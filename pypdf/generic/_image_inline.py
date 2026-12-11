# Copyright (c) 2024, pypdf contributors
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

import logging
from io import BytesIO
from math import ceil
from typing import IO, Any

from .._configuration import get_configuration
from .._utils import (
    WHITESPACES,
    WHITESPACES_AS_BYTES,
    BinaryStreamType,
    StreamType,
    logger_warning,
    read_non_whitespace,
)
from ..errors import LimitReachedError, PdfReadError, PdfStreamError
from ._data_structures import ContentStream, DictionaryObject, read_object
from ._utils import StreamParsingBudget

logger = logging.getLogger(__name__)

# An inline image should be used only for small images (4096 bytes or less),
# but allow twice this for cases where this has been exceeded.
BUFFER_SIZE = 8192


def _check_end_image_marker(stream: StreamType) -> bool:
    ei_tok = read_non_whitespace(stream)
    ei_tok += stream.read(2)
    stream.seek(-len(ei_tok), 1)
    return ei_tok[:2] == b"EI" and (ei_tok[2:3] == b"" or ei_tok[2:3] in WHITESPACES)


def extract_inline__ascii_hex_decode(stream: StreamType) -> bytes:
    """
    Extract HexEncoded stream from inline image.
    The stream will be moved onto the EI.
    """
    data_out = bytearray()
    # Read data until delimiter > and EI as backup.
    while True:
        data_buffered = read_non_whitespace(stream) + (read_bytes := stream.read(BUFFER_SIZE))
        if not data_buffered or not read_bytes:
            raise PdfReadError("Unexpected end of stream.")
        pos_tok = data_buffered.find(b">")
        if pos_tok >= 0:  # found >
            data_out += data_buffered[: pos_tok + 1]
            stream.seek(-len(data_buffered) + pos_tok + 1, 1)
            break
        pos_ei = data_buffered.find(b"EI")
        if pos_ei >= 0:  # found EI
            stream.seek(-len(data_buffered) + pos_ei - 1, 1)
            c = stream.read(1)
            while c in WHITESPACES:
                stream.seek(-2, 1)
                c = stream.read(1)
                pos_ei -= 1
            data_out += data_buffered[:pos_ei]
            break
        if len(data_buffered) == 2:
            data_out += data_buffered
            raise PdfReadError("Unexpected end of stream.")
        # Neither > nor EI found
        data_out += data_buffered[:-2]
        stream.seek(-2, 1)

    if not _check_end_image_marker(stream):
        raise PdfReadError("EI stream not found.")
    return bytes(data_out)


def extract_inline__ascii85_decode(stream: StreamType) -> bytes:
    """
    Extract A85 stream from inline image.
    The stream will be moved onto the EI.
    """
    data_out = bytearray()
    # Read data until delimiter ~>
    while True:
        data_buffered = read_non_whitespace(stream) + (read_bytes := stream.read(BUFFER_SIZE))
        if not data_buffered or not read_bytes:
            raise PdfReadError("Unexpected end of stream.")
        pos_tok = data_buffered.find(b"~>")
        if pos_tok >= 0:  # found!
            data_out += data_buffered[: pos_tok + 2]
            stream.seek(-len(data_buffered) + pos_tok + 2, 1)
            break
        if len(data_buffered) == 2:  # end of buffer
            data_out += data_buffered
            raise PdfReadError("Unexpected end of stream.")
        data_out += data_buffered[
            :-2
        ]  # back by one char in case of in the middle of ~>
        stream.seek(-2, 1)

    if not _check_end_image_marker(stream):
        raise PdfReadError("EI stream not found.")
    return bytes(data_out)


