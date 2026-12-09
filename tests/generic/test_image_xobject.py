"""Test the pypdf.generic._image_xobject module."""
import zlib
from io import BytesIO
from typing import Any

import PIL
import pytest
from PIL import Image, features

from pypdf import PdfReader, PdfWriter, apply_configuration
from pypdf._utils import Version
from pypdf.constants import ColorSpaces, FilterTypes, ImageAttributes, StreamAttributes
from pypdf.errors import EmptyImageDataError, LimitReachedError, PdfReadError
from pypdf.generic import (
    ArrayObject,
    BooleanObject,
    ByteStringObject,
    DecodedStreamObject,
    DictionaryObject,
    EncodedStreamObject,
    FloatObject,
    NameObject,
    NullObject,
    NumberObject,
    PdfObject,
    StreamObject,
    TextStringObject,
)
from pypdf.generic._image_xobject import (
    _convert_image,
    _create_image_from_buffer,
    _create_image_from_bytes,
    _get_allocated_bytes_per_pixel,
    _get_image_mode,
    _get_mode_and_invert_color,
    _get_process_colorant_channels,
    _handle_flate,
    _handle_jpx,
    _merge_image,
    _resize_image,
    _validate_image_size,
    _xobj_to_image,
    bits2byte,
)

from .. import RESOURCE_ROOT, get_data_from_url
from ..utils import get_image_data

_OPENJPEG_VERSION = features.version_codec("jpg_2000")
requires_jpeg2000 = pytest.mark.skipif(
    condition=_OPENJPEG_VERSION is None, reason="Saving JPEG 2000 images requires Pillow with OpenJPEG"
)
requires_cmyk_jpeg2000_saving = pytest.mark.skipif(
    condition=(
        Version(PIL.__version__) < Version("11.1.0")
        or _OPENJPEG_VERSION is None
        or Version(_OPENJPEG_VERSION) < Version("2.5.3")
    ),
    reason="Saving CMYK JPEG 2000 images requires Pillow 11.1.0+ with OpenJPEG 2.5.3+",
)


# A single band value, or one value per band of an RGB, RGBA or CMYK image.
PixelColor = int | tuple[int, int, int] | tuple[int, int, int, int]


def _create_image(
    mode: str, size: tuple[int, int], *, color: PixelColor = 0, diagonal_color: PixelColor | None = None
) -> Image.Image:
    """Create a solid image, optionally with a diagonal line in ``diagonal_color`` from the top left."""
    image = Image.new(mode=mode, size=size, color=color)
    if diagonal_color is not None:
        for i in range(min(size)):
            image.putpixel((i, i), diagonal_color)
    return image


def _handle_flate_indexed_image_mode_1(base: str, lookup_data: bytes) -> Image.Image:
    lookup = DecodedStreamObject()
    lookup.set_data(lookup_data)
    result = _handle_flate(
        size=(3, 3),
        data=b"\x00\xe0\x00",
        mode="1",
        color_space=ArrayObject(
            [NameObject("/Indexed"), NameObject(base), NumberObject(1), lookup]
        ),
        colors=2,
        obj_as_text="dummy",
    )
    return result[0]


@pytest.mark.enable_socket
def test_get_imagemode_recursion_depth() -> None:
    """Avoid infinite recursion for nested color spaces."""
    url = "https://github.com/py-pdf/pypdf/files/12814018/out1.pdf"
    name = "issue2240.pdf"
    # Simple example: Just let the color space object reference itself.
    # The alternative would be to generate a chain of referencing objects.
    content = get_data_from_url(url=url, name=name)
    source = b"\n10 0 obj\n[ /DeviceN [ /HKS#2044#20K /Magenta /Yellow /Black ] 7 0 R 11 0 R 12 0 R ]\nendobj\n"
    target = b"\n10 0 obj\n[ /DeviceN [ /HKS#2044#20K /Magenta /Yellow /Black ] 10 0 R 11 0 R 12 0 R ]\nendobj\n"
    reader = PdfReader(BytesIO(content.replace(source, target)))
    with pytest.raises(
        PdfReadError,
        match=r"Color spaces nested too deeply\. If required, consider increasing MAX_IMAGE_MODE_NESTING_DEPTH\.",
    ):
        reader.pages[0].images[0].image


def test_handle_flate__image_mode_1(caplog: pytest.LogCaptureFixture) -> None:
    data = b"\x00\xe0\x00"
    lookup = DecodedStreamObject()
    expected_data = (
        (66, 66, 66),
        (66, 66, 66),
        (66, 66, 66),
        (0, 19, 55),
        (0, 19, 55),
        (0, 19, 55),
        (66, 66, 66),
        (66, 66, 66),
        (66, 66, 66),
    )

    # No trailing data.
    lookup.set_data(b"\x42\x42\x42\x00\x13\x37")
    result = _handle_flate(
        size=(3, 3),
        data=data,
        mode="1",
        color_space=ArrayObject(
            [NameObject("/Indexed"), NameObject("/DeviceRGB"), NumberObject(1), lookup]
        ),
        colors=2,
        obj_as_text="dummy",
    )
    assert expected_data == get_image_data(result[0])
    assert not caplog.text

    # Trailing whitespace.
    lookup.set_data(b"\x42\x42\x42\x00\x13\x37  \x0a")
    result = _handle_flate(
        size=(3, 3),
        data=data,
        mode="1",
        color_space=ArrayObject(
            [NameObject("/Indexed"), NameObject("/DeviceRGB"), NumberObject(1), lookup]
        ),
        colors=2,
        obj_as_text="dummy",
    )
    assert expected_data == get_image_data(result[0])
    assert not caplog.text

    # Trailing non-whitespace character.
    lookup.set_data(b"\x42\x42\x42\x00\x13\x37\x12")
    result = _handle_flate(
        size=(3, 3),
        data=data,
        mode="1",
        color_space=ArrayObject(
            [
                NameObject("/Indexed"),
                NameObject("/DeviceRGB"),
                NumberObject(1),
                lookup,
            ]
        ),
        colors=2,
        obj_as_text="dummy",
    )
    assert expected_data == get_image_data(result[0])
    assert "Too many lookup values: Expected 6, got 7." in caplog.text

    # Not enough lookup data.
    # `\xe0` of the original input (the middle part) does not use `0x37 = 55` for the lookup
    # here, but received a custom padding of `0`.
    lookup.set_data(b"\x42\x42\x42\x00\x13")
    caplog.clear()
    expected_short_data = tuple([entry if entry[0] == 66 else (0, 19, 0) for entry in expected_data])
    result = _handle_flate(
        size=(3, 3),
        data=data,
        mode="1",
        color_space=ArrayObject(
            [
                NameObject("/Indexed"),
                NameObject("/DeviceRGB"),
                NumberObject(1),
                lookup,
            ]
        ),
        colors=2,
        obj_as_text="dummy",
    )
    assert expected_short_data == get_image_data(result[0])
    assert "Not enough lookup values: Expected 6, got 5." in caplog.text


@pytest.mark.parametrize(
    ("lookup_data", "expected_data"),
    [
        (b"\x00\xff", (0, 0, 0, 255, 255, 255, 0, 0, 0)),
        (b"\xff\x00", (255, 255, 255, 0, 0, 0, 255, 255, 255)),
    ],
)
def test_handle_flate__image_mode_1_device_gray_issue_3850(
        caplog: pytest.LogCaptureFixture,
        lookup_data: bytes,
        expected_data: tuple[int, ...],
) -> None:
    """
    1-bit /Indexed DeviceGray images are extracted with the lookup applied.

    This test is a regression test for issue #3850.
    """
    image = _handle_flate_indexed_image_mode_1("/DeviceGray", lookup_data)
    assert image.mode == "L"
    assert get_image_data(image) == expected_data
    assert not caplog.text


def test_handle_flate__image_mode_1_unsupported_base(caplog: pytest.LogCaptureFixture) -> None:
    """An unknown base resolves to a zero-byte lookup width: skip the lookup with a warning."""
    image = _handle_flate_indexed_image_mode_1("/SomethingUnknown", b"\x00\xff")
    assert image.mode == "RGB"
    assert get_image_data(image) == (
        (0, 0, 0),
        (0, 0, 0),
        (0, 0, 0),
        (255, 255, 255),
        (255, 255, 255),
        (255, 255, 255),
        (0, 0, 0),
        (0, 0, 0),
        (0, 0, 0),
    )
    assert (
        "Cannot apply lookup for base /SomethingUnknown to image with mode 1. "
        "Please share PDF with pypdf dev team"
    ) in caplog.text


