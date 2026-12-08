"""Test the pypdf_cmap module."""
import codecs
import sys
from io import BytesIO
from unittest import mock

import pytest

from pypdf import PdfReader, PdfWriter
from pypdf._cmap import (
    CMapCodec,
    __parse_bfrange__decode,
    _check_token_length,
    _derive_encoding_from_cff_type1_font_file,
    _parse_encoding,
    _parse_encoding_from_embedded_font,
    get_encoding,
    parse_bfchar,
    parse_bfrange,
)
from pypdf._codecs import charset_encoding
from pypdf.errors import LimitReachedError
from pypdf.generic import (
    ArrayObject,
    BooleanObject,
    DecodedStreamObject,
    DictionaryObject,
    EncodedStreamObject,
    FloatObject,
    IndirectObject,
    NameObject,
    NullObject,
    NumberObject,
    PdfObject,
    StreamObject,
    TextStringObject,
)
from pypdf.generic._font import Font

from . import RESOURCE_ROOT, get_data_from_url
from .test_text_extraction import _page_with_helvetica


@pytest.mark.enable_socket
@pytest.mark.slow
@pytest.mark.parametrize(
    ("url", "name", "strict"),
    [
        # compute_space_width:
        (
            None,
            "tika-923406.pdf",
            False,
        ),
        # _parse_to_unicode_process_rg:
        (
            None,
            "tika-959173.pdf",
            False,
        ),
        (
            None,
            "tika-959173.pdf",
            True,
        ),
        # issue #1718:
        (
            None,
            "iss1718.pdf",
            False,
        ),
    ],
)
def test_text_extraction_slow(caplog, url: str, name: str, strict: bool):
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)), strict=strict)
    for page in reader.pages:
        page.extract_text()
    assert caplog.text == ""


@pytest.mark.enable_socket
@pytest.mark.parametrize(
    ("url", "name", "strict"),
    [
        # bfchar_on_2_chars: issue #1293
        (
            None,
            "ASurveyofImageClassificationBasedTechniques.pdf",
            False,
        ),
        # L40, get_font_width_from_default
        (
            None,
            "tika-908104.pdf",
            False,
        ),
        # multiline_bfrange / regression test for issue #1285:
        (
            None,
            "The%20lean%20times%20in%20the%20Peruvian%20economy.pdf",
            False,
        ),
        (
            None,
            "Giacalone.pdf",
            False,
        ),
    ],
)
def test_text_extraction_fast(caplog, url: str, name: str, strict: bool):
    """Text extraction runs without exceptions or warnings"""
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)), strict=strict)
    for page in reader.pages:
        page.extract_text()
    assert caplog.text == ""


@pytest.mark.enable_socket
def test_parse_encoding_advanced_encoding_not_implemented(caplog):
    reader = PdfReader(BytesIO(get_data_from_url(name="tika-957144.pdf")))
    for page in reader.pages:
        page.extract_text()
    # The correctly spelled encoding is /WinAnsiEncoding
    assert "Advanced encoding /WinAnsEncoding not implemented yet" in caplog.text


@pytest.mark.enable_socket
def test_ascii_charset():
    # Issue #1312
    reader = PdfReader(BytesIO(get_data_from_url(name="ascii charset.pdf")))
    assert "/a" not in reader.pages[0].extract_text()


@pytest.mark.enable_socket
@pytest.mark.parametrize(
    ("url", "name", "page_nb", "within_text"),
    [
        (
            None,
            "cmap1370.pdf",
            0,
            "",
        ),
        (
            None,
            "02voc.pdf",
            2,
            "Document delineation and character sequence decoding",
        ),
    ],
    ids=["iss1370", "iss1379"],
)
def test_text_extraction_of_specific_pages(
    url: str, name: str, page_nb: int, within_text
):
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    assert within_text in reader.pages[page_nb].extract_text()


@pytest.mark.enable_socket
def test_iss1533():
    reader = PdfReader(BytesIO(get_data_from_url(name="iss1533.pdf")))
    reader.pages[0].extract_text()  # no error
    font = Font.from_font_resource(reader.pages[0]["/Resources"]["/Font"]["/F"])
    assert font.character_map["\x01"] == "Ü"
    assert isinstance(font.font_descriptor.font_file, EncodedStreamObject)
    assert font.font_descriptor.font_file["/Subtype"] == "/CIDFontType0C"


@pytest.mark.enable_socket
@pytest.mark.parametrize(
    ("url", "name", "page_index", "within_text", "caplog_text"),
    [
        (
            None,
            "tstUCS2.pdf",
            1,
            ["2 / 12", "S0490520090001", "于博"],
            "",
        ),
        (
            None,
            "tst-GBK_EUC.pdf",
            0,
            ["NJA", "中华男科学杂志"],
            "Multiple definitions in dictionary at byte 0x5cb42 for key /MediaBox\n",
        ),
    ],
)
def test_cmap_encodings(caplog, url, name, page_index, within_text, caplog_text):
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    extracted = reader.pages[page_index].extract_text()  # no error
    for contained in within_text:
        assert contained in extracted
    assert caplog_text in caplog.text


@pytest.mark.enable_socket
def test_latex():
    reader = PdfReader(BytesIO(get_data_from_url(name="math_latex.pdf")))
    txt = reader.pages[0].extract_text()  # no error
    for pat in ("α", "β", "γ", "ϕ", "φ", "ℏ", "∫", "∂", "·", "×"):
        assert pat in txt
    # actually the ϕ and φ seems to be crossed in latex


@pytest.mark.enable_socket
def test_unixxx_glyphs():
    reader = PdfReader(BytesIO(get_data_from_url(name="unixxx_glyphs.pdf")))
    txt = reader.pages[0].extract_text()  # no error
    for pat in ("闫耀庭", "龚龑", "张江水", "1′′.2"):
        assert pat in txt


@pytest.mark.enable_socket
def test_cmap_compute_space_width():
    # issue 2137
    # original file URL:
    # url = "https://arxiv.org/pdf/2005.05909.pdf"
    # URL from github issue is too long to pass code type check, use original arxiv URL instead
    # url = "https://github.com/py-pdf/pypdf/files/12489914/Morris.et.al.-.2020.-.TextAttack.A.Framework.for.Adversarial.Attacks.Data.Augmentation.and.Adversarial.Training.in.NLP.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(name="TextAttack_paper.pdf")))
    reader.pages[0].extract_text()  # no error


@pytest.mark.enable_socket
def test_tabs_in_cmap():
    """Issue #2173"""
    reader = PdfReader(BytesIO(get_data_from_url(name="iss2173.pdf")))
    reader.pages[0].extract_text()


@pytest.mark.enable_socket
def test__derive_encoding_from_type1_font_file():
    """This tests deriving an encoding from an embedded Type1 font and addresses issue #2290"""
    reader = PdfReader(BytesIO(get_data_from_url(name="iss2290.pdf")))
    ft = reader.pages[0]["/Resources"]["/Font"]["/F1"]
    embedded_encoding = _parse_encoding_from_embedded_font(ft)
    # The encoding of this font is "/WinAnsiEncoding". Assert that we have
    # correctly derived this encoding from the embedded font.
    win_ansi_encoding = dict(zip(range(256), charset_encoding[ft["/Encoding"]], strict=True))
    for key, value in embedded_encoding.items():
        assert win_ansi_encoding[key] == value


@pytest.mark.enable_socket
def test_eten_b5():
    """Issue #2356"""
    reader = PdfReader(BytesIO(get_data_from_url(name="iss2290.pdf")))
    reader.pages[0].extract_text().startswith("1/7 \n富邦新終身壽險")


