"""Test the pypdf._doc_common module."""
import itertools
import re
import shutil
import subprocess
import sys
import time
from io import BytesIO
from operator import itemgetter
from pathlib import Path
from typing import cast
from unittest import mock

import pytest

from pypdf import PdfReader, PdfWriter, apply_configuration
from pypdf.errors import DeprecationError, LimitReachedError, PdfReadError
from pypdf.filters import FlateDecode
from pypdf.generic import (
    ArrayObject,
    ContentStream,
    DecodedStreamObject,
    Destination,
    DictionaryObject,
    EmbeddedFile,
    EncodedStreamObject,
    Fit,
    IndirectObject,
    NameObject,
    NullObject,
    NumberObject,
    PdfObject,
    RectangleObject,
    TextStringObject,
    TreeObject,
    ViewerPreferences,
)
from tests import RESOURCE_ROOT, SAMPLE_ROOT, get_data_from_url

PDFATTACH_BINARY = shutil.which("pdfattach")


@pytest.mark.skipif(PDFATTACH_BINARY is None, reason="Requires poppler-utils")
def test_attachments(tmpdir):
    tmpdir = Path(tmpdir)

    # No attachments.
    clean_path = SAMPLE_ROOT / "002-trivial-libre-office-writer" / "002-trivial-libre-office-writer.pdf"
    with PdfReader(clean_path) as pdf:
        assert pdf.attachments == {}
        assert list(pdf.attachment_list) == []

    # UF = name.
    attached_path = tmpdir / "attached.pdf"
    file_path = tmpdir / "test.txt"
    file_path.write_bytes(b"Hello World\n")
    subprocess.run([PDFATTACH_BINARY, clean_path, file_path, attached_path])  # noqa: S603
    with PdfReader(attached_path) as pdf:
        assert list(pdf.attachments.keys()) == ["test.txt"]
        assert pdf.attachments["test.txt"] == [b"Hello World\n"]
        assert [(x.name, x.content) for x in pdf.attachment_list] == [("test.txt", b"Hello World\n")]
        assert next(pdf.attachment_list).alternative_name == "test.txt"

    # UF != name.
    different_path = tmpdir / "different.pdf"
    different_path.write_bytes(re.sub(rb" /UF [^/]+ /", b" /UF(my-file.txt) /", attached_path.read_bytes()))
    with PdfReader(different_path) as pdf:
        assert list(pdf.attachments.keys()) == ["test.txt", "my-file.txt"]
        assert pdf.attachments["test.txt"] == [b"Hello World\n"]
        assert pdf.attachments["my-file.txt"] == [b"Hello World\n"]
        assert [(x.name, x.content) for x in pdf.attachment_list] == [("test.txt", b"Hello World\n")]
        assert next(pdf.attachment_list).alternative_name == "my-file.txt"

    # Only name.
    no_f_path = tmpdir / "no-f.pdf"
    no_f_path.write_bytes(re.sub(rb" /UF [^/]+ /", b" /", attached_path.read_bytes()))
    with PdfReader(no_f_path) as pdf:
        assert list(pdf.attachments.keys()) == ["test.txt"]
        assert pdf.attachments["test.txt"] == [b"Hello World\n"]
        assert [(x.name, x.content) for x in pdf.attachment_list] == [("test.txt", b"Hello World\n")]
        assert next(pdf.attachment_list).alternative_name is None

    # UF and F.
    uf_f_path = tmpdir / "uf-f.pdf"
    uf_f_path.write_bytes(attached_path.read_bytes().replace(b" /UF ", b"/F(file.txt) /UF "))
    with PdfReader(uf_f_path) as pdf:
        assert list(pdf.attachments.keys()) == ["test.txt"]
        assert pdf.attachments["test.txt"] == [b"Hello World\n"]
        assert [(x.name, x.content) for x in pdf.attachment_list] == [("test.txt", b"Hello World\n")]
        assert next(pdf.attachment_list).alternative_name == "test.txt"

    # Only F.
    only_f_path = tmpdir / "f.pdf"
    only_f_path.write_bytes(attached_path.read_bytes().replace(b" /UF ", b" /F "))
    with PdfReader(only_f_path) as pdf:
        assert list(pdf.attachments.keys()) == ["test.txt"]
        assert pdf.attachments["test.txt"] == [b"Hello World\n"]
        assert [(x.name, x.content) for x in pdf.attachment_list] == [("test.txt", b"Hello World\n")]
        assert next(pdf.attachment_list).alternative_name == "test.txt"


def test_get_attachments__same_attachment_more_than_twice():
    writer = PdfWriter()
    writer.add_blank_page(100, 100)
    for i in range(5):
        writer.add_attachment("test.txt", f"content{i}")
    assert writer.attachments["test.txt"] == [b"content0", b"content1", b"content2", b"content3", b"content4"]
    assert [(x.name, x.content) for x in writer.attachment_list] == [
        ("test.txt", b"content0"),
        ("test.txt", b"content1"),
        ("test.txt", b"content2"),
        ("test.txt", b"content3"),
        ("test.txt", b"content4"),
    ]


def test_get_attachments__alternative_name_is_none():
    writer = PdfWriter()
    attachment = EmbeddedFile(name="test.txt", pdf_object=writer.root_object)
    assert attachment.alternative_name is None
    with mock.patch(
            "pypdf._writer.PdfWriter.attachment_list",
            new_callable=mock.PropertyMock(return_value=[attachment])
    ), mock.patch(
            "pypdf.generic._files.EmbeddedFile._get_content",
            return_value=b"content"
    ):
        assert dict(writer.attachments) == {"test.txt": [b"content"]}


def test_get_attachments__list_queried_only_once_per_result():
    writer = PdfWriter()
    writer.add_blank_page(100, 100)
    for index in range(5):
        writer.add_attachment(f"test{index}.txt", f"content{index}")

    original_load = EmbeddedFile._load
    with mock.patch("pypdf.generic._files.EmbeddedFile._load", side_effect=original_load) as load_mock:
        for index, (name, content) in enumerate(writer.attachments.items()):
            assert name == f"test{index}.txt"
            assert content == [f"content{index}".encode()]
    load_mock.assert_called_once_with(writer.root_object, strict=False)


@pytest.mark.enable_socket
def test_byte_encoded_named_destinations():
    url = "https://github.com/user-attachments/files/19820164/pypdf_issue.pdf"
    name = "issue3261.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))

    page = reader.pages[0]
    for annotation in page.annotations:
        if annotation.get("/Subtype") == "/Link":
            action = annotation["/A"]
            if action["/S"] == "/GoTo":
                named_dest = action["/D"]
                assert str(named_dest) in reader.named_destinations
                assert TextStringObject(named_dest) in reader.named_destinations

    assert reader.named_destinations == {
        "Doc-Start": {
            "/Title": "Doc-Start",
            "/Page": page.indirect_reference,
            "/Type": "/XYZ",
            "/Left": 133.768,
            "/Top": 667.198,
            "/Zoom": NullObject()
        },
        "cite.dacÃ\xadk2025racerflightweightstaticdata": {
            "/Title": "cite.dacÃ\xadk2025racerflightweightstaticdata",
            "/Page": page.indirect_reference,
            "/Type": "/XYZ",
            "/Left": 133.768,
            "/Top": 614.424,
            "/Zoom": NullObject()
        },
        # This is the same as the previous entry, but with `str(name)` instead of the title.
        "楣整搮捡귃㉫㈰爵捡牥汦杩瑨敷杩瑨瑳瑡捩慤慴": {
            "/Left": 133.768,
            "/Page": page.indirect_reference,
            "/Title": "cite.dacÃ\xadk2025racerflightweightstaticdata",
            "/Top": 614.424,
            "/Type": "/XYZ",
            "/Zoom": NullObject()
        },
        "page.1": {
            "/Title": "page.1",
            "/Page": page.indirect_reference,
            "/Type": "/XYZ",
            "/Left": 132.768,
            "/Top": 705.06,
            "/Zoom": NullObject()
        },
        "section*.1": {
            "/Title": "section*.1",
            "/Page": page.indirect_reference,
            "/Type": "/XYZ",
            "/Left": 133.768,
            "/Top": 642.222,
            "/Zoom": NullObject()
        }
    }


def test_viewer_preferences__indirect_reference():
    input_path = RESOURCE_ROOT / "git.pdf"
    reader = PdfReader(input_path)
    assert (0, 24) not in reader.resolved_objects
    viewer_preferences = reader.viewer_preferences
    assert isinstance(viewer_preferences, ViewerPreferences)
    assert viewer_preferences == {"/DisplayDocTitle": True}
    assert (0, 24) in reader.resolved_objects
    assert id(viewer_preferences) == id(reader.viewer_preferences)
    assert id(viewer_preferences) == id(reader.resolved_objects[(0, 24)])


def test_build_destination__short_array():
    """A one-element array degrades to a null destination instead of raising on
    the unpacking; a valid array with extra fit args still builds.
    """
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)

    dest = writer._build_destination("title", ArrayObject([NumberObject(0)]))
    assert isinstance(dest["/Page"], NullObject)

    dest = writer._build_destination(
        "title", ArrayObject([NumberObject(0), NameObject("/FitR"), NumberObject(1), NumberObject(2)])
    )
    assert dest["/Type"] == "/FitR"


def test_build_destination__non_array():
    """A non-array destination degrades to a null destination rather than
    raising TypeError while unpacking.
    """
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)

    dest = writer._build_destination("title", NumberObject(5))
    assert isinstance(dest["/Page"], NullObject)


def test_named_destinations__non_array_value():
    """A bare number where a destination array is expected is skipped instead
    of crashing named_destinations with a TypeError.
    """
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    names = DictionaryObject()
    names[NameObject("/Names")] = ArrayObject(
        [TextStringObject("foo"), NumberObject(5)]
    )
    dests = DictionaryObject()
    dests[NameObject("/Dests")] = names
    writer.root_object[NameObject("/Names")] = dests

    stream = BytesIO()
    writer.write(stream)
    stream.seek(0)
    reader = PdfReader(stream)

    assert "foo" in reader.named_destinations


def _reader_with_button_field(field: DictionaryObject) -> PdfReader:
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    reference = writer._add_object(field)
    acroform = DictionaryObject()
    acroform[NameObject("/Fields")] = ArrayObject([reference])
    writer.root_object[NameObject("/AcroForm")] = writer._add_object(acroform)
    stream = BytesIO()
    writer.write(stream)
    stream.seek(0)
    return PdfReader(stream)