def test_create_image_from_bytes__zero_data() -> None:
    mode = "RGB"
    size = (1, 1)
    data = b""

    with pytest.raises(EmptyImageDataError, match=r"Data is 0 bytes, cannot process an image from empty data\."):
        _create_image_from_bytes(mode, size, data)


def test_device_rgb_mode_is_not_overwritten() -> None:
    """8-bit /DeviceRGB stays RGB; sub-byte samples stay on the low-bit path (#3367)."""
    x_object: dict[str, Any] = {
        "/ColorSpace": NameObject("/DeviceRGB"),
        "/BitsPerComponent": NumberObject(8),
    }
    # The generic lookup cannot map this name, so a regression cannot pass by accident.
    mode, invert_color = _get_mode_and_invert_color(
        x_object, colors=1, color_space=NameObject("/UnknownSpace")
    )
    assert mode == "RGB"
    assert invert_color is False

    x_object["/BitsPerComponent"] = NumberObject(4)
    mode, invert_color = _get_mode_and_invert_color(
        x_object, colors=3, color_space=NameObject("/DeviceRGB")
    )
    assert mode == "4bits"
    assert invert_color is False

    stream = DecodedStreamObject()
    stream.update(
        {
            NameObject("/Type"): NameObject("/XObject"),
            NameObject("/Subtype"): NameObject("/Image"),
            NameObject("/Width"): NumberObject(1),
            NameObject("/Height"): NumberObject(1),
            NameObject("/ColorSpace"): NameObject("/DeviceRGB"),
            NameObject("/BitsPerComponent"): NumberObject(8),
        }
    )
    stream.set_data(b"\xff\x00\x00")
    image = _xobj_to_image(stream)[2]
    assert image.mode == "RGB"
    assert image.getpixel((0, 0)) == (255, 0, 0)


def test_handle_flate__autodesk_indexed() -> None:
    reader = PdfReader(RESOURCE_ROOT / "AutoCad_Diagram.pdf")
    page = reader.pages[0]
    for name, image in page.images.items():
        assert isinstance(name, str)
        assert name.startswith("/")
        assert image.image is not None
        image.image.load()

    data = RESOURCE_ROOT.joinpath("AutoCad_Diagram.pdf").read_bytes()
    data = data.replace(b"/DeviceRGB\x00255", b"/DeviceRGB")
    reader = PdfReader(BytesIO(data))
    page = reader.pages[0]
    with pytest.raises(
            PdfReadError,
            match=r"^Expected color space with 4 values, got 3: \['/Indexed', '/DeviceRGB', '\\x00\\x80\\x00\\x80\\x80耀"  # noqa: E501
    ):
        for name, image in page.images.items():
            assert isinstance(name, str)
            assert name.startswith("/")
            assert image.image is not None


@pytest.mark.enable_socket
def test_get_mode_and_invert_color() -> None:
    url = "https://github.com/user-attachments/files/18381726/tika-957721.pdf"
    name = "tika-957721.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    page = reader.pages[12]
    for _name, image in page.images.items():  # noqa: PERF102
        assert image.image is not None
        image.image.load()


@pytest.mark.enable_socket
def test_xobj_to_image__icc_based_without_components() -> None:
    """A real-world PDF with an /ICCBased profile without /N, from the unstructured repository."""
    url = "https://raw.githubusercontent.com/Unstructured-IO/unstructured/main/example-docs/pdf/pdf-bad-color-space.pdf"
    name = "pdf-bad-color-space.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    image = reader.pages[0].images[0].image
    assert image is not None
    image.load()
    assert (image.mode, image.size) == ("RGB", (1142, 507))


@pytest.mark.parametrize(
    ("profile", "colors", "expected"),
    [
        # /N is required, but a profile without it is read with the known components
        pytest.param({}, 3, ("RGB", False), id="no-components-rgb"),
        pytest.param({}, 1, ("L", False), id="no-components-gray"),
        pytest.param({}, 4, ("CMYK", True), id="no-components-cmyk"),
        pytest.param(
            {"/Alternate": NameObject("/DeviceRGB")}, 3, ("RGB", False), id="no-components-with-alternate"
        ),
        # /N still wins when it is given
        pytest.param({"/N": NumberObject(1)}, 3, ("L", False), id="components"),
    ],
)
def test_get_image_mode__icc_based_without_components(
    profile: dict[str, object], colors: int, expected: tuple[str, bool]
) -> None:
    stream = DecodedStreamObject()
    for key, value in profile.items():
        stream[NameObject(key)] = value
    color_space = ArrayObject([NameObject("/ICCBased"), stream])
    assert _get_image_mode(color_space, colors, "") == expected


@pytest.mark.enable_socket
def test_get_imagemode__empty_array() -> None:
    url = "https://github.com/user-attachments/files/23050451/poc.pdf"
    name = "issue3499.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    page = reader.pages[0]

    with pytest.raises(expected_exception=PdfReadError, match=r"^ColorSpace field not found in .+"):
        image = page.images[0].image
        assert image is not None
        image.load()


def test_p_image_with_alpha_mask() -> None:
    """
    A palette image with an /SMask is converted to RGB with the mask as its alpha channel.

    ISO 32000-2:2020, 8.9.5.1 (Table 87) and 11.6.5.2: the soft-mask image
    provides the opacity of each sample. pypdf converts the palette image to
    RGB before adding the alpha channel, and the result is saved as PNG.
    """
    # Generate the base image. Use TIFF as this is easy to do on the fly.
    image = _create_image("P", (10, 10))
    image_data = BytesIO()
    image.save(image_data, format="TIFF")

    # Set the common values.
    x_object = StreamObject()
    mask_object = StreamObject()
    for obj in [x_object, mask_object]:
        obj[NameObject(ImageAttributes.WIDTH)] = NumberObject(image.width)
        obj[NameObject(ImageAttributes.HEIGHT)] = NumberObject(image.height)
        obj[NameObject(StreamAttributes.FILTER)] = NameObject(FilterTypes.CCITT_FAX_DECODE)

    # Set the basic image data.
    x_object.set_data(image_data.getvalue())
    x_object[NameObject(ImageAttributes.COLOR_SPACE)] = TextStringObject("palette")

    # Generate the mask image. Will be a diagonal white stripe.
    mask = _create_image("1", image.size, diagonal_color=1)
    mask_data = BytesIO()
    mask.save(mask_data, format="TIFF")

    # Set the mask data.
    mask_object.set_data(mask_data.getvalue())
    mask_object[NameObject(ImageAttributes.COLOR_SPACE)] = TextStringObject("1bit")

    # Add the mask to the image.
    x_object[NameObject("/SMask")] = mask_object

    # Generate the output image and make sure that the diagonal stripe is present.
    extension, data, image = _xobj_to_image(x_object)
    assert extension == ".png"
    assert data.startswith(b"\x89PNG")
    for i in range(10):
        for j in range(10):
            assert image.getpixel((i, j)) == (0, 0, 0, 255 * (i == j))


@pytest.mark.enable_socket
def test_handle_flate__icc_based__image_mode_1() -> None:
    url = "https://github.com/user-attachments/files/23756943/pypdf_bug_3534_iccbased.pdf"
    name = "issue3534.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    page = reader.pages[0]

    image = page.images[0].image
    assert image is not None
    image.load()
    assert image.size == (64, 64)
    assert image.mode == "1"

    for y in range(64):
        for x in range(64):
            # Determine which chess square this pixel belongs to
            square_x = x // 8
            square_y = y // 8
            is_black_square = (square_x + square_y) % 2 == 1
            assert image.getpixel((x, y)) == 255 * int(not is_black_square)


@requires_cmyk_jpeg2000_saving
def test_handle_jpx__explicit_decode() -> None:
    """
    An explicit /Decode array is applied to JPEG 2000 samples.

    ISO 32000-2:2020, 8.9.5.2: [1 0] for a component inverts it. 7.4.9 only
    ignores /Decode when /ColorSpace is absent.
    """
    stream = StreamObject()
    stream[NameObject("/BitsPerComponent")] = NumberObject(8)
    stream[NameObject("/ColorSpace")] = NameObject("/DeviceCMYK")
    stream[NameObject("/Decode")] = ArrayObject([1, 0, 1, 0, 1, 0, 1, 0])
    stream[NameObject("/Filter")] = NameObject("/JPXDecode")
    stream[NameObject("/Height")] = NumberObject(16)
    stream[NameObject("/Width")] = NumberObject(16)
    # Cyan on the diagonal, no ink elsewhere.
    image_data = BytesIO()
    _create_image("CMYK", (16, 16), diagonal_color=255).save(image_data, format="JPEG2000")
    stream.set_data(image_data.getvalue())

    result = _xobj_to_image(x_object=stream)[2]
    for y in range(16):
        for x in range(16):
            assert result.getpixel((x, y)) == (255 * (x != y), 255, 255, 255), (x, y)