def _extract_inline__run_length_runs(stream: StreamType) -> bytes | None:
    """
    Read a RunLengthDecode stream by following its own run lengths.

    RunLengthDecode data is self-delimiting (ISO 32000-2, 7.4.5): every run states
    its length, so the EOD can be located without searching for a byte value of 128,
    which marks the EOD in a length position only and is ordinary image data elsewhere.

    Returns:
        The image data if an EOD followed by the `EI` marker has been reached, with the
        stream moved onto the marker. ``None`` otherwise, leaving the position undefined.
    """
    start_position = stream.tell()
    data_out = bytearray()
    window = b""
    index = 0
    while True:
        # A run never spans more than its length byte plus 128 data bytes.
        if len(window) - index < 129:
            window = window[index:] + stream.read(BUFFER_SIZE)
            index = 0
        if index >= len(window):
            # No EOD before the end of the stream.
            return None
        length = window[index]
        if length == 128:  # EOD
            data_out += b"\x80"
            stream.seek(start_position + len(data_out), 0)
            return bytes(data_out) if _check_end_image_marker(stream) else None
        # A length below 128 is followed by length + 1 bytes to copy, a length
        # above it by the single byte to repeat.
        run_size = length + 2 if length < 128 else 2
        run = window[index : index + run_size]
        if len(run) != run_size:
            # Truncated run.
            return None
        data_out += run
        index += run_size


def extract_inline__run_length_decode(stream: StreamType) -> bytes:
    """
    Extract RL (RunLengthDecode) stream from inline image.
    The stream will be moved onto the EI.
    """
    start_position = stream.tell()
    if (data := _extract_inline__run_length_runs(stream)) is not None:
        return data
    stream.seek(start_position, 0)

    data_out = bytearray()
    # The data does not follow ISO 32000-2, 7.4.5, so fall back to searching for the
    # first byte value of 128 and the `EI` marker.
    while True:
        data_buffered = stream.read(BUFFER_SIZE)
        if not data_buffered:
            raise PdfReadError("Unexpected end of stream.")
        pos_tok = data_buffered.find(b"\x80")
        if pos_tok >= 0:  # found
            # There apparently are cases like in issue #3517, where we have an inline image
            # with up to 51 EOD markers. In these cases, be resilient here and use the
            # default `EI` marker detection instead. Please note that this fallback
            # still omits special `EI` handling within the stream, but for now assume that having
            # both of these cases occur at the same time is very unlikely (and the image stream
            # is broken anyway).
            # For now, do not skip over more than one whitespace character.
            after_token = data_buffered[pos_tok + 1 : pos_tok + 4]
            if after_token.startswith(b"EI") or after_token.endswith(b"EI"):
                data_out += data_buffered[: pos_tok + 1]
                stream.seek(-len(data_buffered) + pos_tok + 1, 1)
            else:
                logger_warning("Early EOD in RunLengthDecode of inline image, using fallback.", source=__name__)
                ei_marker = data_buffered.find(b"EI")
                if ei_marker > 0:
                    data_out += data_buffered[: ei_marker]
                    stream.seek(-len(data_buffered) + ei_marker - 1, 1)
            break
        data_out += data_buffered

    if not _check_end_image_marker(stream):
        raise PdfReadError("EI stream not found.")
    return bytes(data_out)


def extract_inline__dct_decode(stream: BinaryStreamType) -> bytes:
    """
    Extract DCT (JPEG) stream from inline image.
    The stream will be moved onto the EI.
    """
    def read(length: int) -> bytes:
        # If 0 bytes are returned, and *size* was not 0, this indicates end of file.
        # If the object is in non-blocking mode and no bytes are available, `None` is returned.
        _result = stream.read(length)
        if _result is None or len(_result) != length:
            raise PdfReadError("Unexpected end of stream.")
        return _result

    data_out = bytearray()
    # Read Blocks of data (ID/Size/data) up to ID=FF/D9
    # https://www.digicamsoft.com/itu/itu-t81-36.html
    not_first = False
    while True:
        c = read(1)
        if not_first or (c == b"\xff"):
            data_out += c
        if c != b"\xff":
            continue
        not_first = True
        c = read(1)
        data_out += c
        if c == b"\xff":
            stream.seek(-1, 1)  # pragma: no cover
        elif c == b"\x00":  # stuffing
            pass
        elif c == b"\xd9":  # end
            break
        elif c in (
            b"\xc0\xc1\xc2\xc3\xc4\xc5\xc6\xc7\xc9\xca\xcb\xcc\xcd\xce\xcf"
            b"\xda\xdb\xdc\xdd\xde\xdf"
            b"\xe0\xe1\xe2\xe3\xe4\xe5\xe6\xe7\xe8\xe9\xea\xeb\xec\xed\xee\xef\xfe"
        ):
            c = read(2)
            data_out += c
            sz = c[0] * 256 + c[1]
            data_out += read(sz - 2)

    if not _check_end_image_marker(stream):
        raise PdfReadError("EI stream not found.")
    return bytes(data_out)


