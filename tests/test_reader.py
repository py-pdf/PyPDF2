"""Test the pypdf._reader module."""
import io
import struct
import sys
import time
import zlib
from io import BytesIO
from pathlib import Path
from unittest import mock

import pytest

from pypdf import PdfReader, PdfWriter, apply_configuration
from pypdf._crypt_providers import crypt_provider
from pypdf._reader import convert_to_int
from pypdf._utils import get_stream_data
from pypdf.constants import ImageAttributes, PageAttributes, UserAccessPermissions
from pypdf.errors import (
    EmptyFileError,
    FileNotDecryptedError,
    LimitReachedError,
    PdfReadError,
    PdfStreamError,
    WrongPasswordError,
)
from pypdf.filters import FlateDecode
from pypdf.generic import (
    ArrayObject,
    Destination,
    DictionaryObject,
    IndirectObject,
    NameObject,
    NullObject,
    NumberObject,
    PdfObject,
    StreamObject,
    TextStringObject,
)

from . import RESOURCE_ROOT, SAMPLE_ROOT, get_data_from_url, normalize_warnings

HAS_AES = crypt_provider[0] in ["pycryptodome", "cryptography"]


NestedList = int | None | list["NestedList"]


@pytest.mark.parametrize(
    ("src", "num_pages"),
    [("selenium-pypdf-issue-177.pdf", 1), ("pdflatex-outline.pdf", 4)],
)
def test_get_num_pages(src, num_pages):
    src = RESOURCE_ROOT / src
    with PdfReader(src) as reader:
        assert len(reader.pages) == num_pages
        # from #1911
        assert "/Size" in reader.trailer


@pytest.mark.parametrize(
    ("pdf_path", "expected"),
    [
        (
            RESOURCE_ROOT / "crazyones.pdf",
            {
                "/CreationDate": "D:20150604133406-06'00'",
                "/Creator": " XeTeX output 2015.06.04:1334",
                "/Producer": "xdvipdfmx (20140317)",
            },
        ),
        (
            RESOURCE_ROOT / "metadata.pdf",
            {
                "/CreationDate": "D:20220415093243+02'00'",
                "/ModDate": "D:20220415093243+02'00'",
                "/Creator": "pdflatex, or other tool",
                "/Producer": "Latex with hyperref, or other system",
                "/Author": "Martin Thoma",
                "/Keywords": "Some Keywords, other keywords; more keywords",
                "/Subject": "The Subject",
                "/Title": "The Title",
                "/Trapped": "/False",
                "/PTEX.Fullbanner": (
                    "This is pdfTeX, Version "
                    "3.141592653-2.6-1.40.23 (TeX Live 2021) "
                    "kpathsea version 6.3.3"
                ),
            },
        ),
    ],
    ids=["crazyones", "metadata"],
)
def test_read_metadata(pdf_path, expected):
    with open(pdf_path, "rb") as inputfile:
        reader = PdfReader(inputfile)
        docinfo = reader.metadata
        assert docinfo is not None
        metadict = dict(docinfo)
        assert metadict == expected
        docinfo.title
        docinfo.title_raw
        docinfo.author
        docinfo.author_raw
        docinfo.creator
        docinfo.creator_raw
        docinfo.producer
        docinfo.producer_raw
        docinfo.subject
        docinfo.subject_raw
        docinfo.creation_date
        docinfo.creation_date_raw
        docinfo.modification_date
        docinfo.modification_date_raw
        docinfo.keywords
        docinfo.keywords_raw
        if "/Title" in metadict:
            assert isinstance(docinfo.title, str)
            assert metadict["/Title"] == docinfo.title


def test_read_metadata_title_is_utf8():
    with open(RESOURCE_ROOT / "bytes.pdf", "rb") as inputfile:
        reader = PdfReader(inputfile)
        title = reader.metadata.title
        # Should be a str.
        assert title == "Microsoft Word - トランスバース社買収電話会議英語Final.docx"


@pytest.mark.enable_socket
def test_read_utf8_text_strings():
    """UTF-8 text strings with a byte order mark, see ISO 32000-2:2020, 7.9.2.2.1."""
    # PDF 2.0 example file provided by the PDF Association under CC BY-SA 4.0.
    url = (
        "https://raw.githubusercontent.com/pdf-association/pdf20examples/"
        "c20f2c17bfcc4baab7cfe62e70fae64caf14d5fa/pdf20-utf8-test.pdf"
    )
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name="pdf20-utf8-test.pdf")))

    assert reader.metadata.title == "表ポあA鷗ŒéＢ逍Üßªąñ丂㐀𠀀"
    assert reader.metadata.author == "Peter Wyatt"
    assert [item.title for item in reader.outline] == [
        "PDF 2.0 with UTF-8 test file",
        "\u202a\u202atest\u202a",
        "\U0001f308\ufe0f\n",
    ]
    ocgs = reader.root_object["/OCProperties"]["/OCGs"]
    assert [ocg.get_object()["/Name"] for ocg in ocgs] == ["Layer 1", "گچپژ"]
    assert reader.page_labels == ["Prefixi"]


def test_iss1943():
    with PdfReader(RESOURCE_ROOT / "crazyones.pdf") as reader:
        docinfo = reader.metadata
        docinfo.update(
            {
                NameObject("/CreationDate"): TextStringObject(
                    "D:20230705005151Z00'00'"
                ),
                NameObject("/ModDate"): TextStringObject("D:20230705005151Z00'00'"),
            }
        )
        docinfo.creation_date
        docinfo.creation_date_raw
        docinfo.modification_date
        docinfo.modification_date_raw
        docinfo.update({NameObject("/CreationDate"): NumberObject(1)})
        assert docinfo.creation_date is None


@pytest.mark.samples
@pytest.mark.parametrize(
    "pdf_path", [SAMPLE_ROOT / "017-unreadable-meta-data/unreadablemetadata.pdf"]
)
def test_broken_meta_data(pdf_path):
    with open(pdf_path, "rb") as f:
        reader = PdfReader(f)
        assert reader.metadata is None

    with open(RESOURCE_ROOT / "crazyones.pdf", "rb") as f:
        b = f.read(-1)
    reader = PdfReader(BytesIO(b.replace(b"/Info 2 0 R", b"/Info 2    ")))
    with pytest.raises(PdfReadError) as exc:
        reader.metadata
    assert "does not point to a document information dictionary" in repr(exc)


@pytest.mark.parametrize(
    "src",
    [
        RESOURCE_ROOT / "crazyones.pdf",
        RESOURCE_ROOT / "commented.pdf",
    ],
)
def test_get_annotations(src):
    with PdfReader(src) as reader:
        for page in reader.pages:
            if PageAttributes.ANNOTS in page:
                for annot in page[PageAttributes.ANNOTS]:
                    subtype = annot.get_object()[ImageAttributes.SUBTYPE]
                    if subtype == "/Text":
                        annot.get_object()[PageAttributes.CONTENTS]


@pytest.mark.parametrize(
    ("src", "nb_attachments"),
    [
        (RESOURCE_ROOT / "attachment.pdf", 1),
        (RESOURCE_ROOT / "crazyones.pdf", 0),
    ],
)
def test_get_attachments(src, nb_attachments):
    reader = PdfReader(src)

    attachments = {}
    for page in reader.pages:
        if PageAttributes.ANNOTS in page:
            for annotation in page[PageAttributes.ANNOTS]:
                annotobj = annotation.get_object()
                if annotobj[ImageAttributes.SUBTYPE] == "/FileAttachment":
                    fileobj = annotobj["/FS"]
                    attachments[fileobj["/F"]] = fileobj["/EF"]["/F"].get_data()
    assert len(attachments) == nb_attachments


@pytest.mark.parametrize(
    ("src", "outline_elements"),
    [
        (RESOURCE_ROOT / "pdflatex-outline.pdf", 9),
        (RESOURCE_ROOT / "crazyones.pdf", 0),
    ],
)
def test_get_outline(src, outline_elements):
    reader = PdfReader(src)
    outline = reader.outline
    assert len(outline) == outline_elements


@pytest.mark.samples
@pytest.mark.parametrize(
    ("src", "expected_images"),
    [
        ("pdflatex-outline.pdf", []),
        ("crazyones.pdf", []),
        ("git.pdf", ["Image9.png"]),
        ("imagemagick-lzw.pdf", ["Im0.tiff"]),
        ("imagemagick-ASCII85Decode.pdf", ["Im0.png"]),
        ("imagemagick-CCITTFaxDecode.pdf", ["Im0.tiff"]),
        (SAMPLE_ROOT / "019-grayscale-image/grayscale-image.pdf", ["X0.png"]),
    ],
)
def test_get_images(src, expected_images):
    from PIL import Image  # noqa: PLC0415

    src_abs = RESOURCE_ROOT / src
    reader = PdfReader(src_abs)
    page = reader.pages[0]
    images_extracted = page.images

    assert len(images_extracted) == len(expected_images)
    for image, expected_image in zip(images_extracted, expected_images, strict=True):
        assert image.name == expected_image
        assert (
            image.name.split(".")[-1].upper()
            == Image.open(io.BytesIO(image.data)).format
        )


@pytest.mark.parametrize(
    ("strict", "with_prev_0", "startx_correction", "should_fail", "warning_msgs"),
    [
        (
            True,
            False,
            -1,
            False,
            [
                "startxref on same line as offset",
                (
                    "Xref table not zero-indexed. "
                    "ID numbers for objects will be corrected."
                ),
            ],
        ),  # all nominal => no fail
        (True, True, -1, True, ""),  # Prev=0 => fail expected
        (
            False,
            False,
            -1,
            False,
            [
                "startxref on same line as offset",
            ],
        ),
        (
            False,
            True,
            -1,
            False,
            [
                "startxref on same line as offset",
                "/Prev=0 in the trailer - assuming there is no previous xref table",
            ],
        ),  # Prev =0 => no strict so tolerant
        (True, False, 0, True, ""),  # error on startxref, in strict => fail expected
        (True, True, 0, True, ""),
        (
            False,
            False,
            0,
            False,
            [
                "startxref on same line as offset",
                "incorrect startxref pointer(1)",
                "parsing for Object Streams",
            ],
        ),  # error on startxref, but no strict => xref rebuilt,no fail
        (
            False,
            True,
            0,
            False,
            [
                "startxref on same line as offset",
                "incorrect startxref pointer(1)",
                "parsing for Object Streams",
            ],
        ),
    ],
)
def test_get_images_raw(
    caplog, strict, with_prev_0, startx_correction, should_fail, warning_msgs
):
    pdf_data = (
        b"%%PDF-1.7\n"
        b"1 0 obj << /Count 1 /Kids [4 0 R] /Type /Pages >> endobj\n"
        b"2 0 obj << >> endobj\n"
        b"3 0 obj << >> endobj\n"
        b"4 0 obj << /Contents 3 0 R /CropBox [0.0 0.0 2550.0 3508.0]"
        b" /MediaBox [0.0 0.0 2550.0 3508.0] /Parent 1 0 R"
        b" /Resources << /Font << >> >>"
        b" /Rotate 0 /Type /Page >> endobj\n"
        b"5 0 obj << /Pages 1 0 R /Type /Catalog >> endobj\n"
        b"xref 1 5\n"
        b"%010d 00000 n\n"
        b"%010d 00000 n\n"
        b"%010d 00000 n\n"
        b"%010d 00000 n\n"
        b"%010d 00000 n\n"
        b"trailer << %s/Root 5 0 R /Size 6 >>\n"
        b"startxref %d\n"
        b"%%%%EOF"
    )
    pdf_data = pdf_data % (
        # - 1 below in the find because of the double %
        pdf_data.find(b"1 0 obj") - 1,
        pdf_data.find(b"2 0 obj") - 1,
        pdf_data.find(b"3 0 obj") - 1,
        pdf_data.find(b"4 0 obj") - 1,
        pdf_data.find(b"5 0 obj") - 1,
        b"/Prev 0 " if with_prev_0 else b"",
        # startx_correction should be -1 due to double % at the beginning
        # inducing an error on startxref computation
        pdf_data.find(b"xref") + startx_correction,
    )
    pdf_stream = io.BytesIO(pdf_data)
    if should_fail:
        with pytest.raises(PdfReadError) as exc:
            PdfReader(pdf_stream, strict=strict)
        assert exc.type == PdfReadError
        if startx_correction == -1:
            assert (
                exc.value.args[0]
                == "/Prev=0 in the trailer (try opening with strict=False)"
            )
    else:
        PdfReader(pdf_stream, strict=strict)
        assert normalize_warnings(caplog.text) == warning_msgs


def test_issue297(caplog):
    path = RESOURCE_ROOT / "issue-297.pdf"
    with pytest.raises(PdfReadError) as exc:
        reader = PdfReader(path, strict=True)
    assert caplog.text == ""
    assert "Broken xref table" in exc.value.args[0]
    reader = PdfReader(path, strict=False)
    assert normalize_warnings(caplog.text) == [
        "incorrect startxref pointer(1)",
        "parsing for Object Streams",
    ]
    reader.pages[0]


def test_startxref_corrupt_trailing_pointer(caplog):
    """
    A corrupt trailing startxref keyword (e.g. ``tartxref``) must not prevent
    reading when an earlier, intact startxref from a previous revision is still
    present further up the file. See #3238.
    """
    pdf_data = (
        b"%%PDF-1.7\n"
        b"1 0 obj << /Count 1 /Kids [4 0 R] /Type /Pages >> endobj\n"
        b"2 0 obj << >> endobj\n"
        b"3 0 obj << >> endobj\n"
        b"4 0 obj << /Contents 3 0 R /CropBox [0.0 0.0 2550.0 3508.0]"
        b" /MediaBox [0.0 0.0 2550.0 3508.0] /Parent 1 0 R"
        b" /Resources << /Font << >> >>"
        b" /Rotate 0 /Type /Page >> endobj\n"
        b"5 0 obj << /Pages 1 0 R /Type /Catalog >> endobj\n"
        b"xref 1 5\n"
        b"%010d 00000 n\n"
        b"%010d 00000 n\n"
        b"%010d 00000 n\n"
        b"%010d 00000 n\n"
        b"%010d 00000 n\n"
        b"trailer << /Root 5 0 R /Size 6 >>\n"
        b"startxref\n"
        b"%d\n"
        b"%%%%EOF\n"
        # A corrupt, trailing cross-reference pointer left behind by a broken
        # incremental update: the keyword has lost its leading 's'.
        b"tartxref\n"
        b"99999\n"
        b"%%%%EOF"
    )
    pdf_data = pdf_data % (
        # - 1 below in the find because of the double % at the beginning
        pdf_data.find(b"1 0 obj") - 1,
        pdf_data.find(b"2 0 obj") - 1,
        pdf_data.find(b"3 0 obj") - 1,
        pdf_data.find(b"4 0 obj") - 1,
        pdf_data.find(b"5 0 obj") - 1,
        pdf_data.find(b"xref") - 1,
    )
    reader = PdfReader(io.BytesIO(pdf_data))
    assert len(reader.pages) == 1
    assert reader.pages[0].mediabox.width == 2550
    assert normalize_warnings(caplog.text) == [
        "found startxref pointing to a previous revision after a corrupt one",
    ]

    # Recovering from the corrupt pointer violates the standard, so it must
    # only happen in non-strict mode; strict mode raises instead.
    with pytest.raises(PdfReadError, match="startxref not found"):
        PdfReader(io.BytesIO(pdf_data), strict=True)


@pytest.mark.parametrize("value", [b"\xdf", b"", b" ", b"+", b"-", b"++1", b"--1", b"1x", b"1__0", b"_1", b"1_"])
def test_startxref_same_line_garbage_raises_pdfreaderror(value):
    """Corrupt bytes after startxref must raise PdfReadError, not ValueError (#4208)."""
    data = b"startxref" + value + b"\nf\n6\n%"
    with pytest.raises(PdfReadError, match="startxref not found"):
        PdfReader(BytesIO(data))

    # Primary parser path: startxref and garbage share the line above %%EOF
    data = b"%PDF-1.0\nstartxref" + value + b"\n%%EOF\n"
    with pytest.raises(PdfReadError, match="startxref not found"):
        PdfReader(BytesIO(data))


@pytest.mark.parametrize(
    ("value", "expected"),
    [(b"123", 123), (b"+123", 123), (b"-123", -123), (b"0", 0), (b"1_234", 1234)],
)
def test_startxref_same_line_integer_values(value, expected, caplog):
    """Signed offsets and digit separators retain their existing parsing behavior."""
    data = b"\nstartxref " + value
    reader = PdfReader.__new__(PdfReader)
    stream = BytesIO(data)
    stream.seek(0, 2)
    assert reader._find_startxref_pos(stream) == expected
    assert caplog.messages == ["startxref on same line as offset"]
    stream.seek(0, 2)
    assert reader._find_previous_startxref_pos(stream) == expected


def test_startxref_same_line_integer_conversion_limit():
    """Oversized same-line offsets raise PdfReadError instead of ValueError."""
    limit = getattr(sys, "get_int_max_str_digits", lambda: 0)()
    if not limit:
        pytest.skip("Python integer conversion limit is disabled")
    data = b"%PDF-1.0\nstartxref " + b"1" * (limit + 1) + b"\n%%EOF\n"
    with pytest.raises(PdfReadError, match="startxref not found"):
        PdfReader(BytesIO(data))
    stream = BytesIO(data)
    stream.seek(0, 2)
    with pytest.raises(PdfReadError, match="startxref not found"):
        PdfReader._find_previous_startxref_pos(stream)


def test_find_pdf_objects__integer_conversion_limit():
    """Oversized object or generation numbers must not leak ValueError."""
    limit = getattr(sys, "get_int_max_str_digits", lambda: 0)()
    if not limit:
        pytest.skip("Python integer conversion limit is disabled")
    valid_part = b"3 0 obj\n<< /Type /Pages >>\nendobj\n"
    data = (
        b"%PDF-1.4\n"
        + b"1" * (limit + 10)
        + b" 0 obj\n<< /Type /Catalog >>\nendobj\n"
        + b"2 "
        + b"1" * (limit + 10)
        + b" obj\n<< /Type /Catalog >>\nendobj\n"
        + valid_part
    )
    objects = list(PdfReader._find_pdf_objects(data))
    assert objects == [(3, 0, len(data) - len(valid_part))]


def test_find_previous_startxref_pos_recovery_variants():
    """Cover the backward-scan branches of _find_previous_startxref_pos (#3238)."""

    def scan(data: bytes) -> int:
        stream = io.BytesIO(data)
        stream.seek(0, 2)
        return PdfReader._find_previous_startxref_pos(stream)

    # Offset on the line below the keyword (the usual layout)
    assert scan(b"startxref\n12345\ngarbage\n") == 12345

    # Keyword and offset share a line
    assert scan(b"startxref 6789\ngarbage\n") == 6789

    # Garbage on the same line as the keyword must not leak ValueError (#4208)
    with pytest.raises(PdfReadError, match="startxref not found"):
        scan(b"startxref\xdf\nf\n6\n%")

    # A startxref keyword with no numeric offset above it cannot be recovered
    with pytest.raises(PdfReadError, match="startxref not found"):
        scan(b"startxref\nnot-a-number\n")

    # No startxref keyword at all: the scan exhausts the stream and gives up
    with pytest.raises(PdfReadError, match="startxref not found"):
        scan(b"only some bytes\nand more\n")

    # The backward scan is bounded: a long stream without a recoverable
    # pointer hits the line cap and gives up instead of scanning forever
    with pytest.raises(PdfReadError, match="startxref not found"):
        scan(b"x\n" * (PdfReader._MAX_STARTXREF_RECOVERY_LINES + 100))


@pytest.mark.parametrize(
    ("suffix", "duplicates"),
    [
        (b"", 0),
        (b"%%EOF\n", 1),
        (b"\n%%EOF\n", 1),
        (b"\n%%EOF\n\n%%EOF\n", 2),
        (b"\n%%EOF", 1),
    ],
    ids=["none", "adjacent", "blank-line", "two-extra", "no-trailing-newline"],
)
@pytest.mark.parametrize("strict", [False, True])
def test_duplicate_eof_markers(caplog, suffix, duplicates, strict):
    """%%EOF markers appended below the final one still resolve startxref (#4008)."""
    writer = PdfWriter()
    writer.add_blank_page(200, 200)
    buffer = BytesIO()
    writer.write(buffer)
    pdf_data = buffer.getvalue() + suffix

    reader = PdfReader(BytesIO(pdf_data), strict=strict)
    assert len(reader.pages) == 1

    expected = ["Duplicate %%EOF marker(s) found, skipping them"] if duplicates else []
    assert normalize_warnings(caplog.text) == (expected or [""])


@pytest.mark.parametrize(
    "pdf_data",
    [
        # The run of markers is exhausted by reaching the start of the stream.
        b"%%EOF\n%%EOF\n",
        # Same, but with something above the run that is not an offset either.
        b"%PDF-1.7\n%%EOF\n%%EOF\n",
        # The run is longer than the bound on the backward scan, so the scan
        # gives up instead of walking the whole stream.
        b"%PDF-1.7\n" + b"%%EOF\n" * (PdfReader._MAX_STARTXREF_RECOVERY_LINES + 10),
    ],
    ids=["start-of-stream", "no-offset-above", "beyond-scan-limit"],
)
def test_duplicate_eof_markers_without_startxref(pdf_data):
    """A run of %%EOF markers with no offset above it is still reported as broken."""
    with pytest.raises(PdfReadError, match="startxref not found"):
        PdfReader(BytesIO(pdf_data))