def test_missing_entries_in_cmap():
    """
    Issue #2702: this issue is observed on damaged pdfs
    use of this file in test has been discarded as too slow/long
    we will create the same error from crazyones
    """
    pdf_path = RESOURCE_ROOT / "crazyones.pdf"
    reader = PdfReader(pdf_path)
    p = reader.pages[0]
    p["/Resources"]["/Font"]["/F1"][NameObject("/ToUnicode")] = IndirectObject(
        99999999, 0, reader
    )
    p.extract_text()


def test_null_missing_width():
    """For coverage of #2792"""
    writer = PdfWriter(RESOURCE_ROOT / "crazyones.pdf")
    page = writer.pages[0]
    ft = page["/Resources"]["/Font"]["/F1"]
    ft[NameObject("/Widths")] = ArrayObject()
    ft["/FontDescriptor"][NameObject("/MissingWidth")] = NullObject()
    page.extract_text()


@pytest.mark.enable_socket
def test_unigb_utf16():
    """Cf #2812"""
    url = (
        "https://github.com/user-attachments/files/16767536/W020240105322424121296.pdf"
    )
    name = "iss2812.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    assert "《中国能源展望 2060（2024 年版）》编写委员会" in reader.pages[1].extract_text()


@pytest.mark.enable_socket
def test_unigb_utf16_without_tounicode():
    """Decode the SimSun watermark in #2812 without a ToUnicode map."""
    url = (
        "https://github.com/user-attachments/files/16767536/W020240105322424121296.pdf"
    )
    name = "iss2812.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    text = reader.pages[1].extract_text()
    assert "中国石化集团经济技术研究院有限公司" in text
    assert not any(0xD800 <= ord(char) <= 0xDFFF for char in text)


@pytest.mark.enable_socket
def test_too_many_differences():
    """Cf #2836"""
    url = (
        "https://github.com/user-attachments/files/16911741/dumb_extract_text_crash.pdf"
    )
    name = "iss2836.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    assert reader.pages[0].extract_text() == ""


@pytest.mark.enable_socket
def test_iss2925():
    url = (
        "https://github.com/user-attachments/files/17621508/2305.09315.pdf"
    )
    name = "iss2925.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    assert "slicing on the PDG to extract the relevant contextual" in reader.pages[3].extract_text()


@pytest.mark.enable_socket
def test_iss2966():
    """Regression test for issue #2966: indirect objects in fonts"""
    url = (
        "https://github.com/user-attachments/files/17904233/repro_out.pdf"
    )
    name = "iss2966.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    assert "Lorem ipsum dolor sit amet" in reader.pages[0].extract_text()


@pytest.mark.enable_socket
def test_binascii_odd_length_string(caplog):
    """Tests for #2216"""
    url = "https://github.com/user-attachments/files/18199642/iss2216.pdf"
    name = "iss2216.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))

    page = reader.pages[0]
    assert "\n(Many other theorems may\n" in page.extract_text()
    if sys.version_info >= (3, 15):
        assert "Skipping broken line b'143f   143f   10300': Odd number of hexadecimal digits\n" in caplog.text
    else:
        assert "Skipping broken line b'143f   143f   10300': Odd-length string\n" in caplog.text


@pytest.mark.enable_socket
def test_standard_encoding(caplog):
    """Tests for #3156"""
    url = "https://github.com/user-attachments/files/18983503/standard-encoding.pdf"
    name = "issue3156.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))

    page = reader.pages[0]
    assert page.extract_text() == "Lorem ipsum"
    assert "Advanced encoding" not in caplog.text


@pytest.mark.enable_socket
def test_function_in_font_widths(caplog):
    """Tests for #3153"""
    url = "https://github.com/user-attachments/files/18945709/Marseille_pypdf_level_0.2._compressed.pdf"
    name = "issue3153.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))

    page = reader.pages[455]
    assert "La vulnérabilité correspond aux conséquences potentielles" in page.extract_text()
    assert "Expected numeric value for width, got {'/Bounds': [0.25, 0.25]," in caplog.text


def test_get_encoding__encoding_value_is_none():
    ft = DictionaryObject()
    ft[NameObject("/Encoding")] = NullObject()
    assert get_encoding(ft) == (
        dict(zip(range(256), charset_encoding["/StandardEncoding"], strict=True)),
        {}
    )


def _type1_font(font_file_data: bytes) -> DictionaryObject:
    font_file = DecodedStreamObject()
    font_file.set_data(font_file_data)
    font_descriptor = DictionaryObject()
    font_descriptor[NameObject("/FontFile")] = font_file
    ft = DictionaryObject()
    ft[NameObject("/Subtype")] = NameObject("/Type1")
    ft[NameObject("/FontDescriptor")] = font_descriptor
    return ft


def test_get_encoding__type1_font_file_without_encoding():
    # Clear part of the embedded Type1 program has no /Encoding section.
    ft = _type1_font(b"%!PS-AdobeFont\n/FontName /Foo def\neexec\nbinary")
    assert get_encoding(ft) == (
        dict(zip(range(256), charset_encoding["/StandardEncoding"], strict=True)),
        {}
    )


def test_get_encoding__type1_font_file_truncated_dup_line():
    """
    Verify that malformed ``dup`` lines in a Type 1 encoding are safely skipped.

    Covers:
    - Truncated lines missing a character code, glyph name, or ``put`` keyword;
    - Lines whose fourth token is not ``put``;
    - Lines with a non-integer character code; and
    - Valid lines lacking whitespace before the glyph slash (e.g., ``97/a``).
    """
    ft = _type1_font(
        b"/Encoding 256 array\ndup\ndup 65\ndup 66 /c\ndup 97/a put\ndup 97/a tup\ndup abc/a put\nreadonly def\neexec\n"
    )
    encoding = _parse_encoding_from_embedded_font(ft)
    assert encoding == {97: "a"}


@pytest.mark.parametrize(
    ("base_font", "expected"),
    [
        (
            "/Symbol",
            {
                0x20: " ",  # space
                0x61: "α",  # alpha
                0x6D: "μ",  # mu, the Greek letter rather than the micro sign
                0xA4: "⁄",  # fraction slash
                0xE5: "∑",  # summation
            },
        ),
        (
            "/ZapfDingbats",
            {
                0x20: " ",  # space
                0x34: "✔",  # heavy check mark
                0x80: "❨",  # medium left parenthesis ornament
                0x8D: "❵",  # medium right curly bracket ornament
            },
        ),
    ],
)
def test_get_encoding__builtin_encoding_of_symbolic_core_font(base_font, expected):
    ft = DictionaryObject()
    ft[NameObject("/Type")] = NameObject("/Font")
    ft[NameObject("/Subtype")] = NameObject("/Type1")
    ft[NameObject("/BaseFont")] = NameObject(base_font)
    encoding, _character_map = get_encoding(ft)
    assert isinstance(encoding, dict)
    assert len(encoding) == 256
    for code, character in expected.items():
        assert encoding[code] == character


def test_extract_text__symbolic_core_fonts():
    writer = PdfWriter()
    page = writer.add_blank_page(width=200, height=200)
    font_resources = DictionaryObject()
    for font_name, base_font in (("/F1", "/Symbol"), ("/F2", "/ZapfDingbats")):
        font = DictionaryObject()
        font[NameObject("/Type")] = NameObject("/Font")
        font[NameObject("/Subtype")] = NameObject("/Type1")
        font[NameObject("/BaseFont")] = NameObject(base_font)
        font_resources[NameObject(font_name)] = writer._add_object(font)
    resources = DictionaryObject()
    resources[NameObject("/Font")] = font_resources
    page[NameObject("/Resources")] = resources
    content = DecodedStreamObject()
    content.set_data(
        b"BT /F1 12 Tf 10 100 Td (a\\040m\\244b) Tj ET "
        b"BT /F2 12 Tf 10 50 Td (4\\040\\200\\215) Tj ET"
    )
    page[NameObject("/Contents")] = writer._add_object(content)
    buffer = BytesIO()
    writer.write(buffer)

    assert PdfReader(buffer).pages[0].extract_text() == "α μ⁄β\n✔ ❨❵"