def test_build_field__checkbox_missing_normal_appearance():
    # A checkbox whose /AP is not a dictionary raises a clean PdfReadError
    # instead of an uncaught KeyError.
    field = DictionaryObject()
    field[NameObject("/T")] = TextStringObject("CheckBox")
    field[NameObject("/FT")] = NameObject("/Btn")
    field[NameObject("/AP")] = ArrayObject()
    with pytest.raises(PdfReadError, match="Expected appearance dictionary"):
        _reader_with_button_field(field).get_fields()

    # A checkbox whose /AP has no /N sub-dictionary raises likewise.
    field[NameObject("/AP")] = DictionaryObject()
    with pytest.raises(PdfReadError, match="Expected /N appearance dictionary"):
        _reader_with_button_field(field).get_fields()

    # A well-formed /AP /N still collects the appearance states.
    normal = DictionaryObject()
    normal[NameObject("/Yes")] = NumberObject(1)
    appearance = DictionaryObject()
    appearance[NameObject("/N")] = normal
    field[NameObject("/AP")] = appearance
    fields = _reader_with_button_field(field).get_fields()
    assert list(fields["CheckBox"]["/_States_"]) == ["/Yes", "/Off"]


def test_build_field__radio_kid_missing_appearance():
    # A radio kid lacking /AP raises a clean PdfReadError instead of a KeyError.
    field = DictionaryObject()
    field[NameObject("/T")] = TextStringObject("Radio")
    field[NameObject("/FT")] = NameObject("/Btn")
    field[NameObject("/Ff")] = NumberObject(1 << 15)
    field[NameObject("/Kids")] = ArrayObject([DictionaryObject()])
    with pytest.raises(PdfReadError, match="missing /AP"):
        _reader_with_button_field(field).get_fields()


@pytest.mark.enable_socket
def test_named_destinations__tree_is_null_object():
    url = "https://github.com/user-attachments/files/20885216/test.pdf"
    name = "issue3330.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))

    assert reader.named_destinations == {}


@pytest.mark.enable_socket
def test_outline__issue3462():
    url = "https://github.com/user-attachments/files/22293402/e371fffe0b_a7cccde95a.pdf"
    name = "issue3462.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))

    outline_flat = list(
        itertools.chain.from_iterable(
            entry if isinstance(entry, list) else [entry] for entry in reader.outline
        )
    )
    assert list(map(itemgetter("/Title"), outline_flat)) == [
        "AR 2021 - Daftar Isi",
        "Page 1",
        "Page 2",
        "Page 3",
        "Page 4",
        "Page 5",
        "AR 2021 Book 001 (Highlights - Ikhtisar Saham)",
        "Page 1",
        "Page 2",
        "Page 3",
        "Page 4",
        "Page 5",
        "AR 2021 Book 002 (Laporan Manajemen)",
        "Page 1",
        "Page 2",
        "Page 3",
        "Page 4",
        "Page 5",
        "Page 6",
        "Page 7",
        "Page 8",
        "Page 9",
        "AR 2021 Book 003-1 (Profil Perusahaan)",
        "Page 1",
        "Page 2",
        "Page 3",
        "Page 4",
        "Page 5",
        "Page 6",
        "Page 7",
        "Page 8",
        "Page 9",
        "Page 10",
        "Page 11",
        "Page 12",
        "Page 13",
        "Page 14",
        "Page 15",
        "Page 16",
        "Page 17",
        "Page 18",
        "Page 19",
        "Page 20",
        "Page 21",
        "Page 22",
        "Page 23",
        "Page 24",
        "Page 25",
        "Page 26",
        "Page 27",
        "Page 28",
        "Page 29",
        "Page 30",
        "Page 31",
        "Page 32",
        "Page 33",
        "Page 34",
        "Page 35",
        "Page 36",
        "Page 37",
        "Page 38",
        "Page 39",
        "Page 40",
        "Page 41",
        "Page 42",
        "Page 43",
        "Page 44",
        "Page 45",
        "Page 46",
        "Page 47",
        "AR 2021 Book 003-2 (Sumber Daya Manusia)",
        "Page 1",
        "Page 2",
        "Page 3",
        "Page 4",
        "Page 5",
        "Page 6",
        "Page 7",
        "Page 8",
        "Page 9",
        "Page 10",
        "Page 11",
        "Page 12",
        "AR 2021 Book 003-3 (Komposisi pemegang saham)",
        "Page 1",
        "Page 2",
        "Page 3",
        "Page 4",
        "Page 5",
        "Page 6",
        "AR 2021 Book 003-4 (Kronologis Pencatatan Saham)",
        "Page 1",
        "Page 2",
        "AR 2021 Book 003-5 (Akuntan Publik Independen)",
        "Page 1",
        "Page 2",
        "Page 3",
        "AR 2021 Book 004 (Analisa dan Pembahasan Manajemen)",
        "Page 1",
        "Page 2",
        "Page 3",
        "Page 4",
        "Page 5",
        "Page 6",
        "Page 7",
        "Page 8",
        "Page 9",
        "Page 10",
        "Page 11",
        "Page 12",
        "Page 13",
        "Page 14",
        "Page 15",
        "Page 16",
        "Page 17",
        "Page 18",
        "Page 19",
        "Page 20",
        "Page 21",
        "AR 2021 Book 005-1 (Tata Kelola Perusahaan)",
        "Page 1",
        "Page 2",
        "Page 3",
        "Page 4",
        "Page 5",
        "Page 6",
        "Page 7",
        "Page 8",
        "Page 9",
        "Page 10",
        "Page 11",
        "Page 12",
        "AR 2021 Book 005-2 (Direksi-Komisaris)",
        "Page 1",
        "Page 2",
        "Page 3",
        "Page 4",
        "Page 5",
        "Page 6",
        "Page 7",
        "Page 8",
        "Page 9",
        "Page 10",
        "Page 11",
        "Page 12",
        "Page 13",
        "Page 14",
        "Page 15",
        "Page 16",
        "Page 17",
        "Page 18",
        "Page 19",
        "Page 20",
        "Page 21",
        "Page 22",
        "Page 23",
        "Page 24",
        "Page 25",
        "Page 26",
        "Page 27",
        "Page 28",
        "Page 29",
        "Page 30",
        "Page 31",
        "Page 32",
        "Page 33",
        "Page 34",
        "Page 35",
        "Page 36",
        "Page 37",
        "Page 38",
        "AR 2021 Book 005-3 (Komite Audit)",
        "Page 1",
        "Page 2",
        "Page 3",
        "Page 4",
        "Page 5",
        "Page 6",
        "Page 7",
        "Page 8",
        "Page 9",
        "AR 2021 Book 005-4 (Sekretaris Perusahaan)",
        "Page 1",
        "Page 2",
        "Page 3",
        "Page 4",
        "Page 5",
        "Page 6",
        "Page 7",
        "Page 8",
        "Page 9",
        "Page 10",
        "AR 2021 Book 005-5 (Unit Audit Internal)",
        "Page 1",
        "Page 2",
        "Page 3",
        "Page 4",
        "Page 5",
        "Page 6",
        "AR 2021 Book 005-6 (Sistem Pengendalian Internal)",
        "Page 1",
        "Page 2",
        "Page 3",
        "Page 4",
        "Page 5",
        "Page 6",
        "Page 7",
        "Page 8",
        "AR 2021 Book 005-7 (Program Saham)",
        "Page 1",
        "AR 2021 Book 005-8 ( Whistleblowing)",
        "Page 1",
        "Page 2",
        "Page 3",
        "Page 4",
        "Page 5",
        "Page 6",
        "Page 7",
        "Page 8",
        "Page 9",
        "Page 10",
        "Page 11",
        "Page 12",
        "Page 13",
        "Page 14",
        "Page 15",
        "Page 16",
        "Page 17",
        "Page 18",
        "Page 19",
        "Page 20",
        "Page 21",
        "Page 22",
        "Page 23",
        "Page 24",
        "Page 25",
        "AR 2021 Book 006 (Tanggung Jawab Sosial - CSR)",
        "Page 1",
        "Page 2",
        "AR 2021 Book 007-1 (LAPORAN KEUANGAN KONSOLIDASIAN)",
        "Page 1",
        "AR 2021 Book 007-2 (Isi Laporan Keuangan)",
        "AR 2021 Book 008 (Tanggung Jawab Atas Laporan Tahunan)",
        "Page 1",
        "Page 2"
    ]


def test_flatten__cyclic_references():
    path = RESOURCE_ROOT / "crazyones.pdf"

    reader = PdfReader(path)
    assert len(reader.pages) == 1
    reader._flatten()

    # Make the first child point to the object itself.
    pages_object = reader.get_object(10)
    pages_object[NameObject("/Kids")][0].indirect_reference.idnum = 10
    reader.resolved_objects[(10, 0)] = pages_object

    with pytest.raises(expected_exception=PdfReadError, match=r"^Detected cyclic page references\.$"):
        reader._flatten()


def test_flatten__repeated_page_reference():
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    pages = writer.root_object["/Pages"].get_object()
    pages[NameObject("/Rotate")] = NumberObject(180)
    kids = pages["/Kids"]
    kids[0].get_object()[NameObject("/Rotate")] = NumberObject(90)
    kids.append(kids[0])
    pages[NameObject("/Count")] = NumberObject(2)
    pdf = BytesIO()
    writer.write(pdf)
    pdf.seek(0)

    reader = PdfReader(pdf)

    assert len(reader.pages) == 2
    assert [page.rotation for page in reader.pages] == [90, 90]


@pytest.mark.parametrize("list_only", [False, True])
def test_flatten__repeated_page_reference_with_different_inheritance(list_only: bool):
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    pages = writer.root_object["/Pages"].get_object()
    page = pages["/Kids"][0]
    del page.get_object()[NameObject("/MediaBox")]

    first_pages = writer._add_object(
        DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Pages"),
                NameObject("/Kids"): ArrayObject([page]),
                NameObject("/Count"): NumberObject(1),
                NameObject("/MediaBox"): RectangleObject([0, 0, 100, 100]),
            }
        )
    )
    second_pages = writer._add_object(
        DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Pages"),
                NameObject("/Kids"): ArrayObject([page]),
                NameObject("/Count"): NumberObject(1),
                NameObject("/MediaBox"): RectangleObject([0, 0, 200, 200]),
            }
        )
    )
    pages[NameObject("/Kids")] = ArrayObject([first_pages, second_pages])
    pages[NameObject("/Count")] = NumberObject(2)
    pdf = BytesIO()
    writer.write(pdf)
    pdf.seek(0)

    reader = PdfReader(pdf)
    reader._flatten(list_only=list_only)

    assert len(reader.pages) == 2
    assert reader.pages[0]["/MediaBox"] == RectangleObject([0, 0, 100, 100])
    assert reader.pages[1]["/MediaBox"] == RectangleObject([0, 0, 200, 200])


