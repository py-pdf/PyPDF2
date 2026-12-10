"""Test the pypdf.filters module."""
import base64
import os
import random
import string
import struct
import subprocess
import sys
import zlib
from collections.abc import Callable, Sequence
from copy import deepcopy
from io import BytesIO
from itertools import product as cartesian_product
from pathlib import Path
from typing import cast
from unittest import mock

import pytest
from PIL import Image, ImageOps

from pypdf import PdfReader, PdfWriter, apply_configuration
from pypdf._codecs._codecs import LzwCodec
from pypdf._codecs._predictors import Predictor
from pypdf.errors import DependencyError, DeprecationError, LimitReachedError, PdfReadError, PdfStreamError
from pypdf.filters import (
    ASCII85Decode,
    ASCIIHexDecode,
    BrotliDecode,
    CCITTFaxDecode,
    CCITTParameters,
    FlateDecode,
    JBIG2Decode,
    LZWDecode,
    RunLengthDecode,
    decode_stream_data,
    decompress,
)
from pypdf.generic import (
    ArrayObject,
    BooleanObject,
    ContentStream,
    DecodedStreamObject,
    DictionaryObject,
    IndirectObject,
    NameObject,
    NullObject,
    NumberObject,
    PdfObject,
    StreamObject,
    TextStringObject,
)

from . import RESOURCE_ROOT, SAMPLE_ROOT, PILContext, get_data_from_url, get_subprocess_environment
from .test_encryption import HAS_AES
from .test_images import image_similarity
from .utils import get_image_data

filter_inputs = (
    string.ascii_letters,
    string.ascii_lowercase,
    string.ascii_uppercase,
    string.digits,
    string.hexdigits,
    string.octdigits,
    string.punctuation,
    string.printable,
    string.whitespace,  # Add more
)


@pytest.mark.parametrize(
    ("predictor", "s"), list(cartesian_product([1], filter_inputs))
)
def test_flate_decode_encode(predictor, s):
    """FlateDecode encode() and decode() methods work as expected."""
    codec = FlateDecode()
    s = s.encode()
    encoded = codec.encode(s)
    assert codec.decode(encoded, DictionaryObject({"/Predictor": predictor})) == s


def test_flatedecode_unsupported_predictor():
    """
    FlateDecode raises PdfReadError for unsupported predictors.

    Predictor values outside the ranges [1, 2] and [10, 15] are not supported.

    Checks that a PdfReadError is raised when decoding with unsupported predictors.
    """
    codec = FlateDecode()
    predictors = (-10, -1, 0, 3, 9, 16, 20, 100)

    for predictor, s in cartesian_product(predictors, filter_inputs):
        s = s.encode()
        with pytest.raises(PdfReadError):
            codec.decode(codec.encode(s), DictionaryObject({NameObject("/Predictor"): NumberObject(predictor)}))


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (">", b""),
        (
            "6162636465666768696a6b6c6d6e6f707172737475767778797a>",
            string.ascii_lowercase.encode(),
        ),
        (
            "4142434445464748494a4b4c4d4e4f505152535455565758595a>",
            string.ascii_uppercase.encode(),
        ),
        (
            "6162636465666768696a6b6c6d6e6f707172737475767778797a4142434445464748494a4b4c4d4e4f505152535455565758595a>",
            string.ascii_letters.encode(),
        ),
        ("30313233343536373839>", string.digits.encode()),
        (
            "3  031323334353637   3839>",
            string.digits.encode(),
        ),  # Same as previous, but whitespaced
        ("30313233343536373839616263646566414243444546>", string.hexdigits.encode()),
        ("20090a0d0b0c>", string.whitespace.encode()),
        # Odd number of hexadecimal digits behaves as if a 0 (zero) followed the last digit
        ("3938373635343332313>", string.digits[::-1].encode()),
    ],
    ids=[
        "empty",
        "ascii_lowercase",
        "ascii_uppercase",
        "ascii_letters",
        "digits",
        "digits_whitespace",
        "hexdigits",
        "whitespace",
        "odd_number",
    ],
)
def test_ascii_hex_decode_method(data, expected):
    """
    Feeds a bunch of values to ASCIIHexDecode.decode() and ensures the
    correct output is returned.
    """
    assert ASCIIHexDecode.decode(data) == expected


def test_ascii_hex_decode_missing_eod(caplog):
    """ASCIIHexDecode.decode() logs warning when no EOD character is present."""
    ASCIIHexDecode.decode("")
    assert "missing EOD in ASCIIHexDecode, check if output is OK" in caplog.text


def test_ascii_hex_decode_non_hex():
    """ASCIIHexDecode.decode() raises a proper error on invalid bytes."""
    with pytest.raises(PdfStreamError, match="Invalid hexadecimal character"):
        ASCIIHexDecode.decode(b"41ZZ42>")


@pytest.mark.enable_socket
def test_decode_ahx():
    """
    See #1979
    Gray Image in CMYK : requiring reverse
    """
    reader = PdfReader(BytesIO(get_data_from_url(name="NewJersey.pdf")))
    for page in reader.pages:
        for image in page.images:
            # Only the inline images are `/ASCIIHexDecode`, all others are `/JBIG2Decode`.
            if not image.is_inline:
                continue
            assert image.image is not None


def test_ascii85decode_with_overflow():
    inputs = (
        v + "~>"
        for v in "\x01\x02\x03\x04\x05\x06\x07\x08\x0e\x0f"
        "\x10\x11\x12\x13\x14\x15\x16\x17\x18\x19\x1a"
        "\x1b\x1c\x1d\x1e\x1fvwxy{|}~\x7f\x80\x81\x82"
        "\x83\x84\x85\x86\x87\x88\x89\x8a\x8b\x8c\x8d"
        "\x8e\x8f\x90\x91\x92\x93\x94\x95\x96\x97\x98"
        "\x99\x9a\x9b\x9c\x9d\x9e\x9f\xa0¡¢£¤¥¦§¨©ª«¬"
        "\xad®¯°±²³´µ¶·¸¹º»¼½¾¿ÀÁÂÃÄÅÆÇ"
    )

    for i in inputs:
        with pytest.raises(PdfStreamError, match=r"Non-Ascii85 digit found: "):
            ASCII85Decode.decode(i)


def test_ascii85decode_five_zero_bytes():
    """
    ASCII85Decode handles the special case of five zero bytes correctly.

    ISO 32000-1:2008 §7.4.3:

    «As a special case, if all five bytes are 0, they shall be represented by
    the character with code 122 (z) instead of by five exclamation points
    (!!!!!).»
    """
    inputs = ("z", "zz", "zzz")
    exp_outputs = (
        b"\x00\x00\x00\x00",
        b"\x00\x00\x00\x00" * 2,
        b"\x00\x00\x00\x00" * 3,
    )

    assert ASCII85Decode.decode("!!!!!~>") == ASCII85Decode.decode("z~>")

    for expected, i in zip(exp_outputs, inputs, strict=True):
        assert ASCII85Decode.decode(i + "~>") == expected


def test_ccittparameters():
    params = CCITTParameters()
    assert params.K == 0  # zero is the default according to page 78
    assert params.BlackIs1 is False
    assert params.group == 3


@pytest.mark.parametrize(
    ("parameters", "expected_k", "expected_black_is_1"),
    [
        (None, 0, False),
        (
            ArrayObject([{"/K": NumberObject(1)}, {"/Columns": NumberObject(13)}, {"/BlackIs1": BooleanObject(True)}]),
            1, True
        ),
    ],
)
def test_ccitt_get_parameters(parameters, expected_k, expected_black_is_1):
    parameters = CCITTFaxDecode._get_parameters(parameters=parameters, rows=0)
    assert parameters.K == expected_k  # noqa: SIM300
    assert parameters.BlackIs1 == expected_black_is_1


def test_ccitt_get_parameters__indirect_object():
    class Pdf:
        def get_object(self, reference) -> NumberObject:
            return NumberObject(42)

    parameters = CCITTFaxDecode._get_parameters(
        parameters=None, rows=IndirectObject(13, 1, Pdf())
    )
    assert parameters.rows == 42


def test_ccitt_fax_decode():
    data = b""
    parameters = DictionaryObject(
        {"/K": NumberObject(-1), "/Columns": NumberObject(17)}
    )

    # This is the header of an empty TIFF image.
    assert CCITTFaxDecode.decode(data, parameters) == (
        b"II*\x00\x08\x00\x00\x00\x08\x00\x00\x01\x04\x00\x01\x00\x00\x00\x11\x00"
        b"\x00\x00\x01\x01\x04\x00\x01\x00\x00\x00\x00\x00\x00\x00\x02\x01"
        b"\x03\x00\x01\x00\x00\x00\x01\x00\x00\x00\x03\x01\x03\x00\x01\x00"
        b"\x00\x00\x04\x00\x00\x00\x06\x01\x03\x00\x01\x00\x00\x00\x00\x00"
        b"\x00\x00\x11\x01\x04\x00\x01\x00\x00\x00l\x00\x00\x00\x16\x01"
        b"\x04\x00\x01\x00\x00\x00\x00\x00\x00\x00\x17\x01\x04\x00\x01\x00"
        b"\x00\x00\x00\x00\x00\x00\x00\x00"
    )


def test_ccitt_fax_decode__unsigned_columns():
    # /Columns above 2**31 - 1 is a valid unsigned TIFF LONG and must not
    # overflow the packed header.
    data = b"\x00\x01\x02\x03"
    parameters = DictionaryObject(
        {"/K": NumberObject(-1), "/Columns": NumberObject(3_000_000_000)}
    )
    result = CCITTFaxDecode.decode(data, parameters, height=10)
    assert result.endswith(data)
    assert result[18:22] == (3_000_000_000).to_bytes(4, "little")


@pytest.mark.enable_socket
def test_decompress_zlib_error(caplog):
    reader = PdfReader(BytesIO(get_data_from_url(name="tika-952445.pdf")))
    for page in reader.pages:
        assert page.extract_text() == ""
    assert "incorrect startxref pointer(3)" in caplog.text