def test_parse_bfchar(caplog):
    map_dict = {}
    int_entry = []
    parse_bfchar(line=b"057e   1337", map_dict=map_dict, int_entry=int_entry)
    parse_bfchar(line=b"056e   1f310", map_dict=map_dict, int_entry=int_entry)

    assert map_dict == {-1: 2, "ծ": "", "վ": "ጷ"}
    assert int_entry == [1406, 1390]
    if sys.version_info >= (3, 15):
        assert caplog.messages == ["Got invalid hex string: Odd number of hexadecimal digits (b'1f310')"]
    else:
        assert caplog.messages == ["Got invalid hex string: Odd-length string (b'1f310')"]


def test_parse_bfrange__multibyte_source_codes():
    """Source codes are decoded straight from their integer value."""
    # Range without list: <0041>..<0043> -> <0061>..
    map_dict = {}
    int_entry = []
    result = parse_bfrange(line=b"0041 0043 0061", map_dict=map_dict, int_entry=int_entry, multiline_rg=None)
    assert result is None  # closure found
    assert map_dict == {-1: 2, "A": "a", "B": "b", "C": "c"}
    assert int_entry == [0x41, 0x42, 0x43]

    # Range with an explicit list of destinations.
    map_dict = {}
    int_entry = []
    parse_bfrange(line=b"0041 0042 [ 0078 0079 ]", map_dict=map_dict, int_entry=int_entry, multiline_rg=None)
    assert map_dict == {-1: 2, "A": "x", "B": "y"}
    assert int_entry == [0x41, 0x42]

    # Single-byte source codes are decoded via the charmap branch.
    map_dict = {}
    int_entry = []
    parse_bfrange(line=b"20 22 0061", map_dict=map_dict, int_entry=int_entry, multiline_rg=None)
    assert map_dict == {-1: 1, " ": "a", "!": "b", '"': "c"}
    assert int_entry == [0x20, 0x21, 0x22]


def test_parse_bfrange__negative_source_range(caplog):
    """int(token, 16) accepts a leading "-"; negative bounds are rejected as a
    broken line instead of leaking an OverflowError from the byte encoding.
    """
    with pytest.raises(ValueError, match=r"^Negative bfrange source range: b'-1' b'-1'$"):
        parse_bfrange(line=b"-1 -1 <FFFF>", map_dict={}, int_entry=[], multiline_rg=None)

    # End to end through text extraction: the broken line is skipped with a
    # warning and the remaining map keeps applying ("AB" still maps to "ab").
    reader = PdfReader(_page_with_helvetica(b"BT /F1 12 Tf <4142> Tj ET"))
    font = reader.pages[0]["/Resources"]["/Font"]["/F1"]
    to_unicode = StreamObject()
    to_unicode.set_data(b"beginbfrange\n-1 -1 <FFFF>\n<41> <42> <61>\nendbfrange\n")
    font[NameObject("/ToUnicode")] = to_unicode
    assert reader.pages[0].extract_text() == "ab"
    assert any("Skipping broken line" in message for message in caplog.messages)


def test_parse_bfrange__decode_out_of_range_code():
    """A source code that exceeds its declared byte width raises OverflowError."""
    # 0x100 needs two bytes but the declared width is one.
    with pytest.raises(OverflowError):
        __parse_bfrange__decode(map_dict={-1: 1}, code=0x100)


def test_parse_bfrange__iteration_limit():
    writer = PdfWriter()

    to_unicode = StreamObject()
    to_unicode.set_data(
        b"beginbfrange\n"
        b"<00000000> <001FFFFF> <00000000>\n"
        b"endbfrange\n"
    )
    font = writer._add_object(DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
        NameObject("/ToUnicode"): to_unicode,
    }))

    page = writer.add_blank_page(width=100, height=100)
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({
            NameObject("/F1"): font.indirect_reference,
        })
    })

    # Case without list, exceeding list directly.
    with pytest.raises(
            expected_exception=LimitReachedError, match=r"^Maximum /ToUnicode size limit reached: 2097152 > 100000\.$"
    ):
        _ = page.extract_text()

    # Use a pre-filled dummy list to simulate multiple calls where the upper bound does
    # not overflow, but the overall size does. Case without list.
    int_entry = [0] * 99_999
    map_dict = {}
    with pytest.raises(
            expected_exception=LimitReachedError, match=r"^Maximum /ToUnicode size limit reached: 165535 > 100000\.$"
    ):
        _ = parse_bfrange(line=b"0000 FFFF 0000", map_dict=map_dict, int_entry=int_entry, multiline_rg=None)
    assert map_dict == {-1: 2}

    # Exceeding from previous call.
    int_entry.append(1)
    map_dict = {}
    with pytest.raises(
            expected_exception=LimitReachedError, match=r"^Maximum /ToUnicode size limit reached: 100001 > 100000\.$"
    ):
        _ = parse_bfrange(line=b"00000000 00000000 00000000", map_dict=map_dict, int_entry=int_entry, multiline_rg=None)
    assert map_dict == {-1: 4}

    # multiline_rg
    int_entry = [0] * 99_995
    map_dict = {-1: 1}
    with pytest.raises(
            expected_exception=LimitReachedError, match=r"^Maximum /ToUnicode size limit reached: 100001 > 100000\.$"
    ):
        _ = parse_bfrange(
            line=b"0020  0021  0022  0023  0024  0025  0026  2019",
            map_dict=map_dict, int_entry=int_entry, multiline_rg=(32, 251)
        )
    assert map_dict == {-1: 1, " ": " ", "!": "!", '"': '"', "#": "#", "$": "$"}

    # No multiline_rg, but list.
    int_entry = [0] * 99_995
    map_dict = {}
    with pytest.raises(
            expected_exception=LimitReachedError, match=r"^Maximum /ToUnicode size limit reached: 100001 > 100000\.$"
    ):
        _ = parse_bfrange(
            line=b"01 8A [ FFFD FFFD FFFD FFFF FFAB AAAA BBBB",
            map_dict=map_dict, int_entry=int_entry, multiline_rg=None
        )
    assert map_dict == {-1: 1, "\x01": "�", "\x02": "�", "\x03": "�", "\x04": "\uffff", "\x05": "ﾫ"}