@pytest.mark.parametrize(
    ("after_startxref", "before_marker", "after_marker", "expected_warnings"),
    [
        pytest.param(
            b" ", b"", b"", ["EOF marker not at start of line", "startxref on same line as offset"],
            id="offset-on-startxref-line",
        ),
        pytest.param(
            b"\n", b"", b"", ["EOF marker not at start of line"],
            id="offset-on-own-line",
        ),
        pytest.param(
            b" ", b"", b"\n", ["EOF marker not at start of line", "startxref on same line as offset"],
            id="offset-on-startxref-line-newline-after-marker",
        ),
        pytest.param(
            b"\n", b"", b"\n", ["EOF marker not at start of line"],
            id="offset-on-own-line-newline-after-marker",
        ),
        pytest.param(
            b"\r\n", b"", b"\r\n", ["EOF marker not at start of line"],
            id="crlf",
        ),
        pytest.param(
            b"\n", b" ", b"", ["EOF marker not at start of line"],
            id="space-before-marker",
        ),
        pytest.param(
            b"\n", b"\n  ", b"", [],
            id="marker-on-own-line-after-indentation",
        ),
    ],
)
@pytest.mark.parametrize("strict", [False, True], ids=["non-strict", "strict"])
def test_eof_marker_not_at_line_start(
    caplog, after_startxref, before_marker, after_marker, expected_warnings, strict
):
    """%%EOF glued to the startxref offset is still the trailer (#4127)."""
    writer = PdfWriter()
    writer.add_blank_page(200, 200)
    buffer = BytesIO()
    writer.write(buffer)
    data = buffer.getvalue()
    expected = PdfReader(BytesIO(data))._startxref

    start = data.rfind(b"startxref")
    offset = data[start:].split()[1]
    pdf_data = (
        data[:start] + b"startxref" + after_startxref + offset
        + before_marker + b"%%EOF" + after_marker
    )

    caplog.clear()
    reader = PdfReader(BytesIO(pdf_data), strict=strict)
    assert len(reader.pages) == 1
    assert reader._startxref == expected
    assert [warning for warning in normalize_warnings(caplog.text) if warning] == expected_warnings


@pytest.mark.parametrize(
    ("pdffile", "password", "should_fail"),
    [
        ("encrypted-file.pdf", "test", False),
        ("encrypted-file.pdf", b"test", False),
        ("encrypted-file.pdf", "qwerty", True),
        ("encrypted-file.pdf", b"qwerty", True),
    ],
)
def test_get_page_of_encrypted_file(pdffile, password, should_fail):
    """
    Check if we can read a page of an encrypted file.

    This is a regression test for issue 327:
    IndexError for get_page() of decrypted file
    """
    path = RESOURCE_ROOT / pdffile
    if should_fail:
        with pytest.raises(PdfReadError):
            PdfReader(path, password=password)
    else:
        PdfReader(path, password=password).pages[0]


@pytest.mark.parametrize(
    ("src", "expected", "expected_get_fields"),
    [
        (
            "form.pdf",
            {"foo": ""},
            {"foo": {"/DV": "", "/FT": "/Tx", "/T": "foo", "/V": ""}},
        ),
        (
            "form_acrobatReader.pdf",
            {"foo": "Bar"},
            {"foo": {"/DV": "", "/FT": "/Tx", "/T": "foo", "/V": "Bar"}},
        ),
        (
            "form_evince.pdf",
            {"foo": "bar"},
            {"foo": {"/DV": "", "/FT": "/Tx", "/T": "foo", "/V": "bar"}},
        ),
        (
            "crazyones.pdf",
            {},
            None,
        )
    ],
)
def test_get_form(src, expected, expected_get_fields, txt_file_path):
    """Check if we can read out form data."""
    src = RESOURCE_ROOT / src
    reader = PdfReader(src)
    fields = reader.get_form_text_fields()
    assert fields == expected

    with open(txt_file_path, "w") as f:
        fields = reader.get_fields(fileobj=f)
    assert fields == expected_get_fields
    if fields:
        for field in fields.values():
            # Just access the attributes
            [
                field.field_type,
                field.parent,
                field.kids,
                field.name,
                field.alternate_name,
                field.mapping_name,
                field.flags,
                field.value,
                field.default_value,
                field.additional_actions,
            ]


@pytest.mark.enable_socket
def test_reading_choice_field_without_opt_key():
    """Tests reading a choice field in a PDF without an /Opt key."""
    url = "https://github.com/user-attachments/files/23853677/Musterservicevertrag-HNRAGB_Okt2022-Blanko.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name="Musterservicevertrag-HNRAGB_Okt2022-Blanko.pdf")))
    fields = reader.get_fields()

    tn_anrede = fields.get("TN_Anrede")
    assert tn_anrede is not None

    # Ensure that parsing of a choice field without /Opt key worked
    tn_anrede_opt = tn_anrede.get("/Opt")
    assert tn_anrede_opt is None


@pytest.mark.parametrize(
    ("src", "page_number"),
    [
        ("form.pdf", 0),
        ("pdflatex-outline.pdf", 2),
    ],
)
def test_get_page_number(src, page_number):
    src = RESOURCE_ROOT / src
    reader = PdfReader(src)
    reader.get_page(0)
    page = reader.pages[page_number]
    assert reader.get_page_number(page) == page_number


@pytest.mark.parametrize(
    ("src", "expected"),
    [("form.pdf", None), ("AutoCad_Simple.pdf", "/SinglePage")],
)
def test_get_page_layout(src, expected):
    src = RESOURCE_ROOT / src
    reader = PdfReader(src)
    assert reader.page_layout == expected


@pytest.mark.parametrize(
    ("src", "expected"),
    [
        ("form.pdf", "/UseNone"),
        ("crazyones.pdf", None),
    ],
)
def test_get_page_mode(src, expected):
    src = RESOURCE_ROOT / src
    reader = PdfReader(src)
    assert reader.page_mode == expected


def test_read_empty():
    with pytest.raises(EmptyFileError) as exc:
        PdfReader(io.BytesIO())
    assert exc.value.args[0] == "Cannot read an empty file"


def test_read_malformed_header(caplog):
    with pytest.raises(PdfReadError) as exc:
        PdfReader(io.BytesIO(b"foo"), strict=True)
    assert exc.value.args[0] == "PDF starts with 'foo', but '%PDF-' expected"
    caplog.clear()

    with pytest.raises(PdfStreamError):
        PdfReader(io.BytesIO(b"foo"), strict=False)
    assert caplog.messages[0].startswith("invalid pdf header")


def test_read_malformed_body():
    with pytest.raises(PdfReadError) as exc:
        PdfReader(io.BytesIO(b"%PDF-"), strict=True)
    assert (
        exc.value.args[0] == "EOF marker not found"
    )  # used to be:STREAM_TRUNCATED_PREMATURELY


def test_read_prev_0_trailer():
    pdf_data = (
        b"%%PDF-1.7\n"
        b"1 0 obj << /Count 1 /Kids [4 0 R] /Type /Pages >> endobj\n"
        b"2 0 obj << >> endobj\n"
        b"3 0 obj << >> endobj\n"
        b"4 0 obj << /Contents 3 0 R /CropBox [0.0 0.0 2550.0 3508.0]"
        b" /MediaBox [0.0 0.0 2550.0 3508.0] /Parent 1 0 R"
        b" /Resources << /Font << >> >>"
        b" /Rotate 0 /Type /Page >> endobj\n"
        b"5 0 obj << /Pages 1 0 R /Type /Catalog >> endobj\n"
        b"xref 1 5\n"
        b"%010d 00000 n\n"
        b"%010d 00000 n\n"
        b"%010d 00000 n\n"
        b"%010d 00000 n\n"
        b"%010d 00000 n\n"
        b"trailer << %s/Root 5 0 R /Size 6 >>\n"
        b"startxref %d\n"
        b"%%%%EOF"
    )
    with_prev_0 = True
    pdf_data = pdf_data % (
        pdf_data.find(b"1 0 obj"),
        pdf_data.find(b"2 0 obj"),
        pdf_data.find(b"3 0 obj"),
        pdf_data.find(b"4 0 obj"),
        pdf_data.find(b"5 0 obj"),
        b"/Prev 0 " if with_prev_0 else b"",
        pdf_data.find(b"xref") - 1,
    )
    pdf_stream = io.BytesIO(pdf_data)
    with pytest.raises(PdfReadError) as exc:
        PdfReader(pdf_stream, strict=True)
    assert exc.value.args[0] == "/Prev=0 in the trailer (try opening with strict=False)"


def test_circular_xref_prev_reference(caplog):
    """Circular /Prev in trailer should be detected, not loop forever (#3654)."""
    pdf_data = (
        b"%%PDF-1.7\n"
        b"1 0 obj << /Count 1 /Kids [4 0 R] /Type /Pages >> endobj\n"
        b"2 0 obj << >> endobj\n"
        b"3 0 obj << >> endobj\n"
        b"4 0 obj << /Contents 3 0 R /CropBox [0.0 0.0 2550.0 3508.0]"
        b" /MediaBox [0.0 0.0 2550.0 3508.0] /Parent 1 0 R"
        b" /Resources << /Font << >> >>"
        b" /Rotate 0 /Type /Page >> endobj\n"
        b"5 0 obj << /Pages 1 0 R /Type /Catalog >> endobj\n"
        b"xref 1 5\n"
        b"%010d 00000 n\n"
        b"%010d 00000 n\n"
        b"%010d 00000 n\n"
        b"%010d 00000 n\n"
        b"%010d 00000 n\n"
        b"trailer << /Prev %d /Root 5 0 R /Size 6 >>\n"
        b"startxref %d\n"
        b"%%%%EOF"
    )
    xref_offset = pdf_data.find(b"xref") - 1
    pdf_data = pdf_data % (
        pdf_data.find(b"1 0 obj"),
        pdf_data.find(b"2 0 obj"),
        pdf_data.find(b"3 0 obj"),
        pdf_data.find(b"4 0 obj"),
        pdf_data.find(b"5 0 obj"),
        xref_offset,  # /Prev points to same xref = circular
        xref_offset,  # startxref
    )
    PdfReader(io.BytesIO(pdf_data))
    assert "Circular xref chain detected" in caplog.text


def test_cyclic_pages_tree():
    """Circular /Pages reference (multi-hop cycle) must raise PdfReadError, not recurse infinitely (#3847)."""
    # Page tree: root /Pages (obj 2) -> /Pages obj 3 -> /Pages obj 4 -> /Pages obj 5 -> obj 3 (cycle)
    # obj 6 is the only real /Page (reachable directly from root).
    pdf_data = b"""%PDF-1.7

1 0 obj
  << /Type /Catalog
     /Pages 2 0 R
  >>
endobj

2 0 obj
  << /Type /Pages
     /Kids [6 0 R 3 0 R]
     /Count 2
     /MediaBox [0 0 595 842]
  >>
endobj

3 0 obj
  << /Type /Pages
     /Kids [4 0 R]
     /Count 1
     /MediaBox [0 0 595 842]
  >>
endobj

4 0 obj
  << /Type /Pages
     /Kids [5 0 R]
     /Count 1
     /MediaBox [0 0 595 842]
  >>
endobj

5 0 obj
  << /Type /Pages
     /Kids [3 0 R]
     /Count 1
     /MediaBox [0 0 595 842]
  >>
endobj

6 0 obj
  << /Type /Page
     /Parent 2 0 R
     /Resources << /Font << /F1 << /Type /Font /Subtype /Type1 /BaseFont /Courier >> >> >>
     /Contents [7 0 R]
  >>
endobj

7 0 obj
  << /Length 44 >>
stream
  BT /F1 22 Tf 30 800 Td (Test) Tj ET
endstream
endobj

xref
0 8
0000000000 65535 f\x20
0000000010 00000 n\x20
0000000069 00000 n\x20
0000000176 00000 n\x20
0000000277 00000 n\x20
0000000378 00000 n\x20
0000000479 00000 n\x20
0000000744 00000 n\x20
trailer
  << /Root 1 0 R
     /Size 8
  >>
startxref
841
%%EOF
"""
    with pytest.raises(PdfReadError, match=r"^Detected cyclic page references\.$"):
        reader = PdfReader(io.BytesIO(pdf_data), strict=False)
        len(reader.pages)


def test_read_missing_startxref():
    pdf_data = (
        b"%%PDF-1.7\n"
        b"1 0 obj << /Count 1 /Kids [4 0 R] /Type /Pages >> endobj\n"
        b"2 0 obj << >> endobj\n"
        b"3 0 obj << >> endobj\n"
        b"4 0 obj << /Contents 3 0 R /CropBox [0.0 0.0 2550.0 3508.0]"
        b" /MediaBox [0.0 0.0 2550.0 3508.0] /Parent 1 0 R"
        b" /Resources << /Font << >> >>"
        b" /Rotate 0 /Type /Page >> endobj\n"
        b"5 0 obj << /Pages 1 0 R /Type /Catalog >> endobj\n"
        b"xref 1 5\n"
        b"%010d 00000 n\n"
        b"%010d 00000 n\n"
        b"%010d 00000 n\n"
        b"%010d 00000 n\n"
        b"%010d 00000 n\n"
        b"trailer << /Root 5 0 R /Size 6 >>\n"
        # Removed for this test: b"startxref %d\n"
        b"%%%%EOF"
    )
    pdf_data = pdf_data % (
        pdf_data.find(b"1 0 obj"),
        pdf_data.find(b"2 0 obj"),
        pdf_data.find(b"3 0 obj"),
        pdf_data.find(b"4 0 obj"),
        pdf_data.find(b"5 0 obj"),
        # Removed for this test: pdf_data.find(b"xref") - 1,
    )
    pdf_stream = io.BytesIO(pdf_data)
    with pytest.raises(PdfReadError) as exc:
        PdfReader(pdf_stream, strict=True)
    assert exc.value.args[0] == "startxref not found"


def test_read_unknown_zero_pages(caplog):
    pdf_data = (
        b"%%PDF-1.7\n"
        b"1 0 obj << /Count 1 /Kids [4 0 R] /Type /Pages >> endobj\n"
        b"2 0 obj << >> endobj\n"
        b"3 0 obj << >> endobj\n"
        b"4 0 obj << /Contents 3 0 R /CropBox [0.0 0.0 2550.0 3508.0]"
        b" /MediaBox [0.0 0.0 2550.0 3508.0] /Parent 1 0 R"
        b" /Resources << /Font << >> >>"
        b" /Rotate 0 /Type /Page >> endobj\n"
        # Pages 0 0 is the key point:
        b"5 0 obj << /Pages 0 0 R /Type /Catalog >> endobj\n"
        b"xref 1 5\n"
        b"%010d 00000 n\n"
        b"%010d 00000 n\n"
        b"%010d 00000 n\n"
        b"%010d 00000 n\n"
        b"%010d 00000 n\n"
        b"trailer << /Root 5 1 R /Size 6 >>\n"
        b"startxref %d\n"
        b"%%%%EOF"
    )
    pdf_data = pdf_data % (
        pdf_data.find(b"1 0 obj") - 1,
        pdf_data.find(b"2 0 obj") - 1,
        pdf_data.find(b"3 0 obj") - 1,
        pdf_data.find(b"4 0 obj") - 1,
        pdf_data.find(b"5 0 obj") - 1,
        pdf_data.find(b"xref") - 1,
    )
    pdf_stream = io.BytesIO(pdf_data)
    reader = PdfReader(pdf_stream, strict=True)
    warnings = [
        "startxref on same line as offset",
        "Xref table not zero-indexed. ID numbers for objects will be corrected.",
    ]
    assert normalize_warnings(caplog.text) == warnings
    with pytest.raises(PdfReadError) as exc:
        len(reader.pages)

    assert exc.value.args[0] == "Could not find object."
    reader = PdfReader(pdf_stream, strict=False)
    warnings += [
        "Object 5 1 not defined.",
        "startxref on same line as offset",
    ]
    assert normalize_warnings(caplog.text) == warnings
    with pytest.raises(PdfReadError) as exc:
        len(reader.pages)
    assert exc.value.args[0] == "Invalid object in /Pages"


def test_read_encrypted_without_decryption():
    src = RESOURCE_ROOT / "libreoffice-writer-password.pdf"
    reader = PdfReader(src)
    with pytest.raises(FileNotDecryptedError) as exc:
        len(reader.pages)
    assert exc.value.args[0] == "File has not been decrypted"


def test_get_destination_page_number():
    src = RESOURCE_ROOT / "pdflatex-outline.pdf"
    reader = PdfReader(src)
    outline = reader.outline
    for outline_item in outline:
        if not isinstance(outline_item, list):
            reader.get_destination_page_number(outline_item)


def test_get_destination_page_number__page_as_direct_object_in_kids():
    """
    A page written as a direct object in /Kids has no indirect reference.

    Building the page number map skips such pages when resolving an
    outline destination.
    """
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R /Outlines 3 0 R >>",
        b"<< /Type /Pages /Kids [<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] >>] /Count 1 >>",
        b"<< /Type /Outlines /First 4 0 R /Last 4 0 R /Count 1 >>",
        b"<< /Title (Chapter 1) /Parent 3 0 R /Dest [0 /Fit] >>",
    ]
    pdf_data = b"%PDF-1.7\n"
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(pdf_data))
        pdf_data += b"%d 0 obj\n%s\nendobj\n" % (number, body)
    xref = len(pdf_data)
    pdf_data += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    pdf_data += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    pdf_data += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objects) + 1,
        xref,
    )

    reader = PdfReader(BytesIO(pdf_data))
    assert len(reader.pages) == 1
    # The inline page cannot be addressed by an indirect reference, thus the
    # destination cannot be resolved to a page number - but it must not crash.
    assert reader.get_destination_page_number(reader.outline[0]) is None


def test_do_not_get_stuck_on_large_files_without_start_xref():
    """
    Tests for the absence of a DoS bug, where a large file without an
    startxref mark would cause the library to hang for minutes to hours.
    """
    start_time = time.time()
    broken_stream = BytesIO(b"\0" * 5 * 1000 * 1000)
    with pytest.raises(PdfReadError):
        PdfReader(broken_stream)
    parse_duration = time.time() - start_time
    # parsing is expected take less than a second on a modern cpu, but include
    # a large tolerance to account for busy or slow systems
    assert parse_duration < 60


@pytest.mark.enable_socket
def test_decrypt_when_no_id():
    """
    Decrypt an encrypted file that's missing the 'ID' value in its trailer.

    https://github.com/py-pdf/pypdf/issues/608
    """
    with open(RESOURCE_ROOT / "encrypted_doc_no_id.pdf", "rb") as inputfile:
        ipdf = PdfReader(inputfile)
        ipdf.decrypt("")
        assert ipdf.metadata == {"/Producer": "European Patent Office"}


def test_reader_properties():
    reader = PdfReader(RESOURCE_ROOT / "crazyones.pdf")
    assert reader.outline == []
    assert len(reader.pages) == 1
    assert reader.page_layout is None
    assert reader.page_mode is None
    assert reader.is_encrypted is False


@pytest.mark.parametrize(
    "strict",
    [True, False],
)
def test_issue604(caplog, strict):
    """Test with invalid destinations."""
    with open(RESOURCE_ROOT / "issue-604.pdf", "rb") as f:
        pdf = None
        outline = None
        if strict:
            pdf = PdfReader(f, strict=strict)
            with pytest.raises(PdfReadError) as exc:
                outline = pdf.outline
            if "Unknown Destination" not in exc.value.args[0]:
                raise Exception("Expected exception not raised")
            return  # outline is not correct
        pdf = PdfReader(f, strict=strict)
        outline = pdf.outline
        msg = [
            "Unknown destination: 'ms_Thyroid_2_2020_071520_watermarked.pdf' [0, 1]"
        ]
        assert normalize_warnings(caplog.text) == msg

        def get_dest_pages(x) -> NestedList:
            if isinstance(x, list):
                return [get_dest_pages(y) for y in x]
            destination_page_number = pdf.get_destination_page_number(x)
            if destination_page_number is None:
                return destination_page_number
            return destination_page_number + 1

        out = []

        # oi can be destination or a list:preferred to just print them
        for oi in outline:
            out.append(get_dest_pages(oi))  # noqa: PERF401


@pytest.mark.skipif(not HAS_AES, reason="No AES implementation")
def test_user_access_permissions():
    # Not encrypted.
    reader = PdfReader(RESOURCE_ROOT / "crazyones.pdf")
    assert reader.user_access_permissions is None

    # Encrypted.
    reader = PdfReader(RESOURCE_ROOT / "encryption" / "r6-owner-password.pdf")
    assert reader.user_access_permissions == UserAccessPermissions.all()

    # Custom writer permissions.
    writer = PdfWriter(clone_from=RESOURCE_ROOT / "crazyones.pdf")
    writer.encrypt(
        user_password="",
        owner_password="abc",
        permissions_flag=UserAccessPermissions.PRINT | UserAccessPermissions.FILL_FORM_FIELDS,
    )
    output = BytesIO()
    writer.write(output)
    reader = PdfReader(output)
    assert reader.user_access_permissions == (UserAccessPermissions.PRINT | UserAccessPermissions.FILL_FORM_FIELDS)

    # All writer permissions.
    writer = PdfWriter(clone_from=RESOURCE_ROOT / "crazyones.pdf")
    writer.encrypt(
        user_password="",
        owner_password="abc",
        permissions_flag=UserAccessPermissions.all(),
    )
    output = BytesIO()
    writer.write(output)
    reader = PdfReader(output)
    assert reader.user_access_permissions == UserAccessPermissions.all()