def _is_preceded_by_whitespace(stream_out: BytesIO, position: int) -> bool:
    """
    Check whether the byte in front of `position` is a whitespace.

    Returns:
        Whether the preceding byte is whitespace. If no preceding byte exists,
        returns ``False`` because the ``EI`` marker is at the beginning of the
        image data and is therefore not delimited by anything.
    """
    if position <= 0:
        return False
    saved_position = stream_out.tell()
    # Avoid exporting the BytesIO buffer: PyPy may keep the view alive,
    # preventing later writes from resizing the output stream.
    stream_out.seek(position - 1)
    is_whitespace = stream_out.read(1) in WHITESPACES
    stream_out.seek(saved_position)
    return is_whitespace


def _is_followed_by_closing_operator(stream: StreamType, first_byte: bytes) -> bool:
    """
    Check whether `first_byte` starts an exact `Q` or `EMC` operator.

    `first_byte` has already been consumed from the stream, which is restored to its
    current position afterwards. Looking at this byte alone is not sufficient, as
    binary image data can easily be mistaken for one of these operators.
    """
    position = stream.tell()
    if first_byte == b"Q":
        suffix = stream.read(1)
        is_closing_operator = suffix == b"" or suffix in WHITESPACES
    elif first_byte == b"E":
        suffix = stream.read(3)
        is_closing_operator = suffix[:2] == b"MC" and (suffix[2:3] == b"" or suffix[2:3] in WHITESPACES)
    else:
        is_closing_operator = False
    stream.seek(position, 0)
    return is_closing_operator


def extract_inline_default(stream: StreamType) -> bytes:
    """Legacy method, used by default"""
    stream_out = BytesIO()
    # Read the inline image, while checking for EI (End Image) operator.
    while True:
        data_buffered = stream.read(BUFFER_SIZE)
        if not data_buffered:
            raise PdfReadError("Unexpected end of stream.")
        pos_ei = data_buffered.find(
            b"E"
        )  # We can not look straight for "EI" because it may not have been loaded in the buffer

        if pos_ei == -1:
            stream_out.write(data_buffered)
        else:
            # Write out everything including E (the one from EI to be removed)
            stream_out.write(data_buffered[0 : pos_ei + 1])
            sav_pos_ei = stream_out.tell() - 1
            # Seek back in the stream to read the E next
            stream.seek(pos_ei + 1 - len(data_buffered), 1)
            saved_pos = stream.tell()
            # Check for End Image
            tok2 = stream.read(1)  # I of "EI"
            if tok2 != b"I":
                stream.seek(saved_pos, 0)
                continue
            tok3 = stream.read(1)  # possible space after "EI"
            if tok3 == b"":
                # The `EI` marker is at the very end of the stream. There can be
                # no trailing binary data, so this is unambiguously the end of the
                # inline image (#3468).
                stream.seek(saved_pos - 1, 0)
                stream_out.truncate(sav_pos_ei)
                break
            if tok3 not in WHITESPACES:
                stream.seek(saved_pos, 0)
                continue
            while tok3 in WHITESPACES:
                tok3 = stream.read(1)
            # The `EI` marker should be delimited by whitespace on both sides. Preserve the
            # legacy tolerance for a missing leading delimiter only when it is followed by an
            # exact closing operator, as binary image data would match otherwise.
            if not _is_preceded_by_whitespace(stream_out, sav_pos_ei) and not _is_followed_by_closing_operator(
                stream, tok3
            ):
                stream.seek(saved_pos, 0)
                continue
            if is_followed_by_binary_data(stream):
                # Inline image contains `EI ` sequence usually marking the end of it, but
                # is followed by binary data which does not make sense for the actual end.
                stream.seek(saved_pos, 0)
                continue
            # Data contains [\s]EI[\s](Q|EMC): 4 chars are sufficient
            # remove E(I) wrongly inserted earlier
            stream.seek(saved_pos - 1, 0)
            stream_out.truncate(sav_pos_ei)
            break

    return stream_out.getvalue()