def test_flatten__depth_limit():
    writer = PdfWriter()
    page = writer._add_object(
        DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Page"),
                NameObject("/MediaBox"): RectangleObject([0, 0, 100, 100]),
            }
        )
    )
    child = writer._add_object(
        DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Pages"),
                NameObject("/Kids"): ArrayObject([page]),
                NameObject("/Count"): NumberObject(1),
            }
        )
    )
    writer.root_object[NameObject("/Pages")] = writer._add_object(
        DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Pages"),
                NameObject("/Kids"): ArrayObject([child]),
                NameObject("/Count"): NumberObject(1),
            }
        )
    )

    with apply_configuration(page_tree_maximum_depth=1), pytest.raises(
        LimitReachedError, match=r"^Maximum page tree depth reached: 2 > 1\.$"
    ):
        writer._flatten()


def test_flatten__entry_limit_for_reused_paths():
    writer = PdfWriter()
    child = writer._add_object(
        DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Page"),
                NameObject("/MediaBox"): RectangleObject([0, 0, 100, 100]),
            }
        )
    )
    for _ in range(8):
        child = writer._add_object(
            DictionaryObject(
                {
                    NameObject("/Type"): NameObject("/Pages"),
                    NameObject("/Kids"): ArrayObject([child, child]),
                    NameObject("/Count"): NumberObject(2),
                }
            )
        )
    writer.root_object[NameObject("/Pages")] = child

    with apply_configuration(page_tree_maximum_entries=100), pytest.raises(
        LimitReachedError, match=r"^Maximum page tree entry limit reached: 101 > 100\.$"
    ):
        writer._flatten()


def test_flatten__pages_without_kids():
    # A malformed /Pages node may advertise "/Count 0" without providing any
    # /Kids entry. Flattening such a page tree used to raise a bare
    # ``KeyError: '/Kids'`` instead of being handled gracefully (#3811).
    reader = PdfReader(RESOURCE_ROOT / "crazyones.pdf")

    pages_object = reader.root_object["/Pages"]
    del pages_object["/Kids"]
    pages_object[NameObject("/Count")] = NumberObject(0)
    reader.flattened_pages = None

    assert len(reader.pages) == 0
    assert list(reader.pages) == []


def test_flatten__pages_with_null_kids():
    # A /Pages node whose /Kids resolve to a NullObject is treated the same as
    # a missing /Kids: no children rather than a crash (#3811).
    reader = PdfReader(RESOURCE_ROOT / "crazyones.pdf")

    pages_object = reader.root_object["/Pages"]
    pages_object[NameObject("/Kids")] = NullObject()
    pages_object[NameObject("/Count")] = NumberObject(0)
    reader.flattened_pages = None

    assert len(reader.pages) == 0
    assert list(reader.pages) == []


def test_flatten__kid_resolving_to_null():
    # A /Kids entry pointing to a null object cannot contribute a page and is
    # dropped, just like any other damaged child.
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    pages = writer.root_object["/Pages"]
    pages[NameObject("/Kids")] = ArrayObject([*pages["/Kids"], writer._add_object(NullObject())])
    pages[NameObject("/Count")] = NumberObject(2)
    writer.flattened_pages = None

    assert len(writer.pages) == 1


def test_flatten__multi_hop_cycle():
    # A → B → C → A is not caught by comparing a kid against its own parent;
    # the complete traversal path has to be taken into account.
    writer = PdfWriter()
    first = writer._add_object(
        DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Pages"),
                NameObject("/Count"): NumberObject(1),
            }
        )
    )
    node = first
    for _ in range(2):
        node = writer._add_object(
            DictionaryObject(
                {
                    NameObject("/Type"): NameObject("/Pages"),
                    NameObject("/Kids"): ArrayObject([node]),
                    NameObject("/Count"): NumberObject(1),
                }
            )
        )
    first.get_object()[NameObject("/Kids")] = ArrayObject([node])
    writer.root_object[NameObject("/Pages")] = first

    with pytest.raises(PdfReadError, match=r"^Detected cyclic page references\.$"):
        writer._flatten()


def test_flatten__page_tree_node_used_twice():
    # The same intermediate /Pages node below two different parents is not a
    # cycle: its pages are flattened once per reference. The second reference is
    # only reached after the first branch has been walked and left again.
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    shared = writer._add_object(
        DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Pages"),
                NameObject("/Kids"): writer.root_object["/Pages"]["/Kids"],
                NameObject("/Count"): NumberObject(1),
            }
        )
    )
    # One deep and one shallow path to the shared node, so that the second one is
    # reached at a different depth than the first one.
    deep = shared
    for _ in range(3):
        deep = writer._add_object(
            DictionaryObject(
                {
                    NameObject("/Type"): NameObject("/Pages"),
                    NameObject("/Kids"): ArrayObject([deep]),
                    NameObject("/Count"): NumberObject(1),
                }
            )
        )
    shallow = writer._add_object(
        DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Pages"),
                NameObject("/Kids"): ArrayObject([shared]),
                NameObject("/Count"): NumberObject(1),
            }
        )
    )
    writer.root_object[NameObject("/Pages")] = writer._add_object(
        DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Pages"),
                NameObject("/Kids"): ArrayObject([deep, shallow]),
                NameObject("/Count"): NumberObject(2),
            }
        )
    )
    writer.flattened_pages = None

    assert len(writer.pages) == 2


def test_flatten__pages_with_non_array_kids():
    # A /Pages node whose /Kids is neither an array nor null is malformed; we
    # raise a descriptive error instead of failing obscurely on iteration.
    reader = PdfReader(RESOURCE_ROOT / "crazyones.pdf")

    pages_object = reader.root_object["/Pages"]
    pages_object[NameObject("/Kids")] = NumberObject(0)
    reader.flattened_pages = None

    with pytest.raises(PdfReadError, match=r"^Expected /Kids to be an array, got NumberObject\.$"):
        list(reader.pages)


def test_flatten__deep_page_tree_does_not_exhaust_the_stack():
    """A deeply nested /Pages tree is flattened without a RecursionError."""
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    node = writer.root_object["/Pages"]["/Kids"][0]

    # Far deeper than the interpreter's recursion limit would allow a recursive
    # traversal to go, but still one real page at the bottom.
    depth = sys.getrecursionlimit() + 1
    for _ in range(depth):
        node = writer._add_object(
            DictionaryObject(
                {
                    NameObject("/Type"): NameObject("/Pages"),
                    NameObject("/Kids"): ArrayObject([node]),
                    NameObject("/Count"): NumberObject(1),
                }
            )
        )
    writer.root_object[NameObject("/Pages")] = node

    try:
        with apply_configuration(page_tree_maximum_depth=depth + 1):
            writer._flatten()
    except RecursionError:
        # Reported without the (huge) recursion traceback.
        pytest.fail("_flatten exhausted the interpreter stack", pytrace=False)

    assert writer.flattened_pages is not None
    assert len(writer.flattened_pages) == 1


def test_flatten__missing_pages_entry():
    # A document catalog without /Pages is malformed. Flattening must raise a
    # PdfReadError, not an AttributeError from calling .get_object() on None.
    reader = PdfReader(RESOURCE_ROOT / "crazyones.pdf")
    del reader.root_object["/Pages"]
    reader.flattened_pages = None

    with pytest.raises(PdfReadError, match=r"^Invalid object in /Pages$"):
        list(reader.pages)


def test_flatten__error_does_not_leave_a_partial_result():
    # If flattening raises partway through, the pages collected so far must be
    # discarded: a later access has to re-raise rather than silently serve a
    # truncated page list.
    writer = PdfWriter()
    good_kids = [
        writer._add_object(
            DictionaryObject(
                {
                    NameObject("/Type"): NameObject("/Page"),
                    NameObject("/MediaBox"): RectangleObject([0, 0, 10, 10]),
                }
            )
        )
        for _ in range(2)
    ]
    good_subtree = writer._add_object(
        DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Pages"),
                NameObject("/Kids"): ArrayObject(good_kids),
                NameObject("/Count"): NumberObject(2),
            }
        )
    )
    # Second subtree is processed after the first and fails on its /Kids.
    broken_subtree = writer._add_object(
        DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Pages"),
                NameObject("/Kids"): NumberObject(0),
                NameObject("/Count"): NumberObject(1),
            }
        )
    )
    writer.root_object[NameObject("/Pages")] = writer._add_object(
        DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Pages"),
                NameObject("/Kids"): ArrayObject([good_subtree, broken_subtree]),
                NameObject("/Count"): NumberObject(3),
            }
        )
    )

    writer.flattened_pages = None
    with pytest.raises(PdfReadError, match=r"^Expected /Kids to be an array, got NumberObject\.$"):
        writer._flatten()
    assert writer.flattened_pages is None

    with pytest.raises(PdfReadError, match=r"^Expected /Kids to be an array, got NumberObject\.$"):
        len(writer.pages)


def test_flatten__invalid_pages_entry_discards_previous_result():
    # An invalid /Pages entry must also discard a previously flattened page list,
    # so that a later access re-raises rather than serving stale pages.
    writer = PdfWriter()
    writer.add_blank_page(10, 10)
    writer._flatten()
    assert writer.flattened_pages is not None
    assert len(writer.flattened_pages) == 1

    writer.root_object[NameObject("/Pages")] = NumberObject(1)
    with pytest.raises(PdfReadError, match=r"^Invalid object in /Pages$"):
        writer._flatten()
    assert writer.flattened_pages is None

    with pytest.raises(PdfReadError, match=r"^Invalid object in /Pages$"):
        len(writer.pages)


@pytest.mark.enable_socket
@pytest.mark.timeout(10)
def test_get_outline__cyclic_references(caplog):
    url = "https://github.com/user-attachments/files/24859044/circular_outline.pdf"
    name = "circular_outline.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))

    assert reader.outline == [
        {
            "/%is_open%": True,
            "/Page": reader.pages[0].indirect_reference,
            "/Title": "Bookmark A",
            "/Type": "/Fit"
        },
        {
            "/%is_open%": True,
            "/Page": reader.pages[0].indirect_reference,
            "/Title": "Bookmark B",
            "/Type": "/Fit"
        }
    ]
    assert caplog.messages[0].startswith("Detected cycle in outline structure for {")