def test_pages_attribute():
    pdf_path = RESOURCE_ROOT / "crazyones.pdf"
    reader = PdfReader(pdf_path)

    # Test if getting as slice throws an error
    assert len(reader.pages[:]) == 1

    with pytest.raises(IndexError) as exc:
        reader.pages[-1000]

    assert exc.value.args[0] == "Sequence index out of range"

    with pytest.raises(IndexError):
        reader.pages[1000]

    assert exc.value.args[0] == "Sequence index out of range"


@pytest.mark.parametrize(
    ("d", "size", "expected"),
    [
        (b"\x01", 8, 1),
        # Cross-reference stream entry fields are >= 0 (ISO 32000-2, Table 18),
        # so a wide field with the high bit set must not decode to a negative value.
        (b"\x80\x00\x00\x00\x00\x00\x00\x01", 8, 0x8000000000000001),
    ],
)
def test_convert_to_int(d, size, expected):
    assert convert_to_int(d, size) == expected


def test_convert_to_int_error():
    with pytest.raises(PdfReadError) as exc:
        convert_to_int(b"256", 16)
    assert exc.value.args[0] == "Invalid size in convert_to_int"


@pytest.mark.enable_socket
def test_iss925():
    url = "https://github.com/py-pdf/pypdf/files/8796328/1.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name="iss925.pdf")))

    for page_sliced in reader.pages:
        page_object = page_sliced.get_object()
        # Extracts the PDF's Annots (Annotations and Commenting):
        annots = page_object.get("/Annots")
        if annots is not None:
            for annot in annots:
                annot.get_object()


def test_get_object():
    reader = PdfReader(RESOURCE_ROOT / "hello-world.pdf")
    assert reader.get_object(22)["/Type"] == "/Catalog"
    assert reader._get_indirect_object(22, 0)["/Type"] == "/Catalog"


def test_extract_text_hello_world():
    reader = PdfReader(RESOURCE_ROOT / "hello-world.pdf")
    text = reader.pages[0].extract_text().split("\n")
    assert text == [
        "English:",
        "Hello World",
        "Arabic:",
        "مرحبا بالعالم",
        "Russian:",
        "Привет, мир",
        "Chinese (traditional):",
        "你好世界",
        "Thai:",
        "สวัสดีชาวโลก",
        "Japanese:",
        "こんにちは世界",
    ]


def test_read_path():
    path = Path(RESOURCE_ROOT, "crazyones.pdf")
    reader = PdfReader(path)
    assert len(reader.pages) == 1


def test_read_not_binary_mode(caplog):
    with open(RESOURCE_ROOT / "crazyones.pdf") as f:
        msg = (
            "PdfReader stream/file object is not in binary mode. "
            "It may not be read correctly."
        )
        with pytest.raises(io.UnsupportedOperation):
            PdfReader(f)
    assert normalize_warnings(caplog.text) == [msg]


def test_invalid_unicode_stream():
    data = io.TextIOWrapper(io.BytesIO(b"\xff" * 10), encoding="utf-8")
    with pytest.raises(io.UnsupportedOperation):
        PdfReader(data)


@pytest.mark.enable_socket
@pytest.mark.skipif(not HAS_AES, reason="No AES algorithm available")
def test_read_form_416():
    url = "https://github.com/user-attachments/files/31998867/issue_416.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name="issue_416.pdf")))
    fields = reader.get_form_text_fields()
    assert len(fields) > 0


def test_form_topname_with_and_without_acroform(caplog):
    r = PdfReader(RESOURCE_ROOT / "crazyones.pdf")
    r.add_form_topname("no")
    r.rename_form_topname("renamed")
    assert "/AcroForm" not in r.trailer["/Root"]
    r.trailer["/Root"][NameObject("/AcroForm")] = DictionaryObject()
    r.add_form_topname("toto")
    r.rename_form_topname("renamed")
    assert len(r.get_fields()) == 0

    r = PdfReader(RESOURCE_ROOT / "form.pdf")
    r.add_form_topname("top")
    flds = r.get_fields()
    assert "top" in flds
    assert "top.foo" in flds
    r.rename_form_topname("renamed")
    flds = r.get_fields()
    assert "renamed" in flds
    assert "renamed.foo" in flds

    r = PdfReader(RESOURCE_ROOT / "form.pdf")
    r.get_fields()["foo"].indirect_reference.get_object()[
        NameObject("/Parent")
    ] = DictionaryObject()
    r.add_form_topname("top")
    assert "has a non-expected parent" in caplog.text


_TOPNAME_CONTENT = b"BT /F1 12 Tf 20 100 Td (Example) Tj ET\n"


def _make_form_topname_reader(font_id: int = 6, generation: int = 0, compressed: bool = False) -> PdfReader:
    def make_stream(data: bytes, attributes: bytes = b"") -> bytes:
        return b"<< /Length %d " % len(data) + attributes + b" >>\nstream\n" + data + b"\nendstream"

    font_ref = f"{font_id} {generation} R".encode()
    objects = {
        2: b"<< /Type /Catalog /Pages 3 0 R /AcroForm 5 0 R >>",
        3: b"<< /Type /Pages /Kids [4 0 R] /Count 1 >>",
        4: (
            b"<< /Type /Page /Parent 3 0 R /MediaBox [0 0 200 200] /Annots 8 0 R /Contents 10 0 R "
            b"/Resources << /Font << /F1 " + font_ref + b" >> >> >>"
        ),
        5: (
            b"<< /Fields [7 0 R] /DA (/F1 12 Tf 0 g) /NeedAppearances true /DR << /Font << /F1 "
            + font_ref
            + b" >> >> >>"
        ),
        font_id: b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        7: (b"<< /Type /Annot /Subtype /Widget /FT /Tx /T (value) /V (example) /Rect [20 20 180 40] /P 4 0 R >>"),
        8: b"[7 0 R 9 0 R]",
        9: b"<< /Type /Annot /Subtype /Text /Rect [100 100 120 120] /Contents (note) /P 4 0 R >>",
        10: make_stream(FlateDecode.encode(_TOPNAME_CONTENT), b"/Filter /FlateDecode"),
    }
    if compressed:
        assert generation == 0
        header = f"{font_id} 0 ".encode()
        objects[11] = make_stream(header + objects.pop(font_id), b"/Type /ObjStm /N 1 /First %d" % len(header))
    data = bytearray(b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n")
    entries = {}
    for number, body in objects.items():
        object_generation = generation if number == font_id else 0
        entries[number] = (1, len(data), object_generation)
        data.extend(f"{number} {object_generation} obj\n".encode() + body + b"\nendobj\n")
    if compressed:
        entries[font_id] = (2, 11, 0)
    # A low-numbered xref stream leaves higher resource IDs unread after initialization.
    xref_offset = len(data)
    entries[1] = (1, xref_offset, 0)
    size = max(entries) + 1
    free_ids = [number for number in range(size) if number not in entries]
    for number, following in zip(free_ids, [*free_ids[1:], 0], strict=True):
        entries[number] = (0, following, 65535 if number == 0 else 0)
    xref = b"".join(struct.pack(">BIH", *entries[number]) for number in range(size))
    data.extend(b"1 0 obj\n" + make_stream(xref, b"/Type /XRef /Root 2 0 R /Size %d /W [1 4 2]" % size) + b"\nendobj\n")
    data.extend(f"startxref\n{xref_offset}\n%%EOF\n".encode())
    return PdfReader(BytesIO(data), strict=True)


def _assert_topname_resources(reader: PdfReader) -> None:
    page = reader.pages[0]
    font = page["/Resources"]["/Font"]["/F1"]
    assert font["/Type"] == "/Font"
    assert font["/Subtype"] == "/Type1"
    assert font["/BaseFont"] == "/Helvetica"
    contents = page["/Contents"]
    assert isinstance(contents, StreamObject)
    assert contents._data == FlateDecode.encode(_TOPNAME_CONTENT)
    assert contents.get_data() == _TOPNAME_CONTENT
    annotations = page["/Annots"]
    assert isinstance(annotations, ArrayObject)
    assert len(annotations) == 2
    field, note = (entry.get_object() for entry in annotations)
    assert field["/T"] == "value"
    assert field["/V"] == "example"
    assert note["/Subtype"] == "/Text"
    assert note["/Contents"] == "note"
    assert field.raw_get("/P") == note.raw_get("/P") == page.indirect_reference


@pytest.mark.parametrize(
    ("priming", "font_id", "generation", "compressed"),
    [
        ("none", 6, 0, False),
        ("fields", 6, 0, False),
        ("annotations", 6, 0, False),
        ("none", 42, 0, False),
        ("none", 42, 7, False),
        ("none", 12, 0, True),
    ],
    ids=["unread-font", "unread-annots", "unread-content", "sparse", "nonzero-generation", "object-stream"],
)
def test_form_topname_preserves_unread_objects(priming, font_id, generation, compressed, caplog):
    """Repeated form grouping preserves unread resources and field ancestry through serialization."""
    _assert_topname_resources(_make_form_topname_reader(font_id, generation, compressed))
    reader = _make_form_topname_reader(font_id, generation, compressed)
    if priming == "fields":
        assert reader.get_fields()["value"]["/V"] == "example"
    elif priming == "annotations":
        for annotation in reader.pages[0]["/Annots"]:
            annotation.get_object()
    assert (generation, font_id) not in reader.resolved_objects
    if compressed:
        assert reader.xref_objStm == {font_id: (11, 0)}
    source_size = reader.trailer["/Size"]
    inner = reader.add_form_topname("inner")
    cached_after = set(reader.resolved_objects)
    _assert_topname_resources(reader)
    assert (generation, font_id) not in cached_after
    assert inner.indirect_reference.idnum == source_size
    outer = reader.add_form_topname("outer")
    assert outer.indirect_reference.idnum == source_size + 1
    assert outer["/Kids"][0].get_object() is inner
    assert inner["/Parent"] is outer
    writer = PdfWriter()
    writer.append(reader)
    output = BytesIO()
    writer.write(output)
    for document in (reader, PdfReader(output, strict=True)):
        _assert_topname_resources(document)
        assert document.get_fields()["outer.inner.value"]["/V"] == "example"
        field = document.pages[0]["/Annots"][0].get_object()
        assert field["/Parent"]["/T"] == "inner"
        assert field["/Parent"]["/Parent"]["/T"] == "outer"
    assert not caplog.text


@pytest.mark.parametrize("compressed", [False, True])
@pytest.mark.parametrize(
    ("size", "cached_generation", "expected_id"),
    [(None, None, 43), (1, None, 43), (100, None, 100), (1, 0, 201), (1, 7, 201)],
    ids=["missing-size", "underreported-size", "declared-range", "cached-object", "cached-nonzero-generation"],
)
def test_form_topname_allocation_bounds(compressed, size, cached_generation, expected_id):
    """New parent IDs respect file bounds and cached allocations despite missing or underreported /Size."""
    reader = _make_form_topname_reader(42, 0 if compressed else 7, compressed)
    # Alter parsed metadata separately from the valid PDF fixtures above.
    del reader.trailer["/Size"]
    if size is not None:
        reader.trailer[NameObject("/Size")] = NumberObject(size)
    cached = DictionaryObject({NameObject("/Marker"): TextStringObject("example")})
    if cached_generation is not None:
        reader.cache_indirect_object(cached_generation, 200, cached)
    parent = reader.add_form_topname("top")
    assert parent.indirect_reference.idnum == expected_id
    assert parent.indirect_reference.generation == 0
    assert reader.get_object(parent.indirect_reference) is parent
    if cached_generation is not None:
        assert reader.get_object(cached.indirect_reference) is cached
    _assert_topname_resources(reader)


@pytest.mark.enable_socket
def test_extract_text_xref_issue_2(caplog):
    # pdf/0264cf510015b2a4b395a15cb23c001e.pdf
    url = "https://github.com/user-attachments/files/18381758/tika-981961.pdf"
    msg = [
        "incorrect startxref pointer(2)",
        "parsing for Object Streams",
    ]
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name="tika-981961.pdf")))
    for page in reader.pages:
        page.extract_text()
    assert normalize_warnings(caplog.text) == msg


@pytest.mark.enable_socket
@pytest.mark.slow
def test_extract_text_xref_issue_3(caplog):
    # pdf/0264cf510015b2a4b395a15cb23c001e.pdf
    url = "https://github.com/user-attachments/files/18381755/tika-977774.pdf"
    msg = [
        "incorrect startxref pointer(3)",
    ]
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name="tika-977774.pdf")))
    for page in reader.pages:
        page.extract_text()
    assert normalize_warnings(caplog.text) == msg


@pytest.mark.enable_socket
def test_extract_text_pdf15():
    # pdf/0264cf510015b2a4b395a15cb23c001e.pdf
    url = "https://github.com/user-attachments/files/18381751/tika-976030.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name="tika-976030.pdf")))
    for page in reader.pages:
        page.extract_text()


@pytest.mark.enable_socket
def test_extract_text_xref_table_21_bytes_clrf():
    # pdf/0264cf510015b2a4b395a15cb23c001e.pdf
    url = "https://github.com/user-attachments/files/18381723/tika-956939.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name="tika-956939.pdf")))
    for page in reader.pages:
        page.extract_text()


@pytest.mark.enable_socket
def test_get_fields():
    url = "https://github.com/user-attachments/files/18381747/tika-972486.pdf"
    name = "tika-972486.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    fields = reader.get_fields()
    assert fields is not None
    assert "c1-1" in fields
    assert dict(fields["c1-1"]) == (
        {"/FT": "/Btn", "/T": "c1-1", "/_States_": ["/On", "/Off"]}
    )


@pytest.mark.enable_socket
def test_get_full_qualified_fields():
    url = "https://github.com/py-pdf/pypdf/files/10142389/fields_with_dots.pdf"
    name = "fields_with_dots.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    fields = reader.get_form_text_fields(True)
    assert fields is not None
    assert "customer.name" in fields

    fields = reader.get_form_text_fields(False)
    assert fields is not None
    assert "customer.name" not in fields
    assert "name" in fields

    fields = reader.get_fields(True)
    assert fields is not None
    assert "customer.name" in fields
    assert fields["customer.name"]["/T"] == "name"


@pytest.mark.enable_socket
@pytest.mark.filterwarnings("ignore::pypdf.errors.PdfReadWarning")
def test_get_fields_read_else_block():
    # covers also issue 1089
    url = "https://github.com/user-attachments/files/18381705/tika-934771.pdf"
    name = "tika-934771.pdf"
    PdfReader(BytesIO(get_data_from_url(url=url, name=name)))


@pytest.mark.enable_socket
def test_get_fields_read_else_block2():
    url = "https://github.com/user-attachments/files/18381689/tika-914902.pdf"
    name = "tika-914902.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    fields = reader.get_fields()
    assert fields is None


@pytest.mark.enable_socket
@pytest.mark.filterwarnings("ignore::pypdf.errors.PdfReadWarning")
def test_get_fields_read_else_block3():
    url = "https://github.com/user-attachments/files/18381726/tika-957721.pdf"
    name = "tika-957721.pdf"
    PdfReader(BytesIO(get_data_from_url(url=url, name=name)))


@pytest.mark.enable_socket
def test_metadata_is_none():
    url = "https://github.com/user-attachments/files/18381735/tika-963692.pdf"
    name = "tika-963692.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    assert reader.metadata is None


@pytest.mark.enable_socket
def test_get_fields_read_write_report(txt_file_path):
    url = "https://github.com/user-attachments/files/18381683/tika-909655.pdf"
    name = "tika-909655.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    with open(txt_file_path, "w") as fp:
        fields = reader.get_fields(fileobj=fp)
    assert fields


@pytest.mark.parametrize(
    "src",
    [
        RESOURCE_ROOT / "crazyones.pdf",
        RESOURCE_ROOT / "commented.pdf",
    ],
)
def test_xfa(src):
    reader = PdfReader(src)
    assert reader.xfa is None


@pytest.mark.enable_socket
def test_xfa_non_empty():
    url = "https://github.com/user-attachments/files/18381713/tika-942050.pdf"
    name = "tika-942050.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    assert list(reader.xfa.keys()) == [
        "preamble",
        "config",
        "template",
        "PDFSecurity",
        "datasets",
        "postamble",
    ]


@pytest.mark.parametrize(
    ("src", "pdf_header"),
    [
        (RESOURCE_ROOT / "attachment.pdf", "%PDF-1.5"),
        (RESOURCE_ROOT / "crazyones.pdf", "%PDF-1.5"),
    ],
)
def test_header(src, pdf_header):
    reader = PdfReader(src)

    assert reader.pdf_header == pdf_header


@pytest.mark.enable_socket
def test_outline_color():
    reader = PdfReader(BytesIO(get_data_from_url(name="tika-924546.pdf")))
    assert reader.outline[0].color == [0, 0, 1]


@pytest.mark.enable_socket
def test_outline_font_format():
    reader = PdfReader(BytesIO(get_data_from_url(name="tika-924546.pdf")))
    assert reader.outline[0].font_format == 2


def get_outline_property(outline, attribute_name: str):
    results = []
    if isinstance(outline, list):
        for outline_item in outline:
            if isinstance(outline_item, Destination):
                results.append(getattr(outline_item, attribute_name))
            else:
                results.append(get_outline_property(outline_item, attribute_name))
    else:
        raise TypeError(f"got {type(outline)}")
    return results


@pytest.mark.samples
def test_outline_title_issue_1121():
    reader = PdfReader(SAMPLE_ROOT / "014-outlines/mistitled_outlines_example.pdf")

    assert get_outline_property(reader.outline, "title") == [
        "First",
        [
            "Second",
            "Third",
            "Fourth",
            [
                "Fifth",
                "Sixth",
            ],
            "Seventh",
            [
                "Eighth",
                "Ninth",
            ],
        ],
        "Tenth",
        [
            "Eleventh",
            "Twelfth",
            "Thirteenth",
            "Fourteenth",
        ],
        "Fifteenth",
        [
            "Sixteenth",
            "Seventeenth",
        ],
        "Eighteenth",
        "Nineteenth",
        [
            "Twentieth",
            "Twenty-first",
            "Twenty-second",
            "Twenty-third",
            "Twenty-fourth",
            "Twenty-fifth",
            "Twenty-sixth",
            "Twenty-seventh",
        ],
    ]


@pytest.mark.samples
def test_outline_count():
    reader = PdfReader(SAMPLE_ROOT / "014-outlines/mistitled_outlines_example.pdf")

    assert get_outline_property(reader.outline, "outline_count") == [
        5,
        [
            None,
            None,
            2,
            [
                None,
                None,
            ],
            -2,
            [
                None,
                None,
            ],
        ],
        4,
        [
            None,
            None,
            None,
            None,
        ],
        -2,
        [
            None,
            None,
        ],
        None,
        8,
        [
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
        ],
    ]


def test_outline_missing_title(caplog):
    # Strict
    reader = PdfReader(RESOURCE_ROOT / "outline-without-title.pdf", strict=True)
    with pytest.raises(PdfReadError) as exc:
        reader.outline
    assert exc.value.args[0].startswith("Outline Entry Missing /Title attribute:")

    # Non-strict : no errors
    reader = PdfReader(RESOURCE_ROOT / "outline-without-title.pdf", strict=False)
    assert reader.outline[0]["/Title"] == ""


@pytest.mark.enable_socket
@pytest.mark.parametrize(
    ("url", "name"),
    [
        # 1st case : the named_dest are stored directly as a dictionary, PDF 1.1 style
        (
            "https://github.com/py-pdf/pypdf/files/9197028/lorem_ipsum.pdf",
            "lorem_ipsum.pdf",
        ),
        # 2nd case : Dest below names and with Kids...
        (
            "https://github.com/py-pdf/pypdf/files/11714214/PDF32000_2008.pdf",
            "PDF32000_2008.pdf",
        )
        # 3rd case : Dests with Name tree (TODO: Add this case)
    ],
    ids=["stored_directly", "dest_below_names_with_kids"],
)
def test_named_destination(url, name):
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    assert len(reader.named_destinations) > 0


@pytest.mark.enable_socket
def test_outline_with_missing_named_destination():
    url = "https://github.com/user-attachments/files/18381686/tika-913678.pdf"
    name = "tika-913678.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    # outline items in document reference a named destination that is not defined
    assert reader.outline[1][0].title.startswith("Report for 2002AZ3B: Microbial")


@pytest.mark.enable_socket
def test_outline_with_empty_action():
    url = "https://github.com/user-attachments/files/18381697/tika-924546.pdf"
    name = "tika-924546.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    # outline items (entitled Tables and Figures) utilize an empty action (/A)
    # that has no type or destination
    assert reader.outline[-4].title == "Tables"


def test_outline_with_invalid_destinations():
    reader = PdfReader(RESOURCE_ROOT / "outlines-with-invalid-destinations.pdf")
    # contains 9 outline items, 6 with invalid destinations
    # caused by different malformations
    assert len(reader.outline) == 9