def test_bits2byte__limit() -> None:
    with pytest.raises(
            expected_exception=LimitReachedError,
            match=r"^Requested buffer size 76500000 exceeds limit of 75000000\.$"
    ):
        bits2byte(data=b"TEST", size=(9000, 8500), bits=8)


def test_bits2byte__truncated_data(caplog: pytest.LogCaptureFixture) -> None:
    # 4x4 image at 2 bits per sample needs 4 bytes; provide only 1.
    result = bits2byte(data=b"\x00", size=(4, 4), bits=2)
    assert result == bytes(16)
    assert "Image data is not rectangular. Adding padding." in caplog.text


def test_handle_flate__truncated_2bit_image(caplog: pytest.LogCaptureFixture) -> None:
    # A 3x3 indexed image at 2 bits per sample needs 3 bytes; provide only 1.
    # Padding the missing bytes lets the image still be loaded instead of
    # raising IndexError out of bits2byte.
    lookup = DecodedStreamObject()
    lookup.set_data(bytes([0, 0, 0, 10, 10, 10, 20, 20, 20, 30, 30, 30]))
    result = _handle_flate(
        size=(3, 3),
        data=b"\xe4",
        mode="2bits",
        color_space=ArrayObject(
            [NameObject("/Indexed"), NameObject("/DeviceRGB"), NumberObject(3), lookup]
        ),
        colors=1,
        obj_as_text="dummy",
    )
    image = result[0]
    image.load()
    assert image.mode == "RGB"
    assert image.size == (3, 3)
    assert get_image_data(image) == (
        (30, 30, 30), (20, 20, 20), (10, 10, 10),
        (0, 0, 0), (0, 0, 0), (0, 0, 0),
        (0, 0, 0), (0, 0, 0), (0, 0, 0),
    )
    assert "Image data is not rectangular. Adding padding." in caplog.text


def test_get_imagemode__color_components_out_of_range() -> None:
    """A component count above the known modes must not raise IndexError."""
    # The color space is not one of the recognized names, so the mode is
    # otherwise picked by indexing the mode table with the component count.
    # A crafted value larger than that table previously raised IndexError;
    # it should now fall back to the previous mode.
    assert _get_image_mode("/Unknown", 99, "L") == ("L", False)
    assert _get_image_mode("/Unknown", 99, "") == ("", False)


def test_xobj_to_image__non_positive_dimensions() -> None:
    x_object = StreamObject()
    x_object[NameObject(ImageAttributes.WIDTH)] = NumberObject(0)
    x_object[NameObject(ImageAttributes.HEIGHT)] = NumberObject(1)
    x_object[NameObject("/BitsPerComponent")] = NumberObject(8)
    x_object[NameObject(ImageAttributes.COLOR_SPACE)] = NameObject(ColorSpaces.DEVICE_GRAY)
    x_object.set_data(b"\x00")

    with pytest.raises(
        PdfReadError,
        match=r"^Image width and height must be positive, got 0x1\.$",
    ):
        _xobj_to_image(x_object)


def test_xobj_to_image__color_components_out_of_range() -> None:
    """An image with an out-of-range /Colors value degrades to PdfReadError."""
    x_object = StreamObject()
    x_object[NameObject(ImageAttributes.WIDTH)] = NumberObject(4)
    x_object[NameObject(ImageAttributes.HEIGHT)] = NumberObject(4)
    x_object[NameObject("/BitsPerComponent")] = NumberObject(8)
    x_object[NameObject(ImageAttributes.COLOR_SPACE)] = NameObject("/Unknown")
    x_object[NameObject("/Colors")] = NumberObject(8)
    x_object.set_data(b"\x00" * 16)

    with pytest.raises(PdfReadError, match=r"^ColorSpace field not found in .+"):
        _xobj_to_image(x_object)


@pytest.mark.parametrize(
    "decode",
    [
        ArrayObject([NumberObject(1), NumberObject(0), NumberObject(1)]),
        ArrayObject([NumberObject(1)]),
        NumberObject(1),
    ],
    ids=["odd-length-array", "single-value-array", "not-an-array"],
)
def test_xobj_to_image__malformed_decode(
    decode: PdfObject, caplog: pytest.LogCaptureFixture
) -> None:
    """A /Decode without an even number of values must not raise IndexError."""
    x_object = StreamObject()
    x_object[NameObject(ImageAttributes.WIDTH)] = NumberObject(2)
    x_object[NameObject(ImageAttributes.HEIGHT)] = NumberObject(2)
    x_object[NameObject(ImageAttributes.BITS_PER_COMPONENT)] = NumberObject(8)
    x_object[NameObject(ImageAttributes.COLOR_SPACE)] = NameObject(ColorSpaces.DEVICE_GRAY)
    x_object[NameObject(StreamAttributes.FILTER)] = NameObject(FilterTypes.FLATE_DECODE)
    x_object[NameObject(ImageAttributes.DECODE)] = decode
    x_object.set_data(zlib.compress(bytes([0, 64, 128, 255])))

    _, _, image = _xobj_to_image(x_object)
    image.load()
    assert image.size == (2, 2)
    assert "Ignoring malformed /Decode array" in caplog.text


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        ("1", "8000000000"),
        ("RGB", "32000000000"),
        ("CMYK", "32000000000"),
    ],
)
def test_create_image_from_bytes__limit(mode: str, expected: str) -> None:
    with pytest.raises(
            expected_exception=LimitReachedError,
            match=rf"^Requested image buffer size {expected} exceeds limit 75000000\.$"
    ):
        _ = _create_image_from_bytes(mode=mode, size=(100_000, 80_000), data=b"")


@pytest.mark.parametrize("mode", ["I", "F"])
def test_validate_image_size__four_byte_modes(mode: str) -> None:
    """``I``/``F`` use four bytes per pixel although their name is one character long."""
    with pytest.raises(
        expected_exception=LimitReachedError,
        match=r"^Requested image buffer size 100000000 exceeds limit 75000000\.$",
    ):
        _validate_image_size(mode=mode, size=(5_000, 5_000))


@pytest.mark.parametrize("mode", ["I;16", "I;16B", "I;16L", "I;16N"])
def test_validate_image_size__16_bit_modes(mode: str) -> None:
    """16-bit modes use two bytes per pixel, not the length of their name."""
    assert _validate_image_size(mode=mode, size=(5_000, 5_000)) == (25_000_000, 50_000_000)


@pytest.mark.parametrize("mode", ["LA", "La", "PA", "RGB", "YCbCr", "LAB", "HSV"])
def test_validate_image_size__padded_modes(mode: str) -> None:
    """This test ensures that modes Pillow pads to four bytes are counted as four."""
    with pytest.raises(
        expected_exception=LimitReachedError,
        match=r"^Requested image buffer size 100000000 exceeds limit 75000000\.$",
    ):
        _validate_image_size(mode=mode, size=(5_000, 5_000))


def test_create_image_from_bytes__samples_are_expanded_per_band() -> None:
    """This test ensures that raw data is expanded to the number of bands."""
    image = _create_image_from_bytes(mode="RGB", size=(2, 2), data=b"\x01\x02\x03\x04")
    assert image.getpixel((0, 0)) == (1, 1, 1)


def test_get_allocated_bytes_per_pixel__matches_pillow() -> None:
    """This test ensures that the estimate covers every mode Pillow reports.

    The values are the ``pixelsize`` Pillow sets in ``ImagingNewPrologueSubtype()``
    (``src/libImaging/Storage.c``). Comparing the mode set as well makes a mode
    that a newer Pillow adds show up as a failure instead of silently taking the
    fallback of four bytes.
    """
    expected = {
        "1": 1,
        "I;16": 2,
        "I;16B": 2,
        "I;16L": 2,
        "I;16N": 2,
        "L": 1,
        "LA": 4,
        "La": 4,
        "P": 1,
        "PA": 4,
        "RGB": 4,
        "RGBA": 4,
        "RGBX": 4,
        "RGBa": 4,
        "CMYK": 4,
        "F": 4,
        "HSV": 4,
        "I": 4,
        "LAB": 4,
        "YCbCr": 4,
    }
    assert set(expected) == set(Image.MODES)
    for mode, value in expected.items():
        assert _get_allocated_bytes_per_pixel(mode) == value, mode