@pytest.mark.enable_socket
def test_lzw_decode_neg1():
    reader = PdfReader(BytesIO(get_data_from_url(name="tika-921632.pdf")))
    page = reader.pages[47]
    assert page.extract_text().startswith("Chapter 2")


@pytest.mark.enable_socket
def test_issue_399():
    reader = PdfReader(BytesIO(get_data_from_url(name="tika-976970.pdf")))
    reader.pages[1].extract_text()


@pytest.mark.enable_socket
def test_image_without_pillow(tmp_path):
    name = "tika-914102.pdf"
    _ = get_data_from_url(name=name)  # Ensure file is available.
    pdf_path = Path(__file__).parent / "pdf_cache" / name
    pdf_path_str = pdf_path.resolve().as_posix()

    source_file = tmp_path / "script.py"
    source_file.write_text(
        f"""
import sys
from pypdf import PdfReader

import pytest


sys.modules["PIL"] = None
reader = PdfReader("{pdf_path_str}", strict=True)

for page in reader.pages:
    with pytest.raises(ImportError) as exc:
        page.images[0].image
    assert exc.value.args[0] == (
        "pillow is required to do image extraction. "
        "It can be installed via 'pip install pypdf[image]'"
    ), exc.value.args[0]
"""
    )

    result = subprocess.run(  # noqa: S603  # We have the control here.
        [sys.executable, source_file],
        capture_output=True,
        env=get_subprocess_environment(),
    )
    assert result.returncode == 0
    assert result.stdout == b""
    assert (
        result.stderr.replace(b"\r", b"")
        == b"Superfluous whitespace found in object header b'4' b'0'\n"
    )


@pytest.mark.enable_socket
def test_issue_1737():
    reader = PdfReader(BytesIO(get_data_from_url(name="iss1737.pdf")))
    reader.pages[0]["/Resources"]["/XObject"]["/Im0"].get_data()
    reader.pages[0]["/Resources"]["/XObject"]["/Im1"].get_data()
    reader.pages[0]["/Resources"]["/XObject"]["/Im2"].get_data()


@pytest.mark.enable_socket
def test_pa_image_extraction():
    """
    PNG images with PA mode can be extracted.

    This is a regression test for issue #1801
    """
    reader = PdfReader(BytesIO(get_data_from_url(name="issue-1801.pdf")))

    page0 = reader.pages[0]
    images = page0.images
    assert len(images) == 1
    assert images[0].name == "Im1.png"
    assert images[0].image is not None

    # Ensure visual appearance
    expected_data = BytesIO(get_data_from_url(name="issue-1801.png"))
    assert image_similarity(expected_data, images[0].image) == 1


@pytest.mark.enable_socket
def test_1bit_image_extraction():
    """Cf issue #1814"""
    reader = PdfReader(BytesIO(get_data_from_url(name="grimm10")))
    for page in reader.pages:
        for image in page.images:
            assert image.image is not None


@pytest.mark.enable_socket
def test_png_transparency_reverse():
    """Cf issue #1599"""
    pdf_path = RESOURCE_ROOT / "labeled-edges-center-image.pdf"
    reader = PdfReader(pdf_path)
    refimg = Image.open(
        BytesIO(get_data_from_url(name="labeled-edges-center-image.png"))
    )
    data = reader.pages[0].images[0]
    img = Image.open(BytesIO(data.data))
    assert ".jp2" in data.name
    assert get_image_data(img) == get_image_data(refimg)


@pytest.mark.enable_socket
def test_iss1787():
    """Cf issue #1787"""
    reader = PdfReader(BytesIO(get_data_from_url(name="pdf_font_garbled.pdf")))
    refimg = Image.open(BytesIO(get_data_from_url(name="watermark1.png")))
    data = reader.pages[0].images[0]
    img = Image.open(BytesIO(data.data))
    assert ".png" in data.name
    assert get_image_data(img) == get_image_data(refimg)
    obj = data.indirect_reference.get_object()
    obj["/DecodeParms"][NameObject("/Columns")] = NumberObject(1000)
    obj.decoded_self = None
    with pytest.raises(expected_exception=PdfReadError, match=r"^Unsupported PNG filter 244$"):
        _ = reader.pages[0].images[0].image


@pytest.mark.enable_socket
def test_tiff_predictor():
    """Decode Tiff Predictor 2 Images"""
    reader = PdfReader(BytesIO(get_data_from_url(name="tika-977609.pdf")))
    refimg = Image.open(BytesIO(get_data_from_url(name="tifimage.png")))
    data = reader.pages[0].images[0]
    img = Image.open(BytesIO(data.data))
    assert ".png" in data.name
    assert get_image_data(img) == get_image_data(refimg)


@pytest.mark.enable_socket
def test_rgba():
    """Decode RGB with transparency"""
    with PILContext():
        reader = PdfReader(BytesIO(get_data_from_url(name="tika-972174.pdf")))
        data = reader.pages[0].images[0]
        assert ".jp2" in data.name
        similarity = image_similarity(
            data.image, BytesIO(get_data_from_url(name="tika-972174_p0-im0.png"))
        )
        assert similarity > 0.99


@pytest.mark.enable_socket
@pytest.mark.skipif(not HAS_AES, reason="No AES implementation")
def test_cmyk():
    """Decode CMYK"""
    # JPEG compression
    reader = PdfReader(BytesIO(get_data_from_url(name="Vitocal.pdf")))
    refimg = BytesIO(get_data_from_url(name="VitocalImage.png"))
    data = reader.pages[1].images[0]
    assert data.image.mode == "CMYK"
    assert ".jpg" in data.name
    assert image_similarity(data.image, refimg) > 0.99
    # deflate
    reader = PdfReader(BytesIO(get_data_from_url(name="cmyk_deflate.pdf")))
    refimg = BytesIO(get_data_from_url(name="cmyk_deflate.tif"))
    data = reader.pages[0].images[0]
    assert data.image.mode == "CMYK"
    assert ".tif" in data.name
    assert image_similarity(data.image, refimg) > 0.999  # lossless compression expected


@pytest.mark.enable_socket
def test_iss1863():
    """Test doc from iss1863"""
    reader = PdfReader(BytesIO(get_data_from_url(name="o1whh9b3.pdf")))
    for page in reader.pages:
        for image in page.images:
            assert image.image is not None
            assert image.name


@pytest.mark.enable_socket
def test_read_images():
    reader = PdfReader(BytesIO(get_data_from_url(name="selbst.72916.pdf")))
    page = reader.pages[0]
    for image in page.images:
        assert image.image is not None


@pytest.mark.enable_socket
def test_cascaded_filters_images():
    reader = PdfReader(BytesIO(get_data_from_url(name="iss1912.pdf")))
    # for focus, analyse the page 23
    for page in reader.pages:
        for image in page.images:
            assert image.name
            assert image.image is not None


@pytest.mark.enable_socket
def test_calrgb():
    reader = PdfReader(BytesIO(get_data_from_url(name="calRGB.pdf")))
    reader.pages[0].images[0].image


@pytest.mark.enable_socket
def test_index_lookup():
    """The lookup is provided as an str and bytes"""
    reader = PdfReader(BytesIO(get_data_from_url(name="2023USDC.pdf")))
    # TextStringObject Lookup
    refimg = BytesIO(get_data_from_url(name="iss1982_im1.png"))
    data = reader.pages[0].images[-1]
    assert data.image.mode == "RGB"
    assert image_similarity(data.image, refimg) > 0.999
    # ByteStringObject Lookup
    refimg = BytesIO(get_data_from_url(name="iss1982_im2.png"))
    data = reader.pages[-1].images[-1]
    assert data.image.mode == "RGB"
    assert image_similarity(data.image, refimg) > 0.999
    # indexed CMYK images
    # currently with a TODO as we convert the palette to RGB
    reader = PdfReader(BytesIO(get_data_from_url(name="tika-972174.pdf")))
    refimg = Image.open(BytesIO(get_data_from_url(name="usa.png")))
    data = reader.pages[0].images["/Im3"]
    # assert data.image.mode == "PA" but currently "RGBA"
    assert image_similarity(data.image, refimg) > 0.999


@pytest.mark.enable_socket
def test_2bits_image():
    """From #1954, test with 2bits image."""
    reader = PdfReader(BytesIO(get_data_from_url(name="paid.pdf")))
    url_png = "https://user-images.githubusercontent.com/4083478/253568117-ca95cc85-9dea-4145-a5e0-032f1c1aa322.png"
    name_png = "Paid.png"
    refimg = BytesIO(get_data_from_url(url=url_png, name=name_png))
    data = reader.pages[0].images[0]
    assert image_similarity(data.image, refimg) > 0.99


