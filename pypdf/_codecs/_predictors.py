"""
Reversal of the predictor functions which may be applied before /FlateDecode or
/LZWDecode encoding.

See §7.4.4.4 LZW and Flate predictor functions of the PDF 2.0 specification.
"""

import math

from pypdf._configuration import get_configuration
from pypdf._utils import logger_warning
from pypdf.constants import LzwFilterParameters
from pypdf.errors import LimitReachedError, PdfReadError
from pypdf.generic import (
    DictionaryObject,
    IndirectObject,
    NumberObject,
    is_null_or_none,
)


class Predictor:
    """
    Reverse the predictor function declared in the decoding parameters of a stream.

    The predictor is independent of the compression itself and thus shared by the
    /FlateDecode and /LZWDecode filters.
    """

    def __init__(self, decode_parms: DictionaryObject | IndirectObject | None) -> None:
        if isinstance(decode_parms, dict):
            parameters = decode_parms
        else:
            if not is_null_or_none(decode_parms):
                logger_warning(
                    "Detected invalid /DecodeParms, results might be incorrect: %(value)s (type %(type_name)s)",
                    source=__name__, value=decode_parms, type_name=decode_parms.__class__.__name__,
                )
            parameters = DictionaryObject()
        self._parameters = parameters

    def decode(self, data: bytes) -> bytes:
        """
        Reverse the predictor function for the given decoded stream data.

        Args:
            data: The decompressed stream data.

        Returns:
            The data with the prediction removed.

        Raises:
            PdfReadError: Unsupported parameters have been found.

        """
        predictor = self._parameters.get("/Predictor", 1)

        # predictor 1 == no predictor
        if predictor == 1:
            return data

        columns, colors, bits_per_component = self._get_parameters(self._parameters)
        configuration = get_configuration()

        # PNG predictor can vary by row and so is the lead byte on each row
        row_length = (
            math.ceil(columns * colors * bits_per_component / 8) + 1
        )  # number of bytes
        if row_length > configuration.flate_maximum_row_length:
            raise LimitReachedError(
                f"Row length of {row_length} exceeds defined limit of {configuration.flate_maximum_row_length}."
            )

        # TIFF prediction:
        if predictor == 2:
            row_length -= 1  # remove the predictor byte
            bpp = row_length // columns
            data_mut = bytearray(data)
            for i in range(len(data_mut)):
                if i % row_length >= bpp:
                    data_mut[i] = (data_mut[i] + data_mut[i - bpp]) % 256
            return bytes(data_mut)
        # PNG prediction:
        if 10 <= predictor <= 15:
            return self._decode_png_prediction(data, columns, row_length)
        raise PdfReadError(f"Unsupported predictor {predictor!r}")

    @staticmethod
    def _get_parameters(parameters: DictionaryObject) -> tuple[int, int, int]:
        # For details, see table 8 of ISO 32000-2:2020.
        def get(key: str, default: int) -> int:
            _value = parameters.get(key, NumberObject(default)).get_object()
            if not isinstance(_value, int) or _value < 1:
                raise PdfReadError(f"Expected positive number for {key}, got {_value}!")
            return _value

        configuration = get_configuration()
        columns = get(key=LzwFilterParameters.COLUMNS, default=1)
        if columns > configuration.flate_maximum_columns:
            raise LimitReachedError(
                f"Number of columns {columns} exceeds defined limit of {configuration.flate_maximum_columns}."
            )

        colors = get(key=LzwFilterParameters.COLORS, default=1)
        if colors > 16:
            raise LimitReachedError(
                f"Color value {colors} exceeds limit of 16. "
                f"Please open an issue if this limits valid use cases."
            )

        bits_per_component = get(key=LzwFilterParameters.BITS_PER_COMPONENT, default=8)
        if bits_per_component > 16:
            raise PdfReadError(f"More than 16 bits per component are not allowed: {bits_per_component}")

        return columns, colors, bits_per_component

    @staticmethod
    def _decode_png_prediction(data: bytes, columns: int, row_length: int) -> bytes:
        # PNG prediction can vary from row to row
        if (remainder := len(data) % row_length) != 0:
            logger_warning("Image data is not rectangular. Adding padding.", source=__name__)
            data += b"\x00" * (row_length - remainder)
            assert len(data) % row_length == 0
        output = bytearray()
        previous_row_data = bytearray(row_length)
        bpp = (row_length - 1) // columns  # recomputed locally to not change params
        # Masks to add all bytes of two rows at once, without carrying over into the next byte.
        low_mask = int.from_bytes(b"\x7f" * row_length, "big")
        high_mask = int.from_bytes(b"\x80" * row_length, "big")
        for row in range(0, len(data), row_length):
            row_data = bytearray(data[row : row + row_length])
            filter_byte = row_data[0]

            if filter_byte == 0:
                # PNG None Predictor
                pass
            elif filter_byte == 1:
                # PNG Sub Predictor
                for i in range(bpp + 1, row_length):
                    row_data[i] = (row_data[i] + row_data[i - bpp]) % 256
            elif filter_byte == 2:
                # PNG Up Predictor
                current = int.from_bytes(row_data, "big")
                previous = int.from_bytes(previous_row_data, "big")
                # The low 7 bits of each byte are added without carrying into the next byte,
                # the high bit of each byte is added with XOR, dropping its carry.
                low_sum = (current & low_mask) + (previous & low_mask)
                high_bits = (current ^ previous) & high_mask
                row_data = bytearray((low_sum ^ high_bits).to_bytes(row_length, "big"))
            elif filter_byte == 3:
                # PNG Average Predictor
                for i in range(1, bpp + 1):
                    floor = previous_row_data[i] // 2
                    row_data[i] = (row_data[i] + floor) % 256
                for i in range(bpp + 1, row_length):
                    left = row_data[i - bpp]
                    floor = (left + previous_row_data[i]) // 2
                    row_data[i] = (row_data[i] + floor) % 256
            elif filter_byte == 4:
                # PNG Paeth Predictor
                for i in range(1, bpp + 1):
                    row_data[i] = (row_data[i] + previous_row_data[i]) % 256
                for i in range(bpp + 1, row_length):
                    left = row_data[i - bpp]
                    up = previous_row_data[i]
                    up_left = previous_row_data[i - bpp]

                    # The distances of p = left + up - up_left to left, up and up_left.
                    # Avoid calling abs() in this innermost loop.
                    dist_left = up - up_left
                    dist_up = left - up_left
                    dist_up_left = dist_left + dist_up
                    if dist_left < 0:
                        dist_left = -dist_left
                    if dist_up < 0:
                        dist_up = -dist_up
                    if dist_up_left < 0:
                        dist_up_left = -dist_up_left

                    if dist_left <= dist_up and dist_left <= dist_up_left:
                        paeth = left
                    elif dist_up <= dist_up_left:
                        paeth = up
                    else:
                        paeth = up_left

                    row_data[i] = (row_data[i] + paeth) % 256
            else:
                raise PdfReadError(
                    f"Unsupported PNG filter {filter_byte!r}"
                )  # pragma: no cover
            previous_row_data = row_data
            output += row_data[1:]
        return bytes(output)
