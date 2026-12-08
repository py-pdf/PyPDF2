"""Functions to convert an image XObject to an image"""
import functools
from collections.abc import Sequence
from io import BytesIO
from typing import IO, Any, Literal, TypeAlias, cast

from .._configuration import get_configuration
from .._utils import check_if_whitespace_only, logger_warning
from ..constants import ColorSpaces, FilterTypes, ImageAttributes, StreamAttributes
from ..errors import EmptyImageDataError, LimitReachedError, PdfReadError
from ..generic import (
    ArrayObject,
    DecodedStreamObject,
    EncodedStreamObject,
    FloatObject,
    NullObject,
    NumberObject,
    TextStringObject,
    is_null_or_none,
)

try:
    from PIL import Image, UnidentifiedImageError
except ImportError as exception:
    raise ImportError(
        "pillow is required to do image extraction. "
        "It can be installed via 'pip install pypdf[image]'"
    ) from exception

ImageMode: TypeAlias = Literal[
    "", "1", "RGB", "2bits", "4bits", "P", "L", "RGBA", "CMYK"
]

MAX_IMAGE_MODE_NESTING_DEPTH: int = 10

# The maximum valid index value for /Indexed `hival` parameters.
# See section 8.6.6.3 of ISO 32000-2:2020.
_INDEXED_COLOR_SPACE__MAXIMUM_HIVAL = 255

_PROCESS_COLORANTS = ("/Cyan", "/Magenta", "/Yellow", "/Black")


def _get_process_colorant_channels(color_space: Any) -> list[int] | None:
    """
    Return the CMYK channel of each colorant of a /DeviceN space.

    Returns None if the space is something else or uses a colorant which is not a process colorant.
    """
    if not isinstance(color_space, list) or len(color_space) < 2 or color_space[0] != "/DeviceN":
        return None
    colorants = color_space[1].get_object()
    if (
        not isinstance(colorants, list)
        or not colorants
        or not all(colorant in _PROCESS_COLORANTS for colorant in colorants)
    ):
        return None
    return [_PROCESS_COLORANTS.index(colorant) for colorant in colorants]


def _get_image_mode(
    color_space: str | list[Any] | Any,
    color_components: int,
    prev_mode: ImageMode,
    depth: int = 0,
) -> tuple[ImageMode, bool]:
    """
    Returns:
        Image mode, not taking into account mask (transparency).
        ColorInversion is required (like for some DeviceCMYK).

    """
    if depth > MAX_IMAGE_MODE_NESTING_DEPTH:
        raise PdfReadError(
            "Color spaces nested too deeply. If required, consider increasing MAX_IMAGE_MODE_NESTING_DEPTH."
        )
    if is_null_or_none(color_space):
        return "", False
    color_space_str: str = ""
    if isinstance(color_space, str):
        color_space_str = color_space
    elif not isinstance(color_space, list):
        raise PdfReadError(
            "Cannot interpret color space", color_space
        )  # pragma: no cover
    elif not color_space:
        return "", False
    elif color_space[0].startswith("/Cal"):  # /CalRGB or /CalGray
        color_space_str = "/Device" + color_space[0][4:]
    elif color_space[0] == "/ICCBased":
        icc_profile = color_space[1].get_object()
        # /N is required, but a profile without it is read with the components known
        color_components = cast(int, icc_profile.get("/N", color_components))
        color_space_str = icc_profile.get("/Alternate", "")
    elif color_space[0] == "/Indexed":
        color_space_str = color_space[1].get_object()
        if _get_process_colorant_channels(color_space_str) is not None:
            color_space_str = ColorSpaces.DEVICE_CMYK
        mode, invert_color = _get_image_mode(
            color_space_str, color_components, prev_mode, depth + 1
        )
        if mode in ("RGB", "CMYK"):
            mode = "P"
        return mode, invert_color
    elif color_space[0] == "/Separation":
        color_space_str = color_space[2].get_object()
        mode, invert_color = _get_image_mode(
            color_space_str, color_components, prev_mode, depth + 1
        )
        return mode, True
    elif color_space[0] == "/DeviceN":
        original_color_space = color_space
        color_components = len(color_space[1])
        color_space_str = color_space[2].get_object()
        if color_space_str == "/DeviceCMYK" and color_components == 1:
            if original_color_space[1][0] != "/Black":
                logger_warning(
                    "Color %(color)s converted to Gray. Please share PDF with pypdf dev team",
                    source=__name__,
                    color=original_color_space[1][0],
                )
            return "L", True
        mode, invert_color = _get_image_mode(
            color_space_str, color_components, prev_mode, depth + 1
        )
        return mode, invert_color

    mode_map: dict[str, ImageMode] = {
        "1bit": "1",  # must be zeroth position: color_components may index the values
        "/DeviceGray": "L",  # must be first position: color_components may index the values
        "palette": "P",  # must be second position: color_components may index the values
        "/DeviceRGB": "RGB",  # must be third position: color_components may index the values
        "/DeviceCMYK": "CMYK",  # must be fourth position: color_components may index the values
        "2bit": "2bits",
        "4bit": "4bits",
    }

    mode_values = list(mode_map.values())
    mode = (
        mode_map.get(color_space_str)
        or (
            mode_values[color_components]
            if 0 <= color_components < len(mode_values)
            else None
        )
        or prev_mode
    )

    return mode, mode == "CMYK"