def test_validate_image_size__unknown_mode_is_not_rejected() -> None:
    """This test ensures that a missing color space still reaches Pillow.

    ``_get_mode_and_invert_color()`` returns an empty mode when the color space
    is missing and ``_handle_flate()`` builds an image from it, so the empty mode
    must not raise here: the data is malformed and Pillow reports it.
    """
    assert _validate_image_size(mode="", size=(10, 10)) == (100, 0)


def test_create_image_from_buffer__16_bit_png_is_not_rejected() -> None:
    """A 16-bit PNG within the limit must not be rejected as four bytes per pixel."""
    buffer = BytesIO()
    Image.new("I;16", (1_000, 1_000)).save(buffer, format="PNG")
    buffer.seek(0)

    with apply_configuration(image_maximum_buffer_size=3_000_000):
        image = _create_image_from_buffer(buf=buffer, formats=("PNG",))

    assert image.mode == "I;16"
    assert image.size == (1_000, 1_000)


def test_create_image_from_buffer__32_bit_tiff_is_limited() -> None:
    """A 32-bit TIFF is counted as four bytes per pixel instead of one."""
    buffer = BytesIO()
    Image.new("I", (1_000, 1_000)).save(buffer, format="TIFF")
    buffer.seek(0)

    with apply_configuration(image_maximum_buffer_size=3_000_000), pytest.raises(
        expected_exception=LimitReachedError,
        match=r"^Requested image buffer size 4000000 exceeds limit 3000000\.$",
    ):
        _create_image_from_buffer(buf=buffer, formats=("TIFF",))


def _minimal_image_xobject() -> StreamObject:
    """Build the smallest image XObject _xobj_to_image will decode."""
    stream = StreamObject()
    stream[NameObject("/Subtype")] = NameObject("/Image")
    stream[NameObject("/Width")] = NumberObject(1)
    stream[NameObject("/Height")] = NumberObject(1)
    stream[NameObject("/ColorSpace")] = NameObject("/DeviceGray")
    stream[NameObject("/BitsPerComponent")] = NumberObject(8)
    stream.set_data(b"\x00")
    return stream


def test_xobj_to_image__self_referential_smask(
    caplog: pytest.LogCaptureFixture
) -> None:
    """A soft mask pointing at its own image must not recurse."""
    image = _minimal_image_xobject()
    image[NameObject("/SMask")] = image

    extension, _, img = _xobj_to_image(image)

    assert extension == ".png"
    assert img.mode == "L"
    assert "Ignoring cyclic /SMask reference" in caplog.text


def test_xobj_to_image__two_node_smask_cycle(
    caplog: pytest.LogCaptureFixture
) -> None:
    """A -> B -> A soft mask chains must not recurse either."""
    first = _minimal_image_xobject()
    second = _minimal_image_xobject()
    first[NameObject("/SMask")] = second
    second[NameObject("/SMask")] = first

    extension, _, img = _xobj_to_image(first)

    assert extension == ".png"
    # The outer image still gets its mask: the cycle is only broken one level
    # deeper, when the mask's own /SMask points back at an image being converted.
    assert img.mode == "LA"
    assert "Ignoring cyclic /SMask reference" in caplog.text


def test_xobj_to_image__acyclic_smask_still_applied() -> None:
    """The guard must not stop a legitimate soft mask being applied."""
    image = _minimal_image_xobject()
    image[NameObject("/SMask")] = _minimal_image_xobject()

    extension, _, img = _xobj_to_image(image)

    assert extension == ".png"
    assert img.mode == "LA"


def test_xobj_to_image__smask_with_different_size(caplog: pytest.LogCaptureFixture) -> None:
    """A soft mask with other dimensions than its image is scaled to the image size."""
    image = _minimal_image_xobject()
    image[NameObject("/Width")] = NumberObject(2)
    image.set_data(b"\x00\xff")
    mask = _minimal_image_xobject()
    mask[NameObject("/Width")] = NumberObject(4)
    mask[NameObject("/Height")] = NumberObject(2)
    mask.set_data(b"\x80" * 8)
    image[NameObject("/SMask")] = mask

    img = _xobj_to_image(image)[2]

    assert img.mode == "LA"
    assert [img.getpixel((x, 0)) for x in range(2)] == [(0, 128), (255, 128)]
    assert caplog.messages == []


@pytest.mark.parametrize(
    ("image_size", "mask_size", "mask_data", "expected_alpha"),
    [
        ((2, 2), (4, 1), b"\x00\x00\xff\xff", b"\x15\xea\x15\xea"),
        ((4, 1), (2, 1), b"\x00\xff", b"\x00\x35\xca\xff"),
        ((2, 1), (8, 1), b"\x00\x00\x00\xff\x00\x00\x00\x00", b"\x32\x1b"),
    ],
    ids=["other-aspect-ratio", "upscale", "downscale-thin-line"],
)
def test_xobj_to_image__smask_scaled(
    image_size: tuple[int, int], mask_size: tuple[int, int], mask_data: bytes, expected_alpha: bytes
) -> None:
    """
    A soft mask is stretched over its image in each direction separately.

    ISO 32000-1:2008, 11.6.5.3 (Table 145): both images are mapped to the unit square.
    """
    image = _minimal_image_xobject()
    image[NameObject("/Width")] = NumberObject(image_size[0])
    image[NameObject("/Height")] = NumberObject(image_size[1])
    image.set_data(bytes(image_size[0] * image_size[1]))
    mask = _minimal_image_xobject()
    mask[NameObject("/Width")] = NumberObject(mask_size[0])
    mask[NameObject("/Height")] = NumberObject(mask_size[1])
    mask.set_data(mask_data)
    image[NameObject("/SMask")] = mask

    img = _xobj_to_image(image)[2]

    assert img.getchannel("A").tobytes() == expected_alpha


@pytest.mark.parametrize("bits_per_component", [None, 1], ids=["implicit-depth", "explicit-depth"])
def test_xobj_to_image__flate_image_mask(
    bits_per_component: int | None, caplog: pytest.LogCaptureFixture
) -> None:
    image = _minimal_image_xobject()
    del image[NameObject(ImageAttributes.COLOR_SPACE)]
    del image[NameObject(ImageAttributes.BITS_PER_COMPONENT)]
    if bits_per_component is not None:
        image[NameObject(ImageAttributes.BITS_PER_COMPONENT)] = NumberObject(bits_per_component)
    image[NameObject(ImageAttributes.IMAGE_MASK)] = BooleanObject(True)
    image[NameObject(ImageAttributes.WIDTH)] = NumberObject(4)
    image.set_data(b"\xa0")

    extension, _, img = _xobj_to_image(image.flate_encode())

    assert (extension, img.mode, img.size) == (".png", "1", (4, 1))
    assert get_image_data(img) == (255, 0, 255, 0)
    assert not caplog.messages


def test_xobj_to_image__empty_filter_array() -> None:
    """An empty /Filter array means no filter and must not raise IndexError."""
    image = _minimal_image_xobject()
    image[NameObject(StreamAttributes.FILTER)] = ArrayObject([])

    extension, _, img = _xobj_to_image(image)

    # Identical to the same image without any /Filter entry at all.
    expected_extension, _, expected_img = _xobj_to_image(_minimal_image_xobject())
    assert (extension, img.mode, img.tobytes()) == (
        expected_extension, expected_img.mode, expected_img.tobytes()
    )
    assert extension == ".png"


@pytest.mark.parametrize("image_format", ["BMP", "GIF", "PNG", "TIFF"])
def test_xobj_to_image__dct_decode_requires_jpeg(image_format: str) -> None:
    """/DCTDecode data must not be handed to arbitrary Pillow image plugins."""
    data = BytesIO()
    _create_image("L", (1, 1)).save(data, format=image_format)
    image = _minimal_image_xobject()
    image[NameObject(StreamAttributes.FILTER)] = NameObject(FilterTypes.DCT_DECODE)
    image.set_data(data.getvalue())

    with pytest.raises(PIL.UnidentifiedImageError):
        _xobj_to_image(image)

    data = BytesIO()
    _create_image("L", (1, 1)).save(data, format="JPEG")
    image.set_data(data.getvalue())

    extension, _, img = _xobj_to_image(image)

    assert extension == ".jpg"
    assert img.format == "JPEG"