def _build_minimal_pdf(objects: list[tuple[str, str]]) -> bytes:
    """Build a minimal, xref-valid PDF from literal object bodies."""
    out = BytesIO()
    out.write(b"%PDF-1.7\n")
    offsets = [0]
    for num, body in objects:
        offsets.append(out.tell())
        out.write(f"{num} 0 obj\n{body}\nendobj\n".encode())
    xref_pos = out.tell()
    n = len(objects) + 1
    out.write(f"xref\n0 {n}\n".encode())
    out.write(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        out.write(f"{offset:010d} 00000 n \n".encode())
    out.write(f"trailer\n<< /Size {n - 1} /Root 1 0 R >>\n".encode())
    out.write(f"startxref\n{xref_pos}\n%%EOF".encode())
    return out.getvalue()


def test_root_recovery_with_non_integer_size(caplog):
    """Cf #4387: a non-integer /Size in a corrupted trailer must not crash
    the root recovery loop with a TypeError.
    """
    data = _build_minimal_pdf(
        [
            ("1", "<< /Type /Catalog /Pages 2 0 R >>"),
            ("2", "<< /Type /Pages /Kids [3 0 R] /Count 1 >>"),
            ("3", "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] >>"),
        ]
    )
    data = data.replace(b"/Size 3 /Root 1 0 R", b"/Size /Bogus /Root 3 0 R")
    reader = PdfReader(BytesIO(data), strict=False)
    with pytest.raises(PdfReadError):
        len(reader.pages)
    assert all(
        msg in caplog.text
        for msg in (
            "Invalid Root object in trailer",
            'Searching object with "/Catalog" key',
        )
    )


def test_named_destination__fallback_without_pages(caplog):
    """Cf #4386: an unknown fit type must degrade to the missing-destination
    fallback even when the document has no pages.
    """
    data = _build_minimal_pdf(
        [
            ("1", "<< /Type /Catalog /Pages 2 0 R /Names << /Dests << /Dest1 3 0 R >> >> >>"),
            ("2", "<< /Type /Pages /Kids [] /Count 0 >>"),
            ("3", "[ 2 0 R (junk) 0 ]"),  # unknown fit type with an argument
        ]
    )
    reader = PdfReader(BytesIO(data), strict=False)
    destinations = reader.named_destinations
    assert len(destinations) == 1
    destination = destinations["/Dest1"]
    assert destination["/Type"] == "/Fit"
    assert isinstance(destination["/Page"], NullObject)
    assert "Unknown destination: '/Dest1'" in caplog.text


@pytest.mark.parametrize(
    "corrupt_id",
    [b"/ID /Bogus", b"/ID 42", b"/ID (bare-string)"],
)
def test_trailer_id__non_array_raises(corrupt_id):
    """A non-array trailer /ID must fail with the standard PdfReadError."""
    data = _build_minimal_pdf(
        [
            ("1", "<< /Type /Catalog /Pages 2 0 R >>"),
            ("2", "<< /Type /Pages /Kids [3 0 R] /Count 1 >>"),
            ("3", "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] >>"),
        ]
    )
    data = data.replace(b"<< /Size 3 /Root", b"<< /Size 3 " + corrupt_id + b" /Root")
    reader = PdfReader(BytesIO(data))
    with pytest.raises(PdfReadError, match=r"^Trailer /ID entry does not point to an array$"):
        reader._file_identifiers


def test_writer__clone_from__non_array_id_raises():
    """Cloning from a document with a non-array trailer /ID must fail with
    the standard PdfReadError instead of copying the non-array entry into
    the output trailer.
    """
    data = _build_minimal_pdf(
        [
            ("1", "<< /Type /Catalog /Pages 2 0 R >>"),
            ("2", "<< /Type /Pages /Kids [3 0 R] /Count 1 >>"),
            ("3", "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] >>"),
        ]
    )
    data = data.replace(b"<< /Size 3 /Root", b"<< /Size 3 /ID 42 /Root")
    reader = PdfReader(BytesIO(data))
    with pytest.raises(PdfReadError, match=r"^Trailer /ID entry does not point to an array$"):
        PdfWriter(clone_from=reader)


@pytest.mark.enable_socket
def test_pdfreader_multiple_definitions(caplog):
    """iss325"""
    url = "https://github.com/py-pdf/pypdf/files/9176644/multipledefs.pdf"
    name = "multipledefs.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    reader.pages[0].extract_text()
    assert normalize_warnings(caplog.text) == [
        "Multiple definitions in dictionary at byte 0xb5 for key /Group"
    ]


def test_wrong_password_error():
    encrypted_pdf_path = RESOURCE_ROOT / "encrypted-file.pdf"
    with pytest.raises(WrongPasswordError):
        PdfReader(
            encrypted_pdf_path,
            password="definitely_the_wrong_password!",
        )


def test_get_page_number_by_indirect():
    reader = PdfReader(RESOURCE_ROOT / "crazyones.pdf")
    reader._get_page_number_by_indirect(1)


@pytest.mark.enable_socket
def test_corrupted_xref_table():
    # issue #1292
    url = "https://github.com/py-pdf/pypdf/files/9444747/BreezeManual.orig.pdf"
    name = "BreezeMan1.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    reader.pages[0].extract_text()
    url = "https://github.com/py-pdf/pypdf/files/9444748/BreezeManual.failed.pdf"
    name = "BreezeMan2.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    reader.pages[0].extract_text()


@pytest.mark.enable_socket
def test_reader(caplog):
    # iss #1273
    url = "https://github.com/py-pdf/pypdf/files/9464742/shiv_resume.pdf"
    name = "shiv_resume.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    assert "Previous trailer cannot be read" in caplog.text
    caplog.clear()
    # first call requires some reparations...
    reader.pages[0].extract_text()
    caplog.clear()
    # ...and now no more required
    reader.pages[0].extract_text()
    assert caplog.text == ""


@pytest.mark.enable_socket
def test_zeroing_xref():
    # iss #328
    url = (
        "https://github.com/py-pdf/pypdf/files/9066120/"
        "UTA_OSHA_3115_Fall_Protection_Training_09162021_.pdf"
    )
    name = "UTA_OSHA.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    len(reader.pages)


@pytest.mark.enable_socket
def test_thread():
    url = (
        "https://github.com/py-pdf/pypdf/files/9066120/"
        "UTA_OSHA_3115_Fall_Protection_Training_09162021_.pdf"
    )
    name = "UTA_OSHA.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    assert reader.threads is None
    url = "https://github.com/user-attachments/files/18381699/tika-924666.pdf"
    name = "tika-924666.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    assert isinstance(reader.threads, ArrayObject)
    assert len(reader.threads) >= 1


@pytest.mark.enable_socket
def test_build_outline_item(caplog):
    url = "https://github.com/py-pdf/pypdf/files/9464742/shiv_resume.pdf"
    name = "shiv_resume.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    outline = reader._build_outline_item(
        DictionaryObject(
            {
                NameObject("/Title"): TextStringObject("Toto"),
                NameObject("/Dest"): NumberObject(2),
            }
        )
    )
    assert "Removed unexpected destination 2 from destination" in caplog.text
    assert outline["/Title"] == "Toto"
    reader.strict = True
    with pytest.raises(PdfReadError) as exc:
        reader._build_outline_item(
            DictionaryObject(
                {
                    NameObject("/Title"): TextStringObject("Toto"),
                    NameObject("/Dest"): NumberObject(2),
                }
            )
        )
    assert "Unexpected destination 2" in exc.value.args[0]


@pytest.mark.samples
@pytest.mark.parametrize(
    ("src", "page_labels"),
    [
        (RESOURCE_ROOT / "selenium-pypdf-issue-177.pdf", ["1"]),
        (RESOURCE_ROOT / "encrypted_doc_no_id.pdf", ["1", "2", "3"]),
        (RESOURCE_ROOT / "pdflatex-outline.pdf", ["1", "2", "3", "4"]),
        (
            SAMPLE_ROOT / "009-pdflatex-geotopo/GeoTopo.pdf",
            ["i", "ii", "iii", "1", "2", "3"],
        ),
    ],
    ids=[
        "selenium-pypdf-issue-177.pdf",
        "encrypted_doc_no_id.pdf",
        "pdflatex-outline.pdf",
        "GeoTopo.pdf",
    ],
)
def test_page_labels(src, page_labels):
    max_indices = 6
    assert PdfReader(src).page_labels[:max_indices] == page_labels[:max_indices]


@pytest.mark.enable_socket
def test_iss1559():
    url = "https://github.com/py-pdf/pypdf/files/10441992/default.pdf"
    name = "iss1559.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    for p in reader.pages:
        p.extract_text()


@pytest.mark.enable_socket
def test_iss1652():
    # test of an annotation(link) directly stored in the /Annots in the page
    url = "https://github.com/py-pdf/pypdf/files/10818844/tt.pdf"
    name = "invalidNamesDest.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    reader.named_destinations


@pytest.mark.enable_socket
def test_iss1689():
    url = "https://github.com/py-pdf/pypdf/files/10948283/error_file_without_data.pdf"
    name = "iss1689.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    reader.pages[0]


@pytest.mark.enable_socket
def test_iss1710():
    url = "https://github.com/py-pdf/pypdf/files/15234776/irbookonlinereading.pdf"
    name = "irbookonlinereading.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    reader.outline


def test_broken_file_header():
    pdf_data = (
        b"%%PDF-\xa0sd\n"
        b"1 0 obj << /Count 1 /Kids [4 0 R] /Type /Pages >> endobj\n"
        b"2 0 obj << >> endobj\n"
        b"3 0 obj << >> endobj\n"
        b"4 0 obj << /Contents 3 0 R /CropBox [0.0 0.0 2550.0 3508.0]"
        b" /MediaBox [0.0 0.0 2550.0 3508.0] /Parent 1 0 R"
        b" /Resources << /Font << >> >>"
        b" /Rotate 0 /Type /Page >> endobj\n"
        b"5 0 obj << /Pages 1 0 R /Type /Catalog >> endobj\n"
        b"xref 1 5\n"
        b"%010d 00000 n\n"
        b"%010d 00000 n\n"
        b"%010d 00000 n\n"
        b"%010d 00000 n\n"
        b"%010d 00000 n\n"
        b"trailer << %s/Root 5 0 R /Size 6 >>\n"
        b"startxref %d\n"
        b"%%%%EOF"
    )
    with_prev_0 = True
    pdf_data = pdf_data % (
        pdf_data.find(b"1 0 obj"),
        pdf_data.find(b"2 0 obj"),
        pdf_data.find(b"3 0 obj"),
        pdf_data.find(b"4 0 obj"),
        pdf_data.find(b"5 0 obj"),
        b"/Prev 0 " if with_prev_0 else b"",
        pdf_data.find(b"xref") - 1,
    )
    PdfReader(io.BytesIO(pdf_data))


@pytest.mark.enable_socket
def test_iss1756():
    url = "https://github.com/py-pdf/pypdf/files/11105591/641-Attachment-B-Pediatric-Cardiac-Arrest-8-1-2019.pdf"
    name = "iss1756.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    reader.trailer["/ID"]
    # removed to cope with missing cryptodome during commit check : len(reader.pages)


@pytest.mark.enable_socket
@pytest.mark.timeout(30)
def test_iss1825():
    url = "https://github.com/py-pdf/pypdf/files/11367871/MiFO_LFO_FEIS_NOA_Published.3.pdf"
    name = "iss1825.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    page = reader.pages[0]
    page.extract_text()


@pytest.mark.enable_socket
def test_iss2082():
    url = "https://github.com/py-pdf/pypdf/files/12317939/test.pdf"
    name = "iss2082.pdf"
    b = get_data_from_url(url=url, name=name)
    reader = PdfReader(BytesIO(b))
    reader.pages[0].extract_text()

    bb = bytearray(b)
    bb[b.find(b"xref") + 2] = ord(b"E")
    with pytest.raises(PdfReadError):
        reader = PdfReader(BytesIO(bb))


@pytest.mark.enable_socket
def test_issue_140():
    url = "https://github.com/py-pdf/pypdf/files/12168578/bad_pdf_example.pdf"
    name = "issue-140.pdf"
    b = get_data_from_url(url=url, name=name)
    reader = PdfReader(BytesIO(b))
    assert len(reader.pages) == 54


@pytest.mark.enable_socket
def test_xyz_with_missing_param():
    """Cf #2236"""
    url = "https://github.com/py-pdf/pypdf/files/12795356/tt1.pdf"
    name = "issue2236.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    assert reader.outline[0]["/Left"] == 820
    assert reader.outline[0]["/Top"] == 0
    assert reader.outline[1]["/Left"] == 0
    assert reader.outline[0]["/Top"] == 0


@pytest.mark.enable_socket
def test_corrupted_xref():
    url = "https://github.com/py-pdf/pypdf/files/14628314/iss2516.pdf"
    name = "iss2516.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    assert reader.root_object["/Type"] == "/Catalog"


@pytest.mark.enable_socket
def test_truncated_xref(caplog):
    url = "https://github.com/py-pdf/pypdf/files/14843553/002-trivial-libre-office-writer-broken.pdf"
    name = "iss2575.pdf"
    PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    assert "Invalid/Truncated xref table. Rebuilding it." in caplog.text


@pytest.mark.enable_socket
def test_damaged_pdf():
    url = "https://github.com/py-pdf/pypdf/files/15186107/malformed_pdf.pdf"
    name = "malformed_pdf.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)), strict=False)
    len(reader.pages)
    strict_reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)), strict=True)
    with pytest.raises(PdfReadError) as exc:
        len(strict_reader.pages)
    assert (
        exc.value.args[0] == "Expected object ID (21 0) does not match actual (-1 -1)."
    )


@pytest.mark.enable_socket
@pytest.mark.timeout(10)
def test_looping_form(caplog):
    """Cf iss 2643"""
    url = "https://github.com/py-pdf/pypdf/files/15306053/inheritance.pdf"
    name = "iss2643.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)), strict=False)
    flds = reader.get_fields()
    assert all(
        x in flds
        for x in (
            "Text10",
            "Text10.0.0.1.1.1.1.1.1.1.1.1.1.1.1.1.1.1",
            "amt1.0",
            "amt1.1",
            "DSS#3pg3#0hgu7",
        )
    )
    writer = PdfWriter(reader)
    writer.root_object["/AcroForm"]["/Fields"][5]["/Kids"].append(
        writer.root_object["/AcroForm"]["/Fields"][5]["/Kids"][0]
    )
    flds2 = writer.get_fields()
    assert "Text68.0 already parsed" in caplog.text
    assert list(flds.keys()) == list(flds2.keys())


def test_context_manager_with_stream():
    pdf_data = (
        b"%%PDF-1.7\n"
        b"1 0 obj << /Count 1 /Kids [4 0 R] /Type /Pages >> endobj\n"
        b"2 0 obj << >> endobj\n"
        b"3 0 obj << >> endobj\n"
        b"4 0 obj << /Contents 3 0 R /CropBox [0.0 0.0 2550.0 3508.0]"
        b" /MediaBox [0.0 0.0 2550.0 3508.0] /Parent 1 0 R"
        b" /Resources << /Font << >> >>"
        b" /Rotate 0 /Type /Page >> endobj\n"
        b"5 0 obj << /Pages 1 0 R /Type /Catalog >> endobj\n"
        b"xref 1 5\n"
        b"%010d 00000 n\n"
        b"%010d 00000 n\n"
        b"%010d 00000 n\n"
        b"%010d 00000 n\n"
        b"%010d 00000 n\n"
        b"trailer << /Root 5 0 R /Size 6 >>\n"
        b"startxref %d\n"
        b"%%%%EOF"
    )
    pdf_data = pdf_data % (
        pdf_data.find(b"1 0 obj"),
        pdf_data.find(b"2 0 obj"),
        pdf_data.find(b"3 0 obj"),
        pdf_data.find(b"4 0 obj"),
        pdf_data.find(b"5 0 obj"),
        pdf_data.find(b"xref") - 1,
    )
    pdf_stream = io.BytesIO(pdf_data)
    with PdfReader(pdf_stream) as reader:
        assert not reader.stream.closed
    assert not pdf_stream.closed


@pytest.mark.enable_socket
@pytest.mark.timeout(10)
def test_iss2761():
    url = "https://github.com/user-attachments/files/16312198/crash-b26d05712a29b241ac6f9dc7fff57428ba2d1a04.pdf"
    name = "iss2761.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)), strict=False)
    with pytest.raises(PdfReadError):
        reader.pages[0].extract_text()


@pytest.mark.enable_socket
def test_iss2817():
    """Test for rebuilding Xref_ObjStm"""
    url = "https://github.com/user-attachments/files/16764070/crash-7e1356f1179b4198337f282304cb611aea26a199.pdf"
    name = "iss2817.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    assert (
        reader.pages[0]["/Annots"][0].get_object()["/Contents"]
        == "A\xa0\xa0\xa0\xa0\xa0\xa0\xa0\xa0\xa0 B"
    )


@pytest.mark.enable_socket
def test_truncated_files(caplog):
    """Cf #2853"""
    url = "https://github.com/user-attachments/files/16796095/f5471sm-2.pdf"
    name = "iss2780.pdf"  # reused
    b = get_data_from_url(url=url, name=name)
    reader = PdfReader(BytesIO(b))
    assert caplog.text == ""
    # remove \n at end of file : invisible
    reader = PdfReader(BytesIO(b[:-1]))
    assert caplog.text == ""
    # truncate but still detectable
    for i in range(-2, -6, -1):
        caplog.clear()
        reader = PdfReader(BytesIO(b[:i]))
        assert "EOF marker seems truncated" in caplog.text
        assert reader._startxref == 100993
    # remove completely EOF : we will not read last section
    caplog.clear()
    reader = PdfReader(BytesIO(b[:-6]))
    assert "CAUTION: startxref found while searching for %%EOF" in caplog.text
    assert reader._startxref < 100993


@pytest.mark.enable_socket
def test_comments_in_array(caplog):
    """Cf #2843: this deals with comments"""
    url = "https://github.com/user-attachments/files/16992416/crash-2347912aa2a6f0fab5df4ebc8a424735d5d0d128.pdf"
    name = "iss2843.pdf"  # reused
    b = get_data_from_url(url=url, name=name)
    reader = PdfReader(BytesIO(b))
    reader.pages[0]
    assert caplog.text == ""
    reader = PdfReader(BytesIO(b))
    reader.stream = BytesIO(b[:1149])
    with pytest.raises(PdfStreamError):
        reader.pages[0]


@pytest.mark.enable_socket
def test_space_in_names_to_continue_processing(caplog):
    """
    This deals with space not encoded in names inducing errors.
    Also covers case where NameObject not met for key.
    """
    url = "https://github.com/user-attachments/files/17095516/crash-e108c4f677040b61e12fa9f1cfde025d704c9b0d.pdf"
    name = "iss2866.pdf"  # reused
    b = get_data_from_url(url=url, name=name)
    reader = PdfReader(BytesIO(b))
    obj = reader.get_object(70)
    assert all(
        x in obj
        for x in (
            "/BaseFont",
            "/DescendantFonts",
            "/Encoding",
            "/Subtype",
            "/ToUnicode",
            "/Type",
        )
    )
    assert obj["/BaseFont"] == "/AASGAA+Arial,Unicode"  # MS is missing to meet spec
    assert 'PdfReadError("Invalid Elementary Object starting with' in caplog.text

    caplog.clear()

    b = b[:264] + b"(Inv) /d " + b[273:]
    reader = PdfReader(BytesIO(b))
    obj = reader.get_object(70)
    assert all(
        x in obj
        for x in ["/DescendantFonts", "/Encoding", "/Subtype", "/ToUnicode", "/Type"]
    )
    assert all(
        x in caplog.text
        for x in (
            "Expecting a NameObject for key but",
            'PdfReadError("Invalid Elementary Object starting with',
        )
    )
    reader = PdfReader(BytesIO(b), strict=True)
    with pytest.raises(PdfReadError):
        obj = reader.get_object(70)


@pytest.mark.enable_socket
def test_unbalanced_brackets_in_dictionary_object(caplog):
    """Cf #2877"""
    url = "https://github.com/user-attachments/files/17162634/7f40cb209fb97d1782bffcefc5e7be40.pdf"
    name = "iss2877.pdf"  # reused
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    assert len(reader.pages) == 43  # note:  /Count = 46 but 3 kids are None


@pytest.mark.enable_socket
def test_repair_root(caplog):
    """Cf #2877"""
    url = "https://github.com/user-attachments/files/17162216/crash-6620e8b1abfe3da639b654595da859b87f985748.pdf"
    name = "iss2875.pdf"

    b = get_data_from_url(url=url, name=name)
    reader = PdfReader(BytesIO(b))
    assert len(reader.pages) == 1
    assert all(
        msg in caplog.text
        for msg in (
            "Invalid Root object",
            'Searching object with "/Catalog" key',
            "Root found at IndirectObject(2, 0,",
        )
    )

    # no /Root Entry
    reader = PdfReader(BytesIO(b.replace(b"/Root", b"/Roo ")))
    caplog.clear()
    assert len(reader.pages) == 1
    assert all(
        msg in caplog.text
        for msg in (
            'Cannot find "/Root" key in trailer',
            'Searching object with "/Catalog" key',
            "Root found at IndirectObject(2, 0,",
        )
    )

    # Invalid /Root Entry
    caplog.clear()
    reader = PdfReader(
        BytesIO(
            b.replace(b"/Root 1 0 R", b"/Root 2 0 R").replace(b"/Catalog/Pages 3 0 R", b"/Catalo ")
        )
    )
    with pytest.raises(PdfReadError):
        len(reader.pages)
    assert all(
        msg in caplog.text
        for msg in (
            "Invalid Root object in trailer",
            'Searching object with "/Catalog" key',
        )
    )

    # Invalid /Root Entry + error in get_object
    caplog.clear()
    data = b.replace(b"/Root 1 0 R", b"/Root 2 0 R").replace(b"/Catalog/Pages 3 0 R", b"/Catalo ")
    data = data[:5124] + b"A" + data[5125:]
    reader = PdfReader(BytesIO(data))
    with pytest.raises(PdfReadError):
        len(reader.pages)
    assert all(
        msg in caplog.text
        for msg in (
            "Invalid Root object in trailer",
            'Searching object with "/Catalog" key',
        )
    )

    # Invalid /Root Entry without /Type, but /Pages.
    caplog.clear()
    reader = PdfReader(
        BytesIO(
            b.replace(b"/Root 1 0 R", b"/Root 2 0 R").replace(b"/Catalog", b"/Catalo ")
        )
    )
    assert len(reader.pages) == 1
    assert all(
        msg in caplog.text
        for msg in (
            "Invalid Root object in trailer",
            'Searching object with "/Catalog" key',
            f"Possible root found at IndirectObject(2, 0, {id(reader)}), but missing /Catalog key"
        )
    )