def bits2byte(
    data: bytes,
    size: tuple[int, int],
    bits: int,
    colors: int = 1,
    scale: bool = False,
) -> bytes:
    configuration = get_configuration()

    # Number of samples per row = pixels per row * components per pixel.
    samples_per_row = size[0] * colors
    buffer_size = samples_per_row * size[1]
    if buffer_size > configuration.image_maximum_buffer_size:
        raise LimitReachedError(
            f"Requested buffer size {buffer_size} exceeds limit of {configuration.image_maximum_buffer_size}."
        )

    byte_buffer = bytearray(buffer_size)
    mask = (1 << bits) - 1
    # Scale a b-bit sample up to the full 0-255 range (e.g. 4-bit 15 -> 255)
    # when the output is consumed directly as color (RGB) rather than as a
    # palette index.
    factor = 255 // mask if scale and mask else 1

    required = size[1] * ((samples_per_row * bits + 7) // 8)
    if (length := len(data)) < required:
        logger_warning("Image data is not rectangular. Adding padding.", source=__name__)
        data += b"\x00" * (required - length)

    data_index = 0
    bit = 8 - bits
    for y in range(size[1]):
        if bit != 8 - bits:
            data_index += 1
            bit = 8 - bits
        for x in range(samples_per_row):
            byte_buffer[x + y * samples_per_row] = (
                ((data[data_index] >> bit) & mask) * factor
            )
            bit -= bits
            if bit < 0:
                data_index += 1
                bit = 8 - bits
    return bytes(byte_buffer)


def _expand_low_bit_samples(
    mode: ImageMode,
    size: tuple[int, int],
    data: bytes,
    color_space: str | ArrayObject,
) -> tuple[ImageMode, bytes]:
    """
    Expand 2- or 4-bit-per-component samples to one byte per component.

    Pillow has no mode for sub-byte samples, so the packed data has to be
    unpacked before an image can be built from it. A single-component
    /DeviceGray image holds grayscale samples, scaled to the full 0-255 range
    as an "L" image. A multi-component space such as /DeviceRGB has interleaved
    color components, also scaled and combined into an "RGB" image. An indexed
    color space keeps its raw sample values as palette indices ("P").

    Returns the resulting mode and data, unchanged when the mode is not a
    low-bit one.
    """
    if mode not in ("2bits", "4bits"):
        return mode, data
    bits = int(mode[0])
    if color_space == "/DeviceRGB":
        return "RGB", bits2byte(data, size, bits, colors=3, scale=True)
    if color_space == "/DeviceGray":
        return "L", bits2byte(data, size, bits, scale=True)
    return "P", bits2byte(data, size, bits)


def _reduce_16_bit_samples(data: bytes, bits_per_component: Any) -> bytes:
    """
    Keep the most significant byte of each big-endian 16-bit sample.

    Pillow has no 16-bit mode for multi-band images, so raw 16-bit samples are
    reduced to 8 bits the same way pdf.js and MuPDF do. The data has to be raw
    samples: a TIFF or PNG container keeps its own sample depth and is left to
    Pillow. Data with 8 bits or fewer per component is returned unchanged.
    """
    if bits_per_component != 16:
        return data
    return data[::2]


# Bytes per pixel Pillow allocates for a single-band image, keyed by mode.
# Pillow keeps one sample of "1", "L" and "P" in one byte, the 16-bit family in
# two and "I"/"F" in four. Image.getmodetype() cannot tell them apart: it
# reports "L" for "1", "L", "P" and the whole 16-bit family.
_SINGLE_BAND_BYTES_PER_PIXEL: dict[str, int] = {
    "1": 1,
    "L": 1,
    "P": 1,
    "I;16": 2,
    "I;16B": 2,
    "I;16L": 2,
    "I;16N": 2,
    "I": 4,
    "F": 4,
}


def _get_allocated_bytes_per_pixel(mode: str) -> int:
    """Bytes Pillow allocates per pixel for a decoded image in the given mode.

    This is the size of the internal pixel, not the size of the raw data: every
    mode with two or more bands is stored in a four-byte pixel, so "RGB",
    "YCbCr", "LAB", "HSV", "LA", "La" and "PA" all take four bytes although
    they have three or two bands. The length of the mode name says nothing
    about it either: "I" and "F" need four bytes per pixel and the 16-bit modes
    two.

    The number of bands is taken from Pillow, so the multi-band half needs no
    table. The four bytes are Pillow's image32 storage, which the API does not
    report: it holds for every mode Pillow had from 8.0.0 to 12.3.0, and the
    test over Image.MODES fails when a release adds a mode, so the assumption
    cannot go stale unnoticed. The width of a single sample is not exposed in a
    version-independent way either, so those modes stay in a table; an unknown
    mode takes four bytes, the safe direction for a limit.
    """
    try:
        bands = Image.getmodebands(mode)
    except KeyError:
        # Not a mode Pillow knows: _get_mode_and_invert_color() returns an empty
        # mode when the color space is missing, and _handle_flate() builds an
        # image from it. Keep the name length so that such data is still
        # reported by Pillow instead of failing here.
        return len(mode)
    if bands > 1:
        return 4
    return _SINGLE_BAND_BYTES_PER_PIXEL.get(mode, 4)


def _validate_image_size(*, mode: str, size: tuple[int, int]) -> tuple[int, int]:
    pixel_count = size[0] * size[1]
    required_byte_count = pixel_count * _get_allocated_bytes_per_pixel(mode)

    configuration = get_configuration()
    if required_byte_count > configuration.image_maximum_buffer_size:
        raise LimitReachedError(
            f"Requested image buffer size {required_byte_count} exceeds limit "
            f"{configuration.image_maximum_buffer_size}."
        )

    return pixel_count, required_byte_count


def _create_image_from_bytes(
    mode: str, size: tuple[int, int], data: bytes
) -> Image.Image:
    pixel_count, _ = _validate_image_size(mode=mode, size=size)

    try:
        img = Image.frombytes(mode, size, data)
    except ValueError as exc:
        data_length = len(data)
        if data_length == 0:
            raise EmptyImageDataError(
                "Data is 0 bytes, cannot process an image from empty data."
            ) from exc
        if data_length % pixel_count != 0:
            raise
        # The expansion factor counts raw samples per pixel, not the bytes
        # Pillow allocates: the modes that reach this function are "1", "L",
        # "P", "RGB", "RGBA" and "CMYK", whose names spell out their samples,
        # so len(mode) is the sample count.
        raw_byte_count = pixel_count * len(mode)
        k = raw_byte_count / data_length
        data = b"".join(bytes((x,) * int(k)) for x in data)
        img = Image.frombytes(mode, size, data)
    return img


def _create_image_from_buffer(*, buf: IO[bytes], formats: tuple[str, ...] | None = None) -> Image.Image:
    image = Image.open(fp=buf, formats=formats)
    _validate_image_size(mode=image.mode, size=image.size)
    return image


def _convert_image(*, image: Image.Image, mode: str) -> Image.Image:
    _validate_image_size(mode=mode, size=image.size)
    return image.convert(mode)


def _resize_image(*, image: Image.Image, size: tuple[int, int]) -> Image.Image:
    _validate_image_size(mode=image.mode, size=size)
    return image.resize(size)


def _merge_image(*, mode: str, bands: Sequence[Image.Image]) -> Image.Image:
    if not bands:
        return Image.merge(mode=mode, bands=bands)
    _validate_image_size(mode=mode, size=bands[0].size)
    return Image.merge(mode=mode, bands=bands)


def __handle_flate__indexed(color_space: ArrayObject) -> tuple[Any, Any, Any, Any]:
    count = len(color_space)
    if count == 4:
        color_space, base, hival, lookup = (value.get_object() for value in color_space)
        return color_space, base, hival, lookup

    # Deal with strange AutoDesk files where `base` and `hival` look like this:
    #   /DeviceRGB\x00255
    element1 = color_space[1]
    element1 = element1 if isinstance(element1, str) else element1.get_object()
    if count == 3 and "\x00" in element1:
        color_space, lookup = color_space[0].get_object(), color_space[2].get_object()
        base, hival = element1.split("\x00")
        hival = int(hival)
        return color_space, base, hival, lookup
    raise PdfReadError(f"Expected color space with 4 values, got {count}: {color_space}")


def __handle_flate__valid_mode(
        *, img: Image.Image, nb: int, base: Any, lookup: Any, mode: ImageMode, conv: str, hival: int,
        is_hival_limited: bool, obj_as_text: str,
) -> tuple[Image.Image, ImageMode]:
    if nb == 0:
        # A two-color lookup needs at least one byte per color, but the
        # base color space resolves to a 1-bit or palette image, or is unknown.
        logger_warning(
            "Cannot apply lookup for base %(base)s to image with mode %(mode)s. "
            "Please share PDF with pypdf dev team",
            source=__name__,
            base=base,
            mode=img.mode,
        )
    elif img.mode == "1":
        # Two values ("high" and "low").
        expected_count = 2 * nb
        actual_count = len(lookup)
        if actual_count != expected_count:
            if actual_count < expected_count:
                logger_warning(
                    "Not enough lookup values: Expected %(expected_count)d, got %(actual_count)d.",
                    source=__name__,
                    expected_count=expected_count,
                    actual_count=actual_count,
                )
                lookup += bytes([0] * (expected_count - actual_count))
            elif not check_if_whitespace_only(lookup[expected_count:]):
                logger_warning(
                    "Too many lookup values: Expected %(expected_count)d, got %(actual_count)d.",
                    source=__name__,
                    expected_count=expected_count,
                    actual_count=actual_count,
                )
            lookup = lookup[:expected_count]
        colors_arr = [lookup[:nb], lookup[nb:]]
        source = _convert_image(image=img, mode="L")
        bands = [
            source.point(
                [low_value] * 128 + [high_value] * 128
            )
            for low_value, high_value in zip(colors_arr[0], colors_arr[1], strict=True)
        ]
        img = bands[0] if nb == 1 else _merge_image(mode=mode, bands=bands)
    else:
        img = _convert_image(image=img, mode=conv)
        if is_hival_limited:
            lookup = lookup[: (hival + 1) * nb]
        if len(lookup) != (hival + 1) * nb:
            logger_warning("Invalid Lookup Table in %(obj_as_text)s", source=__name__, obj_as_text=obj_as_text)
            lookup = None
        elif mode == "L":
            # gray lookup does not work: it is converted to a similar RGB lookup
            lookup = b"".join([bytes([b, b, b]) for b in lookup])
            mode = "RGB"
        elif mode == "CMYK":
            # Convert the CMYK palette to RGB manually. Pillow can unpack
            # CMYK palettes natively since 10.1.0 (see
            # https://github.com/python-pillow/Pillow/pull/7310),
            # but this is not reliable across versions: Starting with
            # Pillow 12.2.0, the palette stays CMYK and `convert("RGB")`
            # does not convert its colors anymore.
            # Pillow rounds the values while this code truncates them, so
            # results can differ by one for some channels.
            _rgb = []
            for _c, _m, _y, _k in (
                    lookup[n: n + 4] for n in range(0, 4 * (len(lookup) // 4), 4)
            ):
                _r = int(255 * (1 - _c / 255) * (1 - _k / 255))
                _g = int(255 * (1 - _m / 255) * (1 - _k / 255))
                _b = int(255 * (1 - _y / 255) * (1 - _k / 255))
                _rgb.append(bytes((_r, _g, _b)))
            lookup = b"".join(_rgb)
            mode = "RGB"
        if lookup is not None:
            img.putpalette(lookup, rawmode=mode)

    # The palette handling above may have replaced a gray or CMYK palette with an
    # RGB one. Return the mode the palette was written in, so the caller picks the
    # same container as the code inlined in _handle_flate() before #4532. This is
    # not always the mode of the returned image: a gray base is converted to "L".
    return _convert_image(image=img, mode="L" if base == ColorSpaces.DEVICE_GRAY else "RGB"), mode


def _handle_flate(
    size: tuple[int, int],
    data: bytes,
    mode: ImageMode,
    color_space: str | ArrayObject,
    colors: int,
    obj_as_text: str,
) -> tuple[Image.Image, str, str, bool]:
    """
    Process image encoded using the zlib/deflate compression method, corresponds to the FlateDecode filter
    Returns img, image_format, extension, color inversion
    """
    base: Any
    hival: Any
    lookup: Any
    if isinstance(color_space, ArrayObject) and color_space[0] == "/Indexed":
        color_space, base, hival, lookup = __handle_flate__indexed(color_space)
    mode, data = _expand_low_bit_samples(mode, size, data, color_space)
    img = _create_image_from_bytes(mode, size, data)
    if color_space == "/Indexed":
        if isinstance(lookup, (EncodedStreamObject, DecodedStreamObject)):
            lookup = lookup.get_data()
        if isinstance(lookup, TextStringObject):
            lookup = lookup.original_bytes
        if isinstance(lookup, str):
            lookup = lookup.encode()

        is_hival_limited = isinstance(hival, (int, float)) and hival > _INDEXED_COLOR_SPACE__MAXIMUM_HIVAL
        if is_hival_limited:
            logger_warning(
                (
                    "hival %(hival)d of /Indexed color space exceeds the maximum of %(limit)d in %(obj_as_text)s. "
                    "Ignoring additional lookup entries."
                ),
                source=__name__,
                hival=hival,
                limit=_INDEXED_COLOR_SPACE__MAXIMUM_HIVAL,
                obj_as_text=obj_as_text,
            )
            hival = _INDEXED_COLOR_SPACE__MAXIMUM_HIVAL

        if (channels := _get_process_colorant_channels(base)) is not None:
            # Put each tint into its own CMYK channel instead of evaluating the tint transform.
            colorant_count = len(channels)
            expected_length = max(0, int(hival + 1)) * colorant_count
            if is_hival_limited:
                lookup = lookup[: expected_length]
            else:
                # Do not convert more than one surplus entry. This keeps a too long lookup invalid
                # for the length check below without converting all of it.
                lookup = lookup[: expected_length + colorant_count]
            cmyk_lookup = bytearray()
            for index in range(0, len(lookup) - colorant_count + 1, colorant_count):
                cmyk = bytearray(4)
                for channel, tint in zip(channels, lookup[index : index + colorant_count], strict=True):
                    cmyk[channel] = tint
                cmyk_lookup += cmyk
            lookup = bytes(cmyk_lookup)
            base = ColorSpaces.DEVICE_CMYK

        try:
            nb, conv, mode = {  # type: ignore[assignment]
                "1": (0, "", ""),
                "L": (1, "P", "L"),
                "P": (0, "", ""),
                "RGB": (3, "P", "RGB"),
                "CMYK": (4, "P", "CMYK"),
            }[_get_image_mode(base, 0, "")[0]]
        except KeyError:  # pragma: no cover
            logger_warning(
                "Base %(base)s not coded. Please share PDF with pypdf dev team",
                source=__name__,
                base=base,
            )
            lookup = None
        else:
            img, mode = __handle_flate__valid_mode(
                img=img, nb=nb, base=base, lookup=lookup, mode=mode, conv=conv, hival=hival,
                is_hival_limited=is_hival_limited, obj_as_text=obj_as_text
            )
    elif not is_null_or_none(color_space) and color_space[0] == "/ICCBased":
        # Exclude pure black-and-white images.
        # TODO: The ICC profile itself is never applied; only the number of components
        #       (/N) and the alternate color space are used to pick the image mode.
        #       Applying the profile would require an actual color transformation,
        #       for example using PIL.ImageCms.
        #       The reload below uses the same mode, size and data as the image which
        #       has already been created above, so it currently does not change the result.
        if mode != "1":
            # Table 65 - Additional Entries Specific to an ICC Profile Stream Dictionary
            mode2 = _get_image_mode(color_space, colors, mode)[0]
            if mode != mode2:
                img = _create_image_from_bytes(mode, size, data)  # reloaded as mode may have changed
    if mode == "CMYK":
        image_format = "TIFF"
        extension = ".tif"
    else:
        image_format = "PNG"
        extension = ".png"  # mime_type: "image/png"
    return img, image_format, extension, False


def _handle_jpx(
    size: tuple[int, int],
    data: bytes,
    mode: ImageMode,
    color_space: str,
    colors: int,
) -> tuple[Image.Image, str, str, bool]:
    """
    Process image encoded as JPX/JPEG2000
    Returns img, image_format, extension, inversion
    """
    img1: Image.Image = _create_image_from_buffer(buf=BytesIO(data), formats=("JPEG2000",))
    mode, invert_color = _get_image_mode(color_space, colors, mode)
    if mode == "":
        mode = cast(ImageMode, img1.mode)
        invert_color = mode == "CMYK"
    if img1.mode == "RGBA" and mode == "RGB":
        mode = "RGBA"
    # we need to convert to the good mode
    if img1.mode == mode or {img1.mode, mode} == {"L", "P"}:  # compare (unordered) sets
        # L and P are indexed modes which should not be changed.
        img = img1
    elif {img1.mode, mode} == {"RGBA", "CMYK"}:
        # RGBA / CMYK are 4bytes encoding where
        # the encoding should be corrected
        img = _create_image_from_bytes(mode, img1.size, img1.tobytes())
    else:  # pragma: no cover
        img = _convert_image(image=img1, mode=mode)
    # CMYK conversion
    # https://stackverflow.com/questions/38855022/
    if img.mode == "CMYK" and color_space == "/ICCBased":
        img = _convert_image(image=img, mode="RGB")
    return img, "JPEG2000", ".jp2", invert_color


def _apply_decode(
    img: Image.Image,
    x_object: dict[str, Any],
    lfilters: FilterTypes,
    color_space: str | list[Any] | Any,
    invert_color: bool,
) -> Image.Image:
    # CMYK image and other color spaces without decode
    # requires reverting scale (cf p243,2§ last sentence)
    if ImageAttributes.DECODE in x_object:
        decode = x_object[ImageAttributes.DECODE]
        if img.mode == "CMYK" and lfilters == FilterTypes.DCT_DECODE:
            # Adobe writes CMYK JPEGs with inverted component values, which is
            # what the [min max] -> [1 0] remap in the branches below
            # compensates for. An explicit /Decode array is expressed in terms
            # of the true values, so it has to be combined with that inversion
            # rather than replacing it - otherwise an identity /Decode leaves
            # the image inverted (#2931).
            #
            # Substituting s -> 1-s into dmin + s*(dmax-dmin) gives
            # dmax + s*(dmin-dmax), which is the same pair swapped. A malformed
            # odd-length array is left untouched here and dropped with a
            # warning further down.
            decode = [
                value
                for index in range(0, len(decode) - 1, 2)
                for value in (decode[index + 1], decode[index])
            ]
    elif img.mode == "CMYK" and lfilters == FilterTypes.JPX_DECODE:
        decode = [1.0, 0.0] if not invert_color else [0.0, 1.0]
        decode = decode * len(img.getbands())
    elif (img.mode == "CMYK" and lfilters == FilterTypes.DCT_DECODE) or (invert_color and img.mode == "L"):
        decode = [1.0, 0.0] * len(img.getbands())
    else:
        decode = None

    if (
        isinstance(color_space, ArrayObject)
        and color_space[0].get_object() == "/Indexed"
    ):
        decode = None  # decode is meaningless if Indexed
    if (
        isinstance(color_space, ArrayObject)
        and color_space[0].get_object() == "/Separation"
    ):
        decode = [1.0, 0.0] * len(img.getbands())
    if decode is not None and (
        not isinstance(decode, list) or len(decode) % 2 != 0
    ):
        # /Decode is read straight from the image dictionary and must hold an
        # even number of values (a [min max] pair per component). A malformed
        # array would otherwise read past its end at decode[i + 1]; drop it and
        # render the image without the remap.
        logger_warning(
            "Ignoring malformed /Decode array %(decode)s; expected an even number of values.",
            source=__name__,
            decode=decode,
        )
        decode = None
    if decode is not None and not all(decode[i] == i % 2 for i in range(len(decode))):
        lut: list[int] = []
        for i in range(0, len(decode), 2):
            dmin = decode[i]
            dmax = decode[i + 1]
            lut.extend(
                round(255.0 * (j / 255.0 * (dmax - dmin) + dmin)) for j in range(256)
            )
        img = img.point(lut)
    return img


def _get_mode_and_invert_color(
    x_object: dict[str, Any], colors: int, color_space: str | list[Any] | Any
) -> tuple[ImageMode, bool]:
    bits = x_object.get("/BitsPerComponent", 8)
    if (
        ImageAttributes.COLOR_SPACE in x_object
        and x_object[ImageAttributes.COLOR_SPACE] == ColorSpaces.DEVICE_RGB
        and bits >= 8
    ):
        # Full-width /DeviceRGB samples are RGB. Narrower samples stay on
        # the low-bit path so they can be expanded (#3367).
        return "RGB", False
    if bits < 8:
        mode, invert_color = _get_image_mode(
            f"{bits}bit", 0, ""
        )
    else:
        mode, invert_color = _get_image_mode(
            color_space,
            2
            if (
                colors == 1
                and (
                    not is_null_or_none(color_space)
                    and "Gray" not in color_space
                )
            )
            else colors,
            "",
        )
    return mode, invert_color


@functools.lru_cache(maxsize=16)
def _build_matte_lut(matte_component: float) -> bytes:
    """Build a 65536-byte lookup table indexed by ``(alpha << 8) | color``."""
    m = matte_component * 255.0
    rows = [bytes(range(256))]
    for a in range(1, 256):
        inv_alpha = 255.0 / a
        rows.append(
            bytes(
                min(255, max(0, round(m + (c - m) * inv_alpha)))
                for c in range(256)
            )
        )
    return b"".join(rows)


def _unpremultiply_matte(
    img: Image.Image,
    alpha: Image.Image,
    s_mask: Any,
) -> Image.Image:
    """
    Undo /Matte preblending on parent image samples using the soft-mask opacity.

    ISO 32000-1:2008, 11.6.5.3 (Table 146): if the soft-mask dictionary has a
    /Matte array [m_1 ... m_n], each parent color component c' was preblended
    as c' = m + alpha * (c - m), so for alpha > 0 the straight component is
    c = m + (c' - m) / alpha, clamped to [0, 1].
    """
    matte = s_mask.get_object().get(ImageAttributes.MATTE, NullObject()).get_object()
    if is_null_or_none(matte):
        return img

    bands = img.split()
    color_bands = bands[:-1] if img.mode in ("LA", "RGBA") else bands

    if not isinstance(matte, ArrayObject) or len(matte) != len(color_bands):
        logger_warning(
            "Ignoring malformed /Matte array %(matte)s; expected %(count)d numeric values.",
            source=__name__,
            matte=matte,
            count=len(color_bands),
        )
        return img

    matte_values: list[float] = []
    for entry in matte:
        value = entry.get_object()
        if not isinstance(value, (NumberObject, FloatObject)):
            logger_warning(
                "Ignoring malformed /Matte array %(matte)s; expected %(count)d numeric values.",
                source=__name__,
                matte=matte,
                count=len(color_bands),
            )
            return img
        matte_values.append(float(value))

    _validate_image_size(mode="I", size=img.size)
    unpremultiplied_bands: list[Image.Image] = []
    for band, matte_component in zip(color_bands, matte_values, strict=True):
        lut = _build_matte_lut(matte_component)
        packed = Image.frombytes(
            "I",
            img.size,
            _merge_image(mode="LA", bands=(band, alpha)).tobytes(),
            "raw",
            "I;16",
        )
        unpremultiplied_bands.append(packed.point(lut, "L"))

    if len(unpremultiplied_bands) == 1:
        return unpremultiplied_bands[0]
    color_mode = "RGB" if len(unpremultiplied_bands) == 3 else img.mode
    return _merge_image(mode=color_mode, bands=unpremultiplied_bands)


def _apply_alpha(
    *,
    img: Image.Image,
    x_object: dict[str, Any],
    obj_as_text: str,
    image_format: str,
    extension: str,
    visited: set[int],
) -> tuple[Image.Image, str, str]:
    if ImageAttributes.S_MASK not in x_object:
        return img, extension, image_format

    s_mask = x_object[ImageAttributes.S_MASK]
    if id(s_mask) in visited:
        # A soft mask that refers back to an image already being
        # converted would recurse until the interpreter runs out of
        # stack. Such a chain cannot describe a real alpha channel, so
        # drop the mask and keep the image we have.
        logger_warning(
            "Ignoring cyclic /SMask reference in %(obj_as_text)s",
            source=__name__,
            obj_as_text=obj_as_text,
        )
        return img, extension, image_format

    alpha = _xobj_to_image(s_mask, visited=visited)[2]
    # TODO: implement mask
    if alpha.mode != "L":
        alpha = _convert_image(image=alpha, mode="L")
    if img.size != alpha.size:
        # Both are mapped onto the unit square, thus a soft mask may use other dimensions than its image.
        alpha = _resize_image(image=alpha, size=img.size)
    if img.mode == "P":
        img = _convert_image(image=img, mode="RGB")
    elif img.mode == "1":
        img = _convert_image(image=img, mode="L")
    img = _unpremultiply_matte(img=img, alpha=alpha, s_mask=s_mask)
    img.putalpha(alpha)

    if "JPEG" in image_format:
        image_format = "JPEG2000"
        extension = ".jp2"
    else:
        image_format = "PNG"
        extension = ".png"

    return img, extension, image_format


def _jpeg_can_be_returned_unchanged(
    x_object: dict[str, Any], color_space: Any
) -> bool:
    """
    Check whether a /DCTDecode image holds a JPEG file that can be returned
    unchanged instead of being decoded and re-encoded (#4434).

    This requires that nothing has to be applied to the decoded data:

    * No /SMask, /Mask or /Decode entry.
    * A plain grayscale or RGB color space (/DeviceGray, /DeviceRGB, /CalGray,
      /CalRGB or /ICCBased with /N 1 or 3). CMYK is excluded because of the
      Adobe inversion handled in _apply_decode().
    """
    if (
        ImageAttributes.S_MASK in x_object
        or ImageAttributes.MASK in x_object
        or ImageAttributes.DECODE in x_object
    ):
        return False
    # Single-element color space arrays are unwrapped by the caller, so both
    # the bare name and the array form have to be accepted here.
    name = (
        color_space[0].get_object()
        if isinstance(color_space, list) and color_space
        else color_space
    )
    if name in (
        ColorSpaces.DEVICE_GRAY,
        ColorSpaces.DEVICE_RGB,
        "/CalGray",
        "/CalRGB",
    ):
        return True
    if name == "/ICCBased" and isinstance(color_space, list) and len(color_space) > 1:
        icc_profile = color_space[1].get_object()
        return icc_profile.get("/N") in (1, 3)
    return False


def _xobj_to_image(
        x_object: dict[str, Any],
        pillow_parameters: dict[str, Any] | None = None,
        visited: set[int] | None = None,
) -> tuple[str | None, bytes, Any]:
    """
    Args:
        x_object:
        pillow_parameters: parameters provided to Pillow Image.save() method,
            cf. <https://pillow.readthedocs.io/en/stable/reference/Image.html#PIL.Image.Image.save>
        visited: Set of id() values of XObjects already being converted higher
            up the /SMask chain, used to detect cyclic soft masks.

    Returns:
        Tuple[file extension, bytes, PIL.Image.Image]

    """
    if visited is None:
        visited = set()
    visited.add(id(x_object))

    # For error reporting
    obj_as_text = (
        x_object.indirect_reference.__repr__()
        if x_object is None  # pragma: no cover
        else x_object.__repr__()
    )

    # Get size and data
    size = (cast(int, x_object[ImageAttributes.WIDTH]), cast(int, x_object[ImageAttributes.HEIGHT]))
    if size[0] <= 0 or size[1] <= 0:
        raise PdfReadError(
            f"Image width and height must be positive, got {size[0]}x{size[1]}."
        )
    data = x_object.get_data()  # type: ignore[attr-defined]
    if isinstance(data, str):  # pragma: no cover
        data = data.encode()
    if len(data) % (size[0] * size[1]) == 1 and data[-1] == 0x0A:  # i.e. '\n'
        data = data[:-1]

    # Get color properties
    colors = x_object.get("/Colors", 1)
    color_space: Any = x_object.get("/ColorSpace", NullObject()).get_object()
    if isinstance(color_space, list) and len(color_space) == 1:
        color_space = color_space[0].get_object()

    mode, invert_color = _get_mode_and_invert_color(x_object, colors, color_space)

    # Get filters
    filters = x_object.get(StreamAttributes.FILTER, NullObject()).get_object()
    # An empty array is a valid way of saying that no filter is applied: treat it
    # like a missing /Filter entry rather than raising IndexError on the lookup.
    last_filter = filters[-1] if filters and isinstance(filters, list) else filters
    decode_parms = x_object.get(StreamAttributes.DECODE_PARMS)
    if decode_parms and isinstance(decode_parms, (tuple, list)):
        decode_parms = decode_parms[0]
    else:
        decode_parms = {}
    if not isinstance(decode_parms, dict):
        decode_parms = {}

    bits_per_component = x_object.get("/BitsPerComponent", 8)

    extension = None
    if last_filter in (FilterTypes.FLATE_DECODE, FilterTypes.RUN_LENGTH_DECODE):
        img, image_format, extension, _ = _handle_flate(
            size,
            _reduce_16_bit_samples(data, bits_per_component),
            mode,
            color_space,
            colors,
            obj_as_text,
        )
    elif last_filter in (FilterTypes.LZW_DECODE, FilterTypes.ASCII_85_DECODE):
        # The filter does not tell which image format the decoded data has, so
        # let Pillow detect it.
        try:
            img = _create_image_from_buffer(buf=BytesIO(data), formats=("TIFF", "PNG"))
        except UnidentifiedImageError:
            # Not a TIFF or PNG container: interpret the data as raw pixel samples.
            fallback_mode, fallback_data = _expand_low_bit_samples(
                mode, size, _reduce_16_bit_samples(data, bits_per_component), color_space
            )
            img = _create_image_from_bytes(fallback_mode, size, fallback_data)
            # There is no format information, thus fall back to the usual one
            # for the filter.
            image_format = "TIFF" if last_filter == FilterTypes.LZW_DECODE else "PNG"
        else:
            image_format = cast(str, img.format)
        extension = ".tiff" if image_format == "TIFF" else ".png"
    elif last_filter == FilterTypes.DCT_DECODE:
        if not pillow_parameters and _jpeg_can_be_returned_unchanged(
            x_object, color_space
        ):
            # The decoded stream data already is the JPEG file, so return it
            # unchanged. Pillow only reads the header and allocates no pixel
            # buffer, but the size limit the user configured still has to be
            # respected, hence _create_image_from_buffer().
            return ".jpg", data, _create_image_from_buffer(
                buf=BytesIO(data), formats=("JPEG",)
            )
        img, image_format, extension = _create_image_from_buffer(buf=BytesIO(data), formats=("JPEG",)), "JPEG", ".jpg"
        # invert_color kept unchanged
    elif last_filter == FilterTypes.JPX_DECODE:
        img, image_format, extension, invert_color = _handle_jpx(
            size, data, mode, color_space, colors
        )
    elif last_filter == FilterTypes.CCITT_FAX_DECODE:
        img, image_format, extension, invert_color = (
            _create_image_from_buffer(buf=BytesIO(data), formats=("TIFF",)),
            "TIFF",
            ".tiff",
            False,
        )
    elif last_filter == FilterTypes.JBIG2_DECODE:
        img, image_format, extension, invert_color = (
            _create_image_from_buffer(buf=BytesIO(data), formats=("PNG", "PPM")),
            "PNG",
            ".png",
            False,
        )
    elif mode == "CMYK":
        img, image_format, extension, invert_color = (
            _create_image_from_bytes(mode, size, _reduce_16_bit_samples(data, bits_per_component)),
            "TIFF",
            ".tif",
            False,
        )
    elif mode == "":
        raise PdfReadError(f"ColorSpace field not found in {x_object}")
    else:
        # Images without a filter (for example inline images) reach Pillow
        # directly, so low-bit samples have to be expanded here as well.
        mode, data = _expand_low_bit_samples(
            mode, size, _reduce_16_bit_samples(data, bits_per_component), color_space
        )
        img, image_format, extension, invert_color = (
            _create_image_from_bytes(mode, size, data),
            "PNG",
            ".png",
            False,
        )

    img = _apply_decode(img, x_object, last_filter, color_space, invert_color)
    img, extension, image_format = _apply_alpha(
        img=img, x_object=x_object, obj_as_text=obj_as_text, image_format=image_format, extension=extension,
        visited=visited,
    )

    if pillow_parameters is None:
        pillow_parameters = {}
    # Preserve JPEG image quality - see issue #3515.
    if image_format == "JPEG":
        # This prevents: Cannot use 'keep' when original image is not a JPEG:
        # "JPEG" is the value of PIL.JpegImagePlugin.JpegImageFile.format
        img.format = "JPEG"
        if "quality" not in pillow_parameters:
            pillow_parameters["quality"] = "keep"

    # Save image to bytes
    img_byte_arr = BytesIO()
    try:
        img.save(img_byte_arr, format=image_format, **pillow_parameters)
    except OSError:  # pragma: no cover  # covered with pillow 10.3
        # in case of we convert to RGBA and then to PNG
        img1 = _convert_image(image=img, mode="RGBA")
        image_format = "PNG"
        extension = ".png"
        img_byte_arr = BytesIO()
        img1.save(img_byte_arr, format=image_format)
    data = img_byte_arr.getvalue()

    try:
        img = _create_image_from_buffer(buf=BytesIO(data), formats=None)
    except MemoryError:  # pragma: no cover  # TODO: BLE001
        raise
    except Exception as exception:
        logger_warning("Failed loading image: %(exception)s", source=__name__, exception=exception)
        img = None  # type: ignore[assignment,unused-ignore]
    return extension, data, img