def test_parse_bfrange__entry_size_limit():
    writer = PdfWriter()

    to_unicode = StreamObject()
    to_unicode.set_data(
        b"beginbfrange\n"
        b"<00000000> <0000FFFF> <00000000>\n"
        b"endbfrange\n"
    )
    font = writer._add_object(DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
        NameObject("/ToUnicode"): to_unicode,
    }))

    page = writer.add_blank_page(width=100, height=100)
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({
            NameObject("/F1"): font.indirect_reference,
        })
    })

    # multiline_rg
    int_entry = []
    map_dict = {-1: 1}
    with pytest.raises(
            expected_exception=LimitReachedError, match=r"^Maximum /ToUnicode string length exceeded: 1200 > 1024\.$"
    ):
        line = "0020  0021  0022  0023  0024  0025  0026  " + "1234567890" * 120 + " 9876543210" * 100
        _ = parse_bfrange(line=line.encode("utf-8"), map_dict=map_dict, int_entry=int_entry, multiline_rg=(32, 251))
    assert map_dict == {-1: 1, " ": " ", "!": "!", '"': '"', "#": "#", "$": "$", "%": "%", "&": "&"}

    # No multiline_rg with early failure.
    int_entry = []
    map_dict = {}
    with pytest.raises(
            expected_exception=LimitReachedError, match=r"^Maximum /ToUnicode code length exceeded: 30 > 16\.$"
    ):
        _ = parse_bfrange(
            line=("21" * 15 + " BBBB").encode("utf-8"),
            map_dict=map_dict, int_entry=int_entry, multiline_rg=None
        )
    assert map_dict == {}

    with pytest.raises(
            expected_exception=LimitReachedError, match=r"^Maximum /ToUnicode code length exceeded: 32 > 16\.$"
    ):
        _ = parse_bfrange(
            line=("BBBB " + "12" * 16).encode("utf-8"),
            map_dict=map_dict, int_entry=int_entry, multiline_rg=None
        )
    assert map_dict == {}

    # No multiline_rg, but list.
    int_entry = []
    map_dict = {}
    with pytest.raises(
            expected_exception=LimitReachedError, match=r"^Maximum /ToUnicode string length exceeded: 1337 > 1024\.$"
    ):
        _ = parse_bfrange(
            line=("01 8A [ " + "1" * 1337 + " BBBB").encode("utf-8"),
            map_dict=map_dict, int_entry=int_entry, multiline_rg=None
        )
    assert map_dict == {-1: 1}

    # No multiline_rg and no list.
    int_entry = []
    map_dict = {}
    with pytest.raises(
            expected_exception=LimitReachedError, match=r"^Maximum /ToUnicode string length exceeded: 1337 > 1024\.$"
    ):
        _ = parse_bfrange(
            line=("01 8A  " + "1" * 1337 + " BBBB").encode("utf-8"),
            map_dict=map_dict, int_entry=int_entry, multiline_rg=None
        )
    assert map_dict == {-1: 1}


def test_check_token_length__unknown_limit():
    with pytest.raises(
            expected_exception=LimitReachedError, match=r"^Maximum /ToUnicode token length exceeded: 5 > 1\.$"
    ):
        _check_token_length(token=b"ABCDE", limit=1)


def test_parse_to_unicode_skips_truncated_lines(caplog):
    """A truncated bfrange or malformed bfchar line must not crash extraction."""
    writer = PdfWriter()

    to_unicode = StreamObject()
    to_unicode.set_data(
        b"beginbfrange\n"
        b"<0001> <0005>\n"  # missing destination token
        b"endbfrange\n"
        b"beginbfchar\n"
        b"<0001> <0041>\n"  # valid
        b"zz <0042>\n"  # non-hex source
        b"endbfchar\n"
    )
    font = writer._add_object(DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
        NameObject("/ToUnicode"): to_unicode,
    }))

    page = writer.add_blank_page(width=100, height=100)
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({
            NameObject("/F1"): font.indirect_reference,
        })
    })

    # No exception, broken lines reported.
    page.extract_text()
    assert "Skipping broken line b'0001   0005': list index out of range" in caplog.text
    assert "Skipping broken line b'zz  0042': Non-hexadecimal digit found" in caplog.text


def test_parse_bfchar__iteration_limit():
    int_entry = [0] * 99_995
    map_dict = {}
    with pytest.raises(
            expected_exception=LimitReachedError, match=r"^Maximum /ToUnicode size limit reached: 100002 > 100000\.$"
    ):
        parse_bfchar(
            line=b"0003   0020   0008   0025   0009   0026   000A   0027   000B   0028   000C   0029   000D   002A",
            map_dict=map_dict, int_entry=int_entry,
        )
    assert map_dict == {}


def test_parse_bfchar__entry_size_limit():
    int_entry = []
    map_dict = {}

    with pytest.raises(
            expected_exception=LimitReachedError, match=r"^Maximum /ToUnicode code length exceeded: 18 > 16\.$",
    ):
        parse_bfchar(
            line=(b"01" * 9 + b" 0041"),
            map_dict=map_dict,
            int_entry=int_entry,
        )
    assert map_dict == {-1: 9}

    map_dict = {}
    with pytest.raises(
            expected_exception=LimitReachedError, match=r"^Maximum /ToUnicode string length exceeded: 1026 > 1024\.$",
    ):
        parse_bfchar(
            line=(b"01 " + b"ab" * 513),
            map_dict=map_dict,
            int_entry=int_entry,
        )
    assert map_dict == {-1: 1}


def test_parse_bfchar__invalid_tokens(caplog):
    map_dict = {}
    int_entry = []

    parse_bfchar(b"", map_dict, int_entry)
    assert map_dict == {}
    assert caplog.messages == ["Skipping broken line b'': Line is empty."]
    caplog.clear()

    parse_bfchar(b"01 0041 02", map_dict, int_entry)
    assert map_dict == {-1: 1, "\x01": "A"}
    assert caplog.messages == ["Ignoring final token of odd-length line b'01 0041 02'."]


def _make_japanese_cmap_pdf(cmap_name: str, encoding: str) -> bytes:
    """Minimal PDF with a CIDFont using *cmap_name* as /Encoding, no /ToUnicode."""
    writer = PdfWriter()
    page = writer.add_blank_page(width=612, height=792)

    cid_font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/CIDFontType2"),
        NameObject("/BaseFont"): NameObject("/HeiseiMin-W3"),
        NameObject("/CIDSystemInfo"): DictionaryObject({
            NameObject("/Registry"): TextStringObject("Adobe"),
            NameObject("/Ordering"): TextStringObject("Japan1"),
            NameObject("/Supplement"): NumberObject(2),
        }),
        NameObject("/DW"): NumberObject(1000)
    })
    cid_font_ref = writer._add_object(cid_font)

    type0_font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type0"),
        NameObject("/BaseFont"): NameObject("/HeiseiMin-W3"),
        NameObject("/Encoding"): NameObject(cmap_name),
        NameObject("/DescendantFonts"): ArrayObject([cid_font_ref])
    })
    type0_font_ref = writer._add_object(type0_font)

    type1_font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
        NameObject("/Encoding"): NameObject("/WinAnsiEncoding")
    })
    type1_font_ref = writer._add_object(type1_font)

    char_hex = "日本語テスト".encode(encoding).hex().upper()
    content_data = (
        "BT\n/F0 14 Tf\n72 720 Td\n(Hello ASCII) Tj\n"
        f"0 -28 Td\n/F1 14 Tf\n<{char_hex}> Tj\nET\n"
    ).encode("latin-1")
    content_stream = DecodedStreamObject()
    content_stream.set_data(content_data)
    content_ref = writer._add_object(content_stream)

    page.update({
        NameObject("/Contents"): content_ref,
        NameObject("/Resources"): DictionaryObject({
            NameObject("/Font"): DictionaryObject({
                NameObject("/F0"): type1_font_ref,
                NameObject("/F1"): type0_font_ref
            })
        })
    })

    buf = BytesIO()
    writer.write(buf)
    return buf.getvalue()


@pytest.mark.parametrize(
    ("cmap_name", "python_codec"),
    [
        ("/90ms-RKSJ-H", "cp932"),
        ("/90ms-RKSJ-V", "cp932"),
        ("/UniJIS-UTF16-H", "utf-16-be"),
        ("/UniJIS-UTF16-V", "utf-16-be"),
    ],
    ids=["90ms-RKSJ-H", "90ms-RKSJ-V", "UniJIS-UTF16-H", "UniJIS-UTF16-V"],
)
def test_japanese_cmap_encodings(cmap_name: str, python_codec: str, caplog) -> None:
    """Japanese predefined CMaps must be decoded correctly. Resolves #3799."""
    pdf_bytes = _make_japanese_cmap_pdf(cmap_name, python_codec)
    reader = PdfReader(BytesIO(pdf_bytes))
    text = reader.pages[0].extract_text()
    assert "日本語テスト" in text, f"Japanese text garbled for {cmap_name}"
    assert "Hello ASCII"  in text, f"ASCII baseline broken for {cmap_name}"
    assert "Advanced encoding" not in caplog.text