def _generate_pdf_with_root(root_body: bytes, *, with_catalog: bool = False) -> bytes:
    """Build a minimal document whose ``/Root`` points at ``root_body``."""
    objects = [
        b"1 0 obj\n" + root_body + b"\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] >>\nendobj\n",
    ]
    if with_catalog:
        objects.append(b"4 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n")

    data = bytearray(b"%PDF-1.7\n")
    offsets = []
    for obj in objects:
        offsets.append(len(data))
        data += obj
    xref_offset = len(data)
    data += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    for offset in offsets:
        data += b"%010d 00000 n \n" % offset
    data += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objects) + 1, xref_offset
    )
    return bytes(data)


@pytest.mark.parametrize(
    "root_body",
    [b"42", b"[1 2 3]", b"(hello)", b"/Catalog", b"[/Pages]", b"(x /Pages y)"],
    ids=["number", "array", "string", "name", "array-with-pages", "string-with-pages"],
)
def test_root_object__not_a_dictionary(caplog, root_body):
    """A ``/Root`` which does not resolve to a dictionary cannot be used as the catalog."""
    reader = PdfReader(BytesIO(_generate_pdf_with_root(root_body)))
    with pytest.raises(PdfReadError, match=r"^Cannot find Root object in pdf$"):
        _ = reader.root_object
    assert all(
        message in caplog.text
        for message in (
            "Invalid Root object in trailer",
            'Searching object with "/Catalog" key',
        )
    )

    # A catalog elsewhere in the document is still being picked up.
    caplog.clear()
    reader = PdfReader(BytesIO(_generate_pdf_with_root(root_body, with_catalog=True)))
    assert reader.root_object["/Type"] == "/Catalog"
    assert len(reader.pages) == 1
    assert "Root found at IndirectObject(4, 0," in caplog.text


@pytest.mark.enable_socket
def test_issue3151(caplog):
    """Tests for #3151"""
    url = "https://github.com/user-attachments/files/18941494/bible.pdf"
    name = "issue3151.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    assert len(reader.pages) == 742


def test_negative_startxref_is_treated_as_zero(caplog):
    """A negative startxref pointer (the uncovered variant of #3151) is
    repaired like the zero case of #3157 instead of leaking a ValueError
    from a negative seek.
    """
    writer = PdfWriter()
    writer.add_blank_page(100, 100)
    buf = BytesIO()
    writer.write(buf)
    data = buf.getvalue()
    idx = data.rfind(b"startxref")
    num = data[idx : data.rfind(b"%%EOF")].split(b"\n")[1].strip()
    negative_data = data[:idx] + b"startxref\n-" + num + b"\n%%EOF" + data[data.rfind(b"%%EOF") + 5 :]

    # A corrupted (negative) startxref is recovered to a single page.
    reader = PdfReader(BytesIO(negative_data))
    assert len(reader.pages) == 1
    assert caplog.messages == [
        f"Negative startxref pointer (-{int(num)}), treating it as zero.",
        "incorrect startxref pointer(4)",
        "parsing for Object Streams",
    ]

    # A healthy startxref emits no warnings.
    caplog.clear()
    reader = PdfReader(BytesIO(data))
    assert len(reader.pages) == 1
    assert caplog.messages == []


@pytest.mark.enable_socket
def test_issue2886(caplog):
    """Tests for #2886"""
    url = "https://github.com/user-attachments/files/17187711/crash-e8a85d82de01cab5eb44e7993304d8b9d1544970.pdf"
    name = "issue2886.pdf"

    # Actual: 100_067
    # Mock stream size, as xref table is broken: Declared size 200597 exceeds allowed limit of 25000!
    with mock.patch("pypdf.generic._base.NumberObject._LENGTH_LIMIT", 200_000), \
            mock.patch("pypdf._reader.get_stream_size", return_value=5_000_000), \
            pytest.raises(PdfReadError, match=r"Unexpected empty line in Xref table\."):
        _ = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))


@pytest.mark.enable_socket
def test_infinite_loop_for_length_value():
    """Tests for #3112"""
    url = "https://github.com/user-attachments/files/19106009/Special.n.15.du.jeudi.22.fevrier.2024.pdf"
    name = "issue3112.pdf"

    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    writer = PdfWriter()
    with pytest.raises(
            LimitReachedError, match=r"^Detected loop with self reference for IndirectObject\(165, 0, \d+\)\.$"
    ):
        writer.add_page(reader.pages[0])


def test_trailer_cannot_be_read():
    path = RESOURCE_ROOT / "crazyones.pdf"
    data = path.read_bytes().replace(b"/Type/XRef", b"/Type/Invalid")
    with pytest.raises(PdfReadError, match=r"^Trailer cannot be read: Unexpected type '/Invalid'$"):
        reader = PdfReader(BytesIO(data))
        list(reader.pages)


@pytest.mark.enable_socket
def test_read_pdf15_xref_stream():
    data = get_data_from_url(name="issue-3429.pdf")

    with pytest.raises(PdfReadError, match=r"^Trailer cannot be read: Size missing from XRef stream {"):
        PdfReader(BytesIO(data))

    data_modified = data.replace(b"/XRef/", b"/XRef/Size/2/")
    with pytest.raises(
            PdfReadError,
            match=r"^Trailer cannot be read: Limit reached while decompressing\. 1545392 bytes remaining\.$"
    ):
        PdfReader(BytesIO(data_modified))


@pytest.mark.enable_socket
def test_read_standard_xref_table__two_whitespace_characters_between_offset_and_generation():
    """Tests for #3482"""
    url = "https://github.com/user-attachments/files/22591813/helloworld.pdf"
    name = "issue3482.pdf"

    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    assert len(reader.pages) == 1
    assert reader.pages[0].extract_text() == "Hello World!"


def test_read_standard_xref_table__entry_invalid_but_object_found(caplog):
    """Tests for #3841"""
    body = (
        b"%PDF-1.7\n"
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n"
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] >>\nendobj\n"
    )
    xref_offset = len(body)
    corrupt_entry = b"xxxxxxxxxxxxxxxx 0\r\n"
    assert len(corrupt_entry) == 20
    data = body + (
        b"xref\n1 3\n"
        + corrupt_entry
        + b"%010d 00000 n\r\n" % body.index(b"2 0 obj")
        + b"%010d 00000 n\r\n" % body.index(b"3 0 obj")
        + b"trailer\n<< /Size 4 /Root 1 0 R >>\nstartxref\n"
        + b"%d" % xref_offset
        + b"\n%%EOF"
    )

    reader = PdfReader(BytesIO(data))
    assert len(reader.pages) == 1
    assert "entry 1 in Xref table invalid but object found" in caplog.text


def test_read_standard_xref_table__size_limit() -> None:
    reader = PdfReader(RESOURCE_ROOT / "crazyones.pdf")

    with pytest.raises(expected_exception=LimitReachedError, match=r"^Declared size 13 exceeds allowed limit of 5!$"):
        reader._read_standard_xref_table(BytesIO(b"ref\n0 13\n" + b"a" * 100))

    with pytest.raises(
            expected_exception=PdfReadError,
            match=r"^Invalid Elementary Object starting with b'a' @101: b'aaaaaaaaaaaaaaaaaaaaaaaaaaa'$"
    ):
        reader._read_standard_xref_table(BytesIO(b"ref\n0 5\n" + b"a" * 100))


@pytest.mark.enable_socket
def test_root_object_recovery_limit(caplog):
    url = "https://github.com/user-attachments/files/24525509/root_object_recovery_limit.pdf"
    name = "root_object_recovery_limit.pdf"
    data = get_data_from_url(url=url, name=name)

    # Default limit.
    reader = PdfReader(BytesIO(data))
    with pytest.raises(
            expected_exception=LimitReachedError, match=r"^Maximum Root object recovery limit reached\.$"
    ):
        _ = list(reader.pages)
    message_numbers = {
        int(message.split(" ", maxsplit=2)[1])
        for message in caplog.messages
        if message.startswith("Object ") and message.endswith(" 0 not defined.")
    }
    assert sorted(message_numbers) == list(range(5, 10001))

    # Custom limit.
    caplog.clear()
    reader = PdfReader(BytesIO(data), root_object_recovery_limit=42)
    with pytest.raises(
            expected_exception=LimitReachedError, match=r"^Maximum Root object recovery limit reached\.$"
    ):
        _ = list(reader.pages)
    message_numbers = {
        int(message.split(" ", maxsplit=2)[1])
        for message in caplog.messages
        if message.startswith("Object ") and message.endswith(" 0 not defined.")
    }
    assert sorted(message_numbers) == list(range(5, 43))

    # No limit. Do not run actual process for speed reasons.
    reader = PdfReader(BytesIO(data), root_object_recovery_limit=None)
    assert reader._root_object_recovery_limit == sys.maxsize

    # Strict mode.
    with pytest.raises(expected_exception=PdfReadError, match=r"^Broken xref table$"):
        reader = PdfReader(BytesIO(data), strict=True)
        _ = list(reader.pages)


@pytest.mark.timeout(10)
def test_rebuild_xref_table__speed():
    total_len = 2_000_790
    middle = b"\nstartxref   1\n % "
    leading_len = 0x55E  # 1374
    leading = b" " * leading_len
    trailing = b" " * (total_len - leading_len - len(middle))
    data = leading + middle + trailing

    reader = PdfReader(BytesIO(data))
    with pytest.raises(expected_exception=PdfReadError, match=r"^Cannot find Root object in pdf$"):
        _ = list(reader.pages)


@pytest.mark.parametrize("strict", [False, True])
def test_rebuild_xref_table_with_cross_reference_stream(caplog, strict):
    """
    A PDF 1.5+ file may keep the trailer keys inside its cross-reference stream
    instead of behind a ``trailer`` keyword. Rebuilding the xref table has to
    pick them up from there as well, otherwise the trailer stays empty and
    ``/Root`` cannot be resolved. See #3925.
    """
    objects = {
        1: b"<< /Pages 2 0 R /Type /Catalog >>",
        2: b"<< /Count 1 /Kids [3 0 R] /Type /Pages >>",
        3: (
            b"<< /MediaBox [0.0 0.0 2550.0 3508.0] /Parent 2 0 R"
            b" /Resources << >> /Rotate 0 /Type /Page >>"
        ),
    }
    pdf_data = bytearray(b"%PDF-1.5\n")
    offsets = {}
    for number, obj in objects.items():
        offsets[number] = len(pdf_data)
        pdf_data += b"%d 0 obj " % number + obj + b" endobj\n"

    # The cross-reference stream, uncompressed, with /W [1 4 1] entries.
    xref_offset = len(pdf_data)
    entries = b"".join(
        [struct.pack(">BIB", 0, 0, 255)]
        + [struct.pack(">BIB", 1, offsets[number], 0) for number in objects]
        + [struct.pack(">BIB", 1, xref_offset, 0)]
    )
    pdf_data += (
        b"4 0 obj << /Type /XRef /Size 5 /Root 1 0 R /W [1 4 1] /Length %d >>\nstream\n"
        % len(entries)
    )
    pdf_data += entries + b"\nendstream endobj\n"
    pdf_data += b"startxref\n%d\n%%%%EOF\n" % xref_offset
    # /Root is reachable through the cross-reference stream only.
    assert b"trailer" not in pdf_data

    # The trailer keys live in the cross-reference stream; this reads the same
    # way in strict and non-strict mode.
    reader = PdfReader(io.BytesIO(bytes(pdf_data)), strict=strict)
    assert len(reader.pages) == 1
    assert reader.trailer["/Size"] == 5
    assert reader.root_object["/Type"] == "/Catalog"
    assert caplog.text == ""

    # Garbage bytes around the document shift every stored offset, so the xref
    # table has to be rebuilt by scanning the file for the objects. In strict
    # mode the invalid header is rejected outright, so the rebuild path (and the
    # trailer recovered from the cross-reference stream) only applies otherwise.
    garbage = b"PK\x03\x04\x14" + b"0123456789" * 6
    data = io.BytesIO(garbage + bytes(pdf_data) + garbage)
    if strict:
        with pytest.raises(PdfReadError, match="but '%PDF-' expected"):
            PdfReader(data, strict=True)
        return
    reader = PdfReader(data)
    assert len(reader.pages) == 1
    assert reader.pages[0].mediabox.width == 2550
    assert reader.trailer["/Size"] == 5
    assert reader.root_object["/Type"] == "/Catalog"
    assert normalize_warnings(caplog.text) == [
        "invalid pdf header: b'PK\\x03\\x04\\x14'",
        "incorrect startxref pointer(1)",
        "parsing for Object Streams",
    ]


def test_find_pdf_objects():
    data = (
        b"     \n"
        b"  11 0 obj\n"
        b"  12 0 obj\n"
        b"13  1  obj\n"
        b"ob\n"
        b"ab obj\n"
        b"42 1337 obj \n"
        b"\n"
    )

    result = list(PdfReader._find_pdf_objects(data))
    assert result == [(11, 0, 8), (12, 0, 19), (13, 1, 28), (42, 1337, 49)]


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (b"\n\ntrailer", []),
        (b"\n\ntrailer abc", []),
        (b"\n\ntrailer <<", [10]),
        (b"\n\ntrailer << /Key null >>\n\n  trailer << /Key 42 >>\n", [10, 37])
    ]
)
def test_find_pdf_trailers(data: bytes, expected: list[int]):
    result = list(PdfReader._find_pdf_trailers(data))
    assert result == expected


def test_cache_indirect_object_strict_overwrite_error():
    reader = PdfReader(RESOURCE_ROOT / "crazyones.pdf", strict=True)
    reader.resolved_objects[(99, 12345)] = None

    with pytest.raises(PdfReadError, match=r"^Overwriting cache for 99 12345$"):
        reader.cache_indirect_object(99, 12345, None)


def test_objstm_batch_parse_caches_all_objects():
    """Resolving one ObjStm object should batch-cache all siblings."""
    reader = PdfReader(RESOURCE_ROOT / "crazyones.pdf")
    assert len(reader.xref_objStm) > 0

    obj_ids = list(reader.xref_objStm.keys())
    first_obj = reader.get_object(obj_ids[0])
    assert first_obj is not None

    for idnum in obj_ids[1:]:
        cached = reader.cache_get_indirect_object(0, idnum)
        assert cached is not None, f"Object {idnum} was not batch-cached"


def test_objstm_cache_hit_returns_target():
    """Second call to _get_object_from_stream should return cached objects."""
    reader = PdfReader(RESOURCE_ROOT / "crazyones.pdf")
    obj_ids = list(reader.xref_objStm.keys())

    # Trigger batch parse
    reader.get_object(obj_ids[0])

    # Call again — all objects are already cached
    second_id = obj_ids[1]
    ref = IndirectObject(second_id, 0, reader)
    result = reader._get_object_from_stream(ref)
    assert result is reader.cache_get_indirect_object(0, second_id)


def test_objstm_skips_cache_for_overridden_objects():
    """Objects removed from xref_objStm should not be cached during batch parse."""
    reader = PdfReader(RESOURCE_ROOT / "crazyones.pdf")
    obj_ids = list(reader.xref_objStm.keys())
    assert len(obj_ids) >= 2

    # Simulate an incremental update overriding one object
    removed_id = obj_ids[-1]
    saved_entry = reader.xref_objStm.pop(removed_id)
    reader.resolved_objects.clear()

    result = reader.get_object(obj_ids[0])
    assert result is not None
    assert reader.cache_get_indirect_object(0, removed_id) is None
    assert reader.cache_get_indirect_object(0, obj_ids[0]) is not None

    reader.xref_objStm[removed_id] = saved_entry


def test_objstm_does_not_cache_stale_objects_from_non_authoritative_stream():
    """Decompressing a non-authoritative stream must not cache stale object copies."""

    def _write_obj(buf: io.BytesIO, objnum: int, data: str | bytes) -> int:
        offset = buf.tell()
        buf.write(f"{objnum} 0 obj\n".encode())
        buf.write(data if isinstance(data, bytes) else data.encode())
        buf.write(b"\nendobj\n")
        return offset

    def _write_objstm(buf: io.BytesIO, objnum: int, obj_contents: list[tuple[int, bytes]]) -> int:
        header_parts, data_parts, cur = [], [], 0
        for oid, content in obj_contents:
            header_parts.append(f"{oid} {cur}")
            data_parts.append(content)
            cur += len(content) + 1
        header = " ".join(header_parts) + " "
        data = b" ".join(data_parts)
        stream = header.encode() + data
        offset = buf.tell()
        buf.write(f"{objnum} 0 obj\n".encode())
        buf.write(
            f"<< /Type /ObjStm /N {len(obj_contents)} "
            f"/First {len(header)} /Length {len(stream)} >>\n".encode()
        )
        buf.write(b"stream\n")
        buf.write(stream)
        buf.write(b"\nendstream\nendobj\n")
        return offset

    buf = io.BytesIO()
    buf.write(b"%PDF-1.5\n")

    offsets = {}
    offsets[1] = _write_obj(buf, 1, "<< /Type /Catalog /Pages 2 0 R /AcroForm 5 0 R >>")
    offsets[2] = _write_obj(buf, 2, "<< /Type /Pages /Kids [3 0 R] /Count 1 >>")
    offsets[3] = _write_obj(
        buf, 3,
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Annots [6 0 R] >>",
    )
    # Old object stream: AcroForm (obj 5) + field without /V (obj 6)
    offsets[4] = _write_objstm(buf, 4, [
        (5, b"<< /Fields [6 0 R] >>"),
        (6, b"<< /Type /Annot /Subtype /Widget /FT /Tx /T (amount) >>"),
    ])
    # New object stream: field with /V (obj 6, updated)
    offsets[7] = _write_objstm(buf, 7, [
        (6, b"<< /Type /Annot /Subtype /Widget /FT /Tx /T (amount) /V (42) >>"),
    ])

    # Cross-reference stream
    xref_offset = buf.tell()
    raw_entries = [
        (0, 0, 65535),          # obj 0: free
        (1, offsets[1], 0),     # obj 1: catalog
        (1, offsets[2], 0),     # obj 2: pages
        (1, offsets[3], 0),     # obj 3: page
        (1, offsets[4], 0),     # obj 4: old objstm
        (2, 4, 0),              # obj 5: in objstm 4, index 0
        (2, 7, 0),              # obj 6: in objstm 7, index 0 (authoritative)
        (1, offsets[7], 0),     # obj 7: new objstm
        (1, xref_offset, 0),    # obj 8: this xref stream
    ]
    stream_data = bytearray()
    for typ, f1, f2 in raw_entries:
        stream_data.append(typ)
        stream_data.extend(f1.to_bytes(4, "big"))
        stream_data.extend(f2.to_bytes(2, "big"))
    buf.write(
        f"8 0 obj\n<< /Type /XRef /Size 9 /W [1 4 2] "
        f"/Root 1 0 R /Length {len(stream_data)} /Index [0 9] >>".encode()
    )
    buf.write(b"\nstream\n")
    buf.write(bytes(stream_data))
    buf.write(b"\nendstream\nendobj\n")
    buf.write(f"startxref\n{xref_offset}\n%%EOF\n".encode())

    reader = PdfReader(BytesIO(buf.getvalue()))

    # Resolve AcroForm - this decompresses stream 4, which contains
    # the stale copy of obj 6 (without /V).
    acroform = reader.trailer["/Root"].get_object()["/AcroForm"].get_object()
    assert "/Fields" in acroform

    # obj 6 must reflect the authoritative version from stream 7.
    field = reader.get_object(6)
    assert field["/V"] == "42"