@pytest.mark.enable_socket
@pytest.mark.timeout(10)
def test_get_outline__cyclic_references__nested_handling(caplog):
    url = "https://github.com/user-attachments/files/24859044/circular_outline.pdf"
    name = "circular_outline.pdf"
    writer = PdfWriter(clone_from=BytesIO(get_data_from_url(url=url, name=name)))

    nested_outline = DictionaryObject()
    writer._add_object(nested_outline)
    nested_outline.update({
        NameObject("/Title"): TextStringObject("Nested entry"),
        NameObject("/Parent"): writer.get_object(5),
        NameObject("/Dest"): ArrayObject([writer.pages[0].indirect_reference, NameObject("/Fit")]),
        NameObject("/Next"): writer.get_object(6),
    })
    writer.get_object(5)[NameObject("/First")] = nested_outline.indirect_reference
    writer.get_object(6)[NameObject("/First")] = nested_outline.indirect_reference

    assert writer.outline == [
        {
            "/%is_open%": True,
            "/Page": writer.pages[0].indirect_reference,
            "/Title": "Bookmark A",
            "/Type": "/Fit"
        },
        [
            {
                "/%is_open%": True,
                "/Page": writer.pages[0].indirect_reference,
                "/Title": "Nested entry",
                "/Type": "/Fit"
            },
            {
                "/%is_open%": True,
                "/Page": writer.pages[0].indirect_reference,
                "/Title": "Bookmark B",
                "/Type": "/Fit"
            }
        ],
        {
            "/%is_open%": True,
            "/Page": writer.pages[0].indirect_reference,
            "/Title": "Bookmark B",
            "/Type": "/Fit"
        },
        [
            {
                "/%is_open%": True,
                "/Page": writer.pages[0].indirect_reference,
                "/Title": "Nested entry",
                "/Type": "/Fit"
            }
        ]
    ]
    assert caplog.messages[0].startswith("Detected cycle in outline structure for {")


def test_xfa__decompression_limit():
    payload = b"A" * 100_0000
    compressed = FlateDecode.encode(payload, 9)

    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)

    stream = EncodedStreamObject()
    stream._data = compressed
    stream[NameObject("/Filter")] = NameObject("/FlateDecode")
    stream_reference = writer._add_object(stream)

    acro = DictionaryObject()
    acro[NameObject("/XFA")] = ArrayObject([TextStringObject("datasets"), stream_reference])
    writer.root_object[NameObject("/AcroForm")] = writer._add_object(acro)

    data = BytesIO()
    writer.write(data)
    data.flush()

    reader = PdfReader(data)
    with apply_configuration(zlib_maximum_output_length=75_000), pytest.raises(
            expected_exception=LimitReachedError, match=r"^Limit reached while decompressing\. 902 bytes remaining\.$"
    ):
        _ = reader.xfa


def test_get_form_text_fields__mapping_name_without_partial_name():
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)

    # A text field carrying only a mapping name (/TM) and no partial name (/T)
    # is tolerated when building the field tree, so reading the text fields by
    # short name should fall back to the qualified name instead of raising.
    field = DictionaryObject()
    field[NameObject("/FT")] = NameObject("/Tx")
    field[NameObject("/TM")] = TextStringObject("mappingname")
    field[NameObject("/V")] = TextStringObject("hello")

    acro = DictionaryObject()
    acro[NameObject("/Fields")] = ArrayObject([writer._add_object(field)])
    writer.root_object[NameObject("/AcroForm")] = writer._add_object(acro)

    data = BytesIO()
    writer.write(data)
    data.seek(0)

    reader = PdfReader(data)
    assert reader.get_form_text_fields() == {"mappingname": "hello"}


def _build_reader_with_text_fields(*, top_level_titles=(), child_titles=()) -> PdfReader:
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    fields = ArrayObject()
    for index, title in enumerate(top_level_titles):
        fields.append(writer._add_object(DictionaryObject({
            NameObject("/T"): title,
            NameObject("/FT"): NameObject("/Tx"),
            NameObject("/V"): TextStringObject(f"t{index}"),
        })))
    # Same partial names below different parents give the same short name.
    for index, title in enumerate(child_titles):
        parent = writer._add_object(DictionaryObject({NameObject("/T"): TextStringObject(f"p{index}")}))
        child = writer._add_object(DictionaryObject({
            NameObject("/T"): TextStringObject(title),
            NameObject("/FT"): NameObject("/Tx"),
            NameObject("/V"): TextStringObject(str(index)),
            NameObject("/Parent"): parent,
        }))
        parent.get_object()[NameObject("/Kids")] = ArrayObject([child])
        fields.append(parent)
    writer.root_object[NameObject("/AcroForm")] = writer._add_object(DictionaryObject({NameObject("/Fields"): fields}))
    data = BytesIO()
    writer.write(data)
    return PdfReader(data)


@pytest.mark.parametrize(
    ("child_titles", "expected"),
    [
        pytest.param(
            ["x", "x", "x.2", "x", "a.b", "a", "a", "a.b", "x."],
            [
                ("x", "0"), ("x.2", "1"), ("x.2.2", "2"), ("x.4", "3"), ("a.b", "4"),
                ("a", "5"), ("a.3", "6"), ("a.b.2", "7"), ("x.", "8"),
            ],
            id="numbered-duplicates",
        ),
        pytest.param(["x", "x.3", "x", "x"], [("x", "0"), ("x.3", "3")], id="numbered-duplicate-overwrites-name"),
    ],
)
def test_get_form_text_fields__duplicate_names(child_titles, expected):
    reader = _build_reader_with_text_fields(child_titles=child_titles)

    assert list(reader.get_form_text_fields().items()) == expected


def test_get_form_text_fields__name_which_is_not_a_string():
    reader = _build_reader_with_text_fields(top_level_titles=[NumberObject(5)], child_titles=["x", "x"])

    assert reader.get_form_text_fields() == {5: "t0", "x": "0", "x.2": "1"}


@pytest.mark.parametrize(
    ("flags", "expected"),
    [
        pytest.param(32768, ["/A", "/Off", "/B", "/C"], id="radio"),
        pytest.param(32768 | 16384, ["/A", "/B", "/C"], id="radio-no-toggle-to-off"),
    ],
)
def test_get_fields__radio_states_in_order_of_first_appearance(flags, expected):
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    appearance = DecodedStreamObject()
    appearance.set_data(b"")
    appearance_reference = writer._add_object(appearance)
    kids = ArrayObject()
    field = writer._add_object(DictionaryObject({
        NameObject("/T"): TextStringObject("radio"),
        NameObject("/FT"): NameObject("/Btn"),
        NameObject("/Ff"): NumberObject(flags),
        NameObject("/Kids"): kids,
    }))
    shared_normal_appearance = writer._add_object(
        DictionaryObject({NameObject(state): appearance_reference for state in ("/A", "/C")})
    )
    for states in (["/A", "/Off"], ["/B", "/Off"], ["/A", "/C"], None, None):
        normal_appearance = (
            shared_normal_appearance
            if states is None
            else DictionaryObject({NameObject(state): appearance_reference for state in states})
        )
        kids.append(writer._add_object(DictionaryObject({
            NameObject("/Subtype"): NameObject("/Widget"),
            NameObject("/Parent"): field,
            NameObject("/AP"): DictionaryObject({NameObject("/N"): normal_appearance}),
        })))
    acro_form = DictionaryObject({NameObject("/Fields"): ArrayObject([field])})
    writer.root_object[NameObject("/AcroForm")] = writer._add_object(acro_form)

    assert list(writer.get_fields()["radio"]["/_States_"]) == expected


@pytest.mark.timeout(5)
def test_get_pages_showing_field__cyclic() -> None:
    writer = PdfWriter()

    dictionary1 = DictionaryObject()
    reference1 = writer._add_object(dictionary1)
    dictionary2 = DictionaryObject()
    reference2 = writer._add_object(dictionary2)
    dictionary3 = DictionaryObject({NameObject("/Parent"): reference2})
    reference3 = writer._add_object(dictionary3)
    dictionary1[NameObject("/Parent")] = reference3
    dictionary2[NameObject("/Parent")] = reference1

    with pytest.raises(
            expected_exception=LimitReachedError,
            match=r"^Detected cycle in /Parent hierarchy when retrieving value for key 'key'\.$"
    ):
        dictionary1.get_inherited("key")


@pytest.mark.timeout(5)
def test_get_pages_showing_field__orphan_page() -> None:
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    orphan_page = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Page"),
            NameObject("/MediaBox"): ArrayObject(),
        }
    )
    orphan_ref = writer._add_object(orphan_page)
    widget = DictionaryObject(
        {
            NameObject("/FT"): NameObject("/Tx"),
            NameObject("/T"): TextStringObject("field"),
            NameObject("/Subtype"): NameObject("/Widget"),
            NameObject("/P"): orphan_ref,
        }
    )
    widget_ref = writer._add_object(widget)
    acroform = DictionaryObject({NameObject("/Fields"): ArrayObject([widget_ref])})
    writer.root_object[NameObject("/AcroForm")] = writer._add_object(acroform)

    stream = BytesIO()
    writer.write(stream)
    stream.seek(0)

    reader = PdfReader(stream, strict=False)
    field = reader.root_object["/AcroForm"]["/Fields"][0]
    assert reader.get_pages_showing_field(field) == []

    stream.seek(0)
    strict_reader = PdfReader(stream, strict=True)
    strict_field = strict_reader.root_object["/AcroForm"]["/Fields"][0]
    with pytest.raises(PdfReadError, match="not in the page tree"):
        strict_reader.get_pages_showing_field(strict_field)


@pytest.mark.timeout(5)
def test_get_named_destinations__cyclic(caplog) -> None:
    """
    A destination name tree whose /Kids form a cycle is read once with a warning.

    ISO 32000-2:2020, 7.9.6: the /Kids of a name tree node are its children,
    so a node that is its own descendant is malformed.
    """
    writer = PdfWriter()

    tree1 = TreeObject()
    reference1 = writer._add_object(tree1)
    tree2 = TreeObject()
    reference2 = writer._add_object(tree2)
    tree1[NameObject("/Kids")] = ArrayObject([reference2.indirect_reference])
    tree2[NameObject("/Kids")] = ArrayObject([reference1.indirect_reference])
    writer.root_object[NameObject("/Names")] = DictionaryObject({NameObject("/Dests"): reference1})

    assert writer._get_named_destinations() == {}
    assert caplog.messages == ["Detected cycle in destination tree."]


def test_get_named_destinations__shared_kids(caplog) -> None:
    """
    Destination tree nodes that share a /Kids array are read without a warning.

    ISO 32000-2:2020, 7.9.6: a name tree node lists its children in /Kids.
    Several nodes referencing the same /Kids array is not a cycle.
    """
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    destination = ArrayObject([writer.pages[0].indirect_reference, NameObject("/Fit")])
    leaf = DictionaryObject({NameObject("/Names"): ArrayObject([TextStringObject("a"), destination])})
    shared_kids = writer._add_object(ArrayObject([writer._add_object(leaf)]))
    nodes = [DictionaryObject({NameObject("/Kids"): shared_kids}) for _ in range(3)]
    root = DictionaryObject({NameObject("/Kids"): ArrayObject(nodes)})
    writer.root_object[NameObject("/Names")] = DictionaryObject(
        {NameObject("/Dests"): writer._add_object(root)}
    )

    assert list(writer.named_destinations) == ["a"]
    assert caplog.messages == []