def test__derive_encoding_from_cff_type1_font_file_guards(caplog):
    font_file_stream = StreamObject()
    font_dict = DictionaryObject(
        {
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/VSGOOE+Times-Roman"),
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Name"): NameObject("/R77"),
        }
    )
    font_file_stream.update({NameObject("/Subtype"): NameObject("/Type1C")})
    font_descriptor = DictionaryObject({NameObject("/FontFile3"): font_file_stream})
    font_dict[NameObject("/FontDescriptor")] = font_descriptor
    # Ensure a warning is logged when fontTools is missing for CFF Type1 font parsing
    with mock.patch("pypdf.generic._font.HAS_FONTTOOLS", False):
        _parse_encoding(font_dict)
    assert (
        "fontTools is required to fully parse the encoding of a CFF Type1 font in font dictionary"
        in caplog.text
    )

    # Test with fontTools
    pytest.importorskip("fontTools", reason="Requires fontTools")

    # Test raising an exception while parsing font data
    font_file_stream.set_data(b"Corrupt font data")
    font_file_stream.update({NameObject("/Subtype"): NameObject("/Type1C")})
    font_descriptor = DictionaryObject({NameObject("/FontFile3"): font_file_stream})
    font_dict[NameObject("/FontDescriptor")] = font_descriptor
    _parse_encoding(font_dict)

    # Ensure we return early when encoding is a string
    mock_cff_set = mock.MagicMock()
    mock_font_str_encoding = mock.MagicMock()
    mock_font_str_encoding.Encoding = "StandardEncoding"
    mock_cff_set.topDictIndex = [mock_font_str_encoding]

    with mock.patch("fontTools.cffLib.CFFFontSet", return_value=mock_cff_set):
        _parse_encoding(font_dict)


def _generate_font_with_differences(differences: PdfObject) -> DictionaryObject:
    """A Type1 font resource whose /Encoding carries the given /Differences."""
    font = DictionaryObject()
    font[NameObject("/Type")] = NameObject("/Font")
    font[NameObject("/Subtype")] = NameObject("/Type1")
    font[NameObject("/BaseFont")] = NameObject("/Helvetica")
    encoding = DictionaryObject()
    encoding[NameObject("/Differences")] = differences
    font[NameObject("/Encoding")] = encoding
    return font


@pytest.mark.parametrize(
    ("differences", "expected"),
    [
        pytest.param(
            NumberObject(5),
            "Font encoding differences are not an array: 5",
            id="number",
        ),
        pytest.param(
            TextStringObject("abc"),
            "Font encoding differences are not an array: abc",
            id="string",
        ),
        pytest.param(
            DictionaryObject(),
            "Font encoding differences are not an array: {}",
            id="dictionary",
        ),
    ],
)
def test_get_encoding__differences_not_an_array(caplog, differences, expected):
    """/Differences must be an array; iterating a non-array raised a TypeError."""
    encoding, _ = get_encoding(_generate_font_with_differences(differences))

    assert encoding == dict(enumerate(charset_encoding["/StandardEncoding"]))
    assert expected in caplog.text


def test_get_encoding__differences_is_an_array(caplog):
    """The regular path: a proper /Differences array is still applied."""
    encoding, _ = get_encoding(
        _generate_font_with_differences(ArrayObject([NumberObject(65), NameObject("/quotesingle")]))
    )

    assert encoding[65] == "'"
    assert caplog.text == ""


@pytest.mark.parametrize(
    ("entry", "expected"),
    [
        pytest.param(
            NullObject(),
            "Ignoring invalid font encoding difference: NullObject",
            id="null",
        ),
        pytest.param(
            FloatObject(1.5),
            "Ignoring invalid font encoding difference: 1.5",
            id="float",
        ),
        pytest.param(
            BooleanObject(True),
            "Ignoring invalid font encoding difference: True",
            id="boolean",
        ),
        pytest.param(
            ArrayObject([NameObject("/B")]),
            "Ignoring invalid font encoding difference: ['/B']",
            id="array",
        ),
        pytest.param(
            DictionaryObject(),
            "Ignoring invalid font encoding difference: {}",
            id="dictionary",
        ),
    ],
)
def test_get_encoding__differences_with_invalid_entry(
    caplog: pytest.LogCaptureFixture, entry: PdfObject, expected: str
) -> None:
    """An entry that is neither a character code nor a glyph name is skipped without consuming a code."""
    encoding, _ = get_encoding(
        _generate_font_with_differences(ArrayObject([NumberObject(65), entry, NameObject("/quotesingle")]))
    )

    assert encoding[65] == "'"
    assert encoding[66] == "B"
    assert expected in caplog.text


def test_get_encoding__differences_with_indirect_entries(caplog: pytest.LogCaptureFixture) -> None:
    """Character codes and glyph names given as indirect references are resolved."""
    writer = PdfWriter()
    differences = ArrayObject(
        [writer._add_object(NumberObject(65)), writer._add_object(NameObject("/quotesingle"))]
    )

    encoding, _ = get_encoding(_generate_font_with_differences(differences))

    assert encoding[65] == "'"
    assert encoding[66] == "B"
    assert caplog.text == ""


@pytest.mark.parametrize(
    ("glyph_name", "expected"),
    [
        ("/u1D6FD", "𝛽"),
        ("/unknown", "/unknown"),
        ("/uFFFFFFFFFFFFFFFFFFFF", "/uFFFFFFFFFFFFFFFFFFFF"),
    ],
)
def test_get_encoding__unicode_glyph_names(glyph_name, expected):
    """Regression test for #2273: decode Unicode glyph names in /Differences."""
    encoding, _ = get_encoding(
        _generate_font_with_differences(ArrayObject([NumberObject(65), NameObject(glyph_name)]))
    )

    assert encoding[65] == expected


def _build_cff_font_program(encoding: dict[int, str]) -> bytes:
    """A minimal CFF font program whose built-in encoding maps the given character codes to glyph names."""
    from fontTools.fontBuilder import FontBuilder  # noqa: PLC0415
    from fontTools.pens.t2CharStringPen import T2CharStringPen  # noqa: PLC0415

    glyph_names = [".notdef", *sorted(set(encoding.values()))]
    builder = FontBuilder(1000, isTTF=False)
    builder.setupGlyphOrder(glyph_names)
    pen = T2CharStringPen(600, None)
    pen.moveTo((0, 0))
    pen.lineTo((100, 100))
    pen.closePath()
    builder.setupCFF("Test", {"FullName": "Test"}, dict.fromkeys(glyph_names, pen.getCharString()), {})
    cff_encoding = [".notdef"] * 256
    for code, glyph_name in encoding.items():
        cff_encoding[code] = glyph_name
    cff = builder.font["CFF "].cff
    cff.topDictIndex[0].Encoding = cff_encoding
    stream = BytesIO()
    cff.compile(stream, builder.font)
    return stream.getvalue()