def test_xref_stream_reusing_a_live_object_number_does_not_shadow_it():
    """
    An incremental update may reuse the object number of a cross-reference
    stream for a regular object, e.g. the /Names dictionary.

    The xref table then points to that regular object, but pypdf used to cache
    the xref stream itself under its own object number *before* reading the
    subsections, so ``get_object()`` kept returning the xref dictionary and
    the real object could never be reached. Attachments were therefore never
    detected (see #3304).
    """

    def _write_obj(buf: io.BytesIO, objnum: int, data: str | bytes) -> int:
        offset = buf.tell()
        buf.write(f"{objnum} 0 obj\n".encode())
        buf.write(data if isinstance(data, bytes) else data.encode())
        buf.write(b"\nendobj\n")
        return offset

    def _write_xref_stream(
        buf: io.BytesIO,
        objnum: int,
        entries: list[tuple[int, int, int]],
        size: int,
        index: list[int],
        prev: int | None = None,
    ) -> int:
        offset = buf.tell()
        data = bytearray()
        for typ, field1, field2 in entries:
            data.append(typ)
            data.extend(field1.to_bytes(4, "big"))
            data.extend(field2.to_bytes(2, "big"))
        header = (
            f"<< /Type /XRef /Size {size} /W [1 4 2] /Root 1 0 R "
            f"/Length {len(data)} /Index [{index[0]} {index[1]}]"
        )
        if prev is not None:
            header += f" /Prev {prev}"
        header += " >>"
        buf.write(f"{objnum} 0 obj\n{header}".encode())
        buf.write(b"\nstream\n")
        buf.write(bytes(data))
        buf.write(b"\nendstream\nendobj\n")
        return offset

    buf = io.BytesIO()
    buf.write(b"%PDF-1.5\n")

    offsets = {}
    offsets[1] = _write_obj(buf, 1, "<< /Type /Catalog /Pages 2 0 R /Names 4 0 R >>")
    offsets[2] = _write_obj(buf, 2, "<< /Type /Pages /Kids [3 0 R] /Count 1 >>")
    offsets[3] = _write_obj(
        buf, 3, "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 100 100] >>"
    )
    # Object 4 is the /Names dictionary we want to reach.
    offsets[4] = _write_obj(buf, 4, "<< /EmbeddedFiles 5 0 R >>")
    offsets[5] = _write_obj(buf, 5, "<< /Names [(attachment.txt) 6 0 R] >>")
    offsets[6] = _write_obj(
        buf,
        6,
        "<< /Type /Filespec /F (attachment.txt) /UF (attachment.txt) "
        "/EF << /F 7 0 R >> >>",
    )
    offsets[7] = _write_obj(
        buf, 7, "<< /Type /EmbeddedFile /Length 5 >>\nstream\nhello\nendstream"
    )

    # First revision: the cross-reference stream happens to be object 4 as
    # well, but its /Index does not mention object 4 at all.
    first_revision = _write_xref_stream(
        buf,
        4,
        [(0, 0, 65535), (1, offsets[1], 0), (1, offsets[2], 0), (1, offsets[3], 0)],
        size=8,
        index=[0, 4],
    )

    # Incremental revision: a second cross-reference stream (object 8) that
    # defines objects 4..7 and points object 4 at the real /Names dictionary.
    second_revision = _write_xref_stream(
        buf,
        8,
        [
            (1, offsets[4], 0),
            (1, offsets[5], 0),
            (1, offsets[6], 0),
            (1, offsets[7], 0),
        ],
        size=9,
        index=[4, 4],
        prev=first_revision,
    )
    buf.write(f"startxref\n{second_revision}\n%%EOF\n".encode())

    reader = PdfReader(BytesIO(buf.getvalue()))

    # Object 4 must resolve to the /Names dictionary, not to the xref stream.
    names = reader.trailer["/Root"].get_object()["/Names"].get_object()
    assert "/EmbeddedFiles" in names
    assert [attachment.name for attachment in reader.attachment_list] == ["attachment.txt"]


def test_xref_stream_read_before_the_older_revision_does_not_shadow_it():
    """The xref chain is read newest first, so the check must survive that order.

    Here the *newest* revision holds the cross-reference stream (object 4) and
    the older one holds the real /Names dictionary under the same number. When
    the stream is cached the older revision has not been read yet, so at that
    moment nothing seems to claim object 4. The cache therefore has to be
    reconciled once the whole chain has been walked (see #3304).
    """

    def _write_obj(buf: io.BytesIO, objnum: int, data: str | bytes) -> int:
        offset = buf.tell()
        buf.write(f"{objnum} 0 obj\n".encode())
        buf.write(data if isinstance(data, bytes) else data.encode())
        buf.write(b"\nendobj\n")
        return offset

    def _write_xref_stream(
        buf: io.BytesIO,
        objnum: int,
        entries: list[tuple[int, int, int]],
        size: int,
        index: list[int],
        prev: int | None = None,
    ) -> int:
        offset = buf.tell()
        data = bytearray()
        for typ, field1, field2 in entries:
            data.append(typ)
            data.extend(field1.to_bytes(4, "big"))
            data.extend(field2.to_bytes(2, "big"))
        header = (
            f"<< /Type /XRef /Size {size} /W [1 4 2] /Root 1 0 R "
            f"/Length {len(data)} /Index [{index[0]} {index[1]}]"
        )
        if prev is not None:
            header += f" /Prev {prev}"
        header += " >>"
        buf.write(f"{objnum} 0 obj\n{header}".encode())
        buf.write(b"\nstream\n")
        buf.write(bytes(data))
        buf.write(b"\nendstream\nendobj\n")
        return offset

    buf = io.BytesIO()
    buf.write(b"%PDF-1.5\n")

    offsets = {}
    offsets[1] = _write_obj(buf, 1, "<< /Type /Catalog /Pages 2 0 R /Names 4 0 R >>")
    offsets[2] = _write_obj(buf, 2, "<< /Type /Pages /Kids [3 0 R] /Count 1 >>")
    offsets[3] = _write_obj(
        buf, 3, "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 100 100] >>"
    )
    offsets[4] = _write_obj(buf, 4, "<< /EmbeddedFiles 5 0 R >>")
    offsets[5] = _write_obj(buf, 5, "<< /Names [(attachment.txt) 6 0 R] >>")
    offsets[6] = _write_obj(
        buf,
        6,
        "<< /Type /Filespec /F (attachment.txt) /UF (attachment.txt) "
        "/EF << /F 7 0 R >> >>",
    )
    offsets[7] = _write_obj(
        buf, 7, "<< /Type /EmbeddedFile /Length 5 >>\nstream\nhello\nendstream"
    )

    # Older revision: a cross-reference stream (object 8) that points object 4
    # at the real /Names dictionary.
    older_revision = _write_xref_stream(
        buf,
        8,
        [
            (0, 0, 65535),
            (1, offsets[1], 0),
            (1, offsets[2], 0),
            (1, offsets[3], 0),
            (1, offsets[4], 0),
            (1, offsets[5], 0),
            (1, offsets[6], 0),
            (1, offsets[7], 0),
        ],
        size=9,
        index=[0, 8],
    )

    # Newer revision: an incremental update whose cross-reference stream reuses
    # object number 4, while /Index [0 4] does not mention object 4 itself.
    newer_revision = _write_xref_stream(
        buf,
        4,
        [(0, 0, 65535), (1, offsets[1], 0), (1, offsets[2], 0), (1, offsets[3], 0)],
        size=9,
        index=[0, 4],
        prev=older_revision,
    )
    buf.write(f"startxref\n{newer_revision}\n%%EOF\n".encode())

    reader = PdfReader(BytesIO(buf.getvalue()))

    # Object 4 must resolve to the /Names dictionary, not to the newer stream.
    names = reader.trailer["/Root"].get_object()["/Names"].get_object()
    assert "/EmbeddedFiles" in names
    assert [attachment.name for attachment in reader.attachment_list] == ["attachment.txt"]


def test_xref_stream_freed_by_a_later_revision_does_not_shadow_it():
    """A free entry in the xref table overrides the cross-reference stream.

    An incremental update may free the object number that an older revision
    used for its cross-reference stream. The free entry lives in
    ``xref_free_entry`` rather than ``xref``, so ``get_object()`` rejects the
    number, while ``resolved_objects`` would still hand out the cached stream
    dictionary. Reconciling the cache has to look at free entries too
    (see #3304).
    """

    def _write_obj(buf: io.BytesIO, objnum: int, data: str | bytes) -> int:
        offset = buf.tell()
        buf.write(f"{objnum} 0 obj\n".encode())
        buf.write(data if isinstance(data, bytes) else data.encode())
        buf.write(b"\nendobj\n")
        return offset

    def _write_xref_stream(
        buf: io.BytesIO,
        objnum: int,
        entries: list[tuple[int, int, int]],
        size: int,
        index: list[int],
        prev: int | None = None,
    ) -> int:
        offset = buf.tell()
        data = bytearray()
        for typ, field1, field2 in entries:
            data.append(typ)
            data.extend(field1.to_bytes(4, "big"))
            data.extend(field2.to_bytes(2, "big"))
        header = (
            f"<< /Type /XRef /Size {size} /W [1 4 2] /Root 1 0 R "
            f"/Length {len(data)} /Index [{index[0]} {index[1]}]"
        )
        if prev is not None:
            header += f" /Prev {prev}"
        header += " >>"
        buf.write(f"{objnum} 0 obj\n{header}".encode())
        buf.write(b"\nstream\n")
        buf.write(bytes(data))
        buf.write(b"\nendstream\nendobj\n")
        return offset

    def _write_xref_table(
        buf: io.BytesIO,
        entries: list[tuple[int, int, str]],
        size: int,
        prev: int,
    ) -> int:
        offset = buf.tell()
        buf.write(b"xref\n")
        buf.write(f"{entries[0][0]} {len(entries)}\n".encode())
        buf.writelines(f"0000000000 {field2:05d} {marker} \n".encode() for _, field2, marker in entries)
        buf.write(
            f"trailer\n<< /Size {size} /Root 1 0 R /Prev {prev} >>\n".encode()
        )
        return offset

    buf = io.BytesIO()
    buf.write(b"%PDF-1.5\n")

    offsets = {}
    offsets[1] = _write_obj(buf, 1, "<< /Type /Catalog /Pages 2 0 R /Names 4 0 R >>")
    offsets[2] = _write_obj(buf, 2, "<< /Type /Pages /Kids [3 0 R] /Count 1 >>")
    offsets[3] = _write_obj(
        buf, 3, "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 100 100] >>"
    )
    offsets[4] = _write_obj(buf, 4, "<< /EmbeddedFiles 5 0 R >>")
    offsets[5] = _write_obj(buf, 5, "<< /Names [(attachment.txt) 6 0 R] >>")
    offsets[6] = _write_obj(
        buf,
        6,
        "<< /Type /Filespec /F (attachment.txt) /UF (attachment.txt) "
        "/EF << /F 7 0 R >> >>",
    )
    offsets[7] = _write_obj(
        buf, 7, "<< /Type /EmbeddedFile /Length 5 >>\nstream\nhello\nendstream"
    )

    # Older revision: a cross-reference stream that happens to be object 8 and
    # defines every object the document needs.
    older_revision = _write_xref_stream(
        buf,
        8,
        [
            (0, 0, 65535),
            (1, offsets[1], 0),
            (1, offsets[2], 0),
            (1, offsets[3], 0),
            (1, offsets[4], 0),
            (1, offsets[5], 0),
            (1, offsets[6], 0),
            (1, offsets[7], 0),
        ],
        size=9,
        index=[0, 8],
    )

    # Newer revision: a classic xref table that frees object number 8, i.e. the
    # number the older cross-reference stream used for itself.
    newer_revision = _write_xref_table(
        buf, [(8, 65535, "f")], size=9, prev=older_revision
    )
    buf.write(f"startxref\n{newer_revision}\n%%EOF\n".encode())

    reader = PdfReader(BytesIO(buf.getvalue()))

    # The freed number must not stay in the resolved-objects cache, and the rest
    # of the document still has to be readable.
    assert (0, 8) not in reader.resolved_objects
    assert [attachment.name for attachment in reader.attachment_list] == ["attachment.txt"]


def test_xref_stream_does_not_shadow_an_object_stored_in_an_object_stream():
    """A compressed object claims the number over the xref stream as well.

    ``get_object()`` looks in ``xref_objStm`` before ``xref``, so an
    incremental update that stores an object inside an object stream must not
    be hidden by the old cross-reference stream that used the same number.
    """

    def _write_obj(buf: io.BytesIO, objnum: int, data: str | bytes) -> int:
        offset = buf.tell()
        buf.write(f"{objnum} 0 obj\n".encode())
        buf.write(data if isinstance(data, bytes) else data.encode())
        buf.write(b"\nendobj\n")
        return offset

    def _write_xref_stream(
        buf: io.BytesIO,
        objnum: int,
        entries: list[tuple[int, int, int]],
        size: int,
        index: list[int],
        prev: int | None = None,
    ) -> int:
        offset = buf.tell()
        data = bytearray()
        for typ, field1, field2 in entries:
            data.append(typ)
            data.extend(field1.to_bytes(4, "big"))
            data.extend(field2.to_bytes(2, "big"))
        header = (
            f"<< /Type /XRef /Size {size} /W [1 4 2] /Root 1 0 R "
            f"/Length {len(data)} /Index [{index[0]} {index[1]}]"
        )
        if prev is not None:
            header += f" /Prev {prev}"
        header += " >>"
        buf.write(f"{objnum} 0 obj\n{header}".encode())
        buf.write(b"\nstream\n")
        buf.write(bytes(data))
        buf.write(b"\nendstream\nendobj\n")
        return offset

    buf = io.BytesIO()
    buf.write(b"%PDF-1.5\n")

    offsets = {}
    offsets[1] = _write_obj(buf, 1, "<< /Type /Catalog /Pages 2 0 R /Names 4 0 R >>")
    offsets[2] = _write_obj(buf, 2, "<< /Type /Pages /Kids [3 0 R] /Count 1 >>")
    offsets[3] = _write_obj(
        buf, 3, "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 100 100] >>"
    )
    offsets[5] = _write_obj(buf, 5, "<< /Names [(attachment.txt) 6 0 R] >>")
    offsets[6] = _write_obj(
        buf,
        6,
        "<< /Type /Filespec /F (attachment.txt) /UF (attachment.txt) "
        "/EF << /F 7 0 R >> >>",
    )
    offsets[7] = _write_obj(
        buf, 7, "<< /Type /EmbeddedFile /Length 5 >>\nstream\nhello\nendstream"
    )

    # Object 9 is an object stream holding object 4, the real /Names dictionary.
    compressed_object = "<< /EmbeddedFiles 5 0 R >>"
    objstm_header = "4 0\n"
    objstm_payload = objstm_header + compressed_object
    offsets[9] = _write_obj(
        buf,
        9,
        f"<< /Type /ObjStm /N 1 /First {len(objstm_header)} "
        f"/Length {len(objstm_payload)} >>\nstream\n{objstm_payload}\nendstream",
    )

    # Older revision: the cross-reference stream is object 4 and /Index [0 4]
    # never mentions object 4, so it would happily cache itself.
    older_revision = _write_xref_stream(
        buf,
        4,
        [(0, 0, 65535), (1, offsets[1], 0), (1, offsets[2], 0), (1, offsets[3], 0)],
        size=10,
        index=[0, 4],
    )

    # Newer revision: object 4 now lives inside the object stream 9, which is
    # only recorded in xref_objStm, never in xref.
    newer_offset = buf.tell()
    newer_revision = _write_xref_stream(
        buf,
        8,
        [
            (0, 0, 65535),
            (1, offsets[1], 0),
            (1, offsets[2], 0),
            (1, offsets[3], 0),
            (2, 9, 0),
            (1, offsets[5], 0),
            (1, offsets[6], 0),
            (1, offsets[7], 0),
            (1, newer_offset, 0),
            (1, offsets[9], 0),
        ],
        size=10,
        index=[0, 10],
        prev=older_revision,
    )
    buf.write(f"startxref\n{newer_revision}\n%%EOF\n".encode())

    reader = PdfReader(BytesIO(buf.getvalue()))

    assert 4 in reader.xref_objStm
    names = reader.trailer["/Root"].get_object()["/Names"].get_object()
    assert "/EmbeddedFiles" in names
    assert [attachment.name for attachment in reader.attachment_list] == ["attachment.txt"]


def test_xref_table_with_comments_before_trailer():
    """Comments between xref entries and trailer are legal per PDF spec §7.2.3.

    Some PDF producers (e.g. Vectorizer.AI) insert human-readable comments
    between the last xref entry and the ``trailer`` keyword.  pypdf must skip
    these instead of crashing with ``PdfReadError: Could not read Boolean
    object``.
    """
    pdf_data = (
        b"%%PDF-1.4\n"
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
        b"2 0 obj\n<< /Type /Pages /Count 1 /Kids [3 0 R] >>\nendobj\n"
        b"3 0 obj\n<< /Type /Page /MediaBox [0 0 100 100] /Parent 2 0 R >>\nendobj\n"
        b"xref\n"
        b"0 4\n"
        b"0000000000 65535 f \n"
        b"%010d 00000 n \n"
        b"%010d 00000 n \n"
        b"%010d 00000 n \n"
        b"%% This is a legal PDF comment\n"
        b"%% And another one\n"
        b"trailer\n<< /Size 4 /Root 1 0 R >>\n"
        b"startxref\n%d\n"
        b"%%%%EOF\n"
    )
    pdf_data = pdf_data % (
        pdf_data.find(b"1 0 obj") - 1,
        pdf_data.find(b"2 0 obj") - 1,
        pdf_data.find(b"3 0 obj") - 1,
        pdf_data.find(b"xref") - 1,
    )
    reader = PdfReader(BytesIO(pdf_data))
    assert len(reader.pages) == 1


@pytest.mark.timeout(10)
def test_read_pdf15_xref_stream__w_0_0_0(caplog):
    pdf = b"%PDF-1.7\n"
    pdf += b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
    pdf += b"2 0 obj\n<< /Type /Pages /Kids [] /Count 0 >>\nendobj\n"
    startxref = len(pdf)
    encoded = FlateDecode.encode(b"")
    pdf += (
        f"3 0 obj\n<< /Type /XRef /Size 50000000 /W [0 0 0] /Root 1 0 R /Filter /FlateDecode /Length {len(encoded)} >>"
        f"\nstream\n"
    ).encode()
    pdf += encoded + b"\nendstream\nendobj\n"
    pdf += f"startxref\n{startxref}\n%%EOF\n".encode()

    with pytest.raises(
            PdfReadError,
            match=r"^Trailer cannot be read: Cross\-reference stream encodes no entry data\.$"
    ):
        _ = PdfReader(BytesIO(pdf), strict=True)
    assert caplog.messages == []

    _ = PdfReader(BytesIO(pdf), strict=False)
    assert caplog.messages == [
        "Cross-reference stream encodes no entry data.",
    ]


@pytest.mark.timeout(10)
def test_read_pdf15_xref_stream__size_limit(caplog):
    pdf = b"%PDF-1.7\n"
    pdf += b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
    pdf += b"2 0 obj\n<< /Type /Pages /Kids [] /Count 0 >>\nendobj\n"
    startxref = len(pdf)
    encoded = FlateDecode.encode(b"")
    pdf += (
        f"3 0 obj\n<< /Type /XRef /Size 50000000 /W [1 0 0] /Root 1 0 R /Filter /FlateDecode /Length {len(encoded)} >>"
        f"\nstream\n"
    ).encode()
    pdf += encoded + b"\nendstream\nendobj\n"
    pdf += f"startxref\n{startxref}\n%%EOF\n".encode()

    with pytest.raises(
            PdfReadError,
            match=r"^Trailer cannot be read: Total XRef entries 50000000 exceed maximum allowed value 1\.$"
    ):
        _ = PdfReader(BytesIO(pdf), strict=True)
    assert caplog.messages == []

    _ = PdfReader(BytesIO(pdf), strict=False)
    assert caplog.messages == [
        "Clamping XRef count from 50000000 to 1 to fit stream size.",
    ]


@pytest.mark.timeout(10)
def test_get_object_from_stream__size_limit(caplog):
    obj_stm_encoded = FlateDecode.encode(b"4 0 5 6\n")
    pdf = _build_pdf_with_object_stream(b"/N 5000000 /First 4 /Filter /FlateDecode", obj_stm_encoded)

    with pytest.raises(LimitReachedError, match=r"^Value /N 5000000 for object 3 exceeds maximum allowed value 2\.$"):
        reader = PdfReader(BytesIO(pdf), strict=True)
        _ = reader.pages[0]
    assert caplog.messages == []

    # The only /Kids entry cannot be read from the object stream and resolves to
    # null, so it is dropped from the page tree and no page remains.
    with pytest.raises(IndexError, match=r"^Sequence index out of range$"):
        reader = PdfReader(BytesIO(pdf), strict=False)
        _ = reader.pages[0]
    assert caplog.messages == [
        "Value /N 5000000 for object 3 exceeds maximum allowed value 2. Limiting to 2.",
        "Invalid object number (5) or offset (6) in object stream 3; skipping the entry.",
        "Ignoring page tree entry that is not a dictionary: 5",
    ]


def _build_pdf_with_object_stream(obj_stm_dict: bytes, obj_stm_payload: bytes) -> bytes:
    """Build a minimal PDF whose only page (object 4) lives in object stream 3."""
    pdf = b"%PDF-1.7\n"
    header_length = len(pdf)
    pdf += b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
    catalog_length = len(pdf)
    pdf += b"2 0 obj\n<< /Type /Pages /Kids [4 0 R] /Count 1 >>\nendobj\n"
    pages_length = len(pdf)
    pdf += (
        b"3 0 obj\n<< /Type /ObjStm " + obj_stm_dict
        + b" /Length " + str(len(obj_stm_payload)).encode() + b" >>\nstream\n"
        + obj_stm_payload + b"\nendstream\nendobj\n"
    )
    xref = bytearray()
    for xref_type, value, generation in [
            (0, 0, 0),
            (1, header_length, 0),
            (1, catalog_length, 0),
            (1, pages_length, 0),
            (2, 3, 0)
    ]:
        # xref type: 0 = free object, 1 = in-use object (points to byte offset), 2 = compressed (stored in stream)
        xref += struct.pack(">B", xref_type) + struct.pack(">H", value) + struct.pack(">B", generation)
    xref_encoded = FlateDecode.encode(bytes(xref))
    startxref = len(pdf)
    pdf += (
        f"5 0 obj\n<< /Type /XRef /Size 6 /W [1 2 1] /Root 1 0 R /Filter /FlateDecode "
        f"/Length {len(xref_encoded)} >>\nstream\n"
    ).encode()
    pdf += xref_encoded + b"\nendstream\nendobj\n"
    pdf += f"startxref\n{startxref}\n%%EOF\n".encode()
    return pdf