def _create_jpeg_image_xobject(color_space: Any, mode: str = "L", size: tuple[int, int] = (8, 8)) -> StreamObject:
    """Build an image XObject holding a real JPEG file with the given color space."""
    diagonal_colors: dict[str, PixelColor] = {"L": 255, "RGB": (255, 0, 0), "CMYK": (0, 255, 255, 0)}
    data = BytesIO()
    _create_image(mode, size, diagonal_color=diagonal_colors[mode]).save(data, format="JPEG")
    stream = StreamObject()
    stream[NameObject("/Subtype")] = NameObject("/Image")
    stream[NameObject("/Width")] = NumberObject(size[0])
    stream[NameObject("/Height")] = NumberObject(size[1])
    stream[NameObject("/ColorSpace")] = color_space
    stream[NameObject("/BitsPerComponent")] = NumberObject(8)
    stream[NameObject(StreamAttributes.FILTER)] = NameObject(FilterTypes.DCT_DECODE)
    stream.set_data(data.getvalue())
    return stream


@pytest.mark.parametrize(
    ("color_space", "mode"),
    [
        (NameObject(ColorSpaces.DEVICE_GRAY), "L"),
        (NameObject(ColorSpaces.DEVICE_RGB), "RGB"),
        (ArrayObject([NameObject("/CalRGB")]), "RGB"),
        (ArrayObject([NameObject("/CalGray")]), "L"),
    ],
)
def test_xobj_to_image__dct_decode_returns_embedded_jpeg_unchanged(
    color_space: Any, mode: str
) -> None:
    """A plain JPEG is returned byte-identical instead of being re-encoded (#4434)."""
    x_object = _create_jpeg_image_xobject(color_space, mode)
    embedded = x_object.get_data()

    extension, data, img = _xobj_to_image(x_object)

    assert extension == ".jpg"
    assert data == embedded
    assert img.format == "JPEG"
    img.load()
    assert img.size == (8, 8)


@pytest.mark.parametrize(
    ("components", "expected_unchanged"), [(1, True), (3, True), (4, False)]
)
def test_xobj_to_image__dct_decode_icc_based_pass_through(
    components: int, expected_unchanged: bool
) -> None:
    """/ICCBased with 1 or 3 components allows the pass-through, 4 components do not (#4434)."""
    icc_profile = StreamObject()
    icc_profile[NameObject("/N")] = NumberObject(components)
    color_space = ArrayObject([NameObject("/ICCBased"), icc_profile])
    mode = {1: "L", 3: "RGB", 4: "CMYK"}[components]
    x_object = _create_jpeg_image_xobject(color_space, mode)

    _, data, _ = _xobj_to_image(x_object)

    assert (data == x_object.get_data()) is expected_unchanged


def test_xobj_to_image__dct_decode_cmyk_is_reencoded() -> None:
    """CMYK JPEGs keep the re-encoding path with the Adobe inversion (#4434)."""
    x_object = _create_jpeg_image_xobject(NameObject(ColorSpaces.DEVICE_CMYK), "CMYK")
    embedded = x_object.get_data()

    extension, data, img = _xobj_to_image(x_object)

    assert extension == ".jpg"
    assert data != embedded
    assert img.format == "JPEG"
    assert img.mode == "CMYK"


def test_xobj_to_image__dct_decode_with_decode_array_is_reencoded() -> None:
    """A /Decode array must be applied, so the JPEG cannot be passed through (#4434)."""
    x_object = _create_jpeg_image_xobject(NameObject(ColorSpaces.DEVICE_GRAY))
    x_object[NameObject(ImageAttributes.DECODE)] = ArrayObject([0, 1])

    extension, data, _ = _xobj_to_image(x_object)

    assert extension == ".jpg"
    assert data != x_object.get_data()


def test_xobj_to_image__dct_decode_with_smask_is_reencoded() -> None:
    """An /SMask must be applied, so the JPEG cannot be passed through (#4434)."""
    x_object = _create_jpeg_image_xobject(NameObject(ColorSpaces.DEVICE_RGB), "RGB")
    x_object[NameObject(ImageAttributes.S_MASK)] = _minimal_image_xobject()

    extension, data, img = _xobj_to_image(x_object)

    # An alpha channel cannot stay in a plain JPEG, so the image is re-encoded
    # as JPEG 2000 (or PNG when Pillow lacks OpenJPEG).
    assert extension in (".jp2", ".png")
    assert data != x_object.get_data()
    assert img.mode == "RGBA"


def test_xobj_to_image__dct_decode_with_pillow_parameters_is_reencoded() -> None:
    """Explicit Pillow parameters still get a freshly encoded image (#4434)."""
    x_object = _create_jpeg_image_xobject(NameObject(ColorSpaces.DEVICE_RGB), "RGB")

    extension, data, _ = _xobj_to_image(x_object, pillow_parameters={"quality": 75})

    assert extension == ".jpg"
    assert data != x_object.get_data()


def test_xobj_to_image__dct_decode_pass_through_respects_buffer_limit() -> None:
    """The pass-through validates the image size against the configured
    buffer limit just like the re-encoding path (#4434).
    """
    x_object = _create_jpeg_image_xobject(NameObject(ColorSpaces.DEVICE_RGB), "RGB")

    with apply_configuration(image_maximum_buffer_size=10):
        # 8x8 RGB requires 192 bytes, so both paths refuse to decode.
        with pytest.raises(LimitReachedError):
            _xobj_to_image(x_object)
        with pytest.raises(LimitReachedError):
            _xobj_to_image(x_object, pillow_parameters={"quality": 75})


def test_get_imagemode__device_n_single_non_black_cmyk_component(caplog: pytest.LogCaptureFixture) -> None:
    """
    A single-colorant /DeviceN with a /DeviceCMYK alternate is read as inverted gray.

    ISO 32000-2:2020, 8.6.6.5 maps the colorant to the alternate space with a
    tint transform. pypdf skips that and treats the colorant as gray, warning
    when it is not /Black.
    """
    color_space = ArrayObject([
        NameObject("/DeviceN"),
        ArrayObject([NameObject("/Cyan")]),
        NameObject("/DeviceCMYK"),
        DictionaryObject(),
    ])
    assert _get_image_mode(color_space, 1, "") == ("L", True)
    assert caplog.messages == ["Color /Cyan converted to Gray. Please share PDF with pypdf dev team"]


def _create_device_n(*colorants: str) -> ArrayObject:
    return ArrayObject([
        NameObject("/DeviceN"),
        ArrayObject([NameObject(colorant) for colorant in colorants]),
        NameObject("/DeviceCMYK"),
        DictionaryObject(),
    ])


def test_get_process_colorant_channels() -> None:
    """Only a /DeviceN space made of process colorants is mapped to CMYK channels."""
    assert _get_process_colorant_channels(_create_device_n("/Black", "/Cyan")) == [3, 0]
    assert _get_process_colorant_channels(_create_device_n("/Cyan", "/HKS 44 K")) is None
    assert _get_process_colorant_channels(_create_device_n()) is None
    assert _get_process_colorant_channels(NameObject("/DeviceCMYK")) is None
    assert _get_process_colorant_channels(ArrayObject()) is None
    assert _get_process_colorant_channels(ArrayObject([NameObject("/DeviceN")])) is None
    names_not_an_array = DictionaryObject({NameObject("/Cyan"): NumberObject(1)})
    assert _get_process_colorant_channels(ArrayObject([NameObject("/DeviceN"), names_not_an_array])) is None


@pytest.mark.parametrize(
    ("colorants", "lookup_data", "expected_pixels"),
    [
        (["/Cyan"], b"\x00\xff", [(255, 255, 255), (0, 255, 255)]),
        (["/Magenta", "/Black"], b"\x00\x00\xff\x80", [(255, 255, 255), (127, 0, 127)]),
    ],
    ids=["cyan", "magenta-black"],
)
def test_xobj_to_image__indexed_device_n_process_colorants(
    caplog: pytest.LogCaptureFixture, colorants: list[str], lookup_data: bytes, expected_pixels: list[Any]
) -> None:
    """
    An /Indexed lookup over a /DeviceN of process colorants is read as CMYK.

    This test is a regression test for issue #3302.
    """
    lookup = DecodedStreamObject()
    lookup.set_data(lookup_data)
    x_object = EncodedStreamObject()
    x_object[NameObject(ImageAttributes.WIDTH)] = NumberObject(2)
    x_object[NameObject(ImageAttributes.HEIGHT)] = NumberObject(1)
    x_object[NameObject(ImageAttributes.BITS_PER_COMPONENT)] = NumberObject(8)
    x_object[NameObject(ImageAttributes.COLOR_SPACE)] = ArrayObject(
        [NameObject("/Indexed"), _create_device_n(*colorants), NumberObject(1), lookup]
    )
    x_object[NameObject(StreamAttributes.FILTER)] = NameObject(FilterTypes.FLATE_DECODE)
    x_object._data = zlib.compress(b"\x00\x01")

    img = _xobj_to_image(x_object)[2]

    assert img.mode == "RGB"
    assert [img.getpixel((x, 0)) for x in range(2)] == expected_pixels
    assert caplog.messages == []