def _build_pdf_with_cff_font(
    font_program: bytes,
    font_dictionaries: int,
    resource_names: int,
    pages: int,
    font_encoding: NameObject | DictionaryObject | NullObject | None = None,
) -> tuple[PdfWriter, DecodedStreamObject]:
    """
    A PDF showing "AB" with a Type1 font embedding the given CFF font program on each page.

    The single font file stream is shared by `font_dictionaries` font dictionaries, each of which is
    referenced under `resource_names` resource names on every page.
    """
    writer = PdfWriter()
    font_file = DecodedStreamObject()
    font_file.set_data(font_program)
    font_file[NameObject("/Subtype")] = NameObject("/Type1C")
    font_file_reference = writer._add_object(font_file)
    fonts = DictionaryObject()
    for font_index in range(font_dictionaries):
        font_descriptor = writer._add_object(
            DictionaryObject(
                {
                    NameObject("/Type"): NameObject("/FontDescriptor"),
                    NameObject("/FontName"): NameObject("/Test"),
                    NameObject("/Flags"): NumberObject(4),
                    NameObject("/FontBBox"): ArrayObject([NumberObject(0)] * 4),
                    NameObject("/FontFile3"): font_file_reference,
                }
            )
        )
        font_dictionary = DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Test"),
                NameObject("/FontDescriptor"): font_descriptor,
            }
        )
        if font_encoding is not None:
            font_dictionary[NameObject("/Encoding")] = font_encoding
        font = writer._add_object(font_dictionary)
        for name_index in range(resource_names):
            fonts[NameObject(f"/F{font_index}_{name_index}")] = font
    resources = writer._add_object(DictionaryObject({NameObject("/Font"): fonts}))
    for _ in range(pages):
        page = writer.add_blank_page(width=200, height=200)
        contents = DecodedStreamObject()
        contents.set_data(b"BT /F0_0 12 Tf 20 100 Td (AB) Tj ET")
        page[NameObject("/Contents")] = writer._add_object(contents)
        page[NameObject("/Resources")] = resources
    return writer, font_file


def test_cff_type1_font_file_is_parsed_once_per_font_program():
    """
    An embedded CFF font program is parsed once per stream, however many font dictionaries, resource names
    and pages reference it, for reader and writer pages alike. Resolves #4156.
    """
    pytest.importorskip("fontTools", reason="Requires fontTools")
    writer, _ = _build_pdf_with_cff_font(
        _build_cff_font_program({65: "Z", 66: "Y"}), font_dictionaries=2, resource_names=3, pages=4
    )
    stream = BytesIO()
    writer.write(stream)
    reader = PdfReader(stream)

    with mock.patch(
        "pypdf._cmap._derive_encoding_from_cff_type1_font_file",
        wraps=_derive_encoding_from_cff_type1_font_file,
    ) as parse:
        assert [page.extract_text() for page in reader.pages] == ["ZY"] * 4
        assert parse.call_count == 1

        writer = PdfWriter(clone_from=reader)
        assert [page.extract_text() for page in writer.pages] == ["ZY"] * 4
        assert parse.call_count == 2


def test_cff_type1_font_file_is_parsed_again_when_its_data_changes():
    """A writer replacing an embedded CFF font program gets the new program's encoding. Resolves #4156."""
    pytest.importorskip("fontTools", reason="Requires fontTools")
    writer, font_file = _build_pdf_with_cff_font(
        _build_cff_font_program({65: "Z", 66: "Y"}), font_dictionaries=1, resource_names=1, pages=2
    )

    with mock.patch(
        "pypdf._cmap._derive_encoding_from_cff_type1_font_file",
        wraps=_derive_encoding_from_cff_type1_font_file,
    ) as parse:
        assert [page.extract_text() for page in writer.pages] == ["ZY"] * 2
        assert parse.call_count == 1

        font_file.set_data(_build_cff_font_program({65: "Q"}))
        assert [page.extract_text() for page in writer.pages] == ["QB"] * 2
        assert parse.call_count == 2


def _build_cff_font_encoding(
    base_encoding: str | None, differences: list[PdfObject] | None
) -> DictionaryObject:
    encoding = DictionaryObject({NameObject("/Type"): NameObject("/Encoding")})
    if base_encoding is not None:
        encoding[NameObject("/BaseEncoding")] = NameObject(base_encoding)
    if differences is not None:
        encoding[NameObject("/Differences")] = ArrayObject(differences)
    return encoding


@pytest.mark.parametrize(
    ("font_encoding", "expected"),
    [
        # ISO 32000-2:2020, 9.6.6.1: without /Encoding the built-in encoding is the base encoding.
        (None, "ZY"),
        # A null /Encoding is the same as a missing one.
        (NullObject(), "ZY"),
        # An /Encoding dictionary without /Differences keeps the built-in encoding as the base.
        (_build_cff_font_encoding(None, None), "ZY"),
        # A named /Encoding replaces the built-in encoding.
        (NameObject("/WinAnsiEncoding"), "AB"),
        # A /BaseEncoding replaces the built-in encoding, and /Differences override it.
        (_build_cff_font_encoding("/WinAnsiEncoding", [NumberObject(65), NameObject("/A"), NameObject("/B")]), "AB"),
        # Without /BaseEncoding the built-in encoding is the base encoding, but /Differences
        # still take precedence over it.
        (_build_cff_font_encoding(None, [NumberObject(65), NameObject("/A")]), "AY"),
    ],
    ids=[
        "no-encoding",
        "null-encoding",
        "empty-encoding-dict",
        "named-encoding",
        "base-encoding",
        "differences-only",
    ],
)
def test_get_encoding__cff_type1_font_program_is_ranked_below_font_encoding(
    font_encoding: NameObject | DictionaryObject | NullObject | None, expected: str
) -> None:
    """
    The font program's built-in encoding is only the base encoding of a font dictionary.

    The content stream shows the codes 0x41 and 0x42, which the CFF program maps to "Z" and "Y".
    The font dictionary's /Encoding must win over the font program. Resolves #4343.
    """
    pytest.importorskip("fontTools", reason="Requires fontTools")
    writer, _ = _build_pdf_with_cff_font(
        _build_cff_font_program({65: "Z", 66: "Y"}),
        font_dictionaries=1,
        resource_names=1,
        pages=1,
        font_encoding=font_encoding,
    )
    stream = BytesIO()
    writer.write(stream)

    assert PdfReader(stream).pages[0].extract_text() == expected


@pytest.mark.timeout(5)  # Previously: 22 seconds
def test_parse_bfchar__speed() -> None:
    count = 50_000
    pairs = b" ".join(f"{i:04x} 0041".encode() for i in range(count))

    map_dict = {}
    int_entry = []
    parse_bfchar(pairs, map_dict, int_entry)
    assert int_entry == list(range(count))
    assert len(map_dict) == count + 1


def test_get_encoding__unknown_base_encoding_falls_back_to_standard_encoding(caplog: pytest.LogCaptureFixture) -> None:
    """
    An unsupported /BaseEncoding name is not an error: pypdf logs it and uses StandardEncoding.

    ISO 32000-2:2020, 9.6.5.2 "Encodings for simple fonts", Table 112 lists the valid
    /BaseEncoding names; if the entry is absent, StandardEncoding is the default.
    """
    font = DictionaryObject({
        NameObject("/Encoding"): DictionaryObject({
            NameObject("/BaseEncoding"): NameObject("/UnknownEncoding"),
        }),
    })
    encoding, _ = get_encoding(font)
    assert encoding == dict(zip(range(256), charset_encoding["/StandardEncoding"], strict=True))
    assert "not implemented yet" in caplog.text


def test_get_encoding__to_unicode_stream_with_str_data() -> None:
    """
    A /ToUnicode CMap whose stream data is a str instead of bytes is still parsed.

    ISO 32000-2:2020, 9.10.3 "ToUnicode CMaps": the CMap maps character codes to Unicode;
    here code <01> maps to U+0041.
    """
    to_unicode = DecodedStreamObject()
    to_unicode.set_data("beginbfchar\n<01> <0041>\nendbfchar")
    font = DictionaryObject({NameObject("/ToUnicode"): to_unicode})
    _, map_dict = get_encoding(font)
    assert map_dict["\x01"] == "A"