@pytest.mark.parametrize(
    ("obj_stm_dict", "obj_stm_payload", "match"),
    [
        (
            b"/N 1 /First -1",
            b"4 0\n<< /Type /Page /MediaBox [0 0 10 10] /Parent 2 0 R >>",
            r"^Invalid /N \(1\) or /First \(-1\) in object stream 3\.$",
        ),
        (
            b"/N -1 /First 4",
            b"4 0\n<< /Type /Page /MediaBox [0 0 10 10] /Parent 2 0 R >>",
            r"^Invalid /N \(-1\) or /First \(4\) in object stream 3\.$",
        ),
        (
            b"/N 1 /First 5",
            b"4 -1\n<< /Type /Page /MediaBox [0 0 10 10] /Parent 2 0 R >>",
            r"^Invalid object number \(4\) or offset \(-1\) in object stream 3\.$",
        ),
        (
            b"/N 1 /First 999999999999999999999999999999999999",
            b"4 0\n<< /Type /Page /MediaBox [0 0 10 10] /Parent 2 0 R >>",
            r"^Invalid /N \(1\) or /First \(999999999999999999999999999999999999\) in object stream 3\.$",
        ),
    ],
    ids=["negative_first", "negative_n", "negative_entry_offset", "huge_first"],
)
def test_get_object_from_stream__invalid_values(obj_stm_dict, obj_stm_payload, match, caplog):
    """Out-of-range /N, /First or header offsets are rejected, not a ValueError
    or OverflowError from a bad seek.
    """
    pdf = _build_pdf_with_object_stream(obj_stm_dict, obj_stm_payload)

    with pytest.raises(PdfReadError, match=match):
        reader = PdfReader(BytesIO(pdf), strict=True)
        _ = reader.pages[0]
    assert caplog.messages == []

    # In non-strict mode the stream (or entry) is ignored with a warning; the
    # only page cannot be resolved and is dropped from the page tree, exactly
    # like an oversized /N.
    reader = PdfReader(BytesIO(pdf), strict=False)
    assert len(reader.pages) == 0
    assert len(caplog.messages) >= 1
    assert "Invalid" in caplog.messages[0]


def test_named_destinations_cache():
    reader = PdfReader(RESOURCE_ROOT / "crazyones.pdf")

    with mock.patch("pypdf._doc_common.PdfDocCommon._get_named_destinations") as get_mock:
        for _ix in range(20):
            reader.named_destinations.get("foo")

        get_mock.assert_called_once()


@pytest.mark.timeout(10)
def test_read_standard_xref_table__malformed__speed():
    body = (
        b"%PDF-1.7\n"
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n"
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] >>\nendobj\n"
    )
    xref_offset = len(body)
    corrupt_entry = b"xxxxxxxxxxxxxxxx 0\r\n"
    assert len(corrupt_entry) == 20
    entry_count = 20_000
    data = (
        body
        + f"xref\n1 {entry_count}\n".encode("ascii")
        + corrupt_entry * entry_count
        + b"trailer\n<< /Size "
        + str(entry_count + 1).encode("ascii")
        + b" /Root 1 0 R >>\nstartxref\n"
        + str(xref_offset).encode("ascii")
        + b"\n%%EOF\n"
    )

    reader = PdfReader(BytesIO(data))
    assert len(reader.pages) == 1


def test_load_recovery_cache():
    reader = PdfReader(RESOURCE_ROOT / "crazyones.pdf")

    pdf_objects = [
        (1, 0, 10),
        (1, 1, 20),
        (2, 0, 30),
        (3, 1, 42),
    ]
    with mock.patch.object(reader, "_find_pdf_objects", return_value=iter(pdf_objects)):
        assert reader._load_recovery_cache(b"") == {1: (10, 0), 2: (30, 0), 3: (42, 1)}


def test_get_object__missing_ids_scan_stream_once(caplog):
    writer = PdfWriter()
    writer.add_blank_page(72, 72)
    buffer = BytesIO()
    writer.write(buffer)

    buffer.seek(0)
    reader = PdfReader(buffer)
    with mock.patch("pypdf._reader.get_stream_data", wraps=get_stream_data) as mocked:
        for number in range(90001, 90006):
            reader.get_object(number)
        assert mocked.call_count == 1

    missing_warnings = [
        message
        for message in caplog.messages
        if message.startswith("Object ") and message.endswith(" not defined.")
    ]
    assert missing_warnings == [
        "Object 90001 0 not defined.",
        "Object 90002 0 not defined.",
        "Object 90003 0 not defined.",
        "Object 90004 0 not defined.",
        "Object 90005 0 not defined.",
    ]


def test_get_object__recovers_object_missing_from_xref(caplog):
    writer = PdfWriter()
    writer.add_blank_page(72, 72)
    orphan = writer._add_object(
        DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Action"),
                NameObject("/S"): NameObject("/JavaScript"),
                NameObject("/JS"): TextStringObject("1"),
            }
        )
    )
    orphan_id = orphan.idnum
    buffer = BytesIO()
    writer.write(buffer)

    buffer.seek(0)
    reader = PdfReader(buffer)
    for generation_map in reader.xref.values():
        generation_map.pop(orphan_id, None)

    recovered = reader.get_object(orphan_id)
    assert isinstance(recovered, DictionaryObject)
    assert recovered.get("/Type") == "/Action"
    assert f"Object {orphan_id} 0 found" in caplog.messages
    assert reader.get_object(orphan_id) is recovered


def test_get_object__missing_id__strict_raises():
    writer = PdfWriter()
    writer.add_blank_page(72, 72)
    buffer = BytesIO()
    writer.write(buffer)

    buffer.seek(0)
    reader = PdfReader(buffer, strict=True)
    with pytest.raises(expected_exception=PdfReadError, match=r"^Could not find object\.$"):
        reader.get_object(90001)


def test_flatten_rejects_typeless_non_page_kid_strict():
    """A /Kids entry resolving to a typeless non-page dictionary (here a
    linearization parameter dictionary) must not be counted as a page in strict
    mode (#3949).
    """
    writer = PdfWriter()
    writer.add_blank_page(612, 792)
    linearization = writer._add_object(
        DictionaryObject({
            NameObject("/Linearized"): NumberObject(1),
            NameObject("/N"): NumberObject(1),
        })
    )
    writer._pages.get_object()[NameObject("/Kids")].append(linearization)
    output = BytesIO()
    writer.write(output)

    with pytest.raises(PdfReadError, match=r"^Non-page object reached through /Kids: "):
        list(PdfReader(output, strict=True).pages)


def test_flatten_keeps_typeless_real_page_strict():
    """A real page that merely omits the spec-required /Type but carries a
    structural page key must still be counted, even in strict mode (#3949).
    """
    writer = PdfWriter()
    page = writer.add_blank_page(612, 792)
    del page[NameObject("/Type")]
    output = BytesIO()
    writer.write(output)

    reader = PdfReader(output, strict=True)
    assert len(reader.pages) == 1
    assert reader.pages[0].mediabox.width == 612


def make_pdf_with_object_stream(
    object_number: bytes = b"1",
    offset: bytes = b"0",
    object_data: bytes = b"<< /Test true >>",
) -> bytes:
    """
    Construct a minimal PDF containing an object stream whose header
    contains the supplied object number and offset.

    The resulting PDF is intentionally constructed at the byte level so
    malformed object-stream headers can be tested.
    """
    # Object-stream header:
    #
    #   <object-number> <offset>
    #
    # Note that an ObjStm header contains object-number/offset pairs, not
    # object-number/generation pairs. This is important when testing
    # _rebuild_xref_table().
    objstm_header = object_number + b" " + offset + b" "
    objstm_data = objstm_header + object_data

    objstm = (
        b"2 0 obj\n"
         b"<< /Type /ObjStm /N 1 /First "
        + str(len(objstm_header)).encode()
        + b" /Length "
        + str(len(objstm_data)).encode()
        + b" >>\n"
        + b"stream\n"
        + objstm_data
        + b"\nendstream\n"
        + b"endobj\n"
    )

    # A normal indirect object, so PdfReader has something to resolve
    # while rebuilding the xref table.
    catalog = b"1 0 obj\n<< /Type /Catalog >>\nendobj\n"

    header = b"%PDF-1.5\n%\xe2\xe3\xcf\xd3\n"
    body = header + catalog + objstm

    # Calculate offsets.
    catalog_offset = len(header)
    objstm_offset = catalog_offset + len(catalog)

    xref_offset = len(body)

    xref = (
        b"xref\n"
        b"0 3\n"
        b"0000000000 65535 f \n"
        + f"{catalog_offset:010d} 00000 n \n".encode()
        + f"{objstm_offset:010d} 00000 n \n".encode()
    )

    trailer = (
        b"trailer\n"
        b"<< /Size 3 /Root 1 0 R >>\n"
        b"startxref\n"
        + str(xref_offset).encode()
        + b"\n%%EOF\n"
    )

    return body + xref + trailer


def test_rebuild_xref_table__object_stream__long_object_number():
    object_number = b"1" * IndirectObject._MAXIMUM_PART_LENGTH
    pdf = make_pdf_with_object_stream(
        object_number=object_number,
    )
    reader = PdfReader(BytesIO(pdf), strict=True)
    reader._rebuild_xref_table(BytesIO(pdf))
    assert reader.xref_objStm == {
        int(object_number.decode()): (2, 0)
    }

    object_number = b"1" * (IndirectObject._MAXIMUM_PART_LENGTH + 1)
    pdf = make_pdf_with_object_stream(
        object_number=object_number,
    )
    reader = PdfReader(BytesIO(pdf), strict=True)
    with pytest.raises(
        LimitReachedError,
        match=rf"Token exceeds maximum length of {IndirectObject._MAXIMUM_PART_LENGTH} bytes",
    ):
        reader._rebuild_xref_table(BytesIO(pdf))


def test_rebuild_xref_table__object_stream__long_offset():
    offset = b"1" * IndirectObject._MAXIMUM_PART_LENGTH
    pdf = make_pdf_with_object_stream(
        object_number=b"1",
        offset=offset,
    )
    reader = PdfReader(BytesIO(pdf), strict=True)
    reader._rebuild_xref_table(BytesIO(pdf))
    assert reader.xref_objStm == {
        1: (2, int(offset.decode()))
    }

    offset = b"1" * (IndirectObject._MAXIMUM_PART_LENGTH + 1)
    pdf = make_pdf_with_object_stream(
        object_number=b"1",
        offset=offset,
    )
    reader = PdfReader(BytesIO(pdf), strict=True)
    with pytest.raises(
        LimitReachedError,
        match=rf"Token exceeds maximum length of {IndirectObject._MAXIMUM_PART_LENGTH} bytes",
    ):
        reader._rebuild_xref_table(BytesIO(pdf))


@pytest.mark.parametrize(
    ("xref_obj_stm", "root_object", "expected_message"),
    [
        (
            {
                5: 5,
            },
            5,
            r"^Circular object-stream reference detected: 5 -> 5$",
        ),
        (
            {
                5: 6,
                6: 5,
            },
            5,
            r"^Circular object-stream reference detected: 5 -> 6 -> 5$",
        ),
        (
            {
                5: 6,
                6: 7,
                7: 5,
            },
            5,
            r"^Circular object-stream reference detected: 5 -> 6 -> 7 -> 5$",
        ),
        (
            {
                5: 6,
                6: 7,
                7: 8,
                8: 9,
                9: 5,
            },
            5,
            r"^Circular object-stream reference detected: 5 -> 6 -> 7 -> 8 -> 9 -> 5$",
        ),
    ],
    ids=["direct", "intermediate-1", "intermediate-2", "intermediate-4"]
)
def test_get_object_from_stream__circular_reference(
        xref_obj_stm: dict[int, int],
        root_object: int,
        expected_message: str,
) -> None:
    def xref_entry(kind: int, field2: int, field3: int) -> bytes:
        """Encode one entry for /W [1 4 2]."""
        return (
            bytes([kind])
            + field2.to_bytes(4, "big")
            + field3.to_bytes(2, "big")
        )

    # Objects needed by the xref stream:
    #
    #   0 = free
    #   1..4 = free
    #   5..N = compressed objects
    #   N+1 = actual xref stream
    #
    # The xref stream itself is object `xref_object`.
    max_object = max(*xref_obj_stm, *xref_obj_stm.values())
    xref_object = max_object + 1
    size = xref_object + 1

    header = b"%PDF-1.5\n%\xe2\xe3\xcf\xd3\n"
    xref_offset = len(header)

    entries = [
        # object 0: free
        xref_entry(0, 0, 65535),
    ]

    # objects 1 .. xref_object - 1
    for object_id in range(1, xref_object):
        if object_id in xref_obj_stm:
            # TYPE 2:
            #
            # field2 = object-stream number
            # field3 = index within that object stream
            entries.append(
                xref_entry(2, xref_obj_stm[object_id], 0)
            )
        else:
            entries.append(xref_entry(0, 0, 0))

    # xref stream itself: TYPE 1
    entries.append(xref_entry(1, xref_offset, 0))

    entries = b"".join(entries)

    dictionary = (
        f"{xref_object} 0 obj\n".encode("ascii")
        + b"<<\n"
        + b"/Type /XRef\n"
        + f"/Size {size}\n".encode("ascii")
        + b"/W [1 4 2]\n"
        + f"/Index [0 {size}]\n".encode("ascii")
        + f"/Root {root_object} 0 R\n".encode("ascii")
        + b"/Length "
        + str(len(entries)).encode("ascii")
        + b"\n"
        + b">>\n"
        + b"stream\n"
    )

    data = (
        header
        + dictionary
        + entries
        + b"endstream\n"
        + b"endobj\n"
        + b"startxref\n"
        + str(xref_offset).encode("ascii")
        + b"\n"
        + b"%%EOF\n"
    )

    reader = PdfReader(BytesIO(data))
    with pytest.raises(expected_exception=PdfReadError, match=expected_message):
        _ = list(reader.pages)


def test_get_object_from_stream__read_object_raises_and_warns(caplog):
    reader = PdfReader(RESOURCE_ROOT / "crazyones.pdf")
    reader.strict = False
    reader._object_stream_resolution_stack = []
    reader.xref_objStm = {1: (5, 0)}

    # Object stream containing one object: object 1 at offset 0.
    obj_stm = StreamObject()
    obj_stm[NameObject("/Type")] = NameObject("/ObjStm")
    obj_stm[NameObject("/N")] = NumberObject(1)
    obj_stm[NameObject("/First")] = NumberObject(0)
    obj_stm.set_data(b"1 0")

    cached = {}

    def cache_indirect_object(generation: int, idnum: int, obj: PdfObject) -> None:
        cached[(generation, idnum)] = obj

    exc = PdfStreamError("malformed stream")
    with mock.patch.object(reader, "get_object", return_value=obj_stm), \
            mock.patch.object(reader, "cache_get_indirect_object", return_value=None), \
            mock.patch.object(reader, "cache_indirect_object", side_effect=cache_indirect_object), \
            mock.patch("pypdf._reader.read_object", side_effect=lambda *_: (_ for _ in ()).throw(exc)):
        result = reader._get_object_from_stream(IndirectObject(1, 0, reader))

    assert isinstance(result, NullObject)
    assert cached[(0, 1)] is result
    assert "Invalid stream (index 0) within object 1 0: malformed stream" in caplog.text
    assert reader._object_stream_resolution_stack == []


@pytest.mark.timeout(5)
def test_read_standard_xref_table__end_of_file():
    body = b"%PDF-1.0\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n2 0 obj<</Type/Pages/Kids[]/Count 0>>endobj\n"
    tail = b"\nstartxref\n%d\n%%%%EOF" % len(body)  # 19 bytes, starts with LF
    data = body + b"xref\n0 3\n0000000000 65535 f \n" + tail

    with pytest.raises(expected_exception=PdfReadError, match=r"^Unexpected EOF in Xref table\.$"):
        PdfReader(BytesIO(data))