@pytest.mark.enable_socket
def test_4bits_image():
    """
    From #1954, test with 4bits image.

    The 16 x 16 /DeviceGray image has the gray level y in each pixel of row y, from black to white.
    """
    reader = PdfReader(BytesIO(get_data_from_url(name="4bits_image.pdf")))
    image = reader.pages[0].images[0].image
    # 4-bit DeviceGray samples are scaled to the full 0-255 grayscale range.
    expected = bytes(y * 255 // 15 for y in range(16) for _ in range(16))
    assert image.size == (16, 16)
    assert image.mode == "L"
    assert image.tobytes() == expected


@pytest.mark.enable_socket
def test_gray_devicen_cmyk():
    """
    Cf #1979
    Gray Image in CMYK : requiring reverse
    """
    url = "https://github.com/py-pdf/pypdf/files/12080338/example_121.pdf"
    name = "gray_cmyk.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    url_png = "https://user-images.githubusercontent.com/4083478/254545494-42df4949-1557-4f2d-acca-6be6e8de1122.png"
    name_png = "velo.png"
    refimg = BytesIO(get_data_from_url(url=url_png, name=name_png))
    data = reader.pages[0].images[0]
    assert data.image.mode == "L"
    assert image_similarity(data.image, refimg) > 0.999


@pytest.mark.enable_socket
def test_runlengthdecode():
    """From #1954, test with 2bits image."""
    url = "https://github.com/py-pdf/pypdf/files/12159941/out.pdf"
    name = "RunLengthDecode.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    url_png = "https://user-images.githubusercontent.com/4083478/255940800-6d63972e-a3d6-4cf9-aa6f-0793af24cded.png"
    name_png = "RunLengthDecode.png"
    refimg = BytesIO(get_data_from_url(url=url_png, name=name_png))
    data = reader.pages[0].images[0]
    assert image_similarity(data.image, refimg) > 0.999
    url = "https://github.com/py-pdf/pypdf/files/12162905/out.pdf"
    name = "FailedRLE1.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    reader.pages[0].images[0].image
    url = "https://github.com/py-pdf/pypdf/files/12162926/out.pdf"
    name = "FailedRLE2.pdf"
    reader.pages[0].images[0].image


@pytest.mark.enable_socket
def test_4bits_runlengthdecode():
    """From #1954, test with 4bits RunLengthDecode image."""
    reader = PdfReader(BytesIO(get_data_from_url(name="4bits_rle.pdf")))
    image = reader.pages[0].images[0].image
    # A diagonal gradient: each 4-bit sample is (x + y) mod 16, scaled to
    # the full 0-255 grayscale range.
    expected = bytes((x + y) % 16 * 255 // 15 for y in range(16) for x in range(16))
    assert image.size == (16, 16)
    assert image.mode == "L"
    assert image.tobytes() == expected


@pytest.mark.enable_socket
def test_gray_separation_cmyk():
    """
    Cf #1955
    Gray Image in Separation/RGB : requiring reverse
    """
    url = "https://github.com/py-pdf/pypdf/files/12143372/tt.pdf"
    name = "TestWithSeparationBlack.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    url_png = "https://user-images.githubusercontent.com/4083478/254545494-42df4949-1557-4f2d-acca-6be6e8de1122.png"
    name_png = "velo.png"  # reused
    refimg = BytesIO(get_data_from_url(url=url_png, name=name_png))
    data = reader.pages[0].images[0]
    assert data.image.mode == "L"
    assert image_similarity(data.image, refimg) > 0.999


@pytest.mark.enable_socket
def test_singleton_device():
    """From #2023"""
    url = "https://github.com/py-pdf/pypdf/files/12177287/tt.pdf"
    name = "pypdf_with_arr_deviceRGB.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    assert reader.pages[0].images[0].image is not None


@pytest.mark.enable_socket
def test_jpx_no_spacecode():
    """From #2061"""
    url = "https://github.com/py-pdf/pypdf/files/12253581/tt2.pdf"
    name = "jpx_no_spacecode.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    assert reader.pages[0].images[0].image is not None


@pytest.mark.enable_socket
def test_encodedstream_lookup():
    """From #2124"""
    url = "https://github.com/py-pdf/pypdf/files/12455580/10.pdf"
    name = "iss2124.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    assert reader.pages[12].images[0].image is not None


@pytest.mark.enable_socket
def test_convert_1_to_la():
    """From #2165"""
    url = "https://github.com/py-pdf/pypdf/files/12543290/whitepaper.WBT.token.blockchain.whitepaper.pdf"
    name = "iss2165.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    for image in reader.pages[13].images:
        assert image.image is not None


@pytest.mark.enable_socket
def test_nested_device_n_color_space():
    """From #2240"""
    url = "https://github.com/py-pdf/pypdf/files/12814018/out1.pdf"
    name = "issue2240.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    assert reader.pages[0].images[0].image is not None


@pytest.mark.enable_socket
@pytest.mark.skipif(not HAS_AES, reason="No AES implementation")
def test_flate_decode_with_image_mode_1():
    """From #2248"""
    url = "https://github.com/py-pdf/pypdf/files/12847339/Prototype-Declaration-VDE4110-HYD-5000-20000-ZSS-DE.pdf"
    name = "issue2248.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    for image in reader.pages[7].images:
        assert image.image is not None


@pytest.mark.enable_socket
def test_flate_decode_with_image_mode_1__whitespace_at_end_of_lookup():
    """From #2331"""
    url = "https://github.com/py-pdf/pypdf/files/13611048/out1.pdf"
    name = "issue2331.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    assert reader.pages[0].images[0].image is not None


@pytest.mark.enable_socket
def test_ascii85decode__invalid_end__recoverable(caplog):
    """From #2996"""
    url = "https://github.com/user-attachments/files/18050808/1af7d56a-5c8c-4914-85b3-b2536a5525cd.pdf"
    name = "issue2996.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))

    page = reader.pages[1]
    assert page.extract_text() == ""
    assert "Ignoring missing Ascii85 end marker." in caplog.text


def test_ascii85decode__non_recoverable(caplog):
    # Without our custom handling, this would complain about the final `~>` being missing.
    data = "äöüß"
    with pytest.raises(PdfStreamError, match="Non-Ascii85 digit found: Ã"):
        ASCII85Decode.decode(data)
    assert "Ignoring missing Ascii85 end marker." in caplog.text
    caplog.clear()

    data += "~>"
    with pytest.raises(PdfStreamError, match="Non-Ascii85 digit found: Ã"):
        ASCII85Decode.decode(data)
    assert caplog.text == ""


def test_ascii85decode__overflow_group():
    # A group larger than 2**32 - 1 is not recoverable either and must not
    # leak the ValueError of the standard library.
    with pytest.raises(PdfStreamError, match="Ascii85 overflow"):
        ASCII85Decode.decode("<~u~>")


def test_ascii85decode__error_is_pypdf_exception():
    """The decode failure must stay within the PyPdfError hierarchy (#4522)."""
    a85 = bytearray(base64.a85encode(b"BT (Hello World) Tj ET", adobe=True))
    a85[10] = ord("v")  # corrupt one digit
    with pytest.raises(PdfStreamError, match="Non-Ascii85 digit found"):
        ASCII85Decode.decode(bytes(a85))


def test_ascii85decode__ignore_whitespaces(caplog):
    """Whitespace characters must be silently ignored"""
    data = b"Cqa;:3k~\n>"
    result = ASCII85Decode.decode(data)
    assert result == b"l\xbe`\x8d:"


@pytest.mark.enable_socket
def test_ccitt_fax_decode__black_is_1():
    url = "https://github.com/user-attachments/files/19288881/imagemagick-CCITTFaxDecode_BlackIs1-true.pdf"
    name = "issue3193.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    other_reader = PdfReader(RESOURCE_ROOT / "imagemagick-CCITTFaxDecode.pdf")

    actual_image = reader.pages[0].images[0].image
    expected_image_inverted = other_reader.pages[0].images[0].image
    expected_pixels = get_image_data(ImageOps.invert(expected_image_inverted))
    actual_pixels = get_image_data(actual_image)
    assert expected_pixels == actual_pixels

    # AttributeError: 'NullObject' object has no attribute 'get'
    data_modified = get_data_from_url(url=url, name=name).replace(
        b"/DecodeParms [ << /K -1 /BlackIs1 true /Columns 16 /Rows 16 >> ]",
        b"/DecodeParms [ null ]"
    )
    reader = PdfReader(BytesIO(data_modified))
    assert reader.pages[0].images[0].image is not None


@pytest.mark.enable_socket
def test_flate_decode__image_is_none_due_to_size_limit(caplog):
    url = "https://github.com/user-attachments/files/19464256/file.pdf"
    name = "issue3220.pdf"

    with apply_configuration(zlib_maximum_output_length=0, image_maximum_buffer_size=sys.maxsize):
        reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
        images = reader.pages[0].images
        assert len(images) == 1
        image = images[0]
        assert image.name == "Im0.png"
        assert image.image is None

    assert (
        "Failed loading image: Image size (180000000 pixels) exceeds limit of "
        "178956970 pixels, could be decompression bomb DOS attack."
    ) in caplog.messages


@pytest.mark.enable_socket
def test_flate_decode__not_rectangular(caplog):
    url = "https://github.com/user-attachments/files/19663603/issue3241_compressed.txt"
    name = "issue3241.txt"
    data = get_data_from_url(url=url, name=name)
    decode_parms = DictionaryObject()
    decode_parms[NameObject("/Predictor")] = NumberObject(15)
    decode_parms[NameObject("/Columns")] = NumberObject(4881)
    actual = FlateDecode.decode(data=data, decode_parms=decode_parms)
    actual_image = Image.frombytes(mode="1", size=(4881, 81), data=actual)

    url = "https://github.com/user-attachments/assets/c5695850-c076-4255-ab72-7c86851a4a04"
    name = "issue3241.png"
    expected_data = BytesIO(get_data_from_url(url=url, name=name))
    assert image_similarity(expected_data, actual_image) == 1
    assert caplog.messages == ["Image data is not rectangular. Adding padding."]


def test_jbig2decode__binary_errors():
    with apply_configuration(jbig2dec_binary=None), \
            pytest.raises(DependencyError, match=r"jbig2dec binary is not available\."):
        JBIG2Decode.decode(b"dummy")

    result = subprocess.CompletedProcess(
        args=["dummy"], returncode=0, stdout=b"",
        stderr=(
            b"jbig2dec: unrecognized option '--embedded'\n"
            b"Usage: jbig2dec [options] <file.jbig2>\n"
            b"   or  jbig2dec [options] <global_stream> <page_stream>\n"
        )
    )
    with mock.patch("pypdf.filters.subprocess.run", return_value=result), \
            apply_configuration(jbig2dec_binary="/usr/bin/jbig2dec"), \
            pytest.raises(DependencyError, match=r"jbig2dec>=0.19 is required\."):
        JBIG2Decode.decode(b"dummy")

    result = subprocess.CompletedProcess(
        args=["dummy"], returncode=0, stdout=b"",
        stderr=(
            b"jbig2dec: unrecognized option '-M'\n"
            b"Usage: jbig2dec [options] <file.jbig2>\n"
            b"   or  jbig2dec [options] <global_stream> <page_stream>\n"
        )
    )
    with mock.patch("pypdf.filters.subprocess.run", return_value=result), \
            apply_configuration(jbig2dec_binary="/usr/bin/jbig2dec"), \
            pytest.raises(DependencyError, match=r"jbig2dec>=0.19 is required\."):
        JBIG2Decode.decode(b"dummy")


@pytest.mark.skipif(condition=not JBIG2Decode._is_binary_compatible(), reason="Requires recent jbig2dec")
def test_jbig2decode__edge_cases(caplog):
    image_data = (
        b'\x00\x00\x00\x010\x00\x01\x00\x00\x00\x13\x00\x00\x00\x05\x00\x00\x00\x05\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x02\x06"'
        b'\x00\x01\x00\x00\x00\x1c\x00\x00\x00\x05\x00\x00\x00\x05\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x01\x9f\xa8_\xff\xac'

    )
    jbig2_globals = b"\x00\x00\x00\x00\x00\x01\x00\x00\x00\x00\x18\x00\x00\x03\xff\xfd\xff\x02\xfe\xfe\xfe\x00\x00\x00\x01\x00\x00\x00\x01R\xd0u7\xff\xac"  # noqa: E501

    # Validation: Is our image data valid?
    content_stream = ContentStream(stream=None, pdf=None)
    content_stream.set_data(jbig2_globals)
    result = JBIG2Decode.decode(image_data, decode_parms=DictionaryObject({"/JBIG2Globals": content_stream}))
    image = Image.open(BytesIO(result), formats=("PNG", "PPM"))
    for x in range(5):
        for y in range(5):
            assert image.getpixel((x, y)) == (255 if x < 3 else 0), (x, y)
    assert caplog.messages == []

    # No decode_params. Completely white image.
    result = JBIG2Decode.decode(image_data)
    image = Image.open(BytesIO(result), formats=("PNG", "PPM"))
    for x in range(5):
        for y in range(5):
            assert image.getpixel((x, y)) == 255, (x, y)
    assert caplog.messages == [
        "jbig2dec WARNING text region refers to no symbol dictionaries (segment 0x00000002)",
        "jbig2dec WARNING ignoring out of range symbol ID (0/0) (segment 0x00000002)"
    ]
    caplog.clear()

    # JBIG2Globals is NULL. Completely white image.
    result = JBIG2Decode.decode(image_data, decode_parms=DictionaryObject({"/JBIG2Globals": NullObject()}))
    image = Image.open(BytesIO(result), formats=("PNG", "PPM"))
    for x in range(5):
        for y in range(5):
            assert image.getpixel((x, y)) == 255, (x, y)
    assert caplog.messages == [
        "jbig2dec WARNING text region refers to no symbol dictionaries (segment 0x00000002)",
        "jbig2dec WARNING ignoring out of range symbol ID (0/0) (segment 0x00000002)"
    ]
    caplog.clear()

    # JBIG2Globals is DictionaryObject. Completely white image.
    result = JBIG2Decode.decode(image_data, decode_parms=DictionaryObject({"/JBIG2Globals": DictionaryObject()}))
    image = Image.open(BytesIO(result), formats=("PNG", "PPM"))
    for x in range(5):
        for y in range(5):
            assert image.getpixel((x, y)) == 255, (x, y)
    assert caplog.messages == [
        "jbig2dec WARNING text region refers to no symbol dictionaries (segment 0x00000002)",
        "jbig2dec WARNING ignoring out of range symbol ID (0/0) (segment 0x00000002)"
    ]
    caplog.clear()

    # Invalid input.
    with pytest.raises(PdfStreamError, match=r"Unable to decode JBIG2 data\. Exit code: 1"):
        JBIG2Decode.decode(b"aaaaaa")
    assert caplog.messages == [
        "jbig2dec FATAL ERROR page has no image, cannot be completed",
        "jbig2dec WARNING unable to complete page"
    ]


@pytest.mark.timeout(timeout=30, method="thread")
@pytest.mark.enable_socket
def test_flate_decode_stream_with_faulty_tail_bytes():
    """
    Test for #3332

    The test ensures two things:
        1. stream can be decoded at all
        2. decoding doesn't falls through to last fallback in try-except blocks
           that is too slow and takes ages for this stream
    """
    data = get_data_from_url(
        url="https://github.com/user-attachments/files/20901522/faulty_stream_tail_example.1.pdf",
        name="faulty_stream_tail_example.1.pdf"
    )
    expected = get_data_from_url(
        url="https://github.com/user-attachments/files/20941717/decoded.dat.txt",
        name="faulty_stream_tail_example.1.decoded.dat"
    )
    reader = PdfReader(BytesIO(data))
    obj = reader.get_object(IndirectObject(182, 0, reader))
    assert cast(StreamObject, obj).get_data() == expected


@pytest.mark.enable_socket
def test_rle_decode_with_faulty_tail_byte_in_multi_encoded_stream(caplog):
    """
    Test for #3355

    The test ensures that the inner RLE encoded stream can be decoded,
    because this stream contains an extra faulty newline byte in the
    end that can be ignored during decoding.
    """
    data = get_data_from_url(
        url="https://github.com/user-attachments/files/21038398/test_data_rle.txt",
        name="multi_decoding_example_with_faulty_tail_byte.pdf"
    )
    reader = PdfReader(BytesIO(data))
    obj = reader.get_object(IndirectObject(60, 0, reader))
    cast(StreamObject, obj).get_data()
    assert "Found trailing newline in stream data, check if output is OK" in caplog.messages


@pytest.mark.enable_socket
def test_rle_decode_exception_with_corrupted_stream(caplog):
    """
    Additional Test to #3355

    This test must report the EOD warning during RLE decoding and ensures
    that we do not fail during code coverage analyses in the git PR pipeline.
    """
    data = get_data_from_url(
        url="https://github.com/user-attachments/files/21052626/rle_stream_with_error.txt",
        name="rle_stream_with_error.txt"
    )
    decoded = RunLengthDecode.decode(data)
    assert decoded.startswith(b"\x01\x01\x01\x01\x01\x01\x01\x02\x02\x02\x02\x02\x02\x02\x03\x03")
    assert decoded.endswith(b"\x87\x83\x83\x83\x83\x83\x83\x83]]]]]]]RRRRRRRX\xa5")
    assert len(decoded) == 1048576
    assert caplog.messages == ["Early EOD in RunLengthDecode, check if output is OK"]


@pytest.mark.parametrize("s", filter_inputs)
def test_brotli_decode_encode(s):
    """BrotliDecode encode() and decode() methods work as expected."""
    pytest.importorskip("brotli", reason="Requires brotli")

    s_bytes = s.encode()
    encoded = BrotliDecode.encode(s_bytes)
    assert BrotliDecode.decode(encoded) == s_bytes


@pytest.mark.parametrize(
    "function",
    [
        pytest.param(BrotliDecode.decode, id="decode"),
        pytest.param(BrotliDecode.encode, id="encode"),
    ]
)
def test_brotli_missing_installation(function: Callable[[bytes], bytes]) -> None:
    """BrotliDecode raises DependencyError when brotli is not installed."""
    BrotliDecode._check_brotli_available.cache_clear()
    try:
        with mock.patch("pypdf.filters.find_spec", return_value=None), \
                pytest.raises(DependencyError):
            function(b"test data")
    finally:
        BrotliDecode._check_brotli_available.cache_clear()


def test_brotli_decode_output_limit():
    """BrotliDecode raises LimitReachedError when output exceeds limit."""
    pytest.importorskip("brotli", reason="Requires brotli")

    data = b"A" * 100
    compressed = BrotliDecode.encode(data)
    with apply_configuration(brotli_maximum_output_length=100):
        assert BrotliDecode.decode(compressed) == data

    data = b"A" * 101
    compressed = BrotliDecode.encode(data)
    with apply_configuration(brotli_maximum_output_length=100), \
            pytest.raises(LimitReachedError, match=r"^Limit reached while decompressing\.$"):
        BrotliDecode.decode(compressed)

    data = b"A" * 1000
    compressed = BrotliDecode.encode(data)
    with apply_configuration(brotli_maximum_output_length=100), \
            pytest.raises(LimitReachedError, match=r"^Limit reached while decompressing\.$"):
        BrotliDecode.decode(compressed)


@pytest.mark.timeout(10)
def test_brotli_decode_output_limit__speed():
    pytest.importorskip("brotli", reason="Requires brotli")

    large_data = b"A" * 80_000_000
    compressed = BrotliDecode.encode(large_data)
    with pytest.raises(LimitReachedError, match=r"^Limit reached while decompressing\.$"):
        BrotliDecode.decode(compressed)


def test_brotli_decode_stream_data():
    """BrotliDecode works correctly through decode_stream_data."""
    pytest.importorskip("brotli", reason="Requires brotli")

    original = b"Hello, Brotli!"
    compressed = BrotliDecode.encode(original)
    stream = DictionaryObject()
    stream[NameObject("/Filter")] = NameObject("/BrotliDecode")
    stream._data = compressed  # type: ignore[attr-defined]
    assert decode_stream_data(stream) == original


def _encode_tiff_prediction(data: bytes, columns: int, colors: int, bits_per_component: int) -> bytes:
    """Apply the TIFF predictor of §7.4.5 to a raw image."""
    row_length = columns * colors * bits_per_component // 8
    bpp = row_length // columns
    encoded = bytearray(data)
    for i in range(len(encoded)):
        if i % row_length >= bpp:
            encoded[i] = (data[i] - data[i - bpp]) % 256
    return bytes(encoded)


def _encode_png_prediction(
    data: bytes,
    columns: int,
    colors: int,
    bits_per_component: int,
    filter_byte: int | Sequence[int],
) -> bytes:
    """Split a raw image into rows, apply the PNG filter and prefix each row with its type."""
    row_length = columns * colors * bits_per_component // 8
    filters = [filter_byte] if isinstance(filter_byte, int) else list(filter_byte)
    encoded = bytearray()
    for index, row in enumerate(range(0, len(data), row_length)):
        filter_type = filters[index % len(filters)]
        row_data = bytearray(data[row : row + row_length])
        if filter_type == 1:
            bpp = row_length // columns
            for i in range(row_length - 1, bpp - 1, -1):
                row_data[i] = (row_data[i] - row_data[i - bpp]) % 256
        elif filter_type == 2 and row:
            previous = data[row - row_length : row]
            for i in range(row_length):
                row_data[i] = (row_data[i] - previous[i]) % 256
        encoded += bytearray([filter_type])
        encoded += row_data
    return bytes(encoded)


@pytest.mark.parametrize(
    ("predictor", "filter_byte"),
    [
        pytest.param(2, None, id="tiff"),
        pytest.param(15, 0, id="png-none"),
        pytest.param(15, 1, id="png-sub"),
        pytest.param(15, 2, id="png-up"),
    ],
)
def test_brotli_decode_applies_predictor(predictor, filter_byte):
    """BrotliDecode applies the /Predictor transform, as the Brotli extension requires."""
    pytest.importorskip("brotli", reason="Requires brotli")

    data = b"".join(struct.pack("<BBB", *pixel) for pixel in zip(*[iter(range(72))] * 3, strict=False)) * 4
    columns, colors, bits_per_component = 8, 3, 8
    if filter_byte is None:
        predicted = _encode_tiff_prediction(data, columns, colors, bits_per_component)
    else:
        predicted = _encode_png_prediction(data, columns, colors, bits_per_component, filter_byte)

    decode_parms = DictionaryObject(
        {
            NameObject("/Predictor"): NumberObject(predictor),
            NameObject("/Columns"): NumberObject(columns),
            NameObject("/Colors"): NumberObject(colors),
            NameObject("/BitsPerComponent"): NumberObject(bits_per_component),
        }
    )
    assert BrotliDecode.decode(BrotliDecode.encode(predicted), decode_parms) == data


def test_brotli_decode_rejects_unsupported_predictor():
    """BrotliDecode raises PdfReadError for a predictor it cannot undo."""
    pytest.importorskip("brotli", reason="Requires brotli")

    compressed = BrotliDecode.encode(b"0123456789")
    with pytest.raises(PdfReadError, match=r"^Unsupported predictor 3$"):
        BrotliDecode.decode(compressed, DictionaryObject({NameObject("/Predictor"): NumberObject(3)}))


def test_brotli_decode_stream_data_applies_predictor():
    """decode_stream_data forwards /DecodeParms to BrotliDecode."""
    pytest.importorskip("brotli", reason="Requires brotli")

    columns, colors, bits_per_component = 4, 1, 8
    data = bytes(range(32))
    predicted = _encode_png_prediction(data, columns, colors, bits_per_component, filter_byte=1)

    stream = DictionaryObject()
    stream[NameObject("/Filter")] = NameObject("/BrotliDecode")
    stream[NameObject("/DecodeParms")] = DictionaryObject(
        {
            NameObject("/Predictor"): NumberObject(15),
            NameObject("/Columns"): NumberObject(columns),
            NameObject("/Colors"): NumberObject(colors),
            NameObject("/BitsPerComponent"): NumberObject(bits_per_component),
        }
    )
    stream._data = BrotliDecode.encode(predicted)  # type: ignore[attr-defined]
    assert decode_stream_data(stream) == data


def _build_image_pdf(raw_samples: bytes, *, width: int, height: int, filter_name: str, predictor: int) -> bytes:
    """Write a one-page PDF whose single image holds ``raw_samples`` behind a predictor."""
    if filter_name == "/BrotliDecode":
        assert predictor in (2, 15)
        encoded = BrotliDecode.encode(
            _encode_tiff_prediction(raw_samples, width, 3, 8)
            if predictor == 2
            else _encode_png_prediction(raw_samples, width, 3, 8, 1)
        )
    else:
        assert filter_name == "/FlateDecode"
        assert predictor == 15
        encoded = zlib.compress(_encode_png_prediction(raw_samples, width, 3, 8, 1))

    writer = PdfWriter()
    page = writer.add_blank_page(width=200, height=200)

    image_stream = DecodedStreamObject()
    image_stream.set_data(encoded)
    image_stream.update(
        {
            NameObject("/Type"): NameObject("/XObject"),
            NameObject("/Subtype"): NameObject("/Image"),
            NameObject("/Width"): NumberObject(width),
            NameObject("/Height"): NumberObject(height),
            NameObject("/ColorSpace"): NameObject("/DeviceRGB"),
            NameObject("/BitsPerComponent"): NumberObject(8),
            NameObject("/Filter"): NameObject(filter_name),
            NameObject("/DecodeParms"): DictionaryObject(
                {
                    NameObject("/Predictor"): NumberObject(predictor),
                    NameObject("/Columns"): NumberObject(width),
                    NameObject("/Colors"): NumberObject(3),
                    NameObject("/BitsPerComponent"): NumberObject(8),
                }
            ),
        }
    )
    reference = writer._add_object(image_stream)
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/XObject"): DictionaryObject({NameObject("/Im0"): reference})}
    )

    contents = ContentStream(stream=None, pdf=writer)
    contents.set_data(b"q\n200 0 0 200 0 0 cm\n/Im0 Do\nQ\n")
    page.replace_contents(contents)

    buffer = BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


@pytest.mark.parametrize("predictor", [2, 15], ids=["tiff", "png"])
def test_brotli_decode_image_predictor_matches_flate(predictor):
    """
    Regression test for issue #4384 through a complete PDF, not only the filter API.

    The same raw image is stored twice: once with /FlateDecode and the PNG predictor,
    which is the decoding path that already worked, and once with /BrotliDecode and the
    requested predictor. Both have to yield the very same samples, otherwise the
    prediction is left in place and the reader returns the residual image.
    """
    pytest.importorskip("brotli", reason="Requires brotli")

    width, height = 320, 100
    raw_samples = bytes((x * 7 + y * 11) % 251 for y in range(height) for x in range(3 * width))
    control = PdfReader(BytesIO(_build_image_pdf(raw_samples, width=width, height=height,
                                                 filter_name="/FlateDecode", predictor=15)))
    candidate = PdfReader(BytesIO(_build_image_pdf(raw_samples, width=width, height=height,
                                                   filter_name="/BrotliDecode", predictor=predictor)))

    image = candidate.pages[0]["/Resources"]["/XObject"]["/Im0"].get_object()
    assert image["/Filter"] == "/BrotliDecode"
    assert image["/DecodeParms"]["/Predictor"] == predictor

    expected = control.pages[0]["/Resources"]["/XObject"]["/Im0"].get_data()
    assert expected == raw_samples
    assert image.get_data() == expected
    assert candidate.pages[0].images[0].image.tobytes() == control.pages[0].images[0].image.tobytes()


def test_brotli_pdf_roundtrip():
    """A PDF with BrotliDecode-compressed content stream can be read back."""
    pytest.importorskip("brotli", reason="Requires brotli")

    original_text = "Hello, Brotli PDF!"
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    page = writer.pages[0]

    # Build a minimal content stream with BrotliDecode filter
    content = f"BT /F1 12 Tf 50 150 Td ({original_text}) Tj ET".encode()
    compressed = BrotliDecode.encode(content)

    stream = StreamObject()
    stream[NameObject("/Filter")] = NameObject("/BrotliDecode")
    stream._data = compressed

    page[NameObject("/Contents")] = writer._add_object(stream)

    buf = BytesIO()
    writer.write(buf)

    buf.seek(0)
    reader = PdfReader(buf)
    page_content = reader.pages[0].get_contents()
    assert page_content is not None
    raw_data = page_content.get_data()
    assert original_text.encode() in raw_data


def test_rle_decode_truncated_after_run_length(caplog):
    # A replicate run (length byte > 128) that is not followed by the byte to
    # repeat must be handled like any other truncated input instead of reading
    # past the end of the data.
    assert RunLengthDecode.decode(b"\x00A\xff") == b"A"
    assert caplog.messages == ["Missing EOD in RunLengthDecode, check if output is OK"]


def test_decompress():
    data = string.printable.encode("utf-8") + string.printable[::-1].encode("utf-8")
    compressed = FlateDecode.encode(data)

    # Decompress regularly.
    decompressed = decompress(compressed)
    assert decompressed == data

    # Decompress byte-wise.
    with mock.patch("pypdf.filters._decompress_with_limit", side_effect=zlib.error):
        decompressed = decompress(compressed)
        assert decompressed == data

    # Decompress byte-wise with very low output limit.
    with mock.patch("pypdf.filters._decompress_with_limit", side_effect=zlib.error), \
            apply_configuration(zlib_maximum_output_length=len(compressed) - 13), \
            pytest.raises(
                LimitReachedError, match=r"^Limit reached while decompressing\. 12 bytes remaining\.$"
            ):
        decompress(compressed)

    # Decompress byte-wise with input limit.
    with apply_configuration(zlib_maximum_recovery_input_length=1000), \
            pytest.raises(
                LimitReachedError, match=r"^Recovery limit reached while decompressing\. 337 bytes remaining\.$"
            ):
        decompress(b"A" * 1337)


def test_decompress__logging_on_invalid_data(caplog):
    """We do not like suddenly getting empty outputs for non-empty inputs without a warning."""
    codec = FlateDecode()
    encoded = codec.encode(b"My test string")
    assert len(encoded) > 5
    assert codec.decode(encoded[5:]) == b""
    assert caplog.messages == ["Error -3 while decompressing data: incorrect header check"]


def test_ccittfaxdecode__ccf_inline():
    writer = PdfWriter(clone_from=RESOURCE_ROOT / "jpeg.pdf")
    page = writer.pages[0]
    writer.remove_images()

    image_data = (
        b"\nBI\n  /W 16\n  /H 16\n  /CS /G\n  /BPC 1\n  /F [/CCF]\n"
        b"  /DP [ << /K -1 /BlackIs1 false /Columns 16 /Rows 16 >> ]\nID\n"
        b"&\xa0\xbf\xcc9\x14|G#\x1f\xff\xf1\xcc9\x18\xfe\xbbX\xfc\x00@\x04"
        b"\nEI\n"
    )
    content_stream = page.get_contents()
    content_stream.set_data(
        content_stream.get_data().replace(b"/Im4 Do", b"").replace(b"\nET", image_data)
    )
    page.replace_contents(content_stream)

    expected = PdfReader(RESOURCE_ROOT / "imagemagick-CCITTFaxDecode.pdf").pages[0].images[0].image
    assert get_image_data(expected) == get_image_data(page.images[0].image)


def test_dctdecode__dct_inline():
    writer = PdfWriter(clone_from=RESOURCE_ROOT / "jpeg.pdf")
    page = writer.pages[0]
    writer.remove_images()

    image_data = (
        b"\nBI\n  /W 16\n  /H 16\n  /CS /G\n  /BPC 8\n  /F [/DCT]\nID\n"
        b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x01\x01,\x01,\x00\x00\xff\xfe\x00\x13Created with GIMP\xff\xe2"
        b"\x02\xb0ICC_PROFILE\x00\x01\x01\x00\x00\x02\xa0lcms\x040\x00\x00mntrRGB XYZ \x07\xe6\x00\x04\x00\x0f\x00"
        b"\t\x00\x1d\x007acspAPPL\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00"
        b"\x00\x00\x00\x00\x00\x00\xf6\xd6\x00\x01\x00\x00\x00\x00\xd3-lcms\x00\x00\x00\x00\x00\x00\x00\x00\x00"
        b"\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00"
        b"\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\rdesc\x00\x00\x01 \x00\x00\x00@cprt\x00\x00\x01`"
        b"\x00\x00\x006wtpt\x00\x00\x01\x98\x00\x00\x00\x14chad\x00\x00\x01\xac\x00\x00\x00,rXYZ\x00\x00\x01\xd8"
        b"\x00\x00\x00\x14bXYZ\x00\x00\x01\xec\x00\x00\x00\x14gXYZ\x00\x00\x02\x00\x00\x00\x00\x14rTRC\x00\x00"
        b"\x02\x14\x00\x00\x00 gTRC\x00\x00\x02\x14\x00\x00\x00 bTRC\x00\x00\x02\x14\x00\x00\x00 chrm\x00\x00"
        b"\x024\x00\x00\x00$dmnd\x00\x00\x02X\x00\x00\x00$dmdd\x00\x00\x02|\x00\x00\x00$mluc\x00\x00\x00\x00"
        b"\x00\x00\x00\x01\x00\x00\x00\x0cenUS\x00\x00\x00$\x00\x00\x00\x1c\x00G\x00I\x00M\x00P\x00 \x00b\x00"
        b"u\x00i\x00l\x00t\x00-\x00i\x00n\x00 \x00s\x00R\x00G\x00Bmluc\x00\x00\x00\x00\x00\x00\x00\x01\x00\x00"
        b"\x00\x0cenUS\x00\x00\x00\x1a\x00\x00\x00\x1c\x00P\x00u\x00b\x00l\x00i\x00c\x00 \x00D\x00o\x00m\x00a"
        b"\x00i\x00n\x00\x00XYZ \x00\x00\x00\x00\x00\x00\xf6\xd6\x00\x01\x00\x00\x00\x00\xd3-sf32\x00\x00\x00"
        b"\x00\x00\x01\x0cB\x00\x00\x05\xde\xff\xff\xf3%\x00\x00\x07\x93\x00\x00\xfd\x90\xff\xff\xfb\xa1\xff"
        b"\xff\xfd\xa2\x00\x00\x03\xdc\x00\x00\xc0nXYZ \x00\x00\x00\x00\x00\x00o\xa0\x00\x008\xf5\x00\x00\x03"
        b"\x90XYZ \x00\x00\x00\x00\x00\x00$\x9f\x00\x00\x0f\x84\x00\x00\xb6\xc4XYZ \x00\x00\x00\x00\x00\x00b"
        b"\x97\x00\x00\xb7\x87\x00\x00\x18\xd9para\x00\x00\x00\x00\x00\x03\x00\x00\x00\x02ff\x00\x00\xf2\xa7"
        b"\x00\x00\rY\x00\x00\x13\xd0\x00\x00\n[chrm\x00\x00\x00\x00\x00\x03\x00\x00\x00\x00\xa3\xd7\x00\x00T|"
        b"\x00\x00L\xcd\x00\x00\x99\x9a\x00\x00&g\x00\x00\x0f\\mluc\x00\x00\x00\x00\x00\x00\x00\x01\x00\x00"
        b"\x00\x0cenUS\x00\x00\x00\x08\x00\x00\x00\x1c\x00G\x00I\x00M\x00Pmluc\x00\x00\x00\x00\x00\x00\x00"
        b"\x01\x00\x00\x00\x0cenUS\x00\x00\x00\x08\x00\x00\x00\x1c\x00s\x00R\x00G\x00B\xff\xdb\x00C\x00\x01"
        b"\x01\x01\x01\x01\x01\x01\x01\x01\x01\x01\x01\x01\x01\x01\x01\x01\x01\x01\x01\x01\x01\x01\x01\x01"
        b"\x01\x01\x01\x01\x01\x01\x01\x01\x01\x01\x01\x01\x01\x01\x01\x01\x01\x01\x01\x01\x01\x01\x01\x01"
        b"\x01\x01\x01\x01\x01\x01\x01\x01\x01\x01\x01\x01\x01\x01\x01\xff\xc0\x00\x0b\x08\x00\x10\x00\x10"
        b"\x01\x01\x11\x00\xff\xc4\x00\x17\x00\x00\x03\x01\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00"
        b"\x00\x06\x07\x08\n\xff\xc4\x00\x1d\x10\x00\x03\x00\x03\x01\x01\x01\x01\x00\x00\x00\x00\x00\x00"
        b"\x00\x00\x05\x06\x07\x01\x04\x08\x02\x03\x13\x15\xff\xda\x00\x08\x01\x01\x00\x00?\x00\xc4D\x0eA"
        b"\x8e\x91\xa8\xf3\xcf5N\xb5\x7f\x87k\xbc_\x96\xe3\x83]\x9c\\\xff\x00\x19f1^=:A\x98jm.\x03\x9f\x10"
        b"mW\xc2\xcbYF\xd2T\x06\xef,OXfX`^\x18\x0ez\xb4U \x91\x17\xd4\xf6\xbe\xc2\xb7\x85s:{\xa1\x8f\xec;}"
        b"\x8f-l/1|\x19\x86|\x14\xc5+j\x8cm\xf0\xde\x10\xba\x7f\xa5=\xe2\x86\xd8\x18\r\xed$o\xab2h\xbc\xad"
        b"\x8cS\x18\xba\xd8,\xb2\xa3\xbf\xd9\xd8I\x84+\x07\x9d\x1ay\x1cr\xba\x81\nu\x0f\xa7yk\xa0%5\xf2\xf4"
        b"\xf4\x9e\x8d\xe6\x19\x90+s;P\xfd\xd1\xb3\x8f\xac\xf8\x0e@5\xf5\x8f(i\xc3\x0e\xf3\xd3\xbc\xf5\xa5"
        b"\xed:\x85<$\xee\xd1@%i\xde\x1ao\xdaF$\t?Vq\xce\x92\xde\xe1\xbd\x14H\x8a'\"\x8d\xbf75\xaef\x90\xc3|"
        b"\xe8~\x82\x04\xab+3O.\xdeX&\xac\xf2t\x89\xcf\xd3\xfa\x85\xbdFu=\x8e*\xa9\xfb!\x96\xed\xfa\xe3S\xe5A"
        b"\xf2\xa8\xf5\xe8\xd7\x85\xa5\x05\t\xf8a\xff\x00\xff\xd9"
        b"\nEI\n"
    )
    content_stream = page.get_contents()
    content_stream.set_data(
        content_stream.get_data().replace(b"/Im4 Do", b"").replace(b"\nET", image_data)
    )
    page.replace_contents(content_stream)

    expected = PdfReader(RESOURCE_ROOT / "imagemagick-images.pdf").pages[3].images[0].image
    assert get_image_data(expected) == get_image_data(page.images[0].image)


def test_deprecate_inline_image_filters():
    stream = ContentStream(stream=None, pdf=None)
    stream.set_data(b"&\xa0\xbf\xcc9\x14|G#\x1f\xff\xf1\xcc9\x18\xfe\xbbX\xfc\x00@\x04")

    # The abbreviations do not work here, which is one of the reasons for the deprecation.
    stream[NameObject("/Width")] = NumberObject(16)
    stream[NameObject("/Height")] = NumberObject(16)
    stream[NameObject("/ColorSpace")] = NameObject("/DeviceGray")
    stream[NameObject("/BitsPerComponent")] = NumberObject(1)
    stream[NameObject("/Filter")] = NameObject("/CCF")
    stream[NameObject("/DecodeParams")] = ArrayObject(
        [
            DictionaryObject(
                {
                    NameObject("/K"): NumberObject(-1),
                    NameObject("/BlackIs1"): TextStringObject("false"),
                    NameObject("/Columns"): NumberObject(16),
                    NameObject("/Rows"): NumberObject(16),
                }
            )
        ]
    )

    with pytest.raises(
            expected_exception=DeprecationError,
            match=r"^The filter name /CCF is deprecated and has been removed in pypdf 7\.0\.0\. Use /CCITTFaxDecode instead\.$"  # noqa: E501
    ):
        decode_stream_data(stream)


def test_decode_stream_data__default_parms_are_dictionary_objects():
    """A stream without /DecodeParms hands the decoders a DictionaryObject."""
    stream = DecodedStreamObject()
    stream[NameObject("/Filter")] = NameObject("/FlateDecode")
    stream._data = zlib.compress(b"hello")

    with mock.patch.object(FlateDecode, "decode", return_value=b"hello") as decode:
        assert decode_stream_data(stream) == b"hello"

    assert isinstance(decode.call_args.args[1], DictionaryObject)


def test_flatedecode__columns_is_zero():
    data = b"Hello World!"
    parameters = DictionaryObject({
        NameObject("/Predictor"): NumberObject(13),
        NameObject("/Columns"): NumberObject(0)
    })

    with pytest.raises(expected_exception=PdfReadError, match=r"^Expected positive number for /Columns, got 0!$"):
        FlateDecode.decode(FlateDecode.encode(data), parameters)


def test_runlengthdecode__decode_limit():
    uncompressed_size = 76 * 1024 * 1024  # 76 MB target
    runs = uncompressed_size // 128
    encoded = (b"\x81A" * runs) + b"\x80"

    with pytest.raises(expected_exception=LimitReachedError, match=r"^Limit reached while decompressing\.$"):
        RunLengthDecode.decode(encoded)

    uncompressed_size = 5 * 1024
    runs = uncompressed_size // 128
    encoded = (b"\x81A" * runs) + b"\x80"

    # Use a very low limit for this exact comparison, otherwise *pytest* takes ages to render a failure diff.
    with apply_configuration(run_length_maximum_output_length=uncompressed_size):
        assert RunLengthDecode.decode(encoded) == b"A" * uncompressed_size


@pytest.mark.timeout(10)
def test_asciihexdecode__speed():
    encoded = (b"41" * 1_200_000) + b">"
    ASCIIHexDecode.decode(encoded)


def test_flatedecode__upper_limits():
    data = b"Hello World!"
    default_parameters = DictionaryObject({
        NameObject("/Predictor"): NumberObject(13),
        NameObject("/Columns"): NumberObject(200_000),
        NameObject("/Colors"): NumberObject(8),
        NameObject("/BitsPerComponent"): NumberObject(16),
    })
    encoded = FlateDecode.encode(data)

    # Colors
    parameters = deepcopy(default_parameters)
    parameters[NameObject("/Colors")] = NumberObject(128)
    with pytest.raises(
            expected_exception=LimitReachedError,
            match=r"^Color value 128 exceeds limit of 16\. Please open an issue if this limits valid use cases\.$"
    ):
        FlateDecode.decode(data=encoded, decode_parms=parameters)

    # BitsPerComponent
    parameters = deepcopy(default_parameters)
    parameters[NameObject("/BitsPerComponent")] = NumberObject(32)
    with pytest.raises(
            expected_exception=PdfReadError,
            match=r"^More than 16 bits per component are not allowed: 32$"
    ):
        FlateDecode.decode(data=encoded, decode_parms=parameters)

    # Columns
    parameters = deepcopy(default_parameters)
    parameters[NameObject("/Columns")] = NumberObject(300_000)
    with pytest.raises(
            expected_exception=LimitReachedError,
            match=r"^Number of columns 300000 exceeds defined limit of 250000\.$"
    ):
        FlateDecode.decode(data=encoded, decode_parms=parameters)

    # Row length
    parameters = deepcopy(default_parameters)
    parameters[NameObject("/Columns")] = NumberObject(130_000)
    parameters[NameObject("/Colors")] = NumberObject(16)
    with pytest.raises(
            expected_exception=LimitReachedError,
            match=r"^Row length of 4160001 exceeds defined limit of 4000000\.$"
    ):
        FlateDecode.decode(data=encoded, decode_parms=parameters)


def test_lzwdecode__invalid_first_code():
    lzw_data = bytes([0x81, 0x00, 0x00])  # first 9 bits = 100000010 = 258 (>= _table_index)

    with pytest.raises(
            expected_exception=PdfStreamError,
            match=r"^LZW code 258 out of range with empty base at table index 258\.$"
    ):
        LZWDecode.decode(data=lzw_data)


@pytest.mark.parametrize(
    ("predictor", "predicted"),
    [
        # PNG predictors: Sub for the first row, Up for the second row.
        (12, b"\x01\x0a\x14\x1e\x1e\x1e\x1e\x02\x01\x01\x01\x01\x01\x01"),
        # TIFF predictor: horizontal differencing, no filter byte.
        (2, b"\x0a\x14\x1e\x1e\x1e\x1e\x0b\x15\x1f\x1e\x1e\x1e"),
    ],
    ids=["png", "tiff"],
)
def test_lzwdecode__predictor(predictor, predicted):
    parameters = DictionaryObject({
        NameObject("/Predictor"): NumberObject(predictor),
        NameObject("/Colors"): NumberObject(3),
        NameObject("/Columns"): NumberObject(2),
    })
    encoded = LzwCodec().encode(predicted)

    assert LZWDecode.decode(encoded, parameters) == b"\x0a\x14\x1e\x28\x32\x3c\x0b\x15\x1f\x29\x33\x3d"


@pytest.mark.timeout(10)  # Has been 20 seconds before.
def test_flatedecode__decode_png_prediction__speed():
    columns = 4096
    rows = 120000
    row_length = columns + 1  # +1 for PNG filter byte

    # Build raw PNG-predicted data: every row starts with filter byte 0 (PNG None)
    raw = bytearray(rows * row_length)
    for row in range(rows):
        raw[row * row_length] = 0
    data = bytes(raw)

    Predictor._decode_png_prediction(data=data, columns=columns, row_length=row_length)


_LOW_BIT_DEPTH_PNG_PREDICTION = pytest.mark.xfail(
    reason="#4308: For fewer than 8 bits per pixel, the bytes per pixel are rounded down to 0 instead of up to 1",
    strict=True,
)


@pytest.mark.samples
@pytest.mark.parametrize(
    ("pdf_path", "page_index", "bytes_per_row"),
    [
        ("031-png-predictors/png-predictors.pdf", 0, 256 * 3),  # RGB, 8 bits per component
        pytest.param(
            "032-png-predictors-low-bit-depth/png-predictors-low-bit-depth.pdf",
            0,
            256 // 8,
            marks=_LOW_BIT_DEPTH_PNG_PREDICTION,
            id="1-bit",
        ),
        pytest.param(
            "032-png-predictors-low-bit-depth/png-predictors-low-bit-depth.pdf",
            1,
            256 // 4,
            marks=_LOW_BIT_DEPTH_PNG_PREDICTION,
            id="2-bit",
        ),
        pytest.param(
            "032-png-predictors-low-bit-depth/png-predictors-low-bit-depth.pdf",
            2,
            256 // 2,
            marks=_LOW_BIT_DEPTH_PNG_PREDICTION,
            id="4-bit",
        ),
    ],
)
def test_flatedecode__decode_png_prediction__matches_image_without_predictor(pdf_path, page_index, bytes_per_row):
    """
    An image using all PNG filter types is decoded like the same image without a predictor.

    The image /Predicted consists of five bands of 50 rows, using the PNG filters None, Sub, Up, Average
    and Paeth in turn. The image /Reference has the same pixels and no predictor.
    """
    reader = PdfReader(SAMPLE_ROOT / pdf_path)
    x_objects = reader.pages[page_index]["/Resources"]["/XObject"]
    reference = x_objects["/Reference"].get_object()
    predicted = x_objects["/Predicted"].get_object()
    assert predicted["/DecodeParms"]["/Predictor"] == 15
    assert "/DecodeParms" not in reference

    expected = reference.get_data()
    assert len(expected) == bytes_per_row * 250
    decoded = predicted.get_data()
    # The first band uses the PNG filter None.
    assert decoded[: bytes_per_row * 50] == expected[: bytes_per_row * 50]
    assert decoded == expected


@pytest.mark.parametrize(
    ("color_type", "bytes_per_pixel"),
    [
        pytest.param(0, 1, id="grayscale"),
        pytest.param(4, 2, id="grayscale-alpha"),
        pytest.param(2, 3, id="rgb"),
        pytest.param(6, 4, id="rgba"),
    ],
)
def test_flatedecode__decode_png_prediction__matches_png_decoder(color_type, bytes_per_pixel):
    """Rows using all PNG filter types are decoded like the PNG decoder of Pillow does."""
    columns = 9
    rows = 40
    row_length = columns * bytes_per_pixel + 1
    generator = random.Random(color_type)  # noqa: S311
    data = bytearray()
    for row in range(rows):
        data.append(row % 5)  # None, Sub, Up, Average and Paeth filter
        # Small values lead to ties in the Paeth predictor, large ones to sums exceeding a byte.
        limit = 4 if row % 10 < 5 else 256
        data.extend(generator.randrange(limit) for _ in range(row_length - 1))

    def chunk(chunk_type: bytes, chunk_data: bytes) -> bytes:
        checksum = zlib.crc32(chunk_type + chunk_data)
        return struct.pack(">I", len(chunk_data)) + chunk_type + chunk_data + struct.pack(">I", checksum)

    png = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", columns, rows, 8, color_type, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(data))
        + chunk(b"IEND", b"")
    )
    with Image.open(BytesIO(png)) as image:
        expected = image.tobytes()

    assert Predictor._decode_png_prediction(data=bytes(data), columns=columns, row_length=row_length) == expected