@pytest.mark.parametrize(
    "line",
    [
        pytest.param(b"0003  0020  0008 0025 0009 0026 000A 0027 000B 0028 000C 0029 000D 002A", id="below-limit"),
        pytest.param(b"0003  0020  0008  0025 0009 0026 000A 0027 000B   0028 000C 0029    000D 002A", id="above-limit")
    ]
)
def test_parse_bfchar__mapping_size_is_being_recalculated(line: bytes) -> None:
    int_entry = [1, 2, 3]

    with mock.patch("pypdf._cmap.MAPPING_DICTIONARY_SIZE_LIMIT", 10), \
            mock.patch("pypdf._cmap._check_mapping_size") as check_mock:
        parse_bfchar(line=line, int_entry=int_entry, map_dict={})
    check_mock.assert_called_once_with(10)


def _make_embedded_cmap_pdf(
    cmap_data: bytes,
    content_bytes: bytes,
    to_unicode_data: bytes | None = None,
    cmap_dict_extra: dict[NameObject, PdfObject] | None = None,
) -> bytes:
    """Build a minimal PDF with a Type0 font using an embedded CMap stream as /Encoding."""
    writer = PdfWriter()
    page = writer.add_blank_page(width=612, height=792)
    cmap_stream = DecodedStreamObject()
    cmap_stream.set_data(cmap_data)
    cmap_stream[NameObject("/Type")] = NameObject("/CMap")
    if cmap_dict_extra:
        cmap_stream.update(cmap_dict_extra)
    cid_font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/CIDFontType2"),
        NameObject("/BaseFont"): NameObject("/TestCID"),
        NameObject("/DW"): NumberObject(500),
        NameObject("/W"): ArrayObject([NumberObject(1), ArrayObject([NumberObject(600)])]),
    })
    type0_font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type0"),
        NameObject("/BaseFont"): NameObject("/TestType0"),
        NameObject("/Encoding"): writer._add_object(cmap_stream),
        NameObject("/DescendantFonts"): ArrayObject([writer._add_object(cid_font)]),
    })
    if to_unicode_data is not None:
        to_unicode = DecodedStreamObject()
        to_unicode.set_data(to_unicode_data)
        type0_font[NameObject("/ToUnicode")] = writer._add_object(to_unicode)
    content_stream = DecodedStreamObject()
    content_stream.set_data(content_bytes)
    page.update({
        NameObject("/Contents"): writer._add_object(content_stream),
        NameObject("/Resources"): DictionaryObject({
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(type0_font)})
        }),
    })
    buf = BytesIO()
    writer.write(buf)
    return buf.getvalue()


def test_embedded_cmap_type0_two_byte_extract_text() -> None:
    """Regression test for #4379: embedded 2-byte CMap /Encoding must not emit NUL bytes."""
    cmap_data = (
        b"begincmap\n/CIDSystemInfo << /Registry (Adobe) /Ordering (Identity) /Supplement 0 >> def\n"
        b"/CMapName /Custom-H def\n1 begincodespacerange\n<0000> <FFFF>\nendcodespacerange\n"
        b"1 begincidrange\n<0000> <FFFF> 0\nendcidrange\nendcmap\n"
    )
    to_unicode_data = b"beginbfchar\n<0001> <0048>\n<0002> <0069>\n<0003> <0021>\nendbfchar\n"
    reader = PdfReader(BytesIO(_make_embedded_cmap_pdf(
        cmap_data=cmap_data,
        content_bytes=b"BT /F1 12 Tf 72 720 Td <000100020003> Tj ET",
        to_unicode_data=to_unicode_data,
    )))
    assert reader.pages[0].extract_text() == "Hi!"
    assert reader.pages[0].extract_text(extraction_mode="layout").strip() == "Hi!"
    font = Font.from_font_resource(reader.pages[0]["/Resources"]["/Font"]["/F1"].get_object())
    assert isinstance(font.encoding, CMapCodec)
    assert isinstance(font.encoding, codecs.Codec)
    assert font.can_encode("Hi!") is True
    assert font.can_encode("?") is False
    reverse_cmap, encoding_cmap = font._get_typographic_maps()
    assert reverse_cmap["H"] == "\x01"
    assert encoding_cmap["\x01"] == b"\x00\x01"


def test_embedded_cmap_variable_length_and_utf8() -> None:
    """Variable-length 1-4 byte embedded CMaps (including UTF-8 CMap streams) decode cleanly."""
    cmap_var = (
        b"2 begincodespacerange\n<00> <7F>\n<8000> <FFFF>\nendcodespacerange\n"
        b"1 begincidrange\n<00> <7F> 0\nendcidrange\n1 begincidchar\n<8001> 200\nendcidchar\n"
    )
    to_unicode_var = b"beginbfchar\n<41> <0041>\n<20> <0020>\n<8001> <4E2D>\nendbfchar\n"
    reader = PdfReader(BytesIO(_make_embedded_cmap_pdf(
        cmap_data=cmap_var,
        content_bytes=b"BT /F1 12 Tf 72 720 Td <41208001> Tj ET",
        to_unicode_data=to_unicode_var,
    )))
    assert reader.pages[0].extract_text() == "A 中"

    unijis_utf8_cmap = (
        b"%!PS-Adobe-3.0 Resource-CMap\nbegincmap\n/CMapName/UniJIS-UTF8-H def\n"
        b"4 begincodespacerange\n<00><7f>\n<c080><dfbf>\n<e08080><efbfbf>\n<f0808080><f7bfbfbf>\nendcodespacerange\n"
        b"1 beginnotdefrange\n<00><1f>1\nendnotdefrange\n1 beginnotdefchar\n<7f>2\nendnotdefchar\n"
        b"1 begincidchar\n<e0>151\nendcidchar\n1 begincidrange\n<e285a0><e285a9>7575\nendcidrange\nendcmap\n"
    )
    reader_utf8 = PdfReader(BytesIO(_make_embedded_cmap_pdf(
        cmap_data=unijis_utf8_cmap,
        content_bytes=b"BT /F1 12 Tf 72 720 Td (TASK\xe2\x85\xa1 Check\xe0up) Tj ET",
        cmap_dict_extra={NameObject("/CMapName"): NameObject("/UniJIS-UTF8-H")},
    )))
    assert reader_utf8.pages[0].extract_text() == "TASKⅡ Checkàup"
    codec = Font.from_font_resource(reader_utf8.pages[0]["/Resources"]["/Font"]["/F1"].get_object()).encoding
    assert isinstance(codec, CMapCodec)
    assert (codec.lookup_cid(b"\xe0"), codec.lookup_cid(b"\xe2\x85\xa1"), codec.lookup_cid(b"\x7f")) == (151, 7576, 2)
    assert (codec.lookup_cid(b"\x05"), codec.lookup_cid(b"\x50")) == (1, None)
    assert codec.encode("TASKⅡ") == (b"TASK\xe2\x85\xa1", 5)


def test_embedded_cmap_bfchar_and_bfrange() -> None:
    """Embedded CMap with bfchar/bfrange (hex, empty, glyph names, multiline arrays) works."""
    cmap_stream = DecodedStreamObject()
    cmap_stream.set_data(
        b"2 begincodespacerange\n<00> <7F>\n<8000> <80FF>\nendcodespacerange\n"
        b"4 beginbfchar\n<01> <0041>\n<02> <>\n<03> /B\n<04> /UnknownGlyphName\nendbfchar\n"
        b"3 beginbfrange\n<10> <12> <0061>\n<20> <21> [<0078> /y]\n<8001> <8002> [\n<4E2D>\n<6587> ]\nendbfrange\n"
    )
    ft = DictionaryObject({NameObject("/Subtype"): NameObject("/Type0"), NameObject("/Encoding"): cmap_stream})
    codec, _ = get_encoding(ft)
    assert isinstance(codec, CMapCodec)
    assert codec.decode(b"\x01\x02\x03\x04\x10\x11\x12\x20\x21\x80\x01\x80\x02") == ("AB/UnknownGlyphNameabcxy中文", 13)
    assert codec.encode("Ax中") == (b"\x01\x20\x80\x01", 3)