def test_get_named_destinations__shared_names() -> None:
    """
    Destination tree leaves that share a /Names array are read once.

    ISO 32000-2:2020, 7.9.6: a leaf lists its keys and values in /Names. Here
    ten leaves reference the same /Names array, so only one of them counts
    against named_destinations_maximum_entries.
    """
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    destination = ArrayObject([writer.pages[0].indirect_reference, NameObject("/Fit")])
    shared_names = writer._add_object(ArrayObject([TextStringObject("a"), destination]))
    leaves = [DictionaryObject({NameObject("/Names"): shared_names}) for _ in range(10)]
    root = DictionaryObject({NameObject("/Kids"): ArrayObject(leaves)})
    writer.root_object[NameObject("/Names")] = DictionaryObject(
        {NameObject("/Dests"): writer._add_object(root)}
    )

    with apply_configuration(named_destinations_maximum_entries=3):
        assert list(writer.named_destinations) == ["a"]


@pytest.mark.timeout(5)
def test_get_qualified_field_name__cyclic() -> None:
    writer = PdfWriter()

    dictionary1 = DictionaryObject()
    reference1 = writer._add_object(dictionary1)
    dictionary2 = TreeObject()
    reference2 = writer._add_object(dictionary2)
    dictionary1[NameObject("/Parent")] = reference2.indirect_reference
    dictionary2[NameObject("/Parent")] = reference1.indirect_reference

    with pytest.raises(
            expected_exception=LimitReachedError,
            match=r"^Detected cycle in /Parent hierarchy when retrieving qualified field name\.$"
    ):
        _ = writer._get_qualified_field_name(parent=dictionary1)


def test_build_outline_item__non_array_color(caplog):
    """A malformed outline item whose /C is not an array must not crash."""
    writer = PdfWriter()
    writer.add_blank_page(72, 72)

    item = DictionaryObject()
    writer._add_object(item)
    item.update({
        NameObject("/Title"): TextStringObject("Bad color"),
        NameObject("/Dest"): ArrayObject(
            [writer.pages[0].indirect_reference, NameObject("/Fit")]
        ),
        NameObject("/C"): NumberObject(5),  # should be an [r, g, b] array
    })
    outlines = DictionaryObject()
    writer._add_object(outlines)
    outlines.update({
        NameObject("/Type"): NameObject("/Outlines"),
        NameObject("/First"): item.indirect_reference,
        NameObject("/Last"): item.indirect_reference,
    })
    item[NameObject("/Parent")] = outlines.indirect_reference
    writer._root_object[NameObject("/Outlines")] = outlines.indirect_reference

    outline = writer.outline
    assert outline[0]["/Title"] == "Bad color"
    assert "/C" not in outline[0]
    assert any("outline color" in message for message in caplog.messages)

    # The same value is read again, unsanitised, while cloning the outline
    # during append, so that path must tolerate it too.
    target = PdfWriter()
    target.append(writer)


def test_get_page_in_node__cycle():
    writer = PdfWriter()
    page1 = DictionaryObject({
        NameObject("/Count"): NumberObject(100)
    })
    page2 = DictionaryObject({
        NameObject("/Count"): NumberObject(100)
    })
    page3 = DictionaryObject({
        NameObject("/Count"): NumberObject(100),
        NameObject("/Kids"): ArrayObject([writer._add_object(page1)])
    })
    page1[NameObject("/Kids")] = ArrayObject([writer._add_object(page2)])
    page2[NameObject("/Kids")] = ArrayObject([writer._add_object(page3)])
    writer.root_object[NameObject("/Pages")] = writer._add_object(page1)

    with pytest.raises(LimitReachedError, match=r"^Detected cycle in /Pages hierarchy when retrieving page\.$"):
        writer._get_page_in_node(42)


def test_get_outline__depth():
    writer = PdfWriter()
    outlines = [
        DictionaryObject({NameObject("/Title"): TextStringObject(f"Title{i}")})
        for i in range(3)
    ]
    writer.root_object[NameObject("/Outlines")] = DictionaryObject({
        NameObject("/First"): writer._add_object(outlines[0])
    })
    for index, outline in enumerate(outlines[:-1]):
        outline[NameObject("/First")] = writer._add_object(outlines[index + 1])
        outline[NameObject("/Next")] = writer._add_object(outlines[index + 1])
        writer._add_object(outline)

    assert writer._get_outline() == [
        {"/%is_open%": True, "/Page": NullObject(), "/Title": "Title0", "/Type": "/Fit"},
        [
            {"/%is_open%": True, "/Page": NullObject(), "/Title": "Title1", "/Type": "/Fit"},
            [
                {"/%is_open%": True, "/Page": NullObject(), "/Title": "Title2", "/Type": "/Fit"}
            ],
            {"/%is_open%": True, "/Page": NullObject(), "/Title": "Title2", "/Type": "/Fit"}
        ],
        {"/%is_open%": True, "/Page": NullObject(), "/Title": "Title1", "/Type": "/Fit"},
        [
            {"/%is_open%": True, "/Page": NullObject(), "/Title": "Title2", "/Type": "/Fit"}
        ],
        {"/%is_open%": True, "/Page": NullObject(), "/Title": "Title2", "/Type": "/Fit"}
    ]

    with pytest.raises(expected_exception=LimitReachedError, match=r"^Maximum outline depth reached: 101 > 100\.$"):
        writer._get_outline(depth=99)


def test_get_outline__entry_count():
    writer = PdfWriter()
    outlines = [
        DictionaryObject({NameObject("/Title"): TextStringObject(f"Title{i}")})
        for i in range(10)
    ]
    writer.root_object[NameObject("/Outlines")] = DictionaryObject({
        NameObject("/First"): writer._add_object(outlines[0])
    })
    for index, outline in enumerate(outlines[:-1]):
        outline[NameObject("/First")] = writer._add_object(outlines[index + 1])
        outline[NameObject("/Next")] = writer._add_object(outlines[index + 1])
        writer._add_object(outline)

    with apply_configuration(outline_maximum_entries=1000), \
            pytest.raises(
                expected_exception=LimitReachedError, match=r"^Maximum outline entry limit reached: 1001 > 1000\.$"
            ):
        writer._get_outline()


def _create_writer_with_shared_outline_child(count: int) -> PdfWriter:
    """Create a writer whose outline has `count` items that all have the same child."""
    writer = PdfWriter()
    inner = writer._add_object(DictionaryObject({NameObject("/Title"): TextStringObject("Inner")}))
    outlines = [
        DictionaryObject({NameObject("/Title"): TextStringObject(f"Title{i}"), NameObject("/First"): inner})
        for i in range(count)
    ]
    references = [writer._add_object(outline) for outline in outlines]
    for outline, reference in zip(outlines, references[1:], strict=False):
        outline[NameObject("/Next")] = reference
    writer.root_object[NameObject("/Outlines")] = DictionaryObject({NameObject("/First"): references[0]})
    return writer


def _measure_get_outline_cpu_time(count: int, *, reads: int = 1) -> float:
    """Return the CPU time of reading an outline of `count` items, averaged over `reads` readings."""
    writer = _create_writer_with_shared_outline_child(count)
    start = time.process_time()
    for _ in range(reads):
        outline = writer._get_outline()
    cpu_time = (time.process_time() - start) / reads
    assert len(outline) == 2 * count
    assert outline[-2]["/Title"] == f"Title{count - 1}"
    assert outline[-1][0]["/Title"] == "Inner"
    return cpu_time


@pytest.mark.slow
@pytest.mark.timeout(60)
def test_get_outline__speed():
    """
    An outline whose items share one child is read in linear time.

    The test reads outlines of 2,500 and 20,000 items and compares the CPU times,
    so the speed of the machine cancels out. Linear time gives a ratio of about 8,
    quadratic time a ratio of about 64. The limit of 16 is twice the linear ratio.

    Before #4455, every item copied the set of visited items, which is quadratic.
    Ratios measured with Python 3.12 on an Apple M1 Pro:

    * before #4455: 50 to 54, and 27 to 29 with --cov=pypdf
    * after #4455: 7.6 to 11.3, and 7.8 to 9.5 with --cov=pypdf

    The small outline is read eight times within one measurement, so both
    measurements read 20,000 items. A single read of the small outline is too
    short to measure: on Windows, process_time() only advances every 15.6 ms,
    which made the ratio jump between runs. The timeout only guards against a hang.
    """
    small = _measure_get_outline_cpu_time(2_500, reads=8)
    large = _measure_get_outline_cpu_time(20_000)
    assert large / small < 16  # linear would be 8, quadratic would be 64


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        pytest.param(
            NumberObject(1), "AcroForm /Fields is not an array: 1", id="number"
        ),
        pytest.param(
            TextStringObject("x"), "AcroForm /Fields is not an array: x", id="string"
        ),
        pytest.param(
            DictionaryObject(), "AcroForm /Fields is not an array: {}", id="dictionary"
        ),
    ],
)
def test_get_fields__fields_is_not_an_array(caplog, fields, expected):
    """A malformed /Fields raised a TypeError when the loop tried to iterate it."""
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.root_object[NameObject("/AcroForm")] = DictionaryObject(
        {NameObject("/Fields"): fields}
    )
    stream = BytesIO()
    writer.write(stream)
    stream.seek(0)

    assert PdfReader(stream).get_fields() == {}
    assert expected in caplog.text


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        pytest.param(
            NumberObject(1), "Viewer preferences are not a dictionary: 1", id="number"
        ),
        pytest.param(
            ArrayObject(), "Viewer preferences are not a dictionary: []", id="array"
        ),
        pytest.param(
            TextStringObject("x"),
            "Viewer preferences are not a dictionary: x",
            id="string",
        ),
    ],
)
def test_viewer_preferences__not_a_dictionary(caplog, value, expected):
    """A malformed entry raised an AttributeError from the ViewerPreferences init."""
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.root_object[NameObject("/ViewerPreferences")] = value
    stream = BytesIO()
    writer.write(stream)
    stream.seek(0)

    assert PdfReader(stream).viewer_preferences is None
    assert expected in caplog.text


def test_viewer_preferences__reads_a_well_formed_dictionary():
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.create_viewer_preferences().center_window = True
    stream = BytesIO()
    writer.write(stream)
    stream.seek(0)

    assert PdfReader(stream).viewer_preferences == {"/CenterWindow": True}


