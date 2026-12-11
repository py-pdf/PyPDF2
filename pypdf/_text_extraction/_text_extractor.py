# Copyright (c) 2006, Mathieu Fenniak
# Copyright (c) 2007, Ashish Kulkarni <kulkarni.ashish@gmail.com>
#
# All rights reserved.
#
# Redistribution and use in source and binary forms, with or without
# modification, are permitted provided that the following conditions are
# met:
#
# * Redistributions of source code must retain the above copyright notice,
# this list of conditions and the following disclaimer.
# * Redistributions in binary form must reproduce the above copyright notice,
# this list of conditions and the following disclaimer in the documentation
# and/or other materials provided with the distribution.
# * The name of the author may not be used to endorse or promote products
# derived from this software without specific prior written permission.
#
# THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS"
# AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
# IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE
# ARE DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT OWNER OR CONTRIBUTORS BE
# LIABLE FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR
# CONSEQUENTIAL DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF
# SUBSTITUTE GOODS OR SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS
# INTERRUPTION) HOWEVER CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN
# CONTRACT, STRICT LIABILITY, OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE)
# ARISING IN ANY WAY OUT OF THE USE OF THIS SOFTWARE, EVEN IF ADVISED OF THE
# POSSIBILITY OF SUCH DAMAGE.

import math
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, NamedTuple

from .._codecs import encoding_dict_from_named_encoding
from ..generic import DictionaryObject, TextStringObject
from ..generic._font import Font, FontDescriptor
from . import OrientationNotFoundError, crlf_space_check, get_display_str, get_text_operands, mult, orient


def _get_number_operand(operands: list[Any], index: int, default: float) -> float:
    """Return the operand at index as a float, or default if it is missing or not a number."""
    if index < len(operands) and isinstance(operands[index], (int, float)):
        return float(operands[index])
    return default


class _FontState(NamedTuple):
    """Font values the line and word-gap checks use for the text shown before a move."""

    font_resource: DictionaryObject | None
    font_size: float
    synthetic_space_threshold: float
    str_height: float


@dataclass
class _PendingMove:
    """A Td, Tm or T* that no text has been shown after yet."""

    str_widths: float  # Width of the text shown before the first of the moves
    font_state: _FontState  # Font values at the first of the moves