def test_handle_flate__indexed_lookup_stream_with_str_data() -> None:
    """
    An /Indexed color table is applied when the lookup stream holds str data.

    ISO 32000-2:2020, 8.6.6.3 allows the lookup to be a stream or a byte
    string. pypdf encodes str stream data to bytes before using it.
    """
    lookup = DecodedStreamObject()
    # Pass a str on purpose to test the str handling: set_data() is annotated
    # with bytes, but does not check its argument, so callers can store str.
    lookup.set_data("abcdef")  # type: ignore[arg-type]
    color_space = ArrayObject([NameObject("/Indexed"), NameObject("/DeviceRGB"), NumberObject(1), lookup])
    image = _handle_flate(
        size=(2, 1), data=b"\x00\x01", mode="P", color_space=color_space, colors=1, obj_as_text="dummy"
    )[0]
    assert image.mode == "RGB"
    assert [image.getpixel((x, 0)) for x in range(2)] == [(97, 98, 99), (100, 101, 102)]


def test_handle_flate__icc_based_with_different_component_count() -> None:
    """
    An /ICCBased /N that disagrees with the image does not change how its samples are read.

    ISO 32000-2:2020, 8.6.5.5 (Table 65) requires /N to match the profile.
    pypdf keeps the mode it derived from the image dictionary.
    """
    icc_profile = DecodedStreamObject()
    icc_profile[NameObject("/N")] = NumberObject(1)
    color_space = ArrayObject([NameObject("/ICCBased"), icc_profile])
    image = _handle_flate(
        size=(2, 2), data=bytes(range(12)), mode="RGB", color_space=color_space, colors=3, obj_as_text="dummy"
    )[0]
    assert image.size == (2, 2)
    assert image.tobytes() == bytes(range(12))


@requires_cmyk_jpeg2000_saving
def test_xobj_to_image__jpx_rgba_data_with_cmyk_color_space() -> None:
    """
    Four-channel JPEG 2000 data is reinterpreted as CMYK without conversion.

    ISO 32000-2:2020, 7.4.9: a present /ColorSpace determines how the samples
    are interpreted, and the color space in the JPEG 2000 data is ignored.
    Pillow decodes this data as RGBA; its bytes are reused as C, M, Y, K. The
    fourth channel is black, not opacity, even though /SMaskInData defaults to 0.
    """
    image = _minimal_image_xobject()
    image[NameObject(ImageAttributes.WIDTH)] = NumberObject(4)
    image[NameObject(ImageAttributes.HEIGHT)] = NumberObject(4)
    image[NameObject(ImageAttributes.COLOR_SPACE)] = NameObject(ColorSpaces.DEVICE_CMYK)
    image[NameObject(StreamAttributes.FILTER)] = NameObject(FilterTypes.JPX_DECODE)
    data = BytesIO()
    _create_image("RGBA", (4, 4), color=(1, 2, 3, 4)).save(data, format="JPEG2000")
    image.set_data(data.getvalue())

    extension, _, img = _xobj_to_image(image)

    assert extension == ".jp2"
    assert img.mode == "CMYK"
    assert img.getpixel((0, 0)) == (1, 2, 3, 4)


@requires_cmyk_jpeg2000_saving
def test_handle_jpx__cmyk_image_with_icc_based_color_space() -> None:
    """
    CMYK JPEG 2000 data with the color space /ICCBased is converted to RGB.

    The color space is the name /ICCBased on its own, without the ICC profile
    stream that a well-formed [/ICCBased profile] array carries. _xobj_to_image
    passes this name on for a malformed one-element [/ICCBased] array.

    pypdf-specific, not from ISO 32000-2:2020: Pillow's naive CMYK to RGB
    formula is used; no ICC profile is applied.
    """
    data = BytesIO()
    _create_image("CMYK", (4, 4)).save(data, format="JPEG2000")
    image = _handle_jpx(size=(4, 4), data=data.getvalue(), mode="", color_space="/ICCBased", colors=4)[0]
    assert image.mode == "RGB"
    assert image.getpixel((0, 0)) == (255, 255, 255)


@requires_cmyk_jpeg2000_saving
@pytest.mark.xfail(
    reason="Only the name /ICCBased on its own, not an [/ICCBased profile] array, triggers the CMYK to RGB conversion",
    raises=AssertionError,
    strict=True,
)
def test_xobj_to_image__jpx_cmyk_image_with_icc_based_color_space_array() -> None:
    """
    CMYK JPEG 2000 data with an [/ICCBased profile] color space is converted to RGB.

    This is how the color space appears in a well-formed PDF (ISO 32000-2:2020,
    8.6.5.5), so it should be handled like the name /ICCBased on its own.
    """
    icc_profile = DecodedStreamObject()
    icc_profile[NameObject("/N")] = NumberObject(4)
    image = _minimal_image_xobject()
    image[NameObject(ImageAttributes.WIDTH)] = NumberObject(4)
    image[NameObject(ImageAttributes.HEIGHT)] = NumberObject(4)
    image[NameObject(ImageAttributes.COLOR_SPACE)] = ArrayObject([NameObject("/ICCBased"), icc_profile])
    image[NameObject(StreamAttributes.FILTER)] = NameObject(FilterTypes.JPX_DECODE)
    data = BytesIO()
    _create_image("CMYK", (4, 4)).save(data, format="JPEG2000")
    image.set_data(data.getvalue())

    _, _, img = _xobj_to_image(image)

    assert img.mode == "RGB"
    assert img.getpixel((0, 0)) == (255, 255, 255)


_SMASK_IN_DATA_NOT_READ = pytest.mark.xfail(
    reason="/SMaskInData is not read: the opacity channel is always kept as is", raises=AssertionError, strict=True
)


@requires_jpeg2000
@pytest.mark.parametrize(
    ("smask_in_data", "expected_mode", "expected_pixel"),
    [
        pytest.param(None, "RGB", (10, 20, 30), marks=_SMASK_IN_DATA_NOT_READ, id="absent-defaults-to-0"),
        pytest.param(0, "RGB", (10, 20, 30), marks=_SMASK_IN_DATA_NOT_READ, id="0-ignore-opacity"),
        pytest.param(1, "RGBA", (10, 20, 30, 51), id="1-opacity"),
        pytest.param(2, "RGBA", (50, 100, 150, 51), marks=_SMASK_IN_DATA_NOT_READ, id="2-premultiplied-opacity"),
    ],
)
def test_xobj_to_image__jpx_smask_in_data(
    smask_in_data: int | None, expected_mode: str, expected_pixel: tuple[int, ...]
) -> None:
    """
    /SMaskInData decides how an opacity channel in the JPEG 2000 data is used.

    ISO 32000-2:2020, 7.4.9 and 8.9.5.1 (Table 87): 0, the default, ignores it;
    1 uses it as the soft mask; 2 also uses it, but the color channels have been
    premultiplied with it. The alpha of 51 = 255 / 5 un-premultiplies (10, 20, 30)
    exactly to (50, 100, 150).
    """
    image = _minimal_image_xobject()
    image[NameObject(ImageAttributes.WIDTH)] = NumberObject(4)
    image[NameObject(ImageAttributes.HEIGHT)] = NumberObject(4)
    image[NameObject(ImageAttributes.COLOR_SPACE)] = NameObject(ColorSpaces.DEVICE_RGB)
    image[NameObject(StreamAttributes.FILTER)] = NameObject(FilterTypes.JPX_DECODE)
    if smask_in_data is not None:
        image[NameObject("/SMaskInData")] = NumberObject(smask_in_data)
    data = BytesIO()
    _create_image("RGBA", (4, 4), color=(10, 20, 30, 51)).save(data, format="JPEG2000")
    image.set_data(data.getvalue())

    _, _, img = _xobj_to_image(image)

    assert img.mode == expected_mode
    assert img.getpixel((0, 0)) == expected_pixel