def test_embedded_cmap_usecmap_variants() -> None:
    """Embedded CMap streams honor /UseCMap (dict name/stream) and inline usecmap directives."""
    def _parse(data: bytes | str, extra: dict[NameObject, PdfObject] | None = None) -> CMapCodec:
        stream = DecodedStreamObject()
        stream.set_data(data)
        if extra:
            stream.update(extra)
        codec = _parse_encoding(DictionaryObject({NameObject("/Encoding"): stream}))
        assert isinstance(codec, CMapCodec)
        return codec

    codec_id = _parse(b"begincmap\n/Identity-H usecmap\nendcmap\n")
    assert codec_id.decode(b"\x00A\x00B") == ("AB", 4)
    assert codec_id.encode("AB") == (b"\x00A\x00B", 2)
    assert codec_id.count_codes(b"\x00 \x00A") == (2, 0)

    codec_sjis = _parse(b"begincmap\n/90ms-RKSJ-H usecmap\nendcmap\n")
    sjis_bytes = "あ A".encode("cp932")
    assert codec_sjis.decode(sjis_bytes) == ("あ A", len(sjis_bytes))
    assert codec_sjis.count_codes(sjis_bytes) == (3, 1)

    assert _parse("begincmap\n/Custom-UCS2-H usecmap\nendcmap\n").base_encoding == "utf-16-be"

    codec_utf8_body = _parse(
        b"begincmap\n/CMapName /Custom-UTF8-H def\n/Unknown-CMap usecmap\nusecmap\n"
        b"1 begincodespacerange <00> <7F> endcodespacerange\nendcmap\n"
    )
    assert codec_utf8_body.is_utf8 is True
    assert codec_utf8_body.base_encoding is None

    codec_dict_name = _parse(b"begincmap\nendcmap\n", {NameObject("/UseCMap"): NameObject("/UniGB-UTF8-H")})
    assert codec_dict_name.base_encoding == "utf-8"
    assert codec_dict_name.is_utf8 is True

    parent_stream = DecodedStreamObject()
    parent_stream.set_data(
        b"/Identity-H usecmap\n1 begincodespacerange <0000> <FFFF> endcodespacerange\n"
        b"1 begincidchar <0001> 10 endcidchar\n"
    )
    codec_child = _parse(
        b"/MyCustomParent usecmap\n1 begincidchar <0002> 20 endcidchar\n", {NameObject("/UseCMap"): parent_stream}
    )
    assert codec_child.base_encoding == "utf-16-be"
    assert (codec_child.lookup_cid(b"\x00\x01"), codec_child.lookup_cid(b"\x00\x02")) == (10, 20)

    # Self-referential /UseCMap stream must not infinitely recurse; cidrange derives fallback codespace.
    cyclic_stream = DecodedStreamObject()
    cyclic_stream[NameObject("/UseCMap")] = cyclic_stream
    cyclic_stream.set_data(b"1 begincidrange <0000> <00FF> 0 endcidrange\n")
    codec_cyclic = _parse_encoding(DictionaryObject({NameObject("/Encoding"): cyclic_stream}))
    assert isinstance(codec_cyclic, CMapCodec)
    assert codec_cyclic.decode(b"\x00A") == ("A", 2)


def test_embedded_cmap_malformed_lines_and_limits(caplog: pytest.LogCaptureFixture) -> None:
    """Malformed CMap entries log warnings and security limits raise LimitReachedError."""
    malformed = DecodedStreamObject()
    malformed.set_data(
        b"begincodespacerange\n<00> <FFFF>\n<FF> <00>\n<00> <7F>\nendcodespacerange\n"
        b"begincidchar\n<01> -5\nendcidchar\n"
        b"begincidrange\n<01> <0005> 1\n<05> <01> 1\nendcidrange\n"
        b"beginbfrange\n<01> <0005> <0041>\n<05> <01> <0041>\n<01> <02> -1\n<01>\n"
        b"<0000> <0002> <FFFF>\n<01> <01> [<0041> <0042>]\n<FF> <FF> [<0041> <0042>]\nendbfrange\n"
    )
    codec = _parse_encoding(DictionaryObject({NameObject("/Encoding"): malformed}))
    assert isinstance(codec, CMapCodec)
    assert codec.codespace_ranges == ((b"\x00", b"\x7f"),)
    assert codec.bf_map == {b"\x01": "A", b"\xff": "A"}
    assert "Skipping broken CMap line" in caplog.text

    for payload in (
        b"beginbfrange\n<000000> <020000> <0000>\nendbfrange\n",
        b"begincodespacerange\n<" + b"00" * 9 + b"> <" + b"FF" * 9 + b">\nendcodespacerange\n",
    ):
        stream = DecodedStreamObject()
        stream.set_data(payload)
        with pytest.raises(LimitReachedError):
            _parse_encoding(DictionaryObject({NameObject("/Encoding"): stream}))


def test_cmap_codec_decode_encode_error_handlers_and_edge_cases() -> None:
    """Exercise CMapCodec decode/encode error handling, fallbacks, and count_codes."""
    codec_3b = CMapCodec(
        codespace_ranges=[(b"\x00", b"\x7f"), (b"\xe0\x80\x80", b"\xef\xbf\xbf")],
        cid_map={b"\xe1\x80\x80": 65, b"\xe2\x80\x80": -1},
        cid_ranges=[(b"\xe3\x80\x80", b"\xe3\x80\x85", 66)],
        notdef_ranges=[(b"\xe4\x80\x80", b"\xe4\x80\x85", 67)],
        base_encoding="ascii",
    )
    assert codec_3b.decode(b"A\xe1\x80\x80\xe3\x80\x81\xe4\x80\x82") == ("AACC", 10)
    for bad in (b"\xff", b"\xe5\x80\x80", b"\xe2\x80\x80"):
        with pytest.raises(UnicodeDecodeError):
            codec_3b.decode(bad, "strict")
    assert codec_3b.decode(b"\xff\xe5\x80\x80", "replace") == ("\ufffd\ufffd", 4)
    assert codec_3b.decode(b"A\xff\xe5\x80\x80B", "ignore") == ("AB", 6)
    assert codec_3b.count_codes(b"A \xff\xe1\x80\x80") == (3, 1)

    codec_enc = CMapCodec(
        codespace_ranges=[(b"\x80\x00", b"\x80\xff")], cid_map={b"\x90\x00": 1}, base_encoding="ascii"
    )
    assert codec_enc.encode("A\u8005\u9000") == (b"A\x80\x05\x90\x00", 3)
    with pytest.raises(UnicodeEncodeError):
        codec_enc.encode("\U00010000", "strict")
    assert codec_enc.encode("\U00010000", "ignore") == (b"", 1)
    assert codec_enc.encode("\U00010000", "replace") == (b"?", 1)

    codec_restricted = CMapCodec(codespace_ranges=[(b"\x80\x00", b"\x80\xff")], cid_map={b"\x01": 1})
    assert codec_restricted.encode("\u8001\x01") == (b"\x80\x01\x01", 2)
    assert codec_restricted.encode("Z\U00010000", "replace") == (b"??", 2)

    def _bytes_handler(err: UnicodeError) -> tuple[bytes, int]:
        assert isinstance(err, UnicodeEncodeError)
        return (b"\x00\x00", err.end)

    codecs.register_error("test_cmap_bytes_replace", _bytes_handler)
    assert codec_restricted.encode("Z", "test_cmap_bytes_replace") == (b"\x00\x00", 1)

    codec_utf8_narrow = CMapCodec(codespace_ranges=[(b"\x00", b"\x7f")], is_utf8=True)
    assert codec_utf8_narrow.encode("A") == (b"A", 1)
    assert codec_utf8_narrow.encode("é\ud800", "replace") == (b"??", 2)