def _build_objstm_pdf(n_value, first_value=b"4") -> bytes:
    """One page in an object stream (obj 4); xref is a stream (obj 5).

    n_value and first_value are raw header entries (None = omitted).
    """
    objects = {
        1: b"<< /Type /Catalog /Pages 2 0 R >>",
        2: b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
    }
    inner = b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] >>"
    header = b"3 0 "
    n_entry = b"" if n_value is None else b" /N " + n_value
    first_entry = b"" if first_value is None else b" /First " + first_value
    stream_data = header + inner
    head4 = b"<< /Type /ObjStm" + n_entry + first_entry + b" /Length %d >>\nstream\n"
    objects[4] = head4 % len(stream_data) + stream_data + b"\nendstream"
    out = bytearray(b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n")
    offsets = {}
    for num in sorted(objects):
        offsets[num] = len(out)
        out += b"%d 0 obj\n" % num + objects[num] + b"\nendobj\n"
    xref_offset = len(out)
    entries = bytearray()
    entries += bytes([0]) + (0).to_bytes(4, "big") + (65535).to_bytes(2, "big")
    for num in (1, 2):
        entries += bytes([1]) + offsets[num].to_bytes(4, "big") + (0).to_bytes(2, "big")
    entries += bytes([2]) + (4).to_bytes(4, "big") + (0).to_bytes(2, "big")
    entries += bytes([1]) + offsets[4].to_bytes(4, "big") + (0).to_bytes(2, "big")
    entries += bytes([1]) + xref_offset.to_bytes(4, "big") + (0).to_bytes(2, "big")
    objects[5] = (
        b"<< /Type /XRef /Size 6 /Root 1 0 R /W [1 4 2] /Index [0 6] "
        b"/Length %d >>\nstream\n" % len(entries) + bytes(entries) + b"\nendstream"
    )
    out += b"5 0 obj\n" + objects[5] + b"\nendobj\n"
    out += b"startxref\n%d\n%%%%EOF\n" % xref_offset
    return bytes(out)


def test_issue4215__valid_objstm_still_resolves():
    page = PdfReader(BytesIO(_build_objstm_pdf(b"1"))).pages[0]
    assert page is not None


@pytest.mark.parametrize("n_value", [b"/Foo", b"<< /a 1 >>", b"[1 2]", None])
def test_issue4215__malformed_n_raises_pdfreaderror(n_value):
    with pytest.raises(PdfReadError, match="Invalid /ObjStm header"):
        PdfReader(BytesIO(_build_objstm_pdf(n_value))).pages[0]


@pytest.mark.parametrize("first_value", [b"/Foo", None])
def test_issue4215__malformed_first_raises_pdfreaderror(first_value):
    with pytest.raises(PdfReadError, match="Invalid /ObjStm header"):
        PdfReader(BytesIO(_build_objstm_pdf(b"1", first_value))).pages[0]


@pytest.mark.timeout(5)  # Previously: About 25 seconds.
def test_get_object__speed__repeated_invalid_lookups_for_same_object() -> None:
    reader = PdfReader(RESOURCE_ROOT / "crazyones.pdf")
    for _ in range(30_000):
        assert reader.get_object(9999) is None


@pytest.mark.slow
@pytest.mark.timeout(15)  # Previously: About 25 seconds.
def test_read_standard_xref_table__speed__caching() -> None:
    entries = 80_000
    body = bytearray(b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n")
    body += b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
    body += b"2 0 obj\n<< /Type /Pages /Kids [] /Count 0 >>\nendobj\n"
    xref_off = len(body)
    body += b"xref\n"
    body += b"0 %d\n" % entries
    body += b"x" * 20 * entries
    body += b"trailer\n<< /Root 1 0 R /Size 3 >>\nstartxref\n%d\n%%%%EOF\n" % xref_off

    reader = PdfReader(BytesIO(body))
    _ = len(reader.pages)


def _generate_pdf15_xref_stream_pdf_file(
        size: int, encoded: bytes, index: str | None = None, prev: bool = False
) -> bytes:
    pdf = bytearray(b"%PDF-1.7\n")
    pdf += b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
    pdf += b"2 0 obj\n<< /Type /Pages /Kids [] /Count 0 >>\nendobj\n"

    prev_offset = len(pdf) if prev else None
    if prev:
        pdf += (
            f"3 0 obj\n<< /Type /XRef /Size 12 /Index [10 2] /W [1 0 0] /Root 1 0 R /Filter /FlateDecode "
            f"/Length {len(encoded)} >>\nstream\n"
        ).encode()
        pdf += encoded + b"\nendstream\nendobj\n"

    startxref = len(pdf)
    index_entry = f"/Index {index} " if index is not None else ""
    prev_entry = f"/Prev {prev_offset} " if prev_offset is not None else ""

    pdf += (
        f"3 0 obj\n<< /Type /XRef /Size {size} {index_entry}/W [1 0 0] /Root 1 0 R "
        f"{prev_entry}/Filter /FlateDecode /Length {len(encoded)} >>\nstream\n"
    ).encode()
    pdf += encoded + b"\nendstream\nendobj\n"
    pdf += f"startxref\n{startxref}\n%%EOF\n".encode()
    return pdf


@pytest.mark.timeout(10)
@pytest.mark.parametrize("strict", ["True", "False"])
def test_read_pdf15_xref_stream__entry_limit(strict: bool, caplog):
    encoded = FlateDecode.encode(b"\x02" * 10)
    pdf = _generate_pdf15_xref_stream_pdf_file(size=10, encoded=encoded)

    with pytest.raises(
            PdfReadError,
            match=r"^Trailer cannot be read: Maximum XRef stream entry limit reached: 10 > 3\.$"
    ):
        _ = PdfReader(BytesIO(pdf), strict=strict, xref_stream_maximum_entries=3)
    assert caplog.messages == []


@pytest.mark.timeout(10)
def test_read_pdf15_xref_stream__entry_limit__prev(caplog):
    encoded = FlateDecode.encode(b"\x02\x02")
    pdf = _generate_pdf15_xref_stream_pdf_file(size=22, encoded=encoded, index="[20 2]", prev=True)
    reader = PdfReader(BytesIO(pdf), xref_stream_maximum_entries=3)

    assert list(reader.xref_objStm) == [20, 21]
    assert "Previous trailer cannot be read: ('Maximum XRef stream entry limit reached: 4 > 3.',)" in caplog.messages


@pytest.mark.timeout(10)
def test_read_pdf15_xref_stream__negative_count(caplog):
    encoded = FlateDecode.encode(b"\x02" * 2)
    pdf = _generate_pdf15_xref_stream_pdf_file(size=12, encoded=encoded, index="[0 -5 10 2]")

    with pytest.raises(PdfReadError, match=r"^Trailer cannot be read: Negative XRef count -5\.$"):
        _ = PdfReader(BytesIO(pdf), strict=True)
    assert caplog.messages == []

    reader = PdfReader(BytesIO(pdf), strict=False)
    assert list(reader.xref_objStm) == [10, 11]
    assert caplog.messages == ["Negative XRef count -5, using 0."]


def test_process_xref_stream__xrefstm():
    """An /XRefStm entry in a cross-reference stream dictionary is followed."""
    pdf = bytearray(b"%PDF-1.5\n")
    offset_catalog = len(pdf)
    pdf += b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
    offset_pages = len(pdf)
    pdf += b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n"
    offset_page = len(pdf)
    pdf += b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 72 72] >>\nendobj\n"

    # The page is only listed in the cross-reference stream referenced by /XRefStm.
    offset_xrefstm = len(pdf)
    entries = b"\x01" + offset_page.to_bytes(2, "big")
    pdf += b"4 0 obj\n<< /Type /XRef /Size 4 /Index [3 1] /W [1 2 0] /Length %d >>\nstream\n" % len(entries)
    pdf += entries + b"\nendstream\nendobj\n"

    startxref = len(pdf)
    entries = b"\x00\x00\x00"
    entries += b"\x01" + offset_catalog.to_bytes(2, "big")
    entries += b"\x01" + offset_pages.to_bytes(2, "big")
    pdf += (
        b"5 0 obj\n<< /Type /XRef /Size 6 /Index [0 3] /W [1 2 0] /Root 1 0 R /XRefStm %d /Length %d >>\nstream\n"
    ) % (offset_xrefstm, len(entries))
    pdf += entries + b"\nendstream\nendobj\n"
    pdf += b"startxref\n%d\n%%%%EOF\n" % startxref

    reader = PdfReader(BytesIO(pdf), strict=True)

    assert reader.xref[0] == {1: offset_catalog, 2: offset_pages, 3: offset_page}
    assert len(reader.pages) == 1
    assert reader.pages[0].mediabox == [0, 0, 72, 72]


def test_read_standard_xref_table__end_of_file__trailer() -> None:
    data = b"%PDF-1.4\nstartxref\n28\n%%EOF\nxref\n1 0\naaa"

    with pytest.raises(PdfReadError, match=r"^Xref parsing stuck at position 33: b'aaa'$"):
        PdfReader(BytesIO(data))


def test_get_object_from_stream__duplicate_offsets() -> None:
    body_entries = 100
    n = 10
    entries = [
        b"<< /Type /Catalog"
        + b"".join(b" /K%d 0" % i for i in range(body_entries))
        + b" >>"
    ]
    offsets = [0] * n

    header = b"".join(b"%d %d " % (i + 3, offsets[i]) for i in range(n))
    decoded = header + b" ".join(entries)
    compressed = zlib.compress(decoded, 9)

    pdf = bytearray(b"%PDF-1.5\n%\xe2\xe3\xcf\xd3\n")
    offset_objstm = len(pdf)
    pdf += (
        b"1 0 obj\n"
        b"<< /Type /ObjStm /N %d /First %d "
        b"/Filter /FlateDecode /Length %d >>\nstream\n"

    ) % (n, len(header), len(compressed))
    pdf += compressed + b"\nendstream\nendobj\n"

    offset_xref = len(pdf)
    size = n + 3
    xref = bytearray()

    def add_entry(kind: int, field2: int, field3: int) -> None:
        xref.extend(bytes([kind]))
        xref.extend(field2.to_bytes(4, "big"))
        xref.extend(field3.to_bytes(2, "big"))

    add_entry(0, 0, 65535)
    add_entry(1, offset_objstm, 0)
    add_entry(1, offset_xref, 0)
    for i in range(n):
        # Type 2: compressed object in ObjStm object 1.
        add_entry(2, 1, i)

    pdf += (
        b"2 0 obj\n"
        b"<< /Type /XRef /Size %d /Root 3 0 R /W [1 4 2] "
        b"/Length %d >>\nstream\n"
    ) % (size, len(xref))
    pdf += xref + b"\nendstream\nendobj\n"
    pdf += b"startxref\n%d\n%%%%EOF\n" % offset_xref

    reader = PdfReader(BytesIO(pdf), strict=False)

    with pytest.raises(PdfReadError, match=r"^Invalid offset 0 in object stream 1\.$"):
        _ = reader.root_object


@pytest.mark.timeout(5)
def test_read_pdf15_xref_stream__decoded_data_not_retained():
    pdf = bytearray(b"%PDF-1.7\n")
    pdf += b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
    pdf += b"2 0 obj\n<< /Type /Pages /Kids [] /Count 0 >>\nendobj\n"
    encoded = FlateDecode.encode(b"\x02" + b"\x00" * 1000)
    prev_offset = None
    for object_number in range(10, 15):
        offset = len(pdf)
        prev_entry = f"/Prev {prev_offset} " if prev_offset is not None else ""
        pdf += (
            f"{object_number} 0 obj\n<< /Type /XRef /Size {object_number + 1} /Index [{object_number} 1] "
            f"/W [1 0 0] /Root 1 0 R {prev_entry}/Filter /FlateDecode /Length {len(encoded)} >>\nstream\n"
        ).encode()
        pdf += encoded + b"\nendstream\nendobj\n"
        prev_offset = offset
    pdf += f"startxref\n{prev_offset}\n%%EOF\n".encode()

    reader = PdfReader(BytesIO(pdf))
    xref_streams = [
        obj for obj in reader.resolved_objects.values()
        if isinstance(obj, StreamObject) and obj.get("/Type") == "/XRef"
    ]

    assert len(xref_streams) == 5
    assert all(stream.decoded_self is None for stream in xref_streams)
    assert sorted(reader.xref_objStm) == [10, 11, 12, 13, 14]


def test_read_xref__hybrid_pdf__limit():
    pdf = bytearray(b"%PDF-1.5\n")

    # Cross-reference stream (object 1)
    xref_stream_offset = len(pdf)
    xref_stream_data = b"\x00\x00\xff\xff\x01\x00"
    pdf.extend(
        (
            b"1 0 obj\n"
            b"<< /Type /XRef"
            b" /Size 2"
            b" /W [1 1 1]"
            b" /Index [0 2]"
            b" /Length 6"
            b" >>\n"
            b"stream\n"
        ) + xref_stream_data
        + b"\nendstream\n"
        + b"endobj\n"
    )

    # Traditional cross-reference table
    xref_offset = len(pdf)
    pdf.extend(
        (
            "xref\n"
            "0 2\n"
            "0000000000 65535 f \n"
            f"{xref_stream_offset:010d} 00000 n \n"
            "trailer\n"
            f"<< /Size 2 /Root 2 0 R /XRefStm {xref_stream_offset} >>\n"
            "startxref\n"
            f"{xref_offset}\n"
            "%%EOF\n"
        ).encode("ascii")
    )

    with pytest.raises(
            expected_exception=LimitReachedError, match=r"^Maximum XRef stream entry limit reached: 2 > 1\.$"
    ):
        PdfReader(BytesIO(pdf), xref_stream_maximum_entries=1)


def test_read_xref__w_too_short() -> None:
    entries = b"\x00\x00\x01\x0a"
    pdf = (
        b"%PDF-1.5\n"
        b"1 0 obj<< /Type /Catalog /Pages 2 0 R >>endobj\n"
        b"2 0 obj<< /Type /Pages /Kids [3 0 R] /Count 1 >>endobj\n"
        b"3 0 obj<< /Type /Page /Parent 2 0 R /MediaBox [0 0 3 3] >>endobj\n"
    )
    pdf += (
        b"4 0 obj\n<< /Type /XRef /Size 5 /Root 1 0 R /W [1 1] /Length 4 >>\nstream\n"
        + entries
        + b"\nendstream\nendobj\n"
    )
    pdf += b"startxref\n%d\n%%%%EOF\n" % pdf.find(b"4 0 obj")
    with pytest.raises(
        PdfReadError,
        match=r"^Trailer cannot be read: XRef stream /W must have at least 3 entries, got \[1, 1\]\.$",
    ):
        PdfReader(BytesIO(pdf), strict=False)


def test_read_xref__negative_xref_stm_is_ignored(caplog: pytest.LogCaptureFixture) -> None:
    pdf = bytearray(b"%PDF-1.5\n")
    objects = [
        b"1 0 obj<< /Type /Catalog /Pages 2 0 R >>endobj\n",
        b"2 0 obj<< /Type /Pages /Kids [3 0 R] /Count 1 >>endobj\n",
        b"3 0 obj<< /Type /Page /Parent 2 0 R /MediaBox [0 0 3 3] >>endobj\n",
    ]
    offsets = []
    for obj in objects:
        offsets.append(len(pdf))
        pdf.extend(obj)
    xref = len(pdf)
    pdf.extend(b"xref\n0 4\n")
    pdf.extend(b"0000000000 65535 f \n")
    for offset in offsets:
        pdf.extend(b"%010d 00000 n \n" % offset)
    pdf.extend(b"trailer\n<< /Size 4 /Root 1 0 R /XRefStm -5 >>\n")
    pdf.extend(b"startxref\n%d\n%%%%EOF\n" % xref)

    reader = PdfReader(BytesIO(pdf), strict=False)
    assert len(reader.pages) == 1
    assert caplog.messages == [
        "XRef object at -5 can not be read, some object may be missing"
    ]


def _build_pdf_with_resources_in_objstm(objstm_num: int) -> bytes:
    """
    One page whose /Resources (object 4) is, according to the xref stream,
    stored in object stream ``objstm_num``.

    Pointing ``objstm_num`` at a number that is not in the file simulates a
    missing object stream; pointing it at object 5 (the xref stream, whose
    /Type is /XRef) simulates a stream that is not an object stream.
    """
    pdf = bytearray(b"%PDF-1.5\n")
    offsets = {}
    for num, body in (
        (1, b"<< /Type /Catalog /Pages 2 0 R >>"),
        (2, b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>"),
        (3, b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources 4 0 R >>"),
    ):
        offsets[num] = len(pdf)
        pdf += b"%d 0 obj\n" % num + body + b"\nendobj\n"
    xref_offset = len(pdf)
    rows = [
        (0, 0, 0xFFFF),
        (1, offsets[1], 0),
        (1, offsets[2], 0),
        (1, offsets[3], 0),
        (2, objstm_num, 0),
        (1, xref_offset, 0),
    ]
    data = b"".join(struct.pack(">BIH", *row) for row in rows)
    pdf += (
        b"5 0 obj\n<< /Type /XRef /Size 6 /W [1 4 2] /Root 1 0 R /Length %d >>\nstream\n"
        % len(data)
    )
    pdf += data + b"\nendstream\nendobj\n"
    pdf += b"startxref\n%d\n%%%%EOF\n" % xref_offset
    return bytes(pdf)


@pytest.mark.parametrize(
    ("objstm_num", "strict_message"),
    [
        pytest.param(9, r"^Could not find object\.$", id="missing-object-stream"),
        pytest.param(
            5,
            r"^Object stream 5 referenced by object 4 is missing or is not an object stream\.$",
            id="not-an-object-stream",
        ),
    ],
)
def test_get_object_from_stream__invalid_object_stream(objstm_num, strict_message, caplog):
    """An object stream that is missing or is not an /ObjStm does not leak a TypeError or AssertionError."""
    data = _build_pdf_with_resources_in_objstm(objstm_num)

    reader = PdfReader(BytesIO(data))
    writer = PdfWriter()
    writer.add_page(reader.pages[0])
    writer.write(BytesIO())
    assert isinstance(reader.get_object(4), NullObject)
    assert (
        f"Object stream {objstm_num} referenced by object 4 is missing or is not "
        "an object stream; ignoring it."
    ) in caplog.text

    reader = PdfReader(BytesIO(data), strict=True)
    with pytest.raises(PdfReadError, match=strict_message):
        reader.get_object(4)


@pytest.mark.enable_socket
def test_read_xref__unreadable_xref_stm(caplog: pytest.LogCaptureFixture) -> None:
    """
    A trailer whose /XRefStm points to an unreadable cross-reference stream is read with a warning.

    The stream at offset 1008 has a damaged /Length key.
    ISO 32000-2:2020, 7.5.8.4, Table 19: /XRefStm is the offset of a cross-reference
    stream in a hybrid-reference file.
    """
    url = "https://github.com/py-pdf/pypdf/files/5536984/test.pdf"
    name = "pypdf-5536984.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)), strict=True)
    assert len(reader.pages) == 5
    assert "XRef object at 1008 can not be read, some object may be missing" in caplog.messages


def test_read_xref__invalid_subsection_header(caplog: pytest.LogCaptureFixture) -> None:
    """
    A xref subsection header that does not start with an object number raises a
    PdfReadError in strict mode and is repaired by rebuilding the xref table
    with a warning in non-strict mode.
    """
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    buffer = BytesIO()
    writer.write(buffer)
    # The xref subsection header "0 N" with its first number replaced by a name.
    broken = buffer.getvalue().replace(b"xref\n0 ", b"xref\n/0 ", 1)

    with pytest.raises(
        PdfReadError,
        match=r"^Invalid xref subsection header: expected an object number, got '/0'$",
    ):
        PdfReader(BytesIO(broken), strict=True)

    reader = PdfReader(BytesIO(broken), strict=False)
    assert len(reader.pages) == 1
    assert (
        "Invalid xref subsection header: expected an object number, got /0. "
        "Rebuilding xref table."
    ) in caplog.messages


@pytest.mark.samples
def test_read_xref__prev_pointing_to_nowhere() -> None:
    """
    A /Prev offset that points to no cross-reference table raises a PdfReadError in strict mode.

    The /Prev offset 2815238 points into the middle of an object.
    ISO 32000-2:2020, 7.5.5, Table 15: /Prev is the offset of the previous cross-reference section.
    """
    with pytest.raises(PdfReadError, match=r"^Could not find xref table at specified location$"):
        PdfReader(SAMPLE_ROOT / "017-unreadable-meta-data" / "unreadablemetadata.pdf", strict=True)


@pytest.mark.enable_socket
def test_get_object__expected_object_not_found_with_non_zero_indexed_xref(caplog: pytest.LogCaptureFixture) -> None:
    """
    An object whose cross-reference entry points to another object raises a PdfReadError in strict mode.

    The cross-reference table starts at object 1 instead of 0, and object 8 is not found.
    ISO 32000-2:2020, 7.5.4: the first subsection starts with object number 0.
    """
    url = "https://github.com/py-pdf/pypdf/files/14628314/iss2516.pdf"
    name = "iss2516.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)), strict=True)
    assert caplog.messages == ["Xref table not zero-indexed. ID numbers for objects will be corrected."]
    with pytest.raises(
        PdfReadError,
        match=(
            r"^Expected object ID \(8 0\) does not match actual \(-1 -1\); "
            r"xref table not zero-indexed\.$"
        ),
    ):
        reader.get_object(8)


def test_decrypt__not_encrypted() -> None:
    """
    Decrypting a document that is not encrypted raises a PdfReadError.

    ISO 32000-2:2020, 7.6.2: without an /Encrypt entry in the trailer, the document is not encrypted.
    """
    reader = PdfReader(RESOURCE_ROOT / "crazyones.pdf")
    with pytest.raises(PdfReadError, match=r"^Not encrypted file$"):
        reader.decrypt("password")


@pytest.mark.xfail(
    reason="An object that a newer cross-reference section marks as free is read from an older section.",
    strict=True,
)
@pytest.mark.enable_socket
def test_get_object__object_deleted_in_incremental_update() -> None:
    """
    An object deleted by an incremental update is read as the null object.

    The stamp annotation 17 is marked free by a later update of the file, and no object refers to it any more.
    ISO 32000-2:2020, 7.5.6: an incremental update deletes an object by marking it free.
    """
    url = "https://github.com/py-pdf/pypdf/files/10671366/graph_letter.pdf"
    name = "graph_letter.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    assert reader.get_object(17) == NullObject()


def test_rebuild_xref_table__maximum_entries() -> None:
    """Rebuilding a broken xref must honor the discovered-object budget."""
    objects = {
        1: b"<< /Type /Catalog /Pages 2 0 R >>",
        2: b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        3: b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 72 72] >>",
        4: b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 72 72] >>",
        5: b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 72 72] >>",
    }
    pdf_data = bytearray(b"%PDF-1.7\n")
    for number, obj in objects.items():
        pdf_data += b"%d 0 obj\n" % number + obj + b"\nendobj\n"
    pdf_data += b"startxref\n0\n%%%%EOF\n"

    writer = PdfWriter()
    writer.add_blank_page(72, 72)
    valid = BytesIO()
    writer.write(valid)
    reader = PdfReader(BytesIO(valid.getvalue()), xref_rebuild_maximum_entries=2)
    with pytest.raises(
        LimitReachedError,
        match=r"^Maximum xref rebuild entry limit exceeded: 3 > 2\.$",
    ):
        reader._rebuild_xref_table(BytesIO(bytes(pdf_data)))


def test_rebuild_xref_table__maximum_input_length() -> None:
    """Rebuilding must refuse oversized inputs before loading the whole file."""
    writer = PdfWriter()
    writer.add_blank_page(72, 72)
    valid = BytesIO()
    writer.write(valid)
    reader = PdfReader(BytesIO(valid.getvalue()))

    oversized = b"%PDF-1.7\n" + (b"%xxxxxxxx\n" * 5) + b"startxref\n0\n%%%%EOF\n"
    assert len(oversized) > 10
    with apply_configuration(maximum_declared_stream_length=10), pytest.raises(
        LimitReachedError,
        match=rf"^Maximum xref rebuild input length exceeded: {len(oversized)} > 10\.$",
    ):
        reader._rebuild_xref_table(BytesIO(oversized))


def test_rebuild_xref_table__maximum_entries_from_objstm() -> None:
    """ObjStm members must also consume the xref rebuild entry budget."""
    # Two top-level objects stay under the budget; the first ObjStm member
    # pushes entry_count over the limit during the second recovery pass.
    payload = b"10 0\n<< /Type /Page >>"
    objstm = (
        b"<< /Type /ObjStm /N 1 /First 4 /Length %d >>\nstream\n%s\nendstream"
        % (len(payload), payload)
    )
    pdf_data = bytearray(b"%PDF-1.7\n")
    pdf_data += b"1 0 obj\n<< /Type /Catalog >>\nendobj\n"
    pdf_data += b"2 0 obj\n" + objstm + b"\nendobj\n"
    pdf_data += b"startxref\n0\n%%%%EOF\n"

    writer = PdfWriter()
    writer.add_blank_page(72, 72)
    valid = BytesIO()
    writer.write(valid)
    reader = PdfReader(BytesIO(valid.getvalue()), xref_rebuild_maximum_entries=2)
    with pytest.raises(
        LimitReachedError,
        match=r"^Maximum xref rebuild entry limit exceeded: 3 > 2\.$",
    ):
        reader._rebuild_xref_table(BytesIO(bytes(pdf_data)))



def test_reader_does_not_copy_the_stream() -> None:
    """This test is a regression test for issue #4369."""
    # tracemalloc is not available on PyPy (its `_tracemalloc` C module is
    # missing), so this test is skipped there.
    tracemalloc = pytest.importorskip("tracemalloc", reason="Requires tracemalloc")
    writer = PdfWriter()
    writer.add_blank_page(100, 100)
    # Pad well past PdfReader's ~3 KB fixed overhead so a full-stream copy stands out.
    writer.add_metadata({"/Padding": "x" * 100_000})
    buffer = BytesIO()
    writer.write(buffer)
    data = buffer.getvalue()

    # Trigger any one-time lazy imports before starting tracemalloc.
    PdfReader(BytesIO(data))

    stream = BytesIO(data)
    tracemalloc.start()
    try:
        before, _ = tracemalloc.get_traced_memory()
        reader = PdfReader(stream)
        after, _ = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert len(reader.pages) == 1
    # Without copying, retained memory is a few KB; a getbuffer() copy retains >= len(data),
    # so len(data) // 2 cleanly separates normal overhead from a copied stream.
    assert after - before < len(data) // 2