def test_xobj_to_image__jpx_size_limit() -> None:
    side = 70
    image = _create_image(mode="RGB", size=(side, side))
    encoded = BytesIO()
    image.save(
        encoded,
        format="JPEG2000",
        quality_mode="rates",
        quality_layers=[100],
    )
    image.close()

    x_object = DecodedStreamObject()
    x_object.set_data(encoded.getvalue())
    x_object[NameObject("/Type")] = NameObject("/XObject")
    x_object[NameObject("/Subtype")] = NameObject("/Image")
    x_object[NameObject("/Width")] = NumberObject(side)
    x_object[NameObject("/Height")] = NumberObject(side)
    x_object[NameObject("/ColorSpace")] = NameObject("/DeviceRGB")
    x_object[NameObject("/BitsPerComponent")] = NumberObject(8)
    x_object[NameObject("/Filter")] = NameObject("/JPXDecode")

    with apply_configuration(image_maximum_buffer_size=100), \
            pytest.raises(
                expected_exception=LimitReachedError, match=r"^Requested image buffer size 19600 exceeds limit 100\.$"
            ):
        _xobj_to_image(x_object=x_object)


def test_convert_image() -> None:
    image = _create_image(mode="RGB", size=(20, 20))

    with apply_configuration(image_maximum_buffer_size=500):
        _convert_image(image=image, mode="P")

        with pytest.raises(
                expected_exception=LimitReachedError, match=r"^Requested image buffer size 1600 exceeds limit 500\.$"
        ):
            _convert_image(image=image, mode="CMYK")


def test_resize_image() -> None:
    image = _create_image(mode="L", size=(10, 10))

    with apply_configuration(image_maximum_buffer_size=500):
        _resize_image(image=image, size=(20, 20))

        with pytest.raises(
                expected_exception=LimitReachedError, match=r"^Requested image buffer size 900 exceeds limit 500\.$"
        ):
            _resize_image(image=image, size=(30, 30))


def test_merge_image() -> None:
    with pytest.raises(expected_exception=ValueError, match=r"^wrong number of bands$"):
        _merge_image(mode="RGB", bands=[])

    with apply_configuration(image_maximum_buffer_size=100), \
            pytest.raises(
                expected_exception=LimitReachedError, match=r"^Requested image buffer size 6400 exceeds limit 100\.$"
            ):
        _merge_image(mode="RGB", bands=[_create_image(mode="L", size=(40, 40)) for _ in range(3)])


@pytest.mark.parametrize(
    ("base", "entries", "expected_pixels"),
    [
        ("/DeviceGray", [b"\x0a", b"\x14"], [10, 20]),
        ("/DeviceRGB", [b"\x01\x02\x03", b"\x04\x05\x06"], [(1, 2, 3), (4, 5, 6)]),
        ("/DeviceCMYK", [b"\x00\x00\x00\x00", b"\xff\x00\x00\x00"], [(255, 255, 255), (0, 255, 255)]),
    ],
    ids=["device-gray", "device-rgb", "device-cmyk"]
)
def test_handle_flate__indexed_hival_above_maximum(
    caplog: pytest.LogCaptureFixture, base: str, entries: list[bytes], expected_pixels: list[Any]
) -> None:
    """A hival above 255 is limited before the lookup is converted."""
    entry_count = 1000
    lookup = DecodedStreamObject()
    lookup.set_data(b"".join(entries) + bytes(len(entries[0]) * (entry_count - len(entries))))
    color_space = ArrayObject([NameObject("/Indexed"), NameObject(base), NumberObject(entry_count - 1), lookup])

    image = _handle_flate(
        size=(2, 1), data=b"\x00\x01", mode="P", color_space=color_space, colors=1, obj_as_text="dummy"
    )[0]

    assert [image.getpixel((x, 0)) for x in range(2)] == expected_pixels
    assert caplog.messages == [
        "hival 999 of /Indexed color space exceeds the maximum of 255 in dummy. Ignoring additional lookup entries."
    ]


def test_handle_flate__indexed_device_n__hival_above_maximum(caplog: pytest.LogCaptureFixture) -> None:
    """A hival above 255 is limited before a /DeviceN lookup is converted to CMYK."""
    entry_count = 1000
    lookup = DecodedStreamObject()
    lookup.set_data(b"\x00\xff" + bytes(entry_count - 2))
    color_space = ArrayObject(
        [NameObject("/Indexed"), _create_device_n("/Cyan"), NumberObject(entry_count - 1), lookup]
    )

    image = _handle_flate(
        size=(2, 1), data=b"\x00\x01", mode="P", color_space=color_space, colors=1, obj_as_text="dummy"
    )[0]

    assert [image.getpixel((x, 0)) for x in range(2)] == [(255, 255, 255), (0, 255, 255)]
    assert caplog.messages == [
        "hival 999 of /Indexed color space exceeds the maximum of 255 in dummy. Ignoring additional lookup entries."
    ]


def test_handle_flate__indexed_device_n__too_long_lookup(caplog: pytest.LogCaptureFixture) -> None:
    """A /DeviceN lookup with more entries than hival allows is invalid."""
    lookup = DecodedStreamObject()
    lookup.set_data(b"\x00\xff" + bytes(998))
    color_space = ArrayObject([NameObject("/Indexed"), _create_device_n("/Cyan"), NumberObject(1), lookup])

    image = _handle_flate(
        size=(2, 1), data=b"\x00\x01", mode="P", color_space=color_space, colors=1, obj_as_text="dummy"
    )[0]

    assert image.size == (2, 1)
    assert caplog.messages == ["Invalid Lookup Table in dummy"]