@pytest.mark.parametrize(
    ("first", "expected"),
    [
        pytest.param(
            NumberObject(1), "Outline node is not a dictionary: 1", id="number"
        ),
        pytest.param(
            TextStringObject("x"), "Outline node is not a dictionary: x", id="string"
        ),
        pytest.param(ArrayObject(), "Outline node is not a dictionary: []", id="array"),
    ],
)
def test_outline__first_is_not_a_dictionary(caplog, first, expected):
    """A malformed /First raised a TypeError from the first subscript."""
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.root_object[NameObject("/Outlines")] = DictionaryObject(
        {NameObject("/First"): first}
    )
    stream = BytesIO()
    writer.write(stream)
    stream.seek(0)

    assert PdfReader(stream).outline == []
    assert expected in caplog.text


def test_outline__reads_a_well_formed_outline():
    writer = PdfWriter()
    for _ in range(2):
        writer.add_blank_page(width=72, height=72)
    writer.add_outline_item(title="Chapter 1", page_number=0)
    writer.add_outline_item(title="Chapter 2", page_number=1)
    stream = BytesIO()
    writer.write(stream)
    stream.seek(0)

    assert [item.title for item in PdfReader(stream).outline] == [
        "Chapter 1",
        "Chapter 2",
    ]


def _generate_reader_with_outline_action(action: DictionaryObject) -> PdfReader:
    """A reader whose single outline item carries the given /A action."""
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)

    item = DictionaryObject()
    item[NameObject("/Title")] = TextStringObject("Item")
    item[NameObject("/A")] = writer._add_object(action)
    item_ref = writer._add_object(item)

    outlines = DictionaryObject()
    outlines[NameObject("/Type")] = NameObject("/Outlines")
    outlines[NameObject("/First")] = item_ref
    outlines[NameObject("/Last")] = item_ref
    outlines[NameObject("/Count")] = NumberObject(1)
    writer.root_object[NameObject("/Outlines")] = writer._add_object(outlines)

    stream = BytesIO()
    writer.write(stream)
    stream.seek(0)
    return PdfReader(stream)


def test_outline__action_without_s():
    """An /A action without /S must keep the item rather than raise KeyError."""
    action = DictionaryObject()
    action[NameObject("/D")] = ArrayObject([NumberObject(0), NameObject("/Fit")])

    outline = _generate_reader_with_outline_action(action).outline

    assert [item.title for item in outline] == ["Item"]


def test_outline__action_without_s__strict():
    """In strict mode the missing /S must be reported."""
    action = DictionaryObject()
    action[NameObject("/D")] = ArrayObject([NumberObject(0), NameObject("/Fit")])
    reader = _generate_reader_with_outline_action(action)
    reader.strict = True

    with pytest.raises(PdfReadError, match="Outline Action Missing /S attribute"):
        _ = reader.outline


def test_outline__goto_action_without_d_strict():
    """A /GoTo action without /D must be reported in strict mode."""
    action = DictionaryObject()
    action[NameObject("/S")] = NameObject("/GoTo")
    reader = _generate_reader_with_outline_action(action)
    reader.strict = True

    with pytest.raises(PdfReadError, match="Outline Action Missing /D attribute"):
        _ = reader.outline


@pytest.mark.parametrize(
    ("key", "value", "expected"),
    [
        pytest.param(
            "/Dests",
            NumberObject(1),
            "Destination tree is not a dictionary: 1",
            id="number",
        ),
        pytest.param(
            "/Dests",
            ArrayObject(),
            "Destination tree is not a dictionary: []",
            id="array",
        ),
        pytest.param(
            "/Dests",
            TextStringObject("x"),
            "Destination tree is not a dictionary: x",
            id="string",
        ),
    ],
)
def test_get_named_destinations__tree_is_not_a_dictionary(caplog, key, value, expected):
    """A malformed name tree raised a TypeError from the first membership test."""
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.root_object[NameObject(key)] = value
    stream = BytesIO()
    writer.write(stream)
    stream.seek(0)

    assert PdfReader(stream).named_destinations == {}
    assert expected in caplog.text


@pytest.mark.parametrize(
    ("key", "value", "expected"),
    [
        pytest.param(
            "/Names",
            NumberObject(5),
            "Destination tree names are not an array: 5",
            id="names-number",
        ),
        pytest.param(
            "/Names",
            TextStringObject("x"),
            "Destination tree names are not an array: x",
            id="names-string",
        ),
        pytest.param(
            "/Kids",
            NumberObject(7),
            "Destination tree kids are not an array: 7",
            id="kids-number",
        ),
        pytest.param(
            "/Kids",
            TextStringObject("y"),
            "Destination tree kids are not an array: y",
            id="kids-string",
        ),
    ],
)
def test_get_named_destinations__node_entry_is_not_an_array(caplog, key, value, expected):
    """A /Names or /Kids entry that is not an array raised a TypeError from len() or iteration."""
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.root_object[NameObject("/Names")] = DictionaryObject(
        {NameObject("/Dests"): DictionaryObject({NameObject(key): value})}
    )
    stream = BytesIO()
    writer.write(stream)
    stream.seek(0)

    assert PdfReader(stream).named_destinations == {}
    assert expected in caplog.text


@pytest.mark.parametrize(
    ("kid", "expected"),
    [
        pytest.param(NumberObject(5), "Destination tree kid is not a dictionary: 5", id="number"),
        pytest.param(TextStringObject("x"), "Destination tree kid is not a dictionary: x", id="string"),
    ],
)
def test_get_named_destinations__kid_is_not_a_dictionary(caplog, kid, expected):
    """
    A /Kids entry that is not a dictionary is skipped and the other kids are read.

    ISO 32000-2:2020, 7.9.6: the /Kids array of a name tree node holds indirect
    references to its kids, which are name tree nodes, so dictionaries.
    """
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    leaf = DictionaryObject(
        {
            NameObject("/Names"): ArrayObject(
                [TextStringObject("dest1"), ArrayObject([writer.pages[0].indirect_reference, NameObject("/Fit")])]
            )
        }
    )
    writer.root_object[NameObject("/Names")] = DictionaryObject(
        {NameObject("/Dests"): DictionaryObject({NameObject("/Kids"): ArrayObject([kid, writer._add_object(leaf)])})}
    )
    stream = BytesIO()
    writer.write(stream)
    stream.seek(0)

    assert list(PdfReader(stream).named_destinations) == ["dest1"]
    assert expected in caplog.text


def test_get_named_destinations__repeated_null_kid(caplog):
    """
    A /Kids array that references the same null object twice is read without a warning.

    ISO 32000-2:2020, 7.3.9: a reference to the null object is equivalent to an
    omitted entry, so reaching it again is no cycle.
    """
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    null_reference = writer._add_object(NullObject())
    leaf = DictionaryObject(
        {
            NameObject("/Names"): ArrayObject(
                [TextStringObject("dest1"), ArrayObject([writer.pages[0].indirect_reference, NameObject("/Fit")])]
            )
        }
    )
    writer.root_object[NameObject("/Names")] = DictionaryObject(
        {
            NameObject("/Dests"): DictionaryObject(
                {NameObject("/Kids"): ArrayObject([null_reference, null_reference, writer._add_object(leaf)])}
            )
        }
    )
    stream = BytesIO()
    writer.write(stream)
    stream.seek(0)

    assert list(PdfReader(stream).named_destinations) == ["dest1"]
    assert caplog.messages == []


def test_get_named_destinations__names_is_not_a_dictionary():
    """A /Names entry that cannot hold /Dests simply yields no destinations."""
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.root_object[NameObject("/Names")] = NumberObject(1)
    stream = BytesIO()
    writer.write(stream)
    stream.seek(0)

    assert PdfReader(stream).named_destinations == {}


def test_get_named_destinations__reads_a_well_formed_tree():
    writer = PdfWriter()
    for _ in range(2):
        writer.add_blank_page(width=72, height=72)
    writer.add_named_destination("Chapter 1", 0)
    writer.add_named_destination("Chapter 2", 1)
    stream = BytesIO()
    writer.write(stream)
    stream.seek(0)

    assert sorted(PdfReader(stream).named_destinations) == ["Chapter 1", "Chapter 2"]


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        pytest.param(NumberObject(1), "Outlines are not a dictionary: 1", id="number"),
        pytest.param(ArrayObject(), "Outlines are not a dictionary: []", id="array"),
        pytest.param(
            TextStringObject("x"), "Outlines are not a dictionary: x", id="string"
        ),
    ],
)
def test_outline__outlines_entry_is_not_a_dictionary(caplog, value, expected):
    """A malformed /Outlines raised a TypeError from the /First membership test."""
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.root_object[NameObject("/Outlines")] = value
    stream = BytesIO()
    writer.write(stream)
    stream.seek(0)

    assert PdfReader(stream).outline == []
    assert expected in caplog.text


@pytest.mark.parametrize(
    "indirect",
    [pytest.param(False, id="direct"), pytest.param(True, id="indirect")],
)
def test_outline__outlines_entry_is_null(indirect):
    """A null entry, direct or behind a reference, still yields no outline."""
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    value = NullObject()
    writer.root_object[NameObject("/Outlines")] = (
        writer._add_object(value) if indirect else value
    )
    stream = BytesIO()
    writer.write(stream)
    stream.seek(0)

    assert PdfReader(stream).outline == []


def test_outline__outlines_entry_references_a_free_object():
    """
    An /Outlines entry referencing a free object yields no outline.

    PDF files exported by Google apps, such as Slides and Sheets, contain such a reference.
    """
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    reference = writer._add_object(DictionaryObject())
    writer.root_object[NameObject("/Outlines")] = reference
    writer._objects[reference.idnum - 1] = None
    stream = BytesIO()
    writer.write(stream)
    stream.seek(0)

    assert PdfReader(stream).outline == []