def is_followed_by_binary_data(stream: IO[bytes], length: int = 10) -> bool:
    """
    Check if the next bytes of the stream look like binary image data or regular page content.

    This is just some heuristics due to the PDF specification being too imprecise about
    inline images containing the `EI` marker which would end an image. Starting with PDF 2.0,
    we finally get a mandatory length field, but with (proper) PDF 2.0 support being very limited
    everywhere, we should not expect to be able to remove such hacks in the near future - especially
    considering legacy documents as well.

    The actual implementation draws some inspiration from
    https://github.com/itext/itext-java/blob/9.1.0/kernel/src/main/java/com/itextpdf/kernel/pdf/canvas/parser/util/InlineImageParsingUtils.java
    """
    position = stream.tell()
    data = stream.read(length)
    stream.seek(position)
    if not data:
        return False
    operator_start = None
    operator_end = None

    for index, byte in enumerate(data):
        if byte < 32 and byte not in WHITESPACES_AS_BYTES:
            # This covers all characters not being displayable directly, although omitting whitespace
            # to allow for operator detection.
            return True
        is_whitespace = byte in WHITESPACES_AS_BYTES
        if operator_start is None and not is_whitespace:
            # Interpret all other non-whitespace characters as the start of an operation.
            operator_start = index
        if operator_start is not None and is_whitespace:
            # A whitespace stops an operation.
            # Assume that having an inline image with tons of whitespace is rather unlikely.
            operator_end = index
            break

    if operator_start is None:
        # Inline images should not have tons of whitespaces, which would lead to no operator start.
        return False
    if operator_end is None:
        # We probably are inside an operation.
        operator_end = length
    operator_length = operator_end - operator_start
    operator = data[operator_start:operator_end]
    if operator.startswith(b"/") and operator_length > 1:
        # Name object.
        return False
    if operator.replace(b".", b"").isdigit():
        # Graphics operator, for example a move. A number (integer or float).
        return False
    if operator_length > 3:  # noqa: SIM103
        # Usually, the operators inside a content stream should not have more than three characters,
        # especially after an inline image.
        return True
    return False


def _read_settings_dictionary(
        *,
        content_stream: ContentStream,
        stream: StreamType,
        parsing_budget: StreamParsingBudget,
        remaining_count: int | None
) -> DictionaryObject:
    settings = DictionaryObject()

    while True:
        tok = read_non_whitespace(stream)
        if not tok:
            raise PdfReadError("Unexpected end of stream.")
        stream.seek(-1, 1)
        if tok == b"I":
            # "ID" - begin of image data
            break
        remaining_count = ContentStream._check_limits(
            remaining_elements=remaining_count, parsing_budget=parsing_budget, token_decrement=2
        )

        key = read_object(stream, content_stream.pdf, parsing_budget=parsing_budget)
        _ = read_non_whitespace(stream)
        stream.seek(-1, 1)
        value = read_object(stream, content_stream.pdf, parsing_budget=parsing_budget)
        settings[key] = value

    return settings


def extract_inline__not_set(
        *,
        content_stream: ContentStream,
        saved_position: int,
        settings: DictionaryObject,
        stream: StreamType
) -> bytes:
    color_space = settings.get("/CS", "")
    if isinstance(color_space, list):
        color_space = color_space[0] if color_space else ""
    if not isinstance(color_space, str):
        color_space = ""

    if "RGB" in color_space:
        bytes_per_pixel: float = 3
    elif "CMYK" in color_space:
        bytes_per_pixel = 4
    else:
        bits_per_pixel = settings.get(
            "/BPC",
            8 if color_space in {"/I", "/G", "/Indexed", "/DeviceGray"} else -1,
        )
        if isinstance(bits_per_pixel, (int, float)) and bits_per_pixel > 0:
            bytes_per_pixel = bits_per_pixel / 8.0
        else:
            data = extract_inline_default(stream)

            # Move to the `EI` if possible.
            _ei = read_non_whitespace(stream)
            stream.seek(-1, 1)

            return data

    width = settings.get("/W")
    height = settings.get("/H")
    if not isinstance(width, int) or not isinstance(height, int) or not bytes_per_pixel:
        sample_length = -1
    else:
        sample_length = ceil(width * bytes_per_pixel) * height
    remaining_bytes = len(content_stream._data) - saved_position
    if sample_length > get_configuration().image_maximum_buffer_size:
        # TODO: Replace by general inline image limit and employ everywhere.
        raise LimitReachedError("Requested image size exceeds total limit.")

    if 0 < sample_length < remaining_bytes:
        data = stream.read(sample_length)
    else:
        # Without usable dimensions the raw sample length is unknown;
        # fall back to scanning for the `EI` marker.
        data = extract_inline_default(stream)

    # Move to the `EI` if possible.
    _ei = read_non_whitespace(stream)
    stream.seek(-1, 1)

    return data