def test_handle_flate__indexed_hival_above_maximum__unsupported_base(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A truncated lookup for an unknown base is skipped with a warning.

    This test is a regression test for issue #4532.
    """
    lookup = DecodedStreamObject()
    lookup.set_data(b"\x00\xff")
    color_space = ArrayObject([NameObject("/Indexed"), NameObject("/SomethingUnknown"), NumberObject(999), lookup])

    image = _handle_flate(
        size=(2, 1), data=b"\x00\x01", mode="P", color_space=color_space, colors=1, obj_as_text="dummy"
    )[0]

    assert image.mode == "RGB"
    assert caplog.messages == [
        "hival 999 of /Indexed color space exceeds the maximum of 255 in dummy. Ignoring additional lookup entries.",
        "Cannot apply lookup for base /SomethingUnknown to image with mode P. Please share PDF with pypdf dev team",
    ]


def test_handle_flate__indexed_empty_lookup(caplog: pytest.LogCaptureFixture) -> None:
    """An empty lookup is skipped with a warning instead of raising an error."""
    color_space = ArrayObject(
        [NameObject("/Indexed"), NameObject("/SomethingUnknown"), NumberObject(1), ByteStringObject(b"")]
    )

    image = _handle_flate(
        size=(2, 1), data=b"\x00\x01", mode="P", color_space=color_space, colors=1, obj_as_text="dummy"
    )[0]

    assert image.mode == "RGB"
    assert caplog.messages == [
        "Cannot apply lookup for base /SomethingUnknown to image with mode P. Please share PDF with pypdf dev team",
    ]


@pytest.mark.parametrize(
    ("color_space", "matte", "image_data", "mask_data", "expected_mode", "expected_pixels"),
    [
        pytest.param(
            ColorSpaces.DEVICE_RGB,
            [NumberObject(0), NumberObject(0), NumberObject(0)],
            bytes([51, 51, 51, 0, 0, 0, 10, 20, 30, 200, 0, 0]),
            bytes([51, 0, 255, 51]),
            "RGBA",
            [(255, 255, 255, 51), (0, 0, 0, 0), (10, 20, 30, 255), (255, 0, 0, 51)],
            id="rgb-black-matte-and-clamp-high",
        ),
        pytest.param(
            ColorSpaces.DEVICE_RGB,
            [FloatObject(1.0), FloatObject(0.5), NumberObject(0)],
            bytes([215, 147, 40, 55, 128, 0]),
            bytes([51, 51]),
            "RGBA",
            [(55, 225, 200, 51), (0, 130, 0, 51)],
            id="rgb-mixed-matte-and-clamp-low",
        ),
        pytest.param(
            ColorSpaces.DEVICE_GRAY,
            [NumberObject(1)],
            bytes([215, 255]),
            bytes([51, 0]),
            "LA",
            [(55, 51), (255, 0)],
            id="gray-white-matte",
        ),
        pytest.param(
            ColorSpaces.DEVICE_CMYK,
            [NumberObject(0), NumberObject(0), NumberObject(0), NumberObject(0)],
            bytes([51, 0, 0, 0]),
            bytes([51]),
            "RGBA",
            [(0, 255, 255, 51)],
            id="cmyk-black-zero-matte",
        ),
    ],
)
def test_xobj_to_image__smask_matte_unpremultiply(
    color_space: str,
    matte: list[Any],
    image_data: bytes,
    mask_data: bytes,
    expected_mode: str,
    expected_pixels: list[tuple[int, ...]],
) -> None:
    """
    Parent image samples preblended with /Matte are un-premultiplied using the /SMask alpha.

    ISO 32000-1:2008, 11.6.5.3 (Table 146): c' = m + alpha * (c - m), so for
    alpha > 0 the straight color is c = m + (c' - m) / alpha, clamped to [0, 1].
    Regression test for issue #2256.
    """
    width = len(mask_data)
    image = _minimal_image_xobject()
    image[NameObject(ImageAttributes.WIDTH)] = NumberObject(width)
    image[NameObject(ImageAttributes.HEIGHT)] = NumberObject(1)
    image[NameObject(ImageAttributes.COLOR_SPACE)] = NameObject(color_space)
    image.set_data(image_data)

    mask = _minimal_image_xobject()
    mask[NameObject(ImageAttributes.WIDTH)] = NumberObject(width)
    mask[NameObject(ImageAttributes.HEIGHT)] = NumberObject(1)
    mask[NameObject(ImageAttributes.MATTE)] = ArrayObject(matte)
    mask.set_data(mask_data)
    image[NameObject(ImageAttributes.S_MASK)] = mask

    _, _, result = _xobj_to_image(image)

    assert result.mode == expected_mode
    assert [result.getpixel((x, 0)) for x in range(width)] == expected_pixels


@requires_jpeg2000
def test_xobj_to_image__smask_matte_on_rgba_source_and_null_matte() -> None:
    """An RGBA source with an external /SMask + /Matte un-premultiplies its 3 color bands; /Matte null is a no-op."""
    data = BytesIO()
    _create_image("RGBA", (2, 1), color=(51, 51, 51, 255)).save(data, format="PNG")
    image = _minimal_image_xobject()
    image[NameObject(ImageAttributes.WIDTH)] = NumberObject(2)
    image[NameObject(ImageAttributes.HEIGHT)] = NumberObject(1)
    image[NameObject(ImageAttributes.COLOR_SPACE)] = NameObject(ColorSpaces.DEVICE_RGB)
    image[NameObject(StreamAttributes.FILTER)] = NameObject(FilterTypes.LZW_DECODE)
    image.set_data(data.getvalue())

    mask = _minimal_image_xobject()
    mask[NameObject(ImageAttributes.WIDTH)] = NumberObject(2)
    mask[NameObject(ImageAttributes.HEIGHT)] = NumberObject(1)
    mask[NameObject(ImageAttributes.MATTE)] = ArrayObject([NumberObject(0), NumberObject(0), NumberObject(0)])
    mask.set_data(bytes([51, 255]))
    image[NameObject(ImageAttributes.S_MASK)] = mask

    _, _, result = _xobj_to_image(image)
    assert result.mode == "RGBA"
    assert [result.getpixel((0, 0)), result.getpixel((1, 0))] == [(255, 255, 255, 51), (51, 51, 51, 255)]

    # Explicit NullObject /Matte leaves samples untouched without warning.
    mask[NameObject(ImageAttributes.MATTE)] = NullObject()
    _, _, result_null = _xobj_to_image(image)
    assert result_null.getpixel((0, 0)) == (51, 51, 51, 51)


@pytest.mark.parametrize(
    "matte",
    [
        NumberObject(0),
        ArrayObject([NumberObject(0), NumberObject(0)]),
        ArrayObject([NumberObject(0), NameObject("/Bad"), NumberObject(0)]),
        ArrayObject([BooleanObject(True), NumberObject(0), NumberObject(0)]),
    ],
    ids=["not-an-array", "wrong-length", "non-numeric-item", "boolean-item"],
)
def test_xobj_to_image__malformed_smask_matte(
    matte: PdfObject, caplog: pytest.LogCaptureFixture
) -> None:
    """A malformed /Matte entry logs a warning and leaves parent image samples unchanged."""
    image = _minimal_image_xobject()
    image[NameObject(ImageAttributes.COLOR_SPACE)] = NameObject(ColorSpaces.DEVICE_RGB)
    image.set_data(bytes([51, 51, 51]))

    mask = _minimal_image_xobject()
    mask[NameObject(ImageAttributes.MATTE)] = matte
    mask.set_data(bytes([51]))
    image[NameObject(ImageAttributes.S_MASK)] = mask

    _, _, result = _xobj_to_image(image)

    assert result.getpixel((0, 0)) == (51, 51, 51, 51)
    assert "Ignoring malformed /Matte array" in caplog.text


@requires_jpeg2000
def test_image_replace__preserves_dct_smask_matte_colors_issue_2256() -> None:
    """Replacing a JPEG image that has an /SMask with /Matte [0 0 0] preserves straight RGB colors (#2256)."""
    jpeg_buf = BytesIO()
    # Preblended white (255, 255, 255) over black matte [0, 0, 0] at alpha = 51 -> (51, 51, 51).
    Image.new("RGB", (8, 8), color=(51, 51, 51)).save(jpeg_buf, format="JPEG", quality=100, subsampling=0)

    source_writer = PdfWriter()
    page = source_writer.add_blank_page(width=100, height=100)

    indirect_zero = source_writer._add_object(NumberObject(0))
    mask_stream = EncodedStreamObject()
    mask_stream.update(
        {
            NameObject(ImageAttributes.TYPE): NameObject("/XObject"),
            NameObject(ImageAttributes.SUBTYPE): NameObject("/Image"),
            NameObject(ImageAttributes.WIDTH): NumberObject(8),
            NameObject(ImageAttributes.HEIGHT): NumberObject(8),
            NameObject(ImageAttributes.COLOR_SPACE): NameObject(ColorSpaces.DEVICE_GRAY),
            NameObject(ImageAttributes.BITS_PER_COMPONENT): NumberObject(8),
            NameObject(StreamAttributes.FILTER): NameObject(FilterTypes.FLATE_DECODE),
            NameObject(ImageAttributes.MATTE): ArrayObject([indirect_zero, NumberObject(0), NumberObject(0)]),
        }
    )
    mask_stream._data = zlib.compress(bytes([51] * 64))
    mask_ref = source_writer._add_object(mask_stream)

    img_stream = EncodedStreamObject()
    img_stream.update(
        {
            NameObject(ImageAttributes.TYPE): NameObject("/XObject"),
            NameObject(ImageAttributes.SUBTYPE): NameObject("/Image"),
            NameObject(ImageAttributes.WIDTH): NumberObject(8),
            NameObject(ImageAttributes.HEIGHT): NumberObject(8),
            NameObject(ImageAttributes.COLOR_SPACE): NameObject(ColorSpaces.DEVICE_RGB),
            NameObject(ImageAttributes.BITS_PER_COMPONENT): NumberObject(8),
            NameObject(StreamAttributes.FILTER): NameObject(FilterTypes.DCT_DECODE),
            NameObject(ImageAttributes.S_MASK): mask_ref,
        }
    )
    img_stream._data = jpeg_buf.getvalue()
    img_ref = source_writer._add_object(img_stream)

    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/XObject"): DictionaryObject({NameObject("/Im0"): img_ref})}
    )
    content = DecodedStreamObject()
    content.set_data(b"q 100 0 0 100 0 0 cm /Im0 Do Q")
    page[NameObject("/Contents")] = source_writer._add_object(content)

    pdf_bytes = BytesIO()
    source_writer.write(pdf_bytes)
    pdf_bytes.seek(0)

    writer = PdfWriter(clone_from=pdf_bytes)
    for writer_page in writer.pages:
        for img_obj in writer_page.images:
            assert img_obj.image is not None
            img_obj.replace(img_obj.image)

    out_bytes = BytesIO()
    writer.write(out_bytes)
    out_bytes.seek(0)

    replaced_img = PdfReader(out_bytes).pages[0].images[0].image
    assert replaced_img is not None
    assert replaced_img.getpixel((4, 4)) == (255, 255, 255, 51)