class TextExtraction:
    """
    A class to handle PDF text extraction operations.

    This class encapsulates all the state and operations needed for extracting
    text from PDF content streams, replacing the nested functions and nonlocal
    variables in the original implementation.
    """

    def __init__(self) -> None:
        # Text extraction state variables
        self.cm_matrix: list[float] = [1.0, 0.0, 0.0, 1.0, 0.0, 0.0]
        self.tm_matrix: list[float] = [1.0, 0.0, 0.0, 1.0, 0.0, 0.0]
        self.cm_stack: list[
            tuple[
                list[float],
                DictionaryObject | None,
                Font,
                float,
                float,
                float,
                float,
                float,
            ]
        ] = []

        # Store the last modified matrices; can be an intermediate position
        self.cm_prev: list[float] = [1.0, 0.0, 0.0, 1.0, 0.0, 0.0]
        self.tm_prev: list[float] = [1.0, 0.0, 0.0, 1.0, 0.0, 0.0]

        # Store the position at the beginning of building the text
        self.memo_cm: list[float] = [1.0, 0.0, 0.0, 1.0, 0.0, 0.0]
        self.memo_tm: list[float] = [1.0, 0.0, 0.0, 1.0, 0.0, 0.0]

        self.char_scale = 1.0
        self.char_spacing = 0.0
        self.word_spacing = 0.0
        # The threshold between kerning and a synthetic space, set to 0.475 * space_width.
        # Will be set correctly at first Tf.
        self._synthetic_space_threshold: float = 119
        # The synthetic space threshold from before the last Tf operation
        self._previous_synthetic_space_threshold: float | None = None
        self._actual_str_size: dict[str, float] = {
            "str_widths": 0.0,
            "str_height": 0.0,
        }  # will be set to string length calculation result
        self.TL = 0.0
        self.font_size = 12.0  # init just in case of
        # (axis index, min, max) of baselines kept on the current extracted line.
        self._line_span: tuple[int, float, float] | None = None
        # A Td, Tm or T* that no text has been shown after yet, see process_operation.
        self._pending_move: _PendingMove | None = None

        # Text extraction variables
        self.text: str = ""
        self.output: str = ""
        self.rtl_dir: bool = False  # right-to-left
        self.font_resource: DictionaryObject | None = None
        self.font = Font(
            name = "NotInitialized",
            sub_type="Unknown",
            encoding=encoding_dict_from_named_encoding("cp1252"),  # WinAnsiEncoding
            font_descriptor=FontDescriptor(),
            )
        self.orientations: tuple[int, ...] = (0, 90, 180, 270)
        self.visitor_text: Callable[[Any, Any, Any, Any, Any], None] | None = None
        self.font_resources: dict[str, DictionaryObject] = {}
        self.fonts: dict[str, Font] = {}

        self.operation_handlers = {
            b"BT": self._handle_bt,
            b"ET": self._handle_et,
            b"q": self._handle_save_graphics_state,
            b"Q": self._handle_restore_graphics_state,
            b"cm": self._handle_cm,
            b"Tz": self._handle_tz,
            b"Tc": self._handle_tc,
            b"Tw": self._handle_tw,
            b"TL": self._handle_tl,
            b"Tf": self._handle_tf,
            b"Td": self._handle_td,
            b"Tm": self._handle_tm,
            b"T*": self._handle_t_star,
            b"Tj": self._handle_tj_operation,
        }

    def initialize_extraction(
        self,
        orientations: tuple[int, ...] = (0, 90, 180, 270),
        visitor_text: Callable[[Any, Any, Any, Any, Any], None] | None = None,
        font_resources: dict[str, DictionaryObject] | None = None,
        fonts: dict[str, Font] | None = None
    ) -> None:
        """Initialize the extractor with extraction parameters."""
        self.orientations = orientations
        self.visitor_text = visitor_text
        self.font_resources = font_resources or {}
        self.fonts = fonts or {}

        # Reset state
        self.text = ""
        self.output = ""
        self.rtl_dir = False
        self._line_span = None
        self._pending_move = None

    def compute_str_widths(self, str_widths: float) -> float:
        return str_widths / 1000

    def process_operation(self, operator: bytes, operands: list[Any]) -> None:
        if operator in self.operation_handlers:
            handler = self.operation_handlers[operator]
            if operator == b"Tj" and self._pending_move is not None:
                pending_move = self._pending_move
                self._pending_move = None
                font_state = pending_move.font_state
                threshold_font_size = font_state.font_size
                if (
                    0 < self.font_size < font_state.font_size
                    and self._downward_move_span() >= self.font_size
                ):
                    threshold_font_size = self.font_size
                self._post_process_text_operation(pending_move.str_widths, font_state, threshold_font_size)
            str_widths = handler(operands)

            # Post-process operations that affect text positioning. A move only matters once
            # text is shown from the new position, so it is compared then: a move that is not
            # followed by text, like the T* that ends each text object written by ReportLab,
            # must not break the line when the next text object continues on it.
            # The font values are taken at the first move, as when moves were compared right away,
            # so a smaller font set before a superscript does not make its rise a line break.
            if operator in {b"Td", b"Tm", b"T*"}:
                if self._pending_move is None:
                    self._pending_move = _PendingMove(str_widths or 0.0, self._font_state())
                else:
                    self._pending_move.str_widths += str_widths or 0.0
            elif operator == b"Tj":
                self._post_process_text_operation(str_widths or 0.0)

    def process_tj_offset(self, offset: float) -> None:
        """Add a space for a word gap in a TJ array and count the offset in the text width."""
        # The offset moved the pen, so it counts towards the width and the added space does not.
        # Like the glyph widths, it is scaled horizontally.
        str_widths = self._actual_str_size["str_widths"] - offset * self.font_size * self.char_scale
        # A Tf just before this TJ has already moved the text to the output.
        previous = self.text or self.output
        # A positive offset moves the next glyph back (kerning), so only a negative one can be a gap.
        if -offset >= self._synthetic_space_threshold and previous and previous[-1] not in " \n":
            self.process_operation(b"Tj", [" "])
        self._actual_str_size["str_widths"] = str_widths

    def _downward_move_span(self) -> float:
        """Return the downward distance from the previous text in text-space units, or 0.0."""
        m_prev = mult(self.tm_prev, self.cm_prev)
        m = mult(self.tm_matrix, self.cm_matrix)
        scale_y = math.hypot(m[2], m[3])
        if orient(m) in (0, 180):
            delta = m[5] - m_prev[5]
            is_downward = delta * m[3] < 0
        else:
            delta = m[4] - m_prev[4]
            is_downward = delta * m[2] < 0
        if not is_downward or scale_y == 0:
            return 0.0
        return abs(delta) / scale_y

    def _font_state(self) -> _FontState:
        """Return the font values the line and word-gap checks use for the current text."""
        if self._previous_synthetic_space_threshold is not None:
            synthetic_space_threshold = min(self._synthetic_space_threshold, self._previous_synthetic_space_threshold)
        else:
            synthetic_space_threshold = self._synthetic_space_threshold
        return _FontState(
            self.font_resource, self.font_size, synthetic_space_threshold, self._actual_str_size["str_height"]
        )

    def _post_process_text_operation(
        self,
        str_widths: float,
        font_state: _FontState | None = None,
        threshold_font_size: float | None = None,
    ) -> None:
        """Handle common post-processing for text positioning operations."""
        text_was_empty = self.text == ""
        if font_state is None:
            font_state = self._font_state()
        try:
            self.text, self.output, self.cm_prev, self.tm_prev, self._line_span = crlf_space_check(
                self.text,
                (self.cm_prev, self.tm_prev),
                (self.cm_matrix, self.tm_matrix),
                (self.memo_cm, self.memo_tm),
                font_state.font_resource,
                self.orientations,
                self.output,
                font_state.font_size,
                self.visitor_text,
                str_widths,
                self.compute_str_widths(font_state.synthetic_space_threshold * font_state.font_size),
                font_state.str_height,
                self._line_span,
                threshold_font_size=threshold_font_size,
            )
            if text_was_empty or self.text == "":
                self.memo_cm = self.cm_matrix.copy()
                self.memo_tm = self.tm_matrix.copy()
        except OrientationNotFoundError:
            pass

    def _handle_tj(
        self,
        text: str,
        operands: list[str | TextStringObject],
        cm_matrix: list[float],
        tm_matrix: list[float],
        font_resource: DictionaryObject | None,
        font: Font,
        orientations: tuple[int, ...],
        font_size: float,
        rtl_dir: bool,
        visitor_text: Callable[[Any, Any, Any, Any, Any], None] | None,
        actual_str_size: dict[str, float],
    ) -> tuple[str, bool, dict[str, float]]:
        text_operands, is_str_operands, advance = get_text_operands(
            operands,
            cm_matrix,
            tm_matrix,
            font,
            orientations,
            font_size,
            self.char_spacing,
            self.word_spacing,
            self.char_scale,
        )
        if is_str_operands:
            text += text_operands
        else:
            text, rtl_dir, completed = get_display_str(
                text,
                cm_matrix,
                tm_matrix,  # text matrix
                font_resource,
                font,
                text_operands,
                font_size,
                rtl_dir,
                visitor_text,
            )
            self.output += completed
        actual_str_size["str_widths"] += advance
        actual_str_size["str_height"] = font_size
        return text, rtl_dir, actual_str_size

    def _flush_text(self) -> None:
        """Flush accumulated text to output and call visitor if present."""
        self.output += self.text
        if self.visitor_text is not None:
            self.visitor_text(self.text, self.memo_cm, self.memo_tm, self.font_resource, self.font_size)
        self.text = ""
        self.memo_cm = self.cm_matrix.copy()
        self.memo_tm = self.tm_matrix.copy()

    # Operation handlers

    def _handle_bt(self, operands: list[Any]) -> None:
        """Handle BT (Begin Text) operation - Table 5.4 page 405."""
        self.tm_matrix = [1.0, 0.0, 0.0, 1.0, 0.0, 0.0]
        self._flush_text()

    def _handle_et(self, operands: list[Any]) -> None:
        """Handle ET (End Text) operation - Table 5.4 page 405."""
        self._flush_text()

    def _handle_save_graphics_state(self, operands: list[Any]) -> None:
        """Handle q (Save graphics state) operation - Table 4.7 page 219."""
        self.cm_stack.append(
            (
                self.cm_matrix,
                self.font_resource,
                self.font,
                self.font_size,
                self.char_scale,
                self.char_spacing,
                self.word_spacing,
                self.TL,
            )
        )

    def _handle_restore_graphics_state(self, operands: list[Any]) -> None:
        """Handle Q (Restore graphics state) operation - Table 4.7 page 219."""
        try:
            (
                self.cm_matrix,
                self.font_resource,
                self.font,
                self.font_size,
                self.char_scale,
                self.char_spacing,
                self.word_spacing,
                self.TL,
            ) = self.cm_stack.pop()
        except MemoryError:  # pragma: no cover  # TODO: BLE001
            raise
        except Exception:
            self.cm_matrix = [1.0, 0.0, 0.0, 1.0, 0.0, 0.0]

    def _handle_cm(self, operands: list[Any]) -> None:
        """Handle cm (Modify current matrix) operation - Table 4.7 page 219."""
        self.output += self.text
        if self.visitor_text is not None:
            self.visitor_text(self.text, self.memo_cm, self.memo_tm, self.font_resource, self.font_size)
        self.text = ""
        try:
            self.cm_matrix = mult([float(operand) for operand in operands[:6]], self.cm_matrix)
        except MemoryError:  # pragma: no cover  # TODO: BLE001
            raise
        except Exception:
            self.cm_matrix = [1.0, 0.0, 0.0, 1.0, 0.0, 0.0]
        self.memo_cm = self.cm_matrix.copy()
        self.memo_tm = self.tm_matrix.copy()

    def _handle_tz(self, operands: list[Any]) -> None:
        """Handle Tz (Set horizontal text scaling) operation - Table 5.2 page 398."""
        self.char_scale = _get_number_operand(operands, 0, 100.0) / 100

    def _handle_tc(self, operands: list[Any]) -> None:
        """Handle Tc (Set character spacing) operation - Table 5.2 page 398."""
        self.char_spacing = _get_number_operand(operands, 0, 0.0)

    def _handle_tw(self, operands: list[Any]) -> None:
        """Handle Tw (Set word spacing) operation - Table 5.2 page 398."""
        self.word_spacing = _get_number_operand(operands, 0, 0.0)

    def _handle_tl(self, operands: list[Any]) -> None:
        """Handle TL (Set Text Leading) operation - Table 5.2 page 398."""
        # The leading is measured in unscaled text space units (PDF 32000-1, 9.3.5)
        # and T* applies the text matrix to it, so it must not be scaled here.
        self.TL = _get_number_operand(operands, 0, 0.0)

    def _handle_tf(self, operands: list[Any]) -> None:
        """Handle Tf (Set font size) operation - Table 5.2 page 398."""
        if self.text != "":
            self._previous_synthetic_space_threshold = self._synthetic_space_threshold
            self.output += self.text  # .translate(cmap)
            if self.visitor_text is not None:
                self.visitor_text(self.text, self.memo_cm, self.memo_tm, self.font_resource, self.font_size)
        self.text = ""
        self.memo_cm = self.cm_matrix.copy()
        self.memo_tm = self.tm_matrix.copy()
        try:
            self.font_resource = self.font_resources[operands[0]]
            self.font = self.fonts[operands[0]]
        except (KeyError, IndexError):  # font not found / operand missing
            self.font_resource = None
            font_descriptor = FontDescriptor()
            self.font = Font(
                "Unknown",
                space_width=250,
                encoding=dict.fromkeys(range(256), "�"),
                font_descriptor=font_descriptor,
                character_map={},
            )
        self._synthetic_space_threshold = .475 * self.font.space_width
        try:
            self.font_size = float(operands[1])
        except MemoryError:  # pragma: no cover  # TODO: BLE001
            raise
        except Exception:
            pass  # keep previous size

    def _handle_td(self, operands: list[Any]) -> float:
        """Handle Td (Move text position) operation - Table 5.5 page 406."""
        # A special case is a translating only tm:
        # tm = [1, 0, 0, 1, e, f]
        # i.e. tm[4] += tx, tm[5] += ty.
        tx = _get_number_operand(operands, 0, 0.0)
        ty = _get_number_operand(operands, 1, 0.0)
        self.tm_matrix[4] += tx * self.tm_matrix[0] + ty * self.tm_matrix[2]
        self.tm_matrix[5] += tx * self.tm_matrix[1] + ty * self.tm_matrix[3]
        str_widths = self.compute_str_widths(self._actual_str_size["str_widths"])
        self._actual_str_size["str_widths"] = 0.0
        return str_widths

    def _handle_tm(self, operands: list[Any]) -> float:
        """Handle Tm (Set text matrix) operation - Table 5.5 page 406."""
        try:
            tm_matrix = [float(operand) for operand in operands[:6]]
        except (TypeError, ValueError):
            tm_matrix = []
        # Fall back to the identity matrix when Tm carries the wrong number of
        # operands, mirroring _handle_cm, so the text matrix stays a six-element
        # list and later positioning operators do not read past its end.
        self.tm_matrix = tm_matrix if len(tm_matrix) == 6 else [1.0, 0.0, 0.0, 1.0, 0.0, 0.0]
        str_widths = self.compute_str_widths(self._actual_str_size["str_widths"])
        self._actual_str_size["str_widths"] = 0.0
        return str_widths

    def _handle_t_star(self, operands: list[Any]) -> float:
        """Handle T* (Move to next line) operation - Table 5.5 page 406."""
        self.tm_matrix[4] -= self.TL * self.tm_matrix[2]
        self.tm_matrix[5] -= self.TL * self.tm_matrix[3]
        str_widths = self.compute_str_widths(self._actual_str_size["str_widths"])
        self._actual_str_size["str_widths"] = 0.0
        return str_widths

    def _handle_tj_operation(self, operands: list[Any]) -> float:
        """Handle Tj (Show text) operation - Table 5.5 page 406."""
        if not operands or not isinstance(operands[0], (str, bytes)):
            return 0.0
        self._previous_synthetic_space_threshold = None
        self.text, self.rtl_dir, self._actual_str_size = self._handle_tj(
            self.text,
            operands,
            self.cm_matrix,
            self.tm_matrix,
            self.font_resource,
            self.font,
            self.orientations,
            self.font_size,
            self.rtl_dir,
            self.visitor_text,
            self._actual_str_size,
        )
        return 0.0  # str_widths will be handled in post-processing