_FLATE_IMAGE_DATA = (
    b"\x00\xff\xff\xff\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00"
    b"\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\xff\xff\xff\x00\x00\x00\x00\x00\x00\x00\x00"
    b"\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00"
    b"\xff\xff\xff\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00"
    b"\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\xff\xff\xff\x00\x00\x00\x00\x00\x00\x00\x00\x00"
    b"\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\xff"
    b"\xff\xff\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00"
    b"\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\xff\xff\xff\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00"
    b"\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\xff\xff"
    b"\xff\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00"
    b"\x00\x00\x00\x00\x00\x00\x00\x00\x00\xff\xff\xff\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00"
    b"\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\xff\xff\xff"
    b"\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00"
    b"\x00\x00\x00\x00\x00\x00\x00\x00\xff\xff\xff"
)


def _generate_flate_pdf(decode_parms_type: type[PdfObject]) -> bytes:
    compressed = zlib.compress(_FLATE_IMAGE_DATA)
    writer = PdfWriter()
    page = writer.add_blank_page(width=10, height=10)

    if decode_parms_type is DictionaryObject or decode_parms_type is IndirectObject:
        decode_parms = DictionaryObject({
            NameObject("/Predictor"): NumberObject(15),
            NameObject("/Colors"): NumberObject(3),
            NameObject("/BitsPerComponent"): NumberObject(8),
            NameObject("/Columns"): NumberObject(10),
        })
        if decode_parms_type is IndirectObject:
            decode_parms = writer._add_object(decode_parms)
    else:
        decode_parms = decode_parms_type()

    image_stream = DecodedStreamObject()
    image_stream.set_data(compressed)
    image_stream.update({
        NameObject("/Type"): NameObject("/XObject"),
        NameObject("/Subtype"): NameObject("/Image"),
        NameObject("/Width"): NumberObject(10),
        NameObject("/Height"): NumberObject(10),
        NameObject("/ColorSpace"): NameObject("/DeviceRGB"),
        NameObject("/BitsPerComponent"): NumberObject(8),
        NameObject("/Filter"): NameObject("/FlateDecode"),
        NameObject("/DecodeParms"): decode_parms,
    })

    image_reference = writer._add_object(image_stream)
    resources = DictionaryObject({
        NameObject("/XObject"): DictionaryObject({
            NameObject("/Im0"): image_reference
        })
    })
    page[NameObject("/Resources")] = resources

    contents = ContentStream(stream=None, pdf=writer)
    contents.set_data(b"q\n10 0 0 10 0 0 cm\n/Im0 Do\nQ\n")
    page.replace_contents(contents)

    data = BytesIO()
    writer.write(data)
    return data.getvalue()