def test_outline__reads_a_well_formed_outlines_entry():
    writer = PdfWriter()
    for _ in range(2):
        writer.add_blank_page(width=72, height=72)
    writer.add_outline_item(title="Chapter 1", page_number=0)
    stream = BytesIO()
    writer.write(stream)
    stream.seek(0)

    assert [item.title for item in PdfReader(stream).outline] == ["Chapter 1"]


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        pytest.param(NumberObject(1), "Form field is not a dictionary: 1", id="number"),
        pytest.param(ArrayObject(), "Form field is not a dictionary: []", id="array"),
        pytest.param(
            TextStringObject("x"), "Form field is not a dictionary: x", id="string"
        ),
    ],
)
def test_build_field__entry_is_not_a_dictionary(caplog, value, expected):
    """A field entry that is not a dictionary raised a TypeError from the /T test."""
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.root_object[NameObject("/AcroForm")] = DictionaryObject(
        {NameObject("/Fields"): ArrayObject([value])}
    )
    stream = BytesIO()
    writer.write(stream)
    stream.seek(0)

    assert PdfReader(stream).get_fields() == {}
    assert expected in caplog.text


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        pytest.param(NumberObject(1), "AcroForm is not a dictionary: 1", id="number"),
        pytest.param(ArrayObject(), "AcroForm is not a dictionary: []", id="array"),
        pytest.param(
            TextStringObject("x"), "AcroForm is not a dictionary: x", id="string"
        ),
    ],
)
def test_get_fields__acro_form_is_not_a_dictionary(caplog, value, expected):
    """A malformed /AcroForm raised a TypeError from the /Fields membership test."""
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.root_object[NameObject("/AcroForm")] = value
    stream = BytesIO()
    writer.write(stream)
    stream.seek(0)

    assert PdfReader(stream).get_fields() is None
    assert expected in caplog.text


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        pytest.param(NumberObject(1), "Ignoring page tree entry that is not a dictionary: 1", id="number"),
        pytest.param(TextStringObject("x"), "Ignoring page tree entry that is not a dictionary: x", id="string"),
        pytest.param(ArrayObject(), "Ignoring page tree entry that is not a dictionary: []", id="array"),
    ],
)
def test_flatten__kid_is_not_a_dictionary(caplog, value, expected):
    """A /Kids entry that is not a dictionary raised a TypeError from the /Type lookup."""
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    pages = writer.root_object["/Pages"]
    pages[NameObject("/Kids")] = ArrayObject([*pages["/Kids"], value])
    stream = BytesIO()
    writer.write(stream)
    stream.seek(0)

    assert len(PdfReader(stream).pages) == 1
    assert expected in caplog.text


@pytest.mark.parametrize("indirect", [False, True], ids=["inline", "indirect"])
@pytest.mark.parametrize("strict", [False, True], ids=["lenient", "strict"])
def test_flatten__empty_kid_is_skipped(indirect, strict):
    """An empty /Kids entry is skipped instead of being read as a blank page."""
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    pages = writer.root_object["/Pages"]
    kid = writer._add_object(DictionaryObject()) if indirect else DictionaryObject()
    pages[NameObject("/Kids")] = ArrayObject([*pages["/Kids"], kid])
    stream = BytesIO()
    writer.write(stream)
    stream.seek(0)

    assert len(PdfReader(stream, strict=strict).pages) == 1


def _generate_reader_with_xfa(xfa: PdfObject) -> PdfReader:
    """A reader whose /AcroForm carries the given /XFA entry."""
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)

    acro_form = DictionaryObject()
    acro_form[NameObject("/XFA")] = xfa
    writer.root_object[NameObject("/AcroForm")] = writer._add_object(acro_form)

    data = BytesIO()
    writer.write(data)
    data.seek(0)
    return PdfReader(data)


@pytest.mark.parametrize(
    ("xfa", "expected"),
    [
        pytest.param(NumberObject(5), "XFA entry is not an array: 5", id="number"),
        pytest.param(TextStringObject("x"), "XFA entry is not an array: x", id="string"),
        pytest.param(DictionaryObject(), "XFA entry is not an array: {}", id="dictionary"),
    ],
)
def test_xfa__entry_not_an_array(caplog, xfa, expected):
    """Iterating a non-array /XFA raised a TypeError or exhausted the iterator."""
    assert _generate_reader_with_xfa(xfa).xfa == {}
    assert expected in caplog.text


@pytest.mark.parametrize("reference", [False, True])
def test_xfa__null_acro_form(reference):
    """A null /AcroForm, or a reference to the null object, is read as missing."""
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    null = writer._add_object(NullObject()) if reference else NullObject()
    writer.root_object[NameObject("/AcroForm")] = null
    data = BytesIO()
    writer.write(data)
    data.seek(0)

    assert PdfReader(data).xfa is None


def test_xfa__array_with_a_trailing_tag(caplog):
    """/XFA holds tag/value pairs; a trailing tag raised StopIteration."""
    reader = _generate_reader_with_xfa(ArrayObject([TextStringObject("datasets")]))

    assert reader.xfa == {}
    assert caplog.text == ""


def test_flatten__kid_with_unrecognised_type(caplog):
    """
    A /Kids entry whose /Type is neither /Pages nor /Page hits neither branch
    of `if node_type == "/Pages": ... elif node_type == "/Page": ...` in
    _flatten. Unlike a non-dictionary entry (which is logged and skipped),
    this one - and anything nested under it - disappears without a warning.
    """
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)

    hidden_page = writer._add_object(
        DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Page"),
                NameObject("/MediaBox"): RectangleObject([0, 0, 10, 10]),
            }
        )
    )
    weird_node = writer._add_object(
        DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Template"),
                NameObject("/Kids"): ArrayObject([hidden_page]),
                NameObject("/Count"): NumberObject(1),
            }
        )
    )
    pages = writer.root_object["/Pages"]
    pages[NameObject("/Kids")] = ArrayObject([*pages["/Kids"], weird_node])
    pages[NameObject("/Count")] = NumberObject(2)
    stream = BytesIO()
    writer.write(stream)
    stream.seek(0)

    reader = PdfReader(stream)
    assert len(reader.pages) == 1  # this calls '_flatten' internally
    assert caplog.text == ""


@pytest.mark.slow
@pytest.mark.timeout(10)  # Previously 25-30 seconds.
def test_get_fields__speed() -> None:
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)

    kids = ArrayObject()
    for i in range(20_000):
        field = DictionaryObject({
            NameObject("/FT"): NameObject("/Tx"),
            NameObject("/T"): TextStringObject(f"f{i}"),
            NameObject("/Type"): NameObject("/Annot"),
            NameObject("/Subtype"): NameObject("/Widget"),
            NameObject("/Rect"): ArrayObject([
                NumberObject(0), NumberObject(0),
                NumberObject(0), NumberObject(0),
            ]),
        })
        kids.append(writer._add_object(field))

    parent = DictionaryObject({
        NameObject("/T"): TextStringObject("parent"),
        NameObject("/Kids"): kids,
    })

    acro = DictionaryObject({
        NameObject("/Fields"): ArrayObject([writer._add_object(parent)]),
    })
    writer.root_object[NameObject("/AcroForm")] = writer._add_object(acro)

    _ = writer.get_fields()


def test_get_fields__stack_deprecation() -> None:
    writer = PdfWriter()
    message = r"^stack is deprecated and was removed in pypdf 7\.0\.0\.$"

    fields = [DictionaryObject({NameObject("/Key"): NumberObject(i)}) for i in range(2)]
    tree = DictionaryObject({
        NameObject("/Fields"): ArrayObject(map(writer._add_object, fields))
    })

    # Parameter not changed.
    with mock.patch("pypdf._doc_common.PdfDocCommon._build_field") as build_mock:
        writer.get_fields(tree=tree)
    build_mock.assert_not_called()

    # Parameter set to `None` and not `retval`.
    with pytest.raises(expected_exception=DeprecationError, match=message):
        writer.get_fields(tree=tree, stack=None)


def test_get_fields__field_count() -> None:
    writer = PdfWriter()

    fields = [DictionaryObject({NameObject("/Key"): NumberObject(i)}) for i in range(100)]
    fields_array = ArrayObject(map(writer._add_object, fields))
    tree = DictionaryObject({
        NameObject("/Fields"): fields_array
    })
    with apply_configuration(form_fields_maximum_entries=100):
        writer.get_fields(retval={}, tree=tree, _visited=set())

    fields_array.append(
        writer._add_object(DictionaryObject({NameObject("/Key"): NumberObject(1337)}))
    )
    with apply_configuration(form_fields_maximum_entries=100), \
            pytest.raises(expected_exception=LimitReachedError, match=r"^Exceeded maximum number of fields allowed\.$"):
        writer.get_fields(retval={}, tree=tree, _visited=set())


def test_get_fields__field_count__nested() -> None:
    writer = PdfWriter()

    fields = [DictionaryObject({NameObject("/Key"): NumberObject(i)}) for i in range(99)]
    fields.append(
        DictionaryObject({
            NameObject("/Key"): NumberObject(100),
            NameObject("/T"): TextStringObject("dummy"),
            NameObject("/Kids"): ArrayObject([
                writer._add_object(DictionaryObject({
                    NameObject("/Fields"): ArrayObject([
                        DictionaryObject({
                            NameObject("/Key"): NumberObject(101)
                        })
                    ])
                }))
            ])
        })
    )
    fields_array = ArrayObject(map(writer._add_object, fields))
    tree = DictionaryObject({
        NameObject("/Fields"): fields_array
    })

    with apply_configuration(form_fields_maximum_entries=100), \
            pytest.raises(expected_exception=LimitReachedError, match=r"^Exceeded maximum number of fields allowed\.$"):
        writer.get_fields(retval={}, tree=tree, _visited=set())


def test_get_fields__nesting_depth() -> None:
    writer = PdfWriter()

    tree = DictionaryObject({
        NameObject("/Fields"): ArrayObject([
            writer._add_object(DictionaryObject({
                NameObject("/T"): TextStringObject("Dummy"),
                NameObject("/Kids"): ArrayObject([
                    writer._add_object(DictionaryObject({
                        NameObject("/T"): TextStringObject("Dummy"),
                        NameObject("/Kids"): ArrayObject([
                            writer._add_object(DictionaryObject({
                                NameObject("/Key"): NumberObject(42)
                            }))
                        ])
                    }))
                ])
            }))
        ])
    })

    with apply_configuration(form_fields_maximum_depth=1), \
            pytest.raises(expected_exception=LimitReachedError, match=r"^Reached maximum allowed form field depth\.$"):
        writer.get_fields(retval={}, tree=tree, _visited=set())


def _build_deep_named_dest_writer(depth: int) -> PdfWriter:
    writer = PdfWriter()
    writer.add_blank_page(width=10, height=10)

    leaf = DictionaryObject()
    leaf[NameObject("/Names")] = ArrayObject(
        [
            NameObject("/dest1"),
            ArrayObject([writer.pages[0].indirect_reference, NameObject("/Fit")]),
        ]
    )
    current = writer._add_object(leaf)
    for _ in range(depth - 1):
        node = DictionaryObject()
        node[NameObject("/Kids")] = ArrayObject([current])
        current = writer._add_object(node)

    names = DictionaryObject()
    names[NameObject("/Dests")] = current
    writer._root_object[NameObject("/Names")] = writer._add_object(names)
    return writer


def test_named_destinations__maximum_depth() -> None:
    writer = _build_deep_named_dest_writer(depth=5)
    with apply_configuration(named_destinations_maximum_depth=2), \
            pytest.raises(
                expected_exception=LimitReachedError,
                match=r"^Maximum named destination depth exceeded:",
            ):
        _ = writer.named_destinations


def test_named_destinations__maximum_entries() -> None:
    writer = _build_deep_named_dest_writer(depth=10)
    with apply_configuration(named_destinations_maximum_entries=3), \
            pytest.raises(
                expected_exception=LimitReachedError,
                match=r"^Maximum named destination entry limit exceeded:",
            ):
        _ = writer.named_destinations