def _handle_filters(
        *,
        filters: Any,
        stream: StreamType,
        settings: DictionaryObject,
        content_stream: ContentStream,
        saved_position: int
) -> bytes:
    filter_to_use = filters
    if isinstance(filters, list):
        filter_to_use = filter_to_use[0] if filter_to_use else "not set"
    if not isinstance(filter_to_use, str):
        # A valid filter is a name or an array of names; anything else
        # cannot match the abbreviations below, so treat it as unfiltered.
        filter_to_use = "not set"

    if "AHx" in filter_to_use or "ASCIIHexDecode" in filter_to_use:
        return extract_inline__ascii_hex_decode(stream)
    if "A85" in filter_to_use or "ASCII85Decode" in filter_to_use:
        return extract_inline__ascii85_decode(stream)
    if "RL" in filter_to_use or "RunLengthDecode" in filter_to_use:
        return extract_inline__run_length_decode(stream)
    if "DCT" in filter_to_use or "DCTDecode" in filter_to_use:
        return extract_inline__dct_decode(stream)
    if filter_to_use == "not set":
        return extract_inline__not_set(
            settings=settings, stream=stream, content_stream=content_stream, saved_position=saved_position
        )
    return extract_inline_default(stream)


def read_inline_image(
        *,
        content_stream: ContentStream,
        stream: StreamType,
        parsing_budget: StreamParsingBudget
) -> dict[str, DictionaryObject | bytes]:
    """Begin reading the inline image just after the "BI" - begin image."""
    remaining_count: int | None = get_configuration().dictionary_maximum_element_count

    # First read the dictionary of settings.
    settings = _read_settings_dictionary(
        content_stream=content_stream, stream=stream, parsing_budget=parsing_budget, remaining_count=remaining_count
    )

    # We are at the beginning of ID now.
    read = stream.read(3)
    assert read[:2] == b"ID"

    filters = settings.get("/F", settings.get("/Filter", "not set"))
    saved_position = stream.tell()

    data = _handle_filters(
        filters=filters, stream=stream, settings=settings, content_stream=content_stream, saved_position=saved_position
    )

    ei = stream.read(3)
    # An `EI` at the very end of the stream yields only two bytes; rewinding
    # unconditionally would step back into the marker (#3468).
    if len(ei) == 3:
        stream.seek(-1, 1)
    ei_trailing = ei[2:3]
    if ei[:2] != b"EI" or (ei_trailing != b"" and ei_trailing not in WHITESPACES):
        # Deal with wrong/missing `EI` tags. Example: Wrong dimensions.
        stream.seek(saved_position, 0)
        data = extract_inline_default(stream)
        ei = stream.read(3)
        if len(ei) == 3:
            stream.seek(-1, 1)
        ei_trailing = ei[2:3]
        if ei[:2] != b"EI" or (
            ei_trailing != b"" and ei_trailing not in WHITESPACES
        ):  # pragma: no cover
            # Check the same condition again. This should never fail as
            # edge cases are covered by `extract_inline_default` above,
            # but check this to make sure that we are behind the `EI` afterwards.
            raise PdfStreamError(
                f"Could not extract inline image, even using fallback. Expected 'EI', got {ei!r}"
            )

    return {"settings": settings, "data": data}