@pytest.mark.parametrize(
    "decode_params_type",
    [
        DictionaryObject,
        IndirectObject,
    ]
)
def test_flate_decode__decode__decode_parms_types__valid(decode_params_type: type[PdfObject]) -> None:
    reader = PdfReader(BytesIO(_generate_flate_pdf(decode_params_type)))
    page = reader.pages[0]
    images = page.images
    assert len(images) == 1
    image = images[0]
    for i in range(10):
        for j in range(10):
            pixel = (255, 255, 255) if i == j else (0, 0, 0)
            assert image.image.getpixel((i, j)) == pixel


def test_flate_decode__decode__decode_parms_types__array_object(caplog) -> None:
    compressed = zlib.compress(_FLATE_IMAGE_DATA)
    _ = FlateDecode.decode(decode_parms=ArrayObject([NumberObject(10)]), data=compressed)
    assert caplog.messages == ["Detected invalid /DecodeParms, results might be incorrect: [10] (type ArrayObject)"]


def test_flate_decode__decode__decode_parms_types__null_object(caplog) -> None:
    compressed = zlib.compress(_FLATE_IMAGE_DATA)
    _ = FlateDecode.decode(decode_parms=NullObject(), data=compressed)
    assert caplog.messages == []


@pytest.mark.timeout(10)  # Previously took about 28-33 seconds.
def test_decompress__fallback__speed() -> None:
    # `gzip` is an optional module: https://docs.python.org/3/library/gzip.html
    gzip = pytest.importorskip("gzip")

    buf = BytesIO()
    size = 1_000_000
    with gzip.GzipFile(fileobj=buf, mode="wb", compresslevel=1, mtime=0) as f:
        f.write(os.urandom(size))  # incompressible: stream size ~= input size
    compressed = buf.getvalue()

    result = decompress(compressed)
    assert len(result) == size