def test_named_destinations__within_limits() -> None:
    writer = _build_deep_named_dest_writer(depth=3)
    with apply_configuration(
        named_destinations_maximum_depth=100,
        named_destinations_maximum_entries=100_000,
    ):
        dests = writer.named_destinations
    assert "dest1" in dests or "/dest1" in dests


def test_get_num_pages__forged_count_after_decrypt():
    """The unvalidated /Pages /Count must not be used once the document is decrypted."""
    writer = PdfWriter()
    writer.add_blank_page(100, 100)
    pages = cast(DictionaryObject, writer.root_object["/Pages"])
    pages[NameObject("/Count")] = NumberObject(42)
    writer.encrypt("")
    stream = BytesIO()
    writer.write(stream)
    stream.seek(0)

    reader = PdfReader(stream)
    reader.decrypt("")
    assert len(reader.pages) == 1
    assert reader.page_labels == ["1"]


@pytest.mark.timeout(5)
def test_flatten__page_tree_maximum_page_entries() -> None:
    page_key_count = pages_per_intermediate_node = top_level_child_count = 200

    keys = b"".join(b" /K%d 0" % i for i in range(page_key_count))
    leaf = b"<< /Type /Page /MediaBox [0 0 9 9]" + keys + b" >>"
    a_kids = b" ".join(b"4 0 R" for _ in range(pages_per_intermediate_node))
    a_node = b"<< /Type /Pages /Kids [" + a_kids + b"] /Count %d >>" % pages_per_intermediate_node
    top_kids = b" ".join(b"3 0 R" for _ in range(top_level_child_count))
    top_node = b"<< /Type /Pages /Kids [" + top_kids + b"] /Count %d >>" % (
        top_level_child_count * pages_per_intermediate_node
    )
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        top_node,
        a_node,
        leaf,
    ]
    buf = bytearray(b"%PDF-1.7\n")
    offsets = []
    for index, obj in enumerate(objects, start=1):
        offsets.append(len(buf))
        buf += b"%d 0 obj\n" % index + obj + b"\nendobj\n"
    xref_offset = len(buf)
    buf += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    for offset in offsets:
        buf += b"%010d 00000 n \n" % offset
    buf += (
        b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n"
        % (len(objects) + 1, xref_offset)
    )
    data = bytes(buf)

    reader = PdfReader(BytesIO(data))
    with pytest.raises(expected_exception=LimitReachedError, match=r"^Maximum page tree page entry limit exceeded!"):
        _ = len(reader.pages)  # Trigger flattening


def test_xfa__work_limit() -> None:
    writer = PdfWriter()
    writer.add_blank_page(width=10, height=10)

    n_fields = 100
    field_content = b"A" * 1_000
    fields = []
    for _ in range(n_fields):
        stream = ContentStream(stream=None, pdf=None)
        stream.set_data(field_content)
        fields.append(writer._add_object(stream))

    xfa = ArrayObject()
    for index, field in enumerate(fields):
        xfa.append(TextStringObject(f"tag{index}"))
        xfa.append(field)

    writer.root_object[NameObject("/AcroForm")] = DictionaryObject({
        NameObject("/XFA"): xfa,
    })

    with apply_configuration(xfa_decoding_work_maximum_length=5_000), \
            pytest.raises(
                expected_exception=LimitReachedError,
                match=r"^XFA decoding exceeded the maximum accumulated decoding work of 5000 bytes\.$"
            ):
        _ = writer.xfa


def test_get_named_dest_root__dests_without_names_array():
    """
    Named destinations can be added to a /Dests name tree without a /Names array.

    The /Dests entry of the name dictionary is the root of a name tree
    (ISO 32000-2:2020, 7.7.4, Table 32, and 7.9.6). get_named_dest_root()
    returns an empty array and stores it as /Names of that root, so a
    destination added afterwards is written and read back.

    /Names means two different things at two levels of the same structure.
    /Dests sits between those two levels.

    Catalog
    └── /Names  → the name dictionary                (7.7.4, Table 32)
        ├── /Dests       → root of a name tree       (7.9.6, Table 36)
        │   └── /Names   → [(first) dest1 (second) dest2 …]
        ├── /EmbeddedFiles → another name tree
        └── /JavaScript    → another name tree

    1. Catalog /Names is the name dictionary.
       It holds one name tree per category:
        /Dests for named destinations,
        /EmbeddedFiles for attachments,
        /JavaScript, and so on.
    2. /Dests is the root node of the name tree for destinations.
    3. /Names inside a tree node is the flat key/value array of that tree:
        [key1 value1 key2 value2 …].
        A large tree uses /Kids in its place, pointing to child nodes
        that hold the /Names arrays.

    Per Table 36, the root node has *exactly one* of the two:
    /Kids is "present in the root node if and only if Names is not present".
    So a root with neither is invalid.

    What the test builds is exactly that invalid case.
    It then checks two things:
    1. get_named_dest_root() repairs the root by adding
       an empty key/value array: dests["/Names"] == [].
    2. add_named_destination("first", 0) puts "first" into that array,
       and the name is still there after writing the file and reading it back.
    """
    writer = PdfWriter()
    writer.add_blank_page(72, 72)
    dests = DictionaryObject()  # tree root with neither /Names nor /Kids
    # catalog /Names → name dictionary → /Dests:
    writer.root_object[NameObject("/Names")] = DictionaryObject({NameObject("/Dests"): dests})

    assert writer.get_named_dest_root() == []
    assert dests["/Names"] == []

    writer.add_named_destination("first", 0)
    output = BytesIO()
    writer.write(output)
    assert list(PdfReader(output).named_destinations) == ["first"]


def test_named_destinations__entries_without_destination_are_skipped():
    """
    Named destinations without a destination are skipped, and the others are kept.

    The value of a named destination is a destination array or a dictionary
    whose /D entry is one (ISO 32000-2:2020, 12.3.2.4). This holds for both
    places a document can keep its named destinations: the /Dests name tree
    of the name dictionary (7.7.4, Table 32) and the /Dests dictionary of the
    catalog used by PDF 1.1 (7.7.2, Table 29).
    """
    writer = PdfWriter()
    writer.add_blank_page(72, 72)
    page = writer.pages[0].indirect_reference
    no_destination = DictionaryObject({NameObject("/S"): NameObject("/GoTo")})
    with_destination = DictionaryObject({NameObject("/D"): ArrayObject([page, NameObject("/Fit")])})

    # Name tree in the /Names dictionary (PDF 1.2+).
    writer.root_object[NameObject("/Names")] = DictionaryObject({
        NameObject("/Dests"): DictionaryObject({
            NameObject("/Names"): ArrayObject([
                TextStringObject("missing"), no_destination,
                TextStringObject("present"), with_destination,
            ]),
        }),
    })
    assert list(writer.named_destinations) == ["present"]

    # /Dests dictionary in the document catalog (PDF 1.1).
    del writer.root_object["/Names"]
    writer.root_object[NameObject("/Dests")] = DictionaryObject({
        NameObject("/missing"): no_destination,
        NameObject("/present"): with_destination,
    })
    assert list(writer.named_destinations) == ["/present"]


@pytest.mark.enable_socket
@pytest.mark.parametrize(
    ("path", "name", "expected_type"),
    [
        pytest.param(
            RESOURCE_ROOT / "outlines-with-invalid-destinations.pdf", "section.1", IndirectObject, id="page-reference"
        ),
        pytest.param(
            RESOURCE_ROOT / "outlines-with-invalid-destinations.pdf", "section.6", NullObject, id="invalid-page"
        ),
        pytest.param(
            "central.pdf",
            "/file:///tmp/wktemp-794fd81a-d773-4e42-8327-b35c3883952d.html#top",
            NumberObject,
            id="page-number",
        ),
    ],
)
def test_destination_page__first_element_of_destination_array(
    path: Path | str, name: str, expected_type: type
) -> None:
    """
    Destination.page returns the page entry of the destination array as it is.

    ISO 32000-2:2020, 12.3.2.2: the first element of an explicit destination is an indirect
    reference to the page object, or a page number in a remote or embedded go-to action. Files that
    do not follow this give other objects: section.6 of outlines-with-invalid-destinations.pdf
    points to null, and the named destinations of central.pdf (#471) hold page numbers.
    """
    if isinstance(path, str):
        url = "https://github.com/py-pdf/pypdf/files/10704333/central.pdf"
        source: Path | BytesIO = BytesIO(get_data_from_url(url=url, name=path))
    else:
        source = path
    reader = PdfReader(source)

    page = reader.named_destinations[name].page

    assert type(page) is expected_type


@pytest.mark.parametrize(
    "create_document",
    [
        pytest.param(PdfReader, id="reader"),
        pytest.param(lambda path: PdfWriter(clone_from=path), id="writer"),
    ],
)
@pytest.mark.parametrize(
    ("get_page", "expected"),
    [
        pytest.param(lambda document: document.pages[1].indirect_reference, 1, id="page-reference"),
        pytest.param(lambda document: document.pages[1], 1, id="page-object"),
        pytest.param(lambda _: DictionaryObject({NameObject("/Type"): NameObject("/Page")}), None,
                     id="direct-page-dictionary"),
    ],
)
def test_get_destination_page_number__page_given_as_object(create_document, get_page, expected) -> None:
    """
    The page number of a destination is found when it was built with the page object.

    Destination() accepts the page dictionary as well as its reference, and keeps the
    reference of a PageObject of the document; a dictionary that is no object of the
    document has no page number. ISO 32000-2:2020, 12.3.2.2, Table 149.
    """
    document = create_document(RESOURCE_ROOT / "pdflatex-outline.pdf")
    destination = Destination("Destination", get_page(document), Fit.fit())

    assert document.get_destination_page_number(destination) == expected


@pytest.mark.timeout(5)
@pytest.mark.parametrize(
    "key",
    [
        "/Names",
        "/Dests"
    ]
)
def test_named_destinations__names_limit(key: str) -> None:
    writer = PdfWriter()

    names = [TextStringObject(f"name{i}") for i in range(3)]
    if key == "/Names":
        tree = TreeObject()
        tree[NameObject(key)] = ArrayObject(
            item
            for name in names
            for item in (name, NullObject())
        )
    else:
        tree = DictionaryObject({
            name: NullObject() for name in names
        })
    writer.root_object[NameObject("/Names")] = DictionaryObject({NameObject("/Dests"): writer._add_object(tree)})

    with apply_configuration(named_destinations_maximum_entries=2), pytest.raises(
            expected_exception=LimitReachedError,
            match=r"^Maximum named destination entry limit exceeded: 4 > 2\.$",
    ):
        _ = writer.named_destinations