@pytest.mark.parametrize(
    ("parameters", "rows", "expected_message"),
    [
        (
            DictionaryObject({"/Columns": NumberObject(-1)}),
            42,
            r"^Expected valid 32 bit unsigned value for /Columns, got -1!$"
        ),
        (
            DictionaryObject({"/Columns": NumberObject(CCITTFaxDecode._MAXIMUM_UNSIGNED_LONG + 10)}),
            42,
            rf"^Expected valid 32 bit unsigned value for /Columns, got {CCITTFaxDecode._MAXIMUM_UNSIGNED_LONG + 10}!$"
        ),
        (
            DictionaryObject({"/Columns": NumberObject(42)}),
            -1,
            r"^Expected valid 32 bit unsigned value for /Rows, got -1!$"
        ),
        (
            DictionaryObject({"/Columns": NumberObject(42)}),
            CCITTFaxDecode._MAXIMUM_UNSIGNED_LONG + 10,
            fr"^Expected valid 32 bit unsigned value for /Rows, got {CCITTFaxDecode._MAXIMUM_UNSIGNED_LONG + 10}!$"
        ),
    ],
    ids=["columns-negative", "columns-large", "rows-negative", "rows-large"]
)
def test_ccitt_get_parameters__limits(parameters, rows, expected_message):
    with pytest.raises(expected_exception=PdfReadError, match=expected_message):
        CCITTFaxDecode._get_parameters(parameters=parameters, rows=rows)


@pytest.mark.parametrize(
    ("parameters", "rows", "expected_message"),
    [
        (
            DictionaryObject({NameObject("/K"): NameObject("/Wrong")}),
            42,
            r"^Expected integer for /K, got NameObject: '/Wrong'!$"
        ),
        (
            DictionaryObject({NameObject("/Columns"): TextStringObject("x")}),
            42,
            r"^Expected integer for /Columns, got TextStringObject: 'x'!$"
        ),
        (
            DictionaryObject({NameObject("/BlackIs1"): NumberObject(5)}),
            42,
            r"^Expected boolean for /BlackIs1, got NumberObject: 5!$"
        ),
        (
            None,
            NameObject("/Nope"),
            r"^Expected integer for /Rows, got NameObject: '/Nope'!$"
        ),
    ],
    ids=["k-name", "columns-string", "black-is-1-number", "rows-name"]
)
def test_ccitt_get_parameters__invalid_types(parameters, rows, expected_message):
    with pytest.raises(expected_exception=PdfReadError, match=expected_message):
        CCITTFaxDecode._get_parameters(parameters=parameters, rows=rows)


def test_ccitt_get_parameters__skip_null_and_invalid_entries(caplog):
    parameters = CCITTFaxDecode._get_parameters(
        parameters=ArrayObject([
            NullObject(),
            NumberObject(7),
            DictionaryObject({NameObject("/K"): NumberObject(-1)}),
        ]),
        rows=NullObject(),
    )
    assert parameters.K == -1
    assert parameters.rows == 0
    assert "Ignoring invalid DecodeParms entry: 7" in caplog.text


def test_decode_stream_data__ccitt_fax_decode_without_height() -> None:
    content_stream = ContentStream(stream=None, pdf=None)
    content_stream.set_data(b"\x00")
    content_stream[NameObject("/Filter")] = NameObject("/CCITTFaxDecode")

    result = decode_stream_data(content_stream)
    assert result.endswith(b"\x00")


def test_decode_stream_data__non_dictionary_decode_parms(caplog) -> None:
    content_stream = ContentStream(stream=None, pdf=None)
    content_stream.set_data(b"hello")
    content_stream[NameObject("/Filter")] = NameObject("/Crypt")
    content_stream[NameObject("/DecodeParms")] = NumberObject(5)

    assert decode_stream_data(content_stream) == b"hello"
    assert "Ignoring invalid DecodeParms: 5" in caplog.text


def test_decode_stream_data__null_decode_parms(caplog) -> None:
    content_stream = ContentStream(stream=None, pdf=None)
    content_stream.set_data(b"hello")
    content_stream[NameObject("/Filter")] = NameObject("/Crypt")
    content_stream[NameObject("/DecodeParms")] = NullObject()

    assert decode_stream_data(content_stream) == b"hello"
    assert caplog.text == ""


def test_decode_stream_data__filter_limit() -> None:
    content_stream = ContentStream(stream=None, pdf=None)
    content_stream.set_data(b"INVALID")
    content_stream[NameObject("/Filter")] = ArrayObject([NullObject()] * 50)

    with pytest.raises(expected_exception=LimitReachedError, match=r"^Maximum filter count 16 exceeded: 50$"):
        decode_stream_data(content_stream)


def test_decode_stream_data__data_limit() -> None:
    runs = 585_937
    # A large run of `A` is invalid for `CCITTFaxDecode`, but this is not checked anywhere.
    encoded_rle = b"\x81A" * runs + b"\x80"

    content_stream = ContentStream(stream=None, pdf=None)
    content_stream.set_data(encoded_rle)
    content_stream[NameObject("/Filter")] = ArrayObject(
        [NameObject("/RunLengthDecode")] + [NameObject("/CCITTFaxDecode")] * 10
    )
    content_stream[NameObject("/Height")] = NumberObject(42)
    content_stream[NameObject("/DecodeParms")] = ArrayObject(
        [
            DictionaryObject({
                NameObject("/Height"): NumberObject(42),
            })
        ] * 10
    )

    # Would accumulate to 1_426_179_407 bytes.
    with pytest.raises(
            expected_exception=LimitReachedError,
            match=r"^Stream decoding exceeded the maximum accumulated decoding work of 300000000 bytes\.$"
    ):
        decode_stream_data(content_stream)


@pytest.mark.timeout(2)
def test_asciihexdecode__memory() -> None:
    # "ModuleNotFoundError: No module named '_tracemalloc'" on PyPy.
    tracemalloc = pytest.importorskip("tracemalloc", "Needs to measure memory usage")

    data = b"0123456789ABCDEF \n\t" * 99_999 + b">"

    tracemalloc.start()
    try:
        ASCIIHexDecode.decode(data)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    # Allow some overhead, but prevent excessive allocations.
    # The old implementation consumed 17_202_330, which is about `9 * len(data)`.
    assert peak < len(data) * 3
