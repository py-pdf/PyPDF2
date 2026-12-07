"""Test the pypdf._writer module."""

import re
import shutil
import subprocess
import zlib
from collections.abc import Callable
from io import BytesIO
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, cast
from unittest import mock

import pytest

from pypdf import (
    ImageType,
    ObjectDeletionFlag,
    PageObject,
    PdfReader,
    PdfWriter,
    Transformation,
    apply_configuration,
)
from pypdf._doc_common import PdfDocCommon
from pypdf._utils import get_stream_data
from pypdf._writer import _NamedDestinationIndex, _RootPagePrefix
from pypdf.annotations import Link, Text
from pypdf.constants import FieldDictionaryAttributes
from pypdf.errors import DeprecationError, LimitReachedError, PageSizeNotDefinedError, PdfReadError, PyPdfError
from pypdf.generic import (
    ArrayObject,
    ByteStringObject,
    ContentStream,
    DecodedStreamObject,
    Destination,
    DictionaryObject,
    EncodedStreamObject,
    Fit,
    IndirectObject,
    NameObject,
    NullObject,
    NumberObject,
    RectangleObject,
    StreamObject,
    TextStringObject,
    TreeObject,
)
from pypdf.generic._font import Font
from pypdf.generic._viewerpref import BOX_NAMES

from . import RESOURCE_ROOT, SAMPLE_ROOT, get_data_from_url, is_sublist
from .test_images import image_similarity

GHOSTSCRIPT_BINARY = shutil.which("gs")


def _generation_collision_pdf() -> BytesIO:
    objects = {
        1: b"<< /Type /Catalog /Pages 2 0 R >>",
        2: b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        3: b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 100 100] /Refs [5 0 R 5 1 R] >>",
        5: b"<< /Title (generation zero) >>",
    }
    data = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = {}
    for number, body in objects.items():
        offsets[number] = len(data)
        data.extend(f"{number} 0 obj\n".encode())
        data.extend(body)
        data.extend(b"\nendobj\n")

    first_xref = len(data)
    data.extend(b"xref\n0 6\n")
    for number in range(6):
        if number in offsets:
            data.extend(f"{offsets[number]:010d} 00000 n \n".encode())
        else:
            data.extend(b"0000000000 65535 f \n")
    data.extend(b"trailer\n<< /Size 6 /Root 1 0 R >>\n")
    data.extend(f"startxref\n{first_xref}\n%%EOF\n".encode())

    second_offset = len(data)
    data.extend(b"5 1 obj\n<< /Title (generation one) >>\nendobj\n")
    second_xref = len(data)
    data.extend(b"xref\n0 1\n0000000000 65535 f \n5 1\n")
    data.extend(f"{second_offset:010d} 00001 n \n".encode())
    data.extend(f"trailer\n<< /Size 6 /Root 1 0 R /Prev {first_xref} >>\n".encode())
    data.extend(f"startxref\n{second_xref}\n%%EOF\n".encode())
    return BytesIO(data)


def _get_write_target(convert) -> Any:
    if convert is BytesIO:
        return BytesIO()
    with NamedTemporaryFile(suffix=".pdf", delete=False) as temporary:
        return convert(temporary.name)


def test_writer_exception_non_binary(tmp_path, caplog):
    src = RESOURCE_ROOT / "pdflatex-outline.pdf"

    reader = PdfReader(src)
    writer = PdfWriter()
    writer.add_page(reader.pages[0])

    with open(tmp_path / "out.txt", "w") as fp, pytest.raises(TypeError):
        writer.write_stream(fp)
    ending = "to write to is not in binary mode. It may not be written to correctly.\n"
    assert caplog.text.endswith(ending)


def test_writer_clone():
    src = RESOURCE_ROOT / "pdflatex-outline.pdf"

    reader = PdfReader(src)
    writer = PdfWriter(clone_from=reader)
    assert len(writer.pages) == 4
    assert isinstance(writer.pages[0], PageObject)

    writer = PdfWriter(clone_from=src)
    assert len(writer.pages) == 4
    assert isinstance(writer.pages[0], PageObject)


@pytest.mark.parametrize("strict", [True, False])
@pytest.mark.parametrize("use_clone_from", [True, False], ids=("clone-from", "append"))
def test_writer_clone__preserves_object_generation(strict, use_clone_from):
    reader = PdfReader(_generation_collision_pdf(), strict=strict)
    source_references = reader.pages[0]["/Refs"]
    assert [(reference.idnum, reference.generation) for reference in source_references] == [(5, 0), (5, 1)]
    assert [reference.get_object()["/Title"] for reference in source_references] == [
        "generation zero",
        "generation one",
    ]

    if use_clone_from:
        writer = PdfWriter(clone_from=reader)
    else:
        writer = PdfWriter()
        writer.append(reader)
    output = BytesIO()
    writer.write(output)

    references = PdfReader(output, strict=strict).pages[0]["/Refs"]
    assert [reference.get_object()["/Title"] for reference in references] == [
        "generation zero",
        "generation one",
    ]


def test_clone_metadata():
    src = RESOURCE_ROOT / "pdflatex-outline.pdf"
    reader = PdfReader(src)

    writer = PdfWriter(clone_from=reader)
    writer.add_metadata({"/foo": "bar"})
    assert writer.metadata == {
        **reader.metadata,
        "/foo": "bar",
    }

    writer = PdfWriter()
    writer.clone_document_from_reader(reader)
    writer.add_metadata({"/foo": "bar"})
    assert writer.metadata == {
        **reader.metadata,
        "/foo": "bar",
    }
    writer.metadata = None
    writer.add_metadata({"/foo": "bar"})
    assert writer.metadata == {"/foo": "bar"}

    writer = PdfWriter()
    writer.clone_reader_document_root(reader)
    writer.add_metadata({"/foo": "bar"})
    assert writer.metadata == {"/foo": "bar"}


def test_writer_clone_bookmarks():
    # Arrange
    src = RESOURCE_ROOT / "Seige_of_Vicksburg_Sample_OCR-crazyones-merged.pdf"
    reader = PdfReader(src)
    writer = PdfWriter()

    # Act + test cat
    cat = ""

    def cat1(p) -> None:
        nonlocal cat
        cat += p.__repr__()

    writer.clone_document_from_reader(reader, cat1)
    assert "/Page" in cat
    assert writer.pages[0].raw_get("/Parent") == writer._pages
    writer.add_outline_item(title="Page 1", page_number=0)
    writer.add_outline_item(title="Page 2", page_number=1)

    # Assert
    bytes_stream = BytesIO()
    writer.write(bytes_stream)
    bytes_stream.seek(0)
    reader2 = PdfReader(bytes_stream)
    assert len(reader2.pages) == len(reader.pages)
    assert len(reader2.outline) == 2

    # test with append
    writer = PdfWriter()
    writer.append(reader)
    writer.add_outline_item(title="Page 1", page_number=0)
    writer.add_outline_item(title="Page 2", page_number=1)

    # Assert
    bytes_stream = BytesIO()
    writer.write(bytes_stream)
    bytes_stream.seek(0)
    reader2 = PdfReader(bytes_stream)
    assert len(reader2.pages) == len(reader.pages)
    assert len(reader2.outline) == 2


def writer_operate(writer: PdfWriter) -> None:
    """
    To test the writer that initialized by each of the four usages.

    Args:
        writer: A PdfWriter object

    """
    pdf_path = RESOURCE_ROOT / "crazyones.pdf"
    pdf_outline_path = RESOURCE_ROOT / "pdflatex-outline.pdf"

    reader = PdfReader(pdf_path)
    reader_outline = PdfReader(pdf_outline_path)

    page = reader.pages[0]
    with pytest.raises(PageSizeNotDefinedError) as exc:
        writer.add_blank_page()
    assert exc.value.args == ()
    writer.insert_page(page, 1)
    writer.insert_page(reader_outline.pages[0], 0)
    writer.add_outline_item_destination(page)
    writer.remove_links()
    writer.add_outline_item_destination(page)
    oi = writer.add_outline_item(
        title="An outline item",
        page_number=0,
        parent=None,
        color=(255, 0, 15),
        bold=True,
        italic=True,
        fit=Fit.fit_box_vertically(10),
    )
    writer.add_outline_item(
        title="The XYZ fit",
        page_number=0,
        parent=oi,
        color=(255, 0, 15),
        bold=True,
        italic=True,
        fit=Fit.xyz(left=10, top=20, zoom=3),
    )
    writer.add_outline_item(
        title="The XYZ fit no args", page_number=0, parent=oi, color=(255, 0, 15), bold=True, italic=True, fit=Fit.xyz()
    )
    writer.add_outline_item(
        title="The FitH fit",
        page_number=0,
        parent=oi,
        color=(255, 0, 15),
        bold=True,
        italic=True,
        fit=Fit.fit_horizontally(top=10),
    )
    writer.add_outline_item(
        title="The FitV fit",
        page_number=0,
        parent=oi,
        color=(255, 0, 15),
        bold=True,
        italic=True,
        fit=Fit.fit_vertically(left=10),
    )
    writer.add_outline_item(
        title="The FitR fit",
        page_number=0,
        parent=oi,
        color=(255, 0, 15),
        bold=True,
        italic=True,
        fit=Fit.fit_rectangle(left=10, bottom=20, right=30, top=40),
    )
    writer.add_outline_item(
        title="The FitB fit", page_number=0, parent=oi, color=(255, 0, 15), bold=True, italic=True, fit=Fit.fit_box()
    )
    writer.add_outline_item(
        title="The FitBH fit",
        page_number=0,
        parent=oi,
        color=(255, 0, 15),
        bold=True,
        italic=True,
        fit=Fit.fit_box_horizontally(top=10),
    )
    writer.add_outline_item(
        title="The FitBV fit",
        page_number=0,
        parent=oi,
        color=(255, 0, 15),
        bold=True,
        italic=True,
        fit=Fit.fit_box_vertically(left=10),
    )
    writer.add_blank_page()
    writer.add_uri(2, "https://example.com", RectangleObject([0, 0, 100, 100]))
    writer.add_uri(2, "https://example.com", RectangleObject([0, 0, 100, 100]))
    writer.add_annotation(
        page_number=2,
        annotation=Link(target_page_index=1, rect=RectangleObject([0, 0, 100, 100])),
    )
    assert writer._get_page_layout() is None
    writer.page_layout = "broken"
    assert writer.page_layout == "broken"
    writer.page_layout = NameObject("/SinglePage")
    assert writer._get_page_layout() == "/SinglePage"
    assert writer._get_page_mode() is None
    writer.page_mode = "/UseNone"
    assert writer._get_page_mode() == "/UseNone"
    writer.page_mode = NameObject("/UseOC")
    assert writer._get_page_mode() == "/UseOC"
    writer.insert_blank_page(width=100, height=100)
    page = writer.insert_blank_page(width=100)
    assert page.mediabox.height == 100
    page = writer.insert_blank_page(height=100)
    assert page.mediabox.width == 100
    writer.insert_blank_page()  # without parameters

    writer.remove_images()

    writer.add_metadata(reader.metadata)
    writer.add_metadata({"/Author": "Martin Thoma"})
    writer.add_metadata({"/MyCustom": 1234})

    writer.add_attachment("foobar.gif", b"foobarcontent")

    # Check that every key in _idnum_hash is correct
    objects_hash = [o.hash_value() for o in writer._objects]
    for k, v in writer._idnum_hash.items():
        assert v.pdf == writer
        assert k in objects_hash, f"Missing {v}"


def test_insert_blank_page():
    writer = PdfWriter(clone_from=RESOURCE_ROOT / "crazyones.pdf")

    old_page_count = len(writer.pages)

    old_page = writer.pages[0]
    page = writer.insert_blank_page(index=0)
    assert len(writer.pages) == old_page_count + 1
    assert page.mediabox.width == old_page.mediabox.width
    assert page.mediabox.height == old_page.mediabox.height

    old_page = writer.pages[0]
    page = writer.insert_blank_page(width=10, index=0)
    assert len(writer.pages) == old_page_count + 2
    assert page.mediabox.width == 10
    assert page.mediabox.height == old_page.mediabox.height

    old_page = writer.pages[0]
    page = writer.insert_blank_page(width=-10, index=0)
    assert len(writer.pages) == old_page_count + 3
    assert page.mediabox.width == old_page.mediabox.width
    assert page.mediabox.height == old_page.mediabox.height

    old_page = writer.pages[0]
    page = writer.insert_blank_page(height=20, index=0)
    assert len(writer.pages) == old_page_count + 4
    assert page.mediabox.width == old_page.mediabox.width
    assert page.mediabox.height == 20

    old_page = writer.pages[0]
    page = writer.insert_blank_page(height=-20, index=0)
    assert len(writer.pages) == old_page_count + 5
    assert page.mediabox.width == old_page.mediabox.width
    assert page.mediabox.height == old_page.mediabox.height

    page = writer.insert_blank_page(width=30, height=40, index=0)
    assert len(writer.pages) == old_page_count + 6
    assert page.mediabox.width == 30
    assert page.mediabox.height == 40

    old_page = writer.pages[0]
    page = writer.insert_blank_page(width=-30, height=-40, index=0)
    assert len(writer.pages) == old_page_count + 7
    assert page.mediabox.width == old_page.mediabox.width
    assert page.mediabox.height == old_page.mediabox.height

    page = writer.insert_blank_page(width=50, height=60, index=len(writer.pages))
    assert len(writer.pages) == old_page_count + 8
    assert page.mediabox.width == 50
    assert page.mediabox.height == 60

    old_page = writer.pages[0]
    page = writer.insert_blank_page(width=-50, height=-60, index=-len(writer.pages))
    assert len(writer.pages) == old_page_count + 9
    assert page.mediabox.width == old_page.mediabox.width
    assert page.mediabox.height == old_page.mediabox.height

    page = writer.insert_blank_page(width=70, height=80, index=len(writer.pages) // 2)
    assert len(writer.pages) == old_page_count + 10
    assert page.mediabox.width == 70
    assert page.mediabox.height == 80

    page = writer.insert_blank_page(width=70, height=80, index=-len(writer.pages) // 2)
    assert len(writer.pages) == old_page_count + 11
    assert page.mediabox.width == 70
    assert page.mediabox.height == 80

    num_pages = len(writer.pages)

    with pytest.raises(
        IndexError,
        match=re.escape(f"Index should be in range [-{num_pages}, {num_pages}]"),
    ):
        page = writer.insert_blank_page(width=90, height=100, index=len(writer.pages) + 1)

    with pytest.raises(
        IndexError,
        match=re.escape(f"Index should be in range [-{num_pages}, {num_pages}]"),
    ):
        page = writer.insert_blank_page(width=-90, height=-100, index=-len(writer.pages) - 1)


@pytest.mark.parametrize(
    ("width", "height"),
    [
        pytest.param(72, 72, id="both"),
        pytest.param(72, None, id="width-only"),
        pytest.param(None, 72, id="height-only"),
    ],
)
def test_insert_blank_page__no_pages_yet(width, height):
    """A writer with no pages looked up the size of a page that does not exist."""
    writer = PdfWriter()

    if width is None or height is None:
        with pytest.raises(PageSizeNotDefinedError):
            writer.insert_blank_page(width=width, height=height)
        return

    page = writer.insert_blank_page(width=width, height=height)
    assert len(writer.pages) == 1
    assert page.mediabox.width == width
    assert page.mediabox.height == height


def test_insert_blank_page__no_pages_yet_and_no_size():
    """Matches add_blank_page, which raises rather than an opaque IndexError."""
    with pytest.raises(PageSizeNotDefinedError):
        PdfWriter().insert_blank_page()


def _build_writer_with_page_tree(
    kids_layout: list[Any],
    *,
    root_count: int | None = None,
    indirect_count: bool = False,
    indirect_kids: bool = False,
    untyped_page: int | None = None,
    inline_page: int | None = None,
    other_generation_of_page: int | None = None,
) -> PdfWriter:
    """Build the page tree from a layout like [0, [1, 2], 3], where numbers are pages and lists are nodes."""
    writer = PdfWriter()
    pages = [writer.add_blank_page(width, 10).indirect_reference for width in range(1, 5)]
    root = cast(DictionaryObject, writer.root_object["/Pages"])

    def build_kids(layout: list[Any], parent: IndirectObject) -> tuple[ArrayObject, int]:
        kids = ArrayObject()
        page_count = 0
        for item in layout:
            if isinstance(item, int):
                pages[item].get_object()[NameObject("/Parent")] = parent
                kids.append(pages[item].get_object() if item == inline_page else pages[item])
                page_count += 1
                continue
            node = DictionaryObject({NameObject("/Type"): NameObject("/Pages"), NameObject("/Parent"): parent})
            node_reference = writer._add_object(node)
            node_kids, node_count = build_kids(item, node_reference)
            node[NameObject("/Kids")] = node_kids
            node[NameObject("/Count")] = NumberObject(node_count)
            kids.append(node_reference)
            page_count += node_count
        return kids, page_count

    kids, page_count = build_kids(kids_layout, root.indirect_reference)
    if other_generation_of_page is not None:
        # The writer resolves a reference by its object number only.
        kids.append(IndirectObject(pages[other_generation_of_page].idnum, 1, writer))
        page_count += 1
    root[NameObject("/Kids")] = writer._add_object(kids) if indirect_kids else kids
    count = NumberObject(root_count or page_count)
    root[NameObject("/Count")] = writer._add_object(count) if indirect_count else count
    if untyped_page is not None:
        del pages[untyped_page].get_object()[NameObject("/Type")]
    return writer


def _get_page_position(writer: PdfWriter, page_number: int, *, walk_tree: bool) -> object:
    get_page_in_node = PdfDocCommon._get_page_in_node if walk_tree else PdfWriter._get_page_in_node
    try:
        node, index = get_page_in_node(writer, page_number)
    except (KeyError, PyPdfError, TypeError) as exception:
        return repr(exception)
    return node.indirect_reference, index


def _assert_page_positions_as_in_tree_walk(writer: PdfWriter) -> None:
    for page_number in range(-1, len(writer.pages) + 2):
        expected = _get_page_position(writer, page_number, walk_tree=True)
        assert _get_page_position(writer, page_number, walk_tree=False) == expected


@pytest.mark.parametrize(
    ("kids_layout", "tree_options"),
    [
        pytest.param([0, 1, 2, 3], {}, id="flat"),
        pytest.param([0, [1, 2], 3], {}, id="nested"),
        pytest.param([0, 1, 2, 3], {"root_count": 2}, id="root-count-too-small"),
        pytest.param([0, 1, 2, 3], {"root_count": 6}, id="root-count-too-large"),
        pytest.param([0, 1, 2, 3], {"indirect_count": True}, id="indirect-count"),
        pytest.param([0, 1, 2, 3], {"indirect_kids": True}, id="indirect-kids"),
        pytest.param([0, 1, 2, 3], {"untyped_page": 1}, id="page-without-type"),
        pytest.param([0, 1, 2, 3], {"inline_page": 1}, id="inline-page"),
        pytest.param([0, 1, 1, 2], {}, id="page-referenced-twice"),
        pytest.param([[0, 1], 1], {}, id="page-referenced-twice-at-different-levels"),
        pytest.param([0, 1, 2], {"other_generation_of_page": 1}, id="page-referenced-with-other-generation"),
    ],
)
def test_get_page_in_node__same_as_tree_walk(kids_layout, tree_options):
    writer = _build_writer_with_page_tree(kids_layout, **tree_options)
    _assert_page_positions_as_in_tree_walk(writer)


def test_insert_page__root_kids_are_checked_once():
    writer = PdfWriter()
    for _ in range(3):
        writer.add_blank_page(10, 10)
    with mock.patch.object(PdfDocCommon, "_get_page_in_node") as walk_tree, mock.patch.object(
        _RootPagePrefix, "_is_new_page", autospec=True, side_effect=_RootPagePrefix._is_new_page
    ) as is_new_page:
        for index in (0, 2, 4):
            writer.insert_blank_page(5, 5, index=index)
    walk_tree.assert_not_called()
    # Each lookup checks one more kid, and each insertion records the new kid.
    assert is_new_page.call_count == 6
    assert [page.mediabox.width for page in writer.pages] == [5, 10, 5, 10, 5, 10]


def test_insert_page__root_with_pages_before_a_node():
    writer = _build_writer_with_page_tree([0, 1, [2, 3]])
    with mock.patch.object(
        PdfDocCommon, "_get_page_in_node", autospec=True, side_effect=PdfDocCommon._get_page_in_node
    ) as walk_tree:
        writer.insert_blank_page(5, 10, index=0)
        writer.insert_blank_page(6, 10, index=1)
        assert walk_tree.call_count == 0
        writer.insert_blank_page(7, 10, index=4)
        assert walk_tree.call_count == 1
    stream = BytesIO()
    writer.write(stream)
    assert [page.mediabox.width for page in PdfReader(stream).pages] == [5, 6, 1, 2, 7, 3, 4]


def test_insert_page__root_kids_after_changes():
    writer = PdfWriter()
    for width in (1, 2, 3):
        writer.add_blank_page(width, 10)
    writer.insert_blank_page(4, 10, index=0)
    writer.add_blank_page(8, 10)
    del writer.pages[1]
    writer.add_blank_page(5, 10)
    writer.insert_blank_page(6, 10, index=1)
    assert [page.mediabox.width for page in writer.pages] == [4, 6, 2, 3, 8, 5]
    _assert_page_positions_as_in_tree_walk(writer)

    writer.insert_page(writer.pages[3], index=0)
    _assert_page_positions_as_in_tree_walk(writer)

    other = PdfWriter()
    other.add_blank_page(7, 10)
    writer.insert_page(other.pages[0], index=0, excluded_keys=["/Type"])
    _assert_page_positions_as_in_tree_walk(writer)


def _insert_into_incremental_writer(insert: Callable[[PdfWriter, PdfReader], object], *, walk_tree: bool) -> object:
    writer = PdfWriter()
    for width in (1, 2):
        writer.add_blank_page(width, 10)
    stream = BytesIO()
    writer.write(stream)
    reader = PdfReader(stream)
    writer = PdfWriter(reader, incremental=True)
    tree_walk = PdfDocCommon._get_page_in_node if walk_tree else PdfWriter._get_page_in_node
    with mock.patch.object(PdfWriter, "_get_page_in_node", tree_walk):
        try:
            insert(writer, reader)
        except (KeyError, PyPdfError) as exception:
            return repr(exception)
    return [page.mediabox.width for page in writer.pages]


@pytest.mark.parametrize(
    "insert",
    [
        pytest.param(
            lambda writer, reader: (
                writer.insert_blank_page(9, 10, index=0),
                writer.insert_page(reader.pages[0], index=2),
                writer.insert_blank_page(8, 10, index=3),
            ),
            id="page-of-reader-twice",
        ),
        pytest.param(
            lambda writer, reader: (
                writer.insert_blank_page(9, 10, index=0),
                writer.insert_page(reader.pages[0], index=1, excluded_keys=["/Type"]),
            ),
            id="page-of-reader-without-type",
        ),
    ],
)
def test_insert_page__page_of_incremental_reader(insert):
    """Cloning a page of the reader reuses its object number, which can change the page tree."""
    expected = _insert_into_incremental_writer(insert, walk_tree=True)
    assert _insert_into_incremental_writer(insert, walk_tree=False) == expected


def test_insert_page__after_deleting_only_page_of_node():
    """Deleting the only page of a node removes two entries from writer.pages, see _VirtualList.__delitem__."""
    writer = _build_writer_with_page_tree([[0], [1, 2], 3])
    writer.add_blank_page(5, 10)
    stream = BytesIO()
    writer.write(stream)

    writer = PdfWriter(stream, incremental=True)
    del writer.pages[0]
    writer.insert_blank_page(9, 10, index=1)
    stream = BytesIO()
    writer.write(stream)
    assert [page.mediabox.width for page in PdfReader(stream).pages] == [2, 9, 3, 4, 5]


@pytest.mark.parametrize(
    ("convert", "needs_cleanup"),
    [
        pytest.param(str, True, id="str"),
        pytest.param(Path, True, id="path"),
        pytest.param(BytesIO, False, id="bytes-io"),
    ],
)
def test_writer_operations_by_traditional_usage(convert, needs_cleanup):
    write_data_here = _get_write_target(convert)
    writer = PdfWriter()
    writer_operate(writer)

    # finally, write "output" to pypdf-output.pdf
    if needs_cleanup:
        with open(write_data_here, "wb") as output_stream:
            writer.write(output_stream)
    else:
        output_stream = write_data_here
        writer.write(output_stream)

    if needs_cleanup:
        Path(write_data_here).unlink()


@pytest.mark.parametrize(
    ("convert", "needs_cleanup"),
    [
        pytest.param(str, True, id="str"),
        pytest.param(Path, True, id="path"),
        pytest.param(BytesIO, False, id="bytes-io"),
    ],
)
def test_writer_operations_by_semi_traditional_usage(convert, needs_cleanup):
    write_data_here = _get_write_target(convert)

    with PdfWriter() as writer:
        writer_operate(writer)

        # finally, write "output" to pypdf-output.pdf
        if needs_cleanup:
            with open(write_data_here, "wb") as output_stream:
                writer.write(output_stream)
        else:
            output_stream = write_data_here
            writer.write(output_stream)

    if needs_cleanup:
        Path(write_data_here).unlink()


@pytest.mark.parametrize(
    ("convert", "needs_cleanup"),
    [
        pytest.param(str, True, id="str"),
        pytest.param(Path, True, id="path"),
        pytest.param(BytesIO, False, id="bytes-io"),
    ],
)
def test_writer_operations_by_semi_new_traditional_usage(convert, needs_cleanup):
    write_data_here = _get_write_target(convert)

    with PdfWriter() as writer:
        writer_operate(writer)

        # finally, write "output" to pypdf-output.pdf
        writer.write(write_data_here)

    if needs_cleanup:
        Path(write_data_here).unlink()


@pytest.mark.parametrize(
    ("convert", "needs_cleanup"),
    [
        pytest.param(str, True, id="str"),
        pytest.param(Path, True, id="path"),
        pytest.param(BytesIO, False, id="bytes-io"),
    ],
)
def test_writer_operation_by_new_usage(convert, needs_cleanup):
    write_data_here = _get_write_target(convert)

    # This includes write "output" to pypdf-output.pdf
    with PdfWriter(write_data_here) as writer:
        writer_operate(writer)

    if needs_cleanup:
        Path(write_data_here).unlink()


@pytest.mark.parametrize(
    "input_path",
    [
        "side-by-side-subfig.pdf",
        "reportlab-inline-image.pdf",
    ],
)
def test_remove_images(pdf_file_path, input_path):
    pdf_path = RESOURCE_ROOT / input_path

    reader = PdfReader(pdf_path)
    writer = PdfWriter()

    page = reader.pages[0]
    writer.insert_page(page, 0)
    writer.remove_images()
    page_contents_stream = writer.pages[0]["/Contents"]._data
    assert len(page_contents_stream.strip())

    # finally, write "output" to pypdf-output.pdf
    with open(pdf_file_path, "wb") as output_stream:
        writer.write(output_stream)

    with open(pdf_file_path, "rb") as input_stream:
        reader = PdfReader(input_stream)
        if input_path == "side-by-side-subfig.pdf":
            extracted_text = reader.pages[0].extract_text()
            assert extracted_text
            assert "Lorem ipsum dolor sit amet" in extracted_text


@pytest.mark.enable_socket
def test_remove_images_sub_level():
    """
    remove_images() removes images nested in form XObjects.

    Issue #2103.
    """
    url = "https://github.com/py-pdf/pypdf/files/12394781/2210.03142-1.pdf"
    name = "iss2103.pdf"
    writer = PdfWriter(clone_from=BytesIO(get_data_from_url(url=url, name=name)))
    writer.remove_images()
    assert (
        len(
            [
                o.get_object()
                for o in writer.pages[0]["/Resources"]["/XObject"]["/Fm1"][
                    "/Resources"
                ]["/XObject"]["/Im1"]["/Resources"]["/XObject"].values()
                if not isinstance(o.get_object(), NullObject)
            ]
        )
        == 0
    )


@pytest.mark.parametrize(
    "input_path",
    [
        "side-by-side-subfig.pdf",
        "reportlab-inline-image.pdf",
    ],
)
def test_remove_text(input_path, pdf_file_path):
    pdf_path = RESOURCE_ROOT / input_path

    reader = PdfReader(pdf_path)
    writer = PdfWriter()

    page = reader.pages[0]
    writer.insert_page(page, 0)
    assert writer.pages[0].extract_text()
    writer.remove_text()
    assert writer.pages[0].extract_text() == ""

    # finally, write "output" to pypdf-output.pdf
    with open(pdf_file_path, "wb") as output_stream:
        writer.write(output_stream)


@pytest.mark.parametrize(
    ("to_delete", "expected"),
    [
        (ObjectDeletionFlag.TEXT | ObjectDeletionFlag.DRAWING_IMAGES, (False, False, 1)),
        (ObjectDeletionFlag.TEXT | ObjectDeletionFlag.LINKS, (False, True, 0)),
        (ObjectDeletionFlag.ALL_ANNOTATIONS | ObjectDeletionFlag.IMAGES, (True, False, 0)),
    ],
    ids=["text-and-drawings", "text-and-links", "annotations-and-images"],
)
def test_remove_objects_from_page__combined_flags(to_delete, expected):
    """Every part of a combined ObjectDeletionFlag is removed."""
    writer = PdfWriter()
    page = writer.add_blank_page(200, 200)
    writer._merge_content_stream_to_page(page, b"BT /F1 12 Tf (hello) Tj ET 0 0 50 50 re f")
    writer.add_annotation(0, Link(rect=(0, 0, 20, 20), url="https://example.com"))

    writer.remove_objects_from_page(writer.pages[0], to_delete)

    data = writer.pages[0].get_contents().get_data()
    assert (b"Tj" in data, b"re" in data, len(writer.pages[0].get("/Annots", []))) == expected


def test_remove_objects_from_page__list_keeps_text_filters():
    """text_filters also apply when to_delete is a list."""
    writer = PdfWriter()
    page = writer.add_blank_page(200, 200)
    writer._merge_content_stream_to_page(page, b"BT /F1 12 Tf (drop) Tj /F2 12 Tf (keep) Tj ET")

    writer.remove_objects_from_page(
        writer.pages[0], [ObjectDeletionFlag.TEXT], text_filters={"font_ids": ["/F1"]}
    )

    data = writer.pages[0].get_contents().get_data()
    assert b"(drop)" not in data
    assert b"(keep)" in data


def test_remove_objects_from_page__text_filters_only_narrow_text():
    """text_filters select which text goes, not which drawing operators go."""
    writer = PdfWriter()
    page = writer.add_blank_page(200, 200)
    writer._merge_content_stream_to_page(
        page, b"BT /F1 12 Tf (drop) Tj /F2 12 Tf (keep) Tj ET 0 0 50 50 re f"
    )

    writer.remove_objects_from_page(
        writer.pages[0],
        ObjectDeletionFlag.TEXT | ObjectDeletionFlag.DRAWING_IMAGES,
        text_filters={"font_ids": ["/F1"]},
    )

    data = writer.pages[0].get_contents().get_data()
    assert b"(drop)" not in data
    assert b"(keep)" in data
    assert b"re" not in data


def test_remove_objects_from_page__text_filters_follow_the_graphics_state():
    """Q restores the font a Tf set before the matching q, so the text after it uses that font."""
    writer = PdfWriter()
    page = writer.add_blank_page(200, 200)
    writer._merge_content_stream_to_page(
        page, b"BT /F1 12 Tf q /F2 12 Tf (inner) Tj Q (outer) Tj ET"
    )

    writer.remove_objects_from_page(
        writer.pages[0], ObjectDeletionFlag.TEXT, text_filters={"font_ids": ["/F2"]}
    )

    data = writer.pages[0].get_contents().get_data()
    assert b"(inner)" not in data
    assert b"(outer)" in data


def test_remove_objects_from_page__text_filters_with_unbalanced_q():
    """A Q that restores nothing keeps the font in force instead of raising."""
    writer = PdfWriter()
    page = writer.add_blank_page(200, 200)
    writer._merge_content_stream_to_page(
        page, b"BT /F1 12 Tf (before) Tj Q (after) Tj ET"
    )

    writer.remove_objects_from_page(
        writer.pages[0], ObjectDeletionFlag.TEXT, text_filters={"font_ids": ["/F1"]}
    )

    data = writer.pages[0].get_contents().get_data()
    assert b"(before)" not in data
    assert b"(after)" not in data


def test_remove_text_all_operators(pdf_file_path):
    stream = (
        b"BT "
        b"/F0 36 Tf "
        b"50 706 Td "
        b"36 TL "
        b"(The Tj operator) Tj "
        b'1 2 (The double quote operator) " '
        b"(The single quote operator) ' "
        b"ET"
    )
    pdf_data = (
        b"%%PDF-1.7\n"
        b"1 0 obj << /Count 1 /Kids [5 0 R] /Type /Pages >> endobj\n"
        b"2 0 obj << >> endobj\n"
        b"3 0 obj << >> endobj\n"
        b"4 0 obj << /Length %d >>\n"
        b"stream\n" + (b"%s\n" % stream) + b"endstream\n"
        b"endobj\n"
        b"5 0 obj << /Contents 4 0 R /CropBox [0.0 0.0 2550.0 3508.0]\n"
        b" /MediaBox [0.0 0.0 2550.0 3508.0] /Parent 1 0 R"
        b" /Resources << /Font << >> >>"
        b" /Rotate 0 /Type /Page >> endobj\n"
        b"6 0 obj << /Pages 1 0 R /Type /Catalog >> endobj\n"
        b"xref 1 6\n"
        b"%010d 00000 n\n"
        b"%010d 00000 n\n"
        b"%010d 00000 n\n"
        b"%010d 00000 n\n"
        b"%010d 00000 n\n"
        b"%010d 00000 n\n"
        b"trailer << /Root 6 0 R /Size 6 >>\n"
        b"startxref\n%d\n"
        b"%%%%EOF"
    )
    startx_correction = -1
    pdf_data = pdf_data % (
        len(stream),
        pdf_data.find(b"1 0 obj") + startx_correction,
        pdf_data.find(b"2 0 obj") + startx_correction,
        pdf_data.find(b"3 0 obj") + startx_correction,
        pdf_data.find(b"4 0 obj") + startx_correction,
        pdf_data.find(b"5 0 obj") + startx_correction,
        pdf_data.find(b"6 0 obj") + startx_correction,
        # startx_correction should be -1 due to double % at the beginning
        # inducing an error on startxref computation
        pdf_data.find(b"xref"),
    )
    pdf_stream = BytesIO(pdf_data)

    reader = PdfReader(pdf_stream, strict=False)
    writer = PdfWriter()

    page = reader.pages[0]
    writer.insert_page(page, 0)
    writer.remove_text()
    assert writer.pages[0].extract_text() == ""

    # finally, write "output" to pypdf-output.pdf
    with open(pdf_file_path, "wb") as output_stream:
        writer.write(output_stream)


@pytest.mark.parametrize(
    ("resources", "expected"),
    [
        pytest.param(NumberObject(1), "Resources are not a dictionary: 1", id="number"),
        pytest.param(ArrayObject(), "Resources are not a dictionary: []", id="array"),
        pytest.param(
            TextStringObject("x"), "Resources are not a dictionary: x", id="string"
        ),
        pytest.param(
            DictionaryObject({NameObject("/XObject"): NumberObject(1)}),
            "XObject resources are not a dictionary: 1",
            id="xobject-number",
        ),
        pytest.param(NullObject(), None, id="null"),
        pytest.param(
            DictionaryObject({NameObject("/XObject"): NullObject()}), None, id="xobject-null"
        ),
    ],
)
@pytest.mark.parametrize("method", ["remove_images", "remove_text"])
def test_remove_objects__resources_are_not_a_dictionary(caplog, method, resources, expected):
    """Malformed resources do not stop images or text from being removed."""
    writer = PdfWriter()
    page = writer.add_blank_page(width=72, height=72)
    page[NameObject("/Resources")] = resources
    content = DecodedStreamObject()
    content.set_data(
        b"BT /F1 12 Tf (Hello) Tj ET q 10 0 0 10 0 0 cm BI /W 1 /H 1 /BPC 8 /CS /G ID \x80 EI Q"
    )
    page[NameObject("/Contents")] = writer._add_object(content)

    getattr(writer, method)()

    data = page["/Contents"].get_object().get_data()
    if method == "remove_images":
        assert b"BI" not in data
        assert b"(Hello) Tj" in data
    else:
        assert b"(Hello)" not in data
        assert b"BI" in data
    if expected is None:
        assert caplog.text == ""
    else:
        assert expected in caplog.text


@pytest.mark.parametrize(
    ("annotations", "expected"),
    [
        pytest.param(NumberObject(4), "Annotations are not an array: 4", id="number"),
        pytest.param(TextStringObject("x"), "Annotations are not an array: x", id="string"),
        pytest.param(DictionaryObject(), "Annotations are not an array: {}", id="dictionary"),
    ],
)
@pytest.mark.parametrize("method", ["remove_annotations", "remove_links"])
def test_remove_annotations__annotations_are_not_an_array(caplog, method, annotations, expected):
    """An /Annots entry that is not an array is left as is, instead of raising a TypeError."""
    writer = PdfWriter()
    page = writer.add_blank_page(width=72, height=72)
    page[NameObject("/Annots")] = annotations

    if method == "remove_annotations":
        writer.remove_annotations(subtypes=None)
    else:
        writer.remove_links()

    assert page["/Annots"] == annotations
    assert expected in caplog.text


def test_remove_annotations__entries_are_not_dictionaries():
    """Entries that are not dictionaries have no subtype: they are kept by a filter and removed with all."""
    writer = PdfWriter()
    page = writer.add_blank_page(width=72, height=72)
    link = DictionaryObject({NameObject("/Subtype"): NameObject("/Link")})
    page[NameObject("/Annots")] = ArrayObject([NumberObject(1), TextStringObject("x"), link])

    writer.remove_annotations("/Link")
    assert page["/Annots"] == ArrayObject([NumberObject(1), TextStringObject("x")])

    writer.remove_annotations(subtypes=None)
    assert page["/Annots"] == ArrayObject()


def test_write_metadata(pdf_file_path):
    pdf_path = RESOURCE_ROOT / "crazyones.pdf"

    reader = PdfReader(pdf_path)
    writer = PdfWriter()

    writer.add_page(reader.pages[0])
    for page in reader.pages:
        writer.add_page(page)

    metadata = reader.metadata
    writer.add_metadata(metadata)

    writer.add_metadata({"/Title": "The Crazy Ones"})

    # finally, write data to pypdf-output.pdf
    with open(pdf_file_path, "wb") as output_stream:
        writer.write(output_stream)

    # Check if the title was set
    reader = PdfReader(pdf_file_path)
    metadata = reader.metadata
    assert metadata.get("/Title") == "The Crazy Ones"


def test_fill_form(pdf_file_path):
    reader = PdfReader(RESOURCE_ROOT / "form.pdf")
    writer = PdfWriter()

    writer.append(reader, [0])
    writer.append(RESOURCE_ROOT / "crazyones.pdf", [0])

    writer.update_page_form_field_values(
        writer.pages[0], {"foo": "some filled in text"}, flags=FieldDictionaryAttributes.FfBits.ReadOnly, flatten=True
    )

    # check if no fields to fill in the page
    writer.update_page_form_field_values(
        writer.pages[1], {"foo": "some filled in text"}, flags=FieldDictionaryAttributes.FfBits.ReadOnly, flatten=True
    )

    writer.update_page_form_field_values(
        writer.pages[0], {"foo": "some filled in text"}
    )

    # write "output" to pypdf-output.pdf
    with open(pdf_file_path, "wb") as output_stream:
        writer.write(output_stream)


def test_fill_form_with_qualified():
    reader = PdfReader(RESOURCE_ROOT / "form.pdf")
    reader.add_form_topname("top")

    writer = PdfWriter()
    writer.clone_document_from_reader(reader)
    writer.add_page(reader.pages[0])
    writer.update_page_form_field_values(
        writer.pages[0], {"top.foo": "filling"}, flags=FieldDictionaryAttributes.FfBits.ReadOnly
    )
    b = BytesIO()
    writer.write(b)

    reader2 = PdfReader(b)
    fields = reader2.get_fields()
    assert fields["top.foo"]["/V"] == "filling"


@pytest.mark.parametrize(
    ("use_128bit", "user_password", "owner_password"),
    [(True, "userpwd", "ownerpwd"), (False, "userpwd", "ownerpwd")],
    ids=["128-bit-key", "40-bit-key"],
)
def test_encrypt(use_128bit, user_password, owner_password, pdf_file_path):
    reader = PdfReader(RESOURCE_ROOT / "form.pdf")
    writer = PdfWriter()

    page = reader.pages[0]
    orig_text = page.extract_text()

    writer.add_page(page)

    writer.encrypt(
        owner_password=owner_password,
        user_password=user_password,
        use_128bit=use_128bit,
    )
    writer.encrypt(
        user_password=user_password,
        owner_password=owner_password,
        use_128bit=use_128bit,
    )

    # write "output" to pypdf-output.pdf
    with open(pdf_file_path, "wb") as output_stream:
        writer.write(output_stream)

    # Test that the data is not there in clear text
    with open(pdf_file_path, "rb") as input_stream:
        data = input_stream.read()
    # The field name as written unencrypted; a bare b"foo" turns up in about 1 in 1800 encrypted files.
    assert b"(foo)" not in data

    # Test the user password (str):
    reader = PdfReader(pdf_file_path, password="userpwd")
    new_text = reader.pages[0].extract_text()
    assert reader.metadata.get("/Producer") == "pypdf"
    assert new_text == orig_text

    # Test the owner password (str):
    reader = PdfReader(pdf_file_path, password="ownerpwd")
    new_text = reader.pages[0].extract_text()
    assert reader.metadata.get("/Producer") == "pypdf"
    assert new_text == orig_text

    # Test the user password (bytes):
    reader = PdfReader(pdf_file_path, password=b"userpwd")
    new_text = reader.pages[0].extract_text()
    assert reader.metadata.get("/Producer") == "pypdf"
    assert new_text == orig_text

    # Test the owner password (bytes):
    reader = PdfReader(pdf_file_path, password=b"ownerpwd")
    new_text = reader.pages[0].extract_text()
    assert reader.metadata.get("/Producer") == "pypdf"
    assert new_text == orig_text


def test_add_outline_item(pdf_file_path):
    reader = PdfReader(RESOURCE_ROOT / "pdflatex-outline.pdf")
    writer = PdfWriter()

    for page in reader.pages:
        writer.add_page(page)

    outline_item = writer.add_outline_item(
        title="An outline item",
        page_number=1,
        parent=None,
        color=(255, 0, 15),
        bold=True,
        italic=True,
        fit=Fit.fit(),
        is_open=False,
    )
    _o2a = writer.add_outline_item(
        title="Another", page_number=2, parent=outline_item, color=None, bold=False, italic=False, fit=Fit.fit()
    )
    _o2b = writer.add_outline_item(
        title="Another bis", page_number=2, parent=outline_item, color=None, bold=False, italic=False, fit=Fit.fit()
    )
    outline_item2 = writer.add_outline_item(
        title="An outline item 2",
        page_number=1,
        parent=None,
        color=(255, 0, 15),
        bold=True,
        italic=True,
        fit=Fit.fit(),
        is_open=True,
    )
    _o3a = writer.add_outline_item(
        title="Another 2", page_number=2, parent=outline_item2, color=None, bold=False, italic=False, fit=Fit.fit()
    )
    _o3b = writer.add_outline_item(
        title="Another 2bis", page_number=2, parent=outline_item2, color=None, bold=False, italic=False, fit=Fit.fit()
    )

    # write "output" to pypdf-output.pdf
    with open(pdf_file_path, "w+b") as output_stream:
        writer.write(output_stream)
        output_stream.seek(0)
        reader = PdfReader(output_stream)
        assert reader.trailer["/Root"]["/Outlines"]["/Count"] == 4
        assert reader.outline[0]["/Count"] == -2
        assert reader.outline[0]["/%is_open%"] == False  # noqa: E712
        assert reader.outline[2]["/Count"] == 2
        assert reader.outline[2]["/%is_open%"] == True  # noqa: E712
        assert reader.outline[1][0]["/Count"] == 0


def test_add_outline_item_collapsed():
    """Issue #2994: is_open=False must produce a collapsed outline item."""
    reader = PdfReader(RESOURCE_ROOT / "pdflatex-outline.pdf")
    writer = PdfWriter()

    for page in reader.pages:
        writer.add_page(page)

    parent = writer.add_outline_item(title="Parent Item", page_number=0, is_open=False)
    writer.add_outline_item(title="Child Item", page_number=0, parent=parent, is_open=False)

    with BytesIO() as output_stream:
        writer.write(output_stream)
        output_stream.seek(0)
        reader = PdfReader(output_stream)
        assert reader.outline[0]["/Count"] == -1
        # "/%is_open%" is a BooleanObject, not a native bool, so `is False`
        # would always fail; BooleanObject.__eq__ handles `== False` correctly.
        assert reader.outline[0]["/%is_open%"] == False  # noqa: E712


def test_add_outline_item__page_number_invalid_type():
    """An unsupported page_number type must raise a TypeError naming it."""
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)

    with pytest.raises(TypeError, match="page_number: invalid type"):
        writer.add_outline_item(title="Title", page_number="not-a-valid-type")


@pytest.mark.parametrize(
    ("is_open", "expected_count"),
    [
        (True, 2),
        (False, -2),
    ],
    ids=["open", "closed"],
)
def test_add_outline_item_nested_count(is_open, expected_count):
    """Issue #2994: /Count must propagate correctly across multiple children."""
    reader = PdfReader(RESOURCE_ROOT / "pdflatex-outline.pdf")
    writer = PdfWriter()

    for page in reader.pages:
        writer.add_page(page)

    parent = writer.add_outline_item(title="Parent Item", page_number=0, is_open=is_open)
    writer.add_outline_item(title="Child 1", page_number=0, parent=parent)
    writer.add_outline_item(title="Child 2", page_number=0, parent=parent)

    with BytesIO() as output_stream:
        writer.write(output_stream)
        output_stream.seek(0)
        reader = PdfReader(output_stream)
        assert reader.outline[0]["/Count"] == expected_count


def test_add_named_destination(pdf_file_path):
    reader = PdfReader(RESOURCE_ROOT / "pdflatex-outline.pdf")
    writer = PdfWriter()
    assert writer.get_named_dest_root() == []

    for page in reader.pages:
        writer.add_page(page)

    assert writer.get_named_dest_root() == []

    writer.add_named_destination(TextStringObject("A named dest"), 2)
    writer.add_named_destination(TextStringObject("A named dest2"), 2)
    writer.add_named_destination(TextStringObject("A named dest3"), page_number=2)
    writer.add_named_destination(TextStringObject("A named dest3"), page_number=2)

    root = writer.get_named_dest_root()
    assert root[0] == "A named dest"
    assert root[1].pdf == writer
    assert root[1].get_object()["/S"] == NameObject("/GoTo")
    assert root[1].get_object()["/D"][0] == writer.pages[2].indirect_reference
    assert root[2] == "A named dest2"
    assert root[3].pdf == writer
    assert root[3].get_object()["/S"] == NameObject("/GoTo")
    assert root[3].get_object()["/D"][0] == writer.pages[2].indirect_reference
    assert root[4] == "A named dest3"

    # test get_object
    assert writer.get_object(root[1].idnum) == writer.get_object(root[1])
    with pytest.raises(ValueError, match=r"^PDF must be self$") as exc:
        writer.get_object(reader.pages[0].indirect_reference)
    assert exc.value.args[0] == "PDF must be self"

    # write "output" to pypdf-output.pdf
    with open(pdf_file_path, "wb") as output_stream:
        writer.write(output_stream)


def test_add_named_destination__kids_name_tree():
    """Named destinations added to a /Kids-based name tree are kept."""
    other = PdfWriter()
    other.add_blank_page(100, 100)
    other.add_named_destination("chapter-b", 0)
    other_stream = BytesIO()
    other.write(other_stream)

    writer = PdfWriter(clone_from=RESOURCE_ROOT / "pdflatex-outline.pdf")
    existing = set(writer.named_destinations)
    writer.add_named_destination("appendix", 1)
    writer.append(other_stream)

    output = BytesIO()
    writer.write(output)
    assert set(PdfReader(output).named_destinations) == existing | {"appendix", "chapter-b"}
    dests = writer.root_object["/Names"]["/Dests"]
    assert "/Kids" not in dests
    assert dests["/Names"].count("chapter-b") == 1


def test_get_named_dest_root__kids_cycle():
    """A /Kids cycle or a non-dictionary kid in the name tree is skipped."""
    writer = PdfWriter()
    dests = DictionaryObject()
    dests_ref = writer._add_object(dests)
    dests[NameObject("/Kids")] = ArrayObject([dests_ref, NullObject()])
    writer.root_object[NameObject("/Names")] = DictionaryObject({NameObject("/Dests"): dests_ref})
    assert writer.get_named_dest_root() == []
    assert "/Kids" not in dests


def test_append__kids_name_tree_does_not_duplicate_names():
    """Appending names which already exist in a /Kids-based name tree does not duplicate them."""
    writer = PdfWriter(clone_from=RESOURCE_ROOT / "pdflatex-outline.pdf")
    existing = list(writer.named_destinations)
    writer.append(RESOURCE_ROOT / "pdflatex-outline.pdf")
    keys = writer.get_named_dest_root()[::2]
    assert sorted(keys) == sorted(existing)


@pytest.mark.parametrize(
    ("media_box", "expected_top"),
    [
        pytest.param([0, 0, 612, 792], 792, id="letter"),
        pytest.param([0, 0, 595, 842], 842, id="a4"),
        pytest.param([0, 0, 200, 400], 400, id="small"),
        pytest.param([0, 100, 200, 500], 500, id="offset-origin"),
    ],
)
@pytest.mark.parametrize(
    "kwargs",
    [pytest.param({}, id="omitted-fit"), pytest.param({"fit": None}, id="none-fit")],
)
def test_add_named_destination__fit_h_uses_the_page_top(media_box, expected_top, kwargs):
    """The /FitH top must be the page's own top edge, whatever its size."""
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=400)
    writer.pages[0][NameObject("/MediaBox")] = RectangleObject(media_box)

    writer.add_named_destination("Target", 0, **kwargs)

    destination = writer.get_named_dest_root()[1].get_object()["/D"]
    assert destination[1] == "/FitH"
    assert destination[2] == expected_top


@pytest.mark.parametrize(
    ("fit", "expected"),
    [
        pytest.param(Fit.fit(), ["/Fit"], id="fit-page"),
        pytest.param(Fit.xyz(left=10, top=20, zoom=1.5), ["/XYZ", 10, 20, 1.5], id="xyz-coordinates"),
        pytest.param(Fit.xyz(), ["/XYZ", NullObject(), NullObject(), NullObject()], id="xyz-null"),
        pytest.param(Fit.xyz(left=0, top=None, zoom=0), ["/XYZ", 0, NullObject(), 0], id="xyz-zero-and-null"),
        pytest.param(Fit.fit_horizontally(top=25), ["/FitH", 25], id="fit-h-top"),
        pytest.param(Fit.fit_horizontally(), ["/FitH", NullObject()], id="fit-h-null"),
        pytest.param(Fit.fit_vertically(left=30), ["/FitV", 30], id="fit-v-left"),
        pytest.param(Fit.fit_vertically(), ["/FitV", NullObject()], id="fit-v-null"),
        pytest.param(
            Fit.fit_rectangle(left=10, bottom=20, right=100, top=200),
            ["/FitR", 10, 20, 100, 200],
            id="fit-rectangle",
        ),
        pytest.param(Fit.fit_box(), ["/FitB"], id="fit-box"),
        pytest.param(Fit.fit_box_horizontally(top=40), ["/FitBH", 40], id="fit-box-h-top"),
        pytest.param(Fit.fit_box_horizontally(), ["/FitBH", NullObject()], id="fit-box-h-null"),
        pytest.param(Fit.fit_box_vertically(left=50), ["/FitBV", 50], id="fit-box-v-left"),
        pytest.param(Fit.fit_box_vertically(), ["/FitBV", NullObject()], id="fit-box-v-null"),
    ],
)
def test_add_named_destination_with_fit(fit, expected):
    """Custom fit modes and arguments survive a round trip (issue #3522)."""
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=400)
    writer.add_blank_page(width=300, height=500)

    destination_ref = writer.add_named_destination("Target", 1, fit=fit)
    action = destination_ref.get_object()
    assert action["/S"] == "/GoTo"
    assert action["/D"][0] == writer.pages[1].indirect_reference
    assert action["/D"][1:] == expected

    stream = BytesIO()
    writer.write(stream)
    reader = PdfReader(stream)
    destination = reader.named_destinations["Target"]
    assert reader.get_destination_page_number(destination) == 1
    assert destination.dest_array[1:] == expected


def _build_reader_with_named_destinations(*, titles) -> PdfReader:
    writer = PdfWriter()
    page = writer.add_blank_page(100, 100)
    names = ArrayObject()
    for title in titles:
        names.extend([TextStringObject(title), ArrayObject([page.indirect_reference, NameObject("/Fit")])])
    writer.root_object[NameObject("/Names")] = DictionaryObject(
        {NameObject("/Dests"): DictionaryObject({NameObject("/Names"): names})}
    )
    output = BytesIO()
    writer.write(output)
    return PdfReader(output)


def _get_named_destination_titles(writer: PdfWriter) -> list[str]:
    return [str(title) for title in writer.get_named_dest_root()[::2]]


_MANY_TITLES = [f"d{index:02d}" for index in range(40)]


@pytest.mark.parametrize(
    "titles",
    [pytest.param(["c", "a", "b"], id="few-destinations"), pytest.param(_MANY_TITLES[::-1], id="many-destinations")],
)
def test_append__named_destinations_sorted_without_duplicates(titles):
    writer = PdfWriter()
    writer.append(_build_reader_with_named_destinations(titles=titles))
    writer.append(_build_reader_with_named_destinations(titles=[titles[0], "zz"]))

    assert _get_named_destination_titles(writer) == [*sorted(titles), "zz"]


def test_append__named_destinations_into_unsorted_array():
    writer = PdfWriter()
    writer.add_blank_page(100, 100)
    names = writer.get_named_dest_root()
    for title in ("zz", "aa"):
        names.extend([TextStringObject(title), ArrayObject([NumberObject(0), NameObject("/Fit")])])

    writer.append(_build_reader_with_named_destinations(titles=_MANY_TITLES))

    # Each title goes before the first greater key, as in add_named_destination_array().
    assert _get_named_destination_titles(writer) == [*_MANY_TITLES, "zz", "aa"]


def test_append__named_destinations_into_indirect_array():
    writer = PdfWriter()
    writer.add_blank_page(100, 100)
    names = writer.get_named_dest_root()
    dests = writer.root_object["/Names"]["/Dests"]
    dests[NameObject("/Names")] = writer._add_object(names)

    writer.append(_build_reader_with_named_destinations(titles=_MANY_TITLES[1:]))
    writer.append(_build_reader_with_named_destinations(titles=_MANY_TITLES[:2]))

    assert _get_named_destination_titles(writer) == _MANY_TITLES


def test_named_destination_index__titles_which_are_not_strings():
    names = ArrayObject([TextStringObject("a"), NullObject()])
    index = _NamedDestinationIndex(is_enabled=True)

    assert index.contains(DictionaryObject({NameObject("/a"): NullObject()}), "/a")
    assert not index.contains(names, b"a")
    assert index.insert(names, "b", NullObject())
    assert not index.insert(names, b"c", NullObject())
    # The pending "b" is added before the array is scanned again.
    assert names[::2] == ["a", "b"]
    index.record_insertion(names, b"c")
    assert index.contains(names, "b")


@pytest.mark.parametrize(
    "catalog_dests",
    [
        pytest.param(False, id="names-tree-only"),
        pytest.param(True, id="with-catalog-dests"),
    ],
)
def test_resolve_links__named_destinations(catalog_dests):
    source = PdfWriter()
    source.add_blank_page(width=100, height=100)
    source.add_blank_page(width=100, height=100)
    source.add_named_destination("Target", 1)
    link = DictionaryObject({
        NameObject("/Type"): NameObject("/Annot"),
        NameObject("/Subtype"): NameObject("/Link"),
        NameObject("/Rect"): RectangleObject([0, 0, 10, 10]),
        NameObject("/Dest"): TextStringObject("Target"),
    })
    source.pages[0][NameObject("/Annots")] = ArrayObject([source._add_object(link) for _ in range(3)])
    stream = BytesIO()
    source.write(stream)
    reader = PdfReader(stream)

    writer = PdfWriter()
    if catalog_dests:
        # Takes precedence when reading the named destinations, but new ones are added to /Names.
        writer.root_object[NameObject("/Dests")] = DictionaryObject()
    for page in reader.pages:
        writer.add_page(page)
    with mock.patch.object(
        PdfWriter, "_get_named_destinations", autospec=True, side_effect=PdfWriter._get_named_destinations
    ) as get_named_destinations:
        writer.write(BytesIO())

    # Collecting the named destinations is expensive, thus it is done once for all links.
    assert get_named_destinations.call_count == 1
    # Each name is added once, even if it cannot be read back.
    assert writer.get_named_dest_root()[::2] == ["Target"]
    assert writer.get_named_dest_root()[1]["/D"][0] == writer.pages[1].indirect_reference


def test_append_with_direct_dests_dictionary():
    """
    Tests for #4027.

    A `/Dests` name tree written as a direct object inside `/Names` carries no
    `indirect_reference`, which `get_named_dest_root()` read for no reason. It
    took down every `append()` of a document that has named destinations.
    """
    target = PdfWriter()
    target.add_blank_page(100, 100)
    names = DictionaryObject()
    dests = DictionaryObject()
    dests[NameObject("/Names")] = ArrayObject()
    names[NameObject("/Dests")] = dests
    target.root_object[NameObject("/Names")] = names
    target_stream = BytesIO()
    target.write(target_stream)

    source = PdfWriter()
    source.add_blank_page(100, 100)
    source.add_named_destination(TextStringObject("A named dest"), 0)
    source_stream = BytesIO()
    source.write(source_stream)

    writer = PdfWriter(clone_from=target_stream)
    assert not hasattr(writer.root_object["/Names"]["/Dests"], "indirect_reference")

    writer.append(source_stream)

    assert "A named dest" in writer.get_named_dest_root()


def test_add_named_destination_sort_order(pdf_file_path):
    """
    add_named_destination() keeps the named destinations sorted.

    Issue #1927.
    """
    writer = PdfWriter()

    assert writer.get_named_dest_root() == []

    writer.add_blank_page(200, 200)
    writer.add_named_destination("b", 0)
    # "a" should be moved before "b" on insert
    writer.add_named_destination("a", 0)

    root = writer.get_named_dest_root()

    assert len(root) == 4
    assert (
        root[0] == "a"
    ), '"a" was not inserted before "b" in the named destination root'
    assert root[2] == "b"

    # write "output" to pypdf-output.pdf
    with open(pdf_file_path, "wb") as output_stream:
        writer.write(output_stream)


def test_add_uri(pdf_file_path):
    reader = PdfReader(RESOURCE_ROOT / "pdflatex-outline.pdf")
    writer = PdfWriter()

    for page in reader.pages:
        writer.add_page(page)

    writer.add_uri(
        1,
        "http://www.example.com",
        RectangleObject([0, 0, 100, 100]),
        border=[1, 2, 3, [4]],
    )
    writer.add_uri(
        2,
        "https://pypdf.readthedocs.io/en/latest/",
        RectangleObject([20, 30, 50, 80]),
        border=[1, 2, 3],
    )
    writer.add_uri(
        3,
        "https://pypdf.readthedocs.io/en/latest/user/adding-pdf-annotations.html",
        "[ 200 300 250 350 ]",
        border=[0, 0, 0],
    )
    writer.add_uri(
        3,
        "https://pypdf.readthedocs.io/en/latest/user/adding-pdf-annotations.html",
        [100, 200, 150, 250],
        border=[0, 0, 0],
    )

    # A string rect in the documented "[ xLL yLL xUR yUR ]" form must become a
    # RectangleObject; it previously collapsed to a single NumberObject of 0.
    string_rect = writer.pages[3]["/Annots"][0].get_object()["/Rect"]
    assert list(string_rect) == [200, 300, 250, 350]
    list_rect = writer.pages[3]["/Annots"][1].get_object()["/Rect"]
    assert list(list_rect) == [100, 200, 150, 250]

    # write "output" to pypdf-output.pdf
    with open(pdf_file_path, "wb") as output_stream:
        writer.write(output_stream)


def test_link_annotation(pdf_file_path):
    reader = PdfReader(RESOURCE_ROOT / "pdflatex-outline.pdf")
    writer = PdfWriter()

    for page in reader.pages:
        writer.add_page(page)

    writer.add_annotation(
        page_number=1,
        annotation=Link(
            target_page_index=2,
            rect=RectangleObject(
                [0, 0, 100, 100],
            ),
            border=[1, 2, 3, [4]],
            fit=Fit.fit(),
        ),
    )
    writer.add_annotation(
        page_number=2,
        annotation=Link(
            target_page_index=3,
            rect=RectangleObject(
                [0, 0, 100, 100],
            ),
            border=[1, 2, 3],
            fit=Fit.fit_horizontally(),
        ),
    )
    writer.add_annotation(
        page_number=3,
        annotation=Link(
            target_page_index=0,
            rect=RectangleObject(
                [200, 300, 250, 350],
            ),
            border=[0, 0, 0],
            fit=Fit.xyz(left=0, top=0, zoom=2),
        ),
    )
    writer.add_annotation(
        page_number=3,
        annotation=Link(
            target_page_index=0,
            rect=RectangleObject([100, 200, 150, 250]),
            border=[0, 0, 0],
        ),
    )

    # write "output" to pypdf-output.pdf
    with open(pdf_file_path, "wb") as output_stream:
        writer.write(output_stream)


def test_append_preserves_internal_link_annotation():
    """
    `append()`/`merge()` must keep internal `Link` annotations whose
    destination references the target page by index (as produced by
    `Link(target_page_index=...)`) and remap that index to the cloned page.

    Tests #3953
    """
    source = PdfWriter()
    for _ in range(3):
        source.add_blank_page(width=595, height=842)
    source.add_annotation(
        page_number=1,
        annotation=Link(
            rect=(57, 700, 500, 720),
            target_page_index=2,
            fit=Fit(fit_type="/Fit"),
        ),
    )
    source_buffer = BytesIO()
    source.write(source_buffer)
    source_buffer.seek(0)
    reader = PdfReader(source_buffer)

    # Two pre-existing pages so the appended pages (and the destination page
    # index) are shifted, exercising the remapping.
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    writer.add_blank_page(width=100, height=100)
    writer.append(reader)

    result_buffer = BytesIO()
    writer.write(result_buffer)
    result_buffer.seek(0)
    result = PdfReader(result_buffer)

    link_page = result.pages[3]
    assert "/Annots" in link_page
    annotation = link_page["/Annots"][0].get_object()
    assert annotation["/Subtype"] == "/Link"
    destination = annotation["/Dest"]
    # The bare page index must have been resolved to an indirect page reference
    # pointing at the correctly offset cloned page (index 4).
    target = destination[0].get_object()
    assert result.pages[4].indirect_reference.idnum == destination[0].idnum
    assert target["/Type"] == "/Page"


@pytest.mark.parametrize("operation", ["append", "merge", "add_page"])
@pytest.mark.parametrize(
    "exclude_annotations",
    [
        pytest.param(False, id="with-annotations"),
        pytest.param(True, id="without-annotations"),
    ],
)
def test_transfer_internal_links_without_spurious_warnings(
    operation, exclude_annotations, caplog
):
    """Excluding annotations during cloning must not warn about missing links (#4084)."""
    source = PdfWriter()
    source.add_blank_page(width=200, height=200)
    source.add_blank_page(width=200, height=200)
    source.add_annotation(
        0, Link(rect=(10, 10, 90, 30), target_page_index=1)
    )
    source_buffer = BytesIO()
    source.write(source_buffer)
    source_buffer.seek(0)
    reader = PdfReader(source_buffer)

    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    excluded = ["/Annots"] if exclude_annotations else []
    caplog.set_level("WARNING", logger="pypdf")
    if operation == "append":
        writer.append(reader, excluded_fields=excluded)
    elif operation == "merge":
        writer.merge(1, reader, excluded_fields=excluded)
    else:
        for page in reader.pages:
            writer.add_page(page, excluded_keys=excluded)

    result_buffer = BytesIO()
    writer.write(result_buffer)
    result_buffer.seek(0)
    result = PdfReader(result_buffer)
    assert len(result.pages) == 3
    if exclude_annotations:
        assert all("/Annots" not in page for page in result.pages)
    else:
        annotations = result.pages[1]["/Annots"]
        assert len(annotations) == 1
        annotation = annotations[0].get_object()
        assert annotation["/Subtype"] == "/Link"
        assert annotation["/Dest"][0] == result.pages[2].indirect_reference
    assert caplog.messages == []


def test_get_cloned_page_out_of_range_index_is_dropped():
    """
    A destination index that points past the end of the source document
    resolves to `None` instead of raising `IndexError`.

    Tests #3953
    """
    source = PdfWriter()
    source.add_blank_page(width=100, height=100)
    source_buffer = BytesIO()
    source.write(source_buffer)
    source_buffer.seek(0)
    reader = PdfReader(source_buffer)

    writer = PdfWriter()
    writer.append(reader)
    # The source document has a single page, so index 5 is out of range.
    assert writer._get_cloned_page(5, {}, reader) is None


@pytest.mark.parametrize(
    "annotation",
    [
        # Empty /Dest array.
        DictionaryObject({
            NameObject("/Subtype"): NameObject("/Link"),
            NameObject("/Dest"): ArrayObject([]),
        }),
        # Empty /GoTo action destination.
        DictionaryObject({
            NameObject("/Subtype"): NameObject("/Link"),
            NameObject("/A"): DictionaryObject({
                NameObject("/S"): NameObject("/GoTo"),
                NameObject("/D"): ArrayObject([]),
            }),
        }),
        # /Dest that is not an array at all.
        DictionaryObject({
            NameObject("/Subtype"): NameObject("/Link"),
            NameObject("/Dest"): NumberObject(5),
        }),
    ],
    ids=["empty-dest-array", "empty-goto-action-dest", "non-array-dest"],
)
def test_malformed_link_destination_does_not_crash_transfer(annotation):
    """A link with an empty or non-array destination must not abort page transfer."""
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.pages[0][NameObject("/Annots")] = ArrayObject([writer._add_object(annotation)])
    stream = BytesIO()
    writer.write(stream)
    stream.seek(0)
    reader = PdfReader(stream)

    # append() routes the annotation through _insert_filtered_annotations.
    appended = PdfWriter()
    appended.append(reader)
    appended.write(BytesIO())

    # add_page() + write() routes it through extract_links()/_resolve_links().
    added = PdfWriter()
    for page in reader.pages:
        added.add_page(page)
    added.write(BytesIO())


def test_io_streams():
    """
    A document can be read from and written to a BytesIO stream.

    This is the example "Streaming data" of the docs.
    """
    filepath = RESOURCE_ROOT / "pdflatex-outline.pdf"
    with open(filepath, "rb") as fh:
        bytes_stream = BytesIO(fh.read())

    # Read from bytes stream
    reader = PdfReader(bytes_stream)
    assert len(reader.pages) == 4

    # Write to bytes stream
    writer = PdfWriter()
    with BytesIO() as output_stream:
        writer.write(output_stream)


def test_regression_issue670(pdf_file_path):
    filepath = RESOURCE_ROOT / "crazyones.pdf"
    reader = PdfReader(filepath, strict=False)
    for _ in range(2):
        writer = PdfWriter()
        writer.add_page(reader.pages[0])
        with open(pdf_file_path, "wb") as f_pdf:
            writer.write(f_pdf)


def test_issue301():
    """
    A document with an invalid stream length object can be copied.

    Issue #301.
    """
    with open(RESOURCE_ROOT / "issue-301.pdf", "rb") as f:
        reader = PdfReader(f)
        writer = PdfWriter()
        writer.append_pages_from_reader(reader)
        b = BytesIO()
        writer.write(b)


def test_append_pages_from_reader_append():
    """Use append_pages_from_reader with a callable."""
    with open(RESOURCE_ROOT / "issue-301.pdf", "rb") as f:
        reader = PdfReader(f)
        writer = PdfWriter()
        writer.append_pages_from_reader(reader, callable)
        b = BytesIO()
        writer.write(b)


@pytest.mark.enable_socket
@pytest.mark.slow
@pytest.mark.parametrize(
    ("url", "name"),
    [
        (
            "https://github.com/user-attachments/files/18381699/tika-924666.pdf",
            "test_sweep_indirect_references_nullobject_exception.pdf",
        ),
        (
            "https://github.com/user-attachments/files/18381694/tika-922840.pdf",
            "test_write_outline_item_on_page_fitv.pdf",
        ),
        ("https://github.com/py-pdf/pypdf/files/10715624/test.pdf", "iss1627.pdf"),
    ],
    ids=["tika-924666", "tika-922840", "issue-1627"],
)
@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_some_appends(pdf_file_path, url, name):
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    merger = PdfWriter()
    merger.append(reader)
    merger.write(pdf_file_path)


def test_pdf_header():
    writer = PdfWriter()
    assert writer.pdf_header == "%PDF-1.3"

    reader = PdfReader(RESOURCE_ROOT / "crazyones.pdf")
    writer.add_page(reader.pages[0])
    assert writer.pdf_header == "%PDF-1.5"

    writer.pdf_header = b"%PDF-1.6"
    assert writer.pdf_header == "%PDF-1.6"


def test_pdf_header__keep_initial_header():
    reader = PdfReader(RESOURCE_ROOT / "crazyones.pdf")
    writer = PdfWriter(clone_from=reader)
    assert writer.pdf_header == "%PDF-1.3"

    writer = PdfWriter(clone_from=reader, keep_initial_header=True)
    assert writer.pdf_header == "%PDF-1.5"


def test_write_dict_stream_object(pdf_file_path):
    stream = (
        b"BT "
        b"/F0 36 Tf "
        b"50 706 Td "
        b"36 TL "
        b"(The Tj operator) Tj "
        b'1 2 (The double quote operator) " '
        b"(The single quote operator) ' "
        b"ET"
    )

    stream_object = StreamObject()
    stream_object[NameObject("/Type")] = NameObject("/Text")
    stream_object._data = stream

    writer = PdfWriter()

    page_object = PageObject.create_blank_page(writer, 1000, 1000)
    # Construct dictionary object (PageObject) with stream object
    # Writer will replace this stream object with indirect object
    page_object[NameObject("/Test")] = stream_object

    page_object = writer.add_page(page_object)
    with open(pdf_file_path, "wb") as fp:
        writer.write(fp)

    for k, v in page_object.items():
        if k == "/Test":
            assert repr(v) != repr(stream_object)
            assert isinstance(v, IndirectObject)
            assert str(v) == str(stream_object)  # expansion of IndirectObjects
            assert str(v.get_object()) == str(stream_object)
            break
    else:
        pytest.fail("/Test not found")

    # Check that every key in _idnum_hash is correct
    objects_hash = [o.hash_value() for o in writer._objects]
    for k, v in writer._idnum_hash.items():
        assert v.pdf == writer
        assert k in objects_hash, f"Missing {v}"


def test_add_single_annotation(pdf_file_path):
    pdf_path = RESOURCE_ROOT / "crazyones.pdf"
    reader = PdfReader(pdf_path)
    page = reader.pages[0]
    writer = PdfWriter()
    writer.add_page(page)

    annot_dict = {
        "/Type": "/Annot",
        "/Subtype": "/Text",
        "/Rect": [270.75, 596.25, 294.75, 620.25],
        "/Contents": "Note in second paragraph",
        "/C": [1, 1, 0],
        "/M": "D:20220406191858+02'00",
        "/Popup": {
            "/Type": "/Annot",
            "/Subtype": "/Popup",
            "/Rect": [294.75, 446.25, 494.75, 596.25],
            "/M": "D:20220406191847+02'00",
        },
        "/T": "moose",
    }
    writer.add_annotation(0, annot_dict)
    annotation = writer.pages[0]["/Annots"][-1].get_object()
    assert annotation["/Subtype"] == "/Text"
    assert annotation["/Contents"] == "Note in second paragraph"

    # Inspect manually by adding 'assert False' and viewing the PDF
    with open(pdf_file_path, "wb") as fp:
        writer.write(fp)


@pytest.mark.samples
def test_colors_in_outline_item(pdf_file_path):
    reader = PdfReader(SAMPLE_ROOT / "004-pdflatex-4-pages/pdflatex-4-pages.pdf")
    writer = PdfWriter()
    writer.clone_document_from_reader(reader)
    purple_rgb = (0.5019607843137255, 0.0, 0.5019607843137255)
    writer.add_outline_item(title="First Outline Item", page_number=2, color="800080")
    writer.add_outline_item(title="Second Outline Item", page_number=3, color="#800080")
    writer.add_outline_item(title="Third Outline Item", page_number=4, color=purple_rgb)

    with open(pdf_file_path, "wb") as f:
        writer.write(f)

    reader2 = PdfReader(pdf_file_path)
    for outline_item in reader2.outline:
        # convert float to string because of mutability
        assert [f"{c:.5f}" for c in outline_item.color] == [
            f"{p:.5f}" for p in purple_rgb
        ]


@pytest.mark.samples
def test_write_empty_stream():
    reader = PdfReader(SAMPLE_ROOT / "004-pdflatex-4-pages/pdflatex-4-pages.pdf")
    writer = PdfWriter()
    writer.clone_document_from_reader(reader)

    with pytest.raises(ValueError, match=r"^Output\(stream=''\) is empty\.$") as exc:
        writer.write("")
    assert exc.value.args[0] == "Output(stream='') is empty."


def test_startup_dest():
    pdf_file_writer = PdfWriter()
    pdf_file_writer.append_pages_from_reader(PdfReader(RESOURCE_ROOT / "issue-604.pdf"))

    assert pdf_file_writer.open_destination is None
    pdf_file_writer.open_destination = pdf_file_writer.pages[9]
    # checked also using Acrobat to verify the good page is opened
    op = pdf_file_writer.root_object["/OpenAction"]
    assert op[0] == pdf_file_writer.pages[9].indirect_reference
    assert op[1] == "/Fit"
    op = pdf_file_writer.open_destination
    assert op.raw_get("/Page") == pdf_file_writer.pages[9].indirect_reference
    assert op["/Type"] == "/Fit"
    pdf_file_writer.open_destination = op
    assert pdf_file_writer.open_destination == op

    # irrelevant, just for coverage
    pdf_file_writer.root_object[NameObject("/OpenAction")][0] = NumberObject(0)
    pdf_file_writer.open_destination
    with pytest.raises(Exception, match=r"^Invalid Destination \['/Fit'\]: ") as exc:
        del pdf_file_writer.root_object[NameObject("/OpenAction")][0]
        pdf_file_writer.open_destination
    assert "Invalid Destination" in str(exc.value)

    pdf_file_writer.open_destination = "Test"
    # checked also using Acrobat to verify open_destination
    op = pdf_file_writer.root_object["/OpenAction"]
    assert isinstance(op, TextStringObject)
    assert op == "Test"
    op = pdf_file_writer.open_destination
    assert isinstance(op, TextStringObject)
    assert op == "Test"

    # irrelevant, this is just for coverage
    pdf_file_writer.root_object[NameObject("/OpenAction")] = NumberObject(0)
    assert pdf_file_writer.open_destination is None
    pdf_file_writer.open_destination = None
    assert "/OpenAction" not in pdf_file_writer.root_object
    pdf_file_writer.open_destination = None


@pytest.mark.enable_socket
def test_iss471():
    url = "https://github.com/py-pdf/pypdf/files/9139245/book.pdf"
    name = "book_471.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))

    writer = PdfWriter()
    writer.append(reader, excluded_fields=[])
    assert isinstance(
        writer.pages[0]["/Annots"][0].get_object()["/Dest"], TextStringObject
    )


@pytest.mark.enable_socket
def test_reset_translation():
    url = "https://github.com/user-attachments/files/18381699/tika-924666.pdf"
    name = "tika-924666.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    writer = PdfWriter()
    writer.append(reader, (0, 10))
    nb = len(writer._objects)
    writer.append(reader, (0, 10))
    assert (
        len(writer._objects) == nb + 11
    )  # +10 (pages) +1 because of the added outline
    nb += 1
    writer.reset_translation(reader)
    writer.append(reader, (0, 10))
    assert len(writer._objects) >= nb + 200
    nb = len(writer._objects)
    writer.reset_translation(reader.pages[0].indirect_reference)
    writer.append(reader, (0, 10))
    assert len(writer._objects) >= nb + 200
    nb = len(writer._objects)
    writer.reset_translation()
    writer.append(reader, (0, 10))
    assert len(writer._objects) >= nb + 200
    nb = len(writer.pages)
    writer.append(reader, [reader.pages[0], reader.pages[0]])
    assert len(writer.pages) == nb + 2


def test_reset_translation_invalid_parameter():
    writer = PdfWriter()
    with pytest.raises(TypeError, match=r"^Invalid parameter not-a-reader$"):
        writer.reset_translation("not-a-reader")


def test_threads_empty():
    writer = PdfWriter()
    thr = writer.threads
    assert isinstance(thr, ArrayObject)
    assert len(thr) == 0
    thr2 = writer.threads
    assert thr == thr2


@pytest.mark.enable_socket
def test_append_without_annots_and_articles():
    url = "https://github.com/user-attachments/files/18381699/tika-924666.pdf"
    name = "tika-924666.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    writer = PdfWriter()
    writer.append(reader, None, (0, 10), True, ["/B"])
    writer.reset_translation()
    writer.append(reader, (0, 10), True, ["/B"])
    assert writer.threads == []
    writer = PdfWriter()
    writer.append(reader, None, (0, 10), True, ["/Annots"])
    assert "/Annots" not in writer.pages[5]
    writer = PdfWriter()
    writer.append(reader, None, (0, 10), True, [])
    assert "/Annots" in writer.pages[5]
    assert len(writer.threads) >= 1


@pytest.mark.enable_socket
def test_append_multiple():
    url = "https://github.com/user-attachments/files/18381699/tika-924666.pdf"
    name = "tika-924666.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    writer = PdfWriter()
    writer.append(
        reader, [0, 0, 0]
    )  # to demonstrate multiple insertion of same page at once
    writer.append(reader, [0, 0, 0])  # second pack
    pages = writer.root_object["/Pages"]["/Kids"]
    assert pages[0] not in pages[1:]  # page not repeated
    assert pages[-1] not in pages[0:-1]  # page not repeated


@pytest.mark.samples
def test_set_page_label(pdf_file_path):
    src = RESOURCE_ROOT / "GeoBase_NHNC1_Data_Model_UML_EN.pdf"  # File without labels
    reader = PdfReader(src)

    expected = [
        "i",
        "ii",
        "1",
        "2",
        "A",
        "B",
        "1",
        "2",
        "3",
        "4",
        "A",
        "i",
        "I",
        "II",
        "1",
        "2",
        "3",
        "I",
        "II",
    ]

    # Tests full length with labels assigned at first and last elements
    # Tests different labels assigned to consecutive ranges
    writer = PdfWriter(reader, full=True)
    writer.set_page_label(0, 1, "/r")
    writer.set_page_label(4, 5, "/A")
    writer.set_page_label(10, 10, "/A")
    writer.set_page_label(11, 11, "/r")
    writer.set_page_label(12, 13, "/R")
    writer.set_page_label(17, 18, "/R")
    writer.write(pdf_file_path)
    assert PdfReader(pdf_file_path).page_labels == expected

    writer = PdfWriter()  # Same labels, different set order
    writer.clone_document_from_reader(reader)
    writer.set_page_label(17, 18, "/R")
    writer.set_page_label(4, 5, "/A")
    writer.set_page_label(10, 10, "/A")
    writer.set_page_label(0, 1, "/r")
    writer.set_page_label(12, 13, "/R")
    writer.set_page_label(11, 11, "/r")
    writer.write(pdf_file_path)
    assert PdfReader(pdf_file_path).page_labels == expected

    # Tests labels assigned only in the middle
    # Tests label assigned to a range already containing labelled ranges
    expected = ["1", "2", "i", "ii", "iii", "iv", "v", "1"]
    writer = PdfWriter()
    writer.clone_document_from_reader(reader)
    writer.set_page_label(3, 4, "/a")
    writer.set_page_label(5, 5, "/A")
    writer.set_page_label(2, 6, "/r")
    writer.write(pdf_file_path)
    assert PdfReader(pdf_file_path).page_labels[: len(expected)] == expected

    # Tests labels assigned inside a previously existing range
    expected = ["1", "2", "i", "a", "b", "A", "1", "1", "2"]
    # Ones repeat because user did not cover the entire original range
    writer = PdfWriter()
    writer.clone_document_from_reader(reader)
    writer.set_page_label(2, 6, "/r")
    writer.set_page_label(3, 4, "/a")
    writer.set_page_label(5, 5, "/A")
    writer.write(pdf_file_path)
    assert PdfReader(pdf_file_path).page_labels[: len(expected)] == expected

    # Tests invalid user input
    writer = PdfWriter()
    writer.clone_document_from_reader(reader)
    with pytest.raises(
        ValueError, match="At least one of style and prefix must be given"
    ):
        writer.set_page_label(0, 5, start=2)
    with pytest.raises(
        ValueError, match="page_index_from must be greater or equal than 0"
    ):
        writer.set_page_label(-1, 5, "/r")
    with pytest.raises(
        ValueError, match="page_index_to must be greater or equal than page_index_from"
    ):
        writer.set_page_label(5, 0, "/r")
    with pytest.raises(ValueError, match="page_index_to exceeds number of pages"):
        writer.set_page_label(0, 19, "/r")
    with pytest.raises(
        ValueError, match="If given, start must be greater or equal than one"
    ):
        writer.set_page_label(0, 5, "/r", start=-1)
    with pytest.raises(ValueError, match=r"style must be one of: /D, /R, /r, /A, /a"):
        writer.set_page_label(0, 5, "/Nonsense")

    pdf_file_path.unlink()

    src = (
        SAMPLE_ROOT / "009-pdflatex-geotopo/GeoTopo.pdf"
    )  # File with pre existing labels
    reader = PdfReader(src)

    # Tests adding labels to existing ones
    expected = ["i", "ii", "A", "B", "1"]
    writer = PdfWriter()
    writer.clone_document_from_reader(reader)
    writer.set_page_label(2, 3, "/A")
    writer.write(pdf_file_path)
    assert PdfReader(pdf_file_path).page_labels[: len(expected)] == expected

    # Tests replacing existing labels
    expected = ["A", "B", "1", "1", "2"]
    writer = PdfWriter()
    writer.clone_document_from_reader(reader)
    writer.set_page_label(0, 1, "/A")
    writer.write(pdf_file_path)
    assert PdfReader(pdf_file_path).page_labels[: len(expected)] == expected

    pdf_file_path.unlink()

    # Tests prefix and start.
    src = RESOURCE_ROOT / "issue-604.pdf"  # File without page labels
    reader = PdfReader(src)
    writer = PdfWriter()
    writer.clone_document_from_reader(reader)

    writer.set_page_label(0, 0, prefix="FRONT")
    writer.set_page_label(1, 2, "/D", start=2)
    writer.set_page_label(3, 6, prefix="UPDATES")
    writer.set_page_label(7, 10, "/D", prefix="THYR-")
    writer.set_page_label(11, 21, "/D", prefix="PAP-")
    writer.set_page_label(22, 30, "/D", prefix="FOLL-")
    writer.set_page_label(31, 39, "/D", prefix="HURT-")
    writer.write(pdf_file_path)


def test_set_page_label__start_none():
    """`start=None` is a legitimate "not set" value and must not crash at write time (#4285).

    It behaves exactly like the default `0`: no `/St` entry is written, so numbering
    restarts at 1 per the PDF spec.
    """
    writer = PdfWriter()
    for _ in range(4):
        writer.add_blank_page(width=100, height=100)
    writer.set_page_label(0, 3, "/D", None, None)

    buffer = BytesIO()
    writer.write(buffer)
    buffer.seek(0)

    assert PdfReader(buffer).page_labels == ["1", "2", "3", "4"]


def test_set_page_label__prefix_only_without_start():
    """A prefix-only label with `style=None` and `start=None` works (#4285)."""
    writer = PdfWriter()
    for _ in range(4):
        writer.add_blank_page(width=100, height=100)
    writer.set_page_label(0, 3, None, "P", None)

    buffer = BytesIO()
    writer.write(buffer)
    buffer.seek(0)

    assert PdfReader(buffer).page_labels == ["P", "P", "P", "P"]


@pytest.mark.enable_socket
def test_iss1601():
    url = "https://github.com/py-pdf/pypdf/files/10579503/badges-38.pdf"
    name = "badge-38.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    original_cs_operations = ContentStream(
        reader.pages[0].get_contents(), reader
    ).operations
    writer = PdfWriter()
    page_1 = writer.add_blank_page(
        reader.pages[0].mediabox[2], reader.pages[0].mediabox[3]
    )
    page_1.merge_transformed_page(reader.pages[0], Transformation())
    page_1_cs_operations = page_1.get_contents().operations
    assert is_sublist(original_cs_operations, page_1_cs_operations)
    page_1 = writer.add_blank_page(
        reader.pages[0].mediabox[2], reader.pages[0].mediabox[3]
    )
    page_1.merge_page(reader.pages[0])
    page_1_cs_operations = page_1.get_contents().operations
    assert is_sublist(original_cs_operations, page_1_cs_operations)


def test_attachments():
    writer = PdfWriter()
    writer.add_blank_page(100, 100)
    b = BytesIO()
    writer.write(b)
    b.seek(0)
    reader = PdfReader(b)
    assert reader.attachments == {}

    to_add = [
        ("foobar.txt", b"foobarcontent"),
        ("foobar2.txt", b"foobarcontent2"),
        ("foobar2.txt", "2nd_foobarcontent"),
    ]
    for name, content in to_add:
        writer.add_attachment(name, content)

    b = BytesIO()
    writer.write(b)
    b.seek(0)
    reader = PdfReader(b)
    assert sorted(reader.attachments.keys()) == sorted({name for name, _ in to_add})
    assert str(reader.attachments) == "LazyDict(keys=['foobar.txt', 'foobar2.txt'])"

    # We've added the same key twice - hence only 2 and not 3:
    att = reader.attachments
    assert len(att) == 2  # we have 2 keys, but 3 attachments!

    # The content for foobar.txt is a single list value, as it only occurs once.
    assert att["foobar.txt"] == [b"foobarcontent"]

    # The content for foobar2.txt is a list with different values.
    assert att["foobar2.txt"] == [b"foobarcontent2", b"2nd_foobarcontent"]


@pytest.mark.enable_socket
def test_iss1614():
    # test of an annotation(link) directly stored in the /Annots in the page
    url = "https://github.com/py-pdf/pypdf/files/10669995/broke.pdf"
    name = "iss1614.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    writer = PdfWriter()
    writer.append(reader)
    # test for 2nd error case reported in #1614
    url = "https://github.com/py-pdf/pypdf/files/10696390/broken.pdf"
    name = "iss1614.2.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    writer.append(reader)


@pytest.mark.enable_socket
def test_new_removes():
    # test of an annotation(link) directly stored in the /Annots in the page
    url = "https://github.com/py-pdf/pypdf/files/10807951/tt.pdf"
    name = "iss1650.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))

    writer = PdfWriter()
    writer.clone_document_from_reader(reader)
    writer.remove_images()
    b = BytesIO()
    writer.write(b)
    bb = get_stream_data(b)
    assert b"/Im0 Do" not in bb
    assert b"/Fm0 Do" in bb
    assert b" TJ" in bb

    writer = PdfWriter()
    writer.clone_document_from_reader(reader)
    writer.remove_text()
    b = BytesIO()
    writer.write(b)
    bb = get_stream_data(b)
    assert b"/Im0" in bb
    assert b"Chap" not in bb
    assert b" TJ" not in bb

    # Test removing text in a specified font
    writer = PdfWriter()
    writer.clone_document_from_reader(reader)
    b = BytesIO()
    writer.write(b)
    temp_reader = PdfReader(b)
    text = temp_reader.pages[0].extract_text()
    assert "Arbeitsschritt" in text
    assert "Modelltechnik" in text
    writer.remove_text(font_names=["LiberationSans-Bold"])
    b = BytesIO()
    writer.write(b)
    temp_reader = PdfReader(b)
    text = temp_reader.pages[0].extract_text()
    assert "Arbeitsschritt" not in text
    assert "Modelltechnik" in text

    # Test removing text in a specified font that doesn't exist (nothing should happen)
    writer = PdfWriter()
    writer.clone_document_from_reader(reader)
    b = BytesIO()
    writer.write(b)
    temp_reader = PdfReader(b)
    text = temp_reader.pages[0].extract_text()
    assert "Arbeitsschritt" in text
    assert "Modelltechnik" in text
    writer.remove_text(font_names=["ComicSans-Oblique"])
    b = BytesIO()
    writer.write(b)
    temp_reader = PdfReader(b)
    text = temp_reader.pages[0].extract_text()
    assert "Arbeitsschritt" in text
    assert "Modelltechnik" in text

    url = "https://github.com/py-pdf/pypdf/files/10832029/tt2.pdf"
    name = "GeoBaseWithComments.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    writer.append(reader)
    writer.remove_objects_from_page(writer.pages[0], [ObjectDeletionFlag.LINKS])
    assert "/Links" not in [
        a.get_object()["/Subtype"] for a in writer.pages[0]["/Annots"]
    ]
    writer.remove_objects_from_page(writer.pages[0], ObjectDeletionFlag.ATTACHMENTS)
    assert "/FileAttachment" not in [
        a.get_object()["/Subtype"] for a in writer.pages[0]["/Annots"]
    ]

    writer.pages[0]["/Annots"].append(
        DictionaryObject({NameObject("/Subtype"): TextStringObject("/3D")})
    )
    assert "/3D" in [a.get_object()["/Subtype"] for a in writer.pages[0]["/Annots"]]
    writer.remove_objects_from_page(writer.pages[0], ObjectDeletionFlag.OBJECTS_3D)
    assert "/3D" not in [a.get_object()["/Subtype"] for a in writer.pages[0]["/Annots"]]

    writer.remove_links()
    assert len(writer.pages[0]["/Annots"]) == 0
    assert len(writer.pages[3]["/Annots"]) == 0

    writer.remove_annotations("/Text")


@pytest.mark.enable_socket
def test_remove_text__font_filter_follows_the_graphics_state():
    """`Tf` sets the text state, which `Q` restores, so the font in force for a
    text-showing operator is not always the last one named by a `Tf`.
    """
    url = "https://github.com/py-pdf/pypdf/files/10832029/tt2.pdf"
    name = "GeoBaseWithComments.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))

    # Page 3 sets Arial,Bold inside a q/Q pair and shows these two headings
    # after the Q, relying on the restored font.
    headings = ("FUTURE WORK", "Key word Description")

    writer = PdfWriter(clone_from=reader)
    writer.remove_text(font_names=["Arial,Bold"])
    text = writer.pages[2].extract_text()
    for heading in headings:
        assert heading not in text

    writer = PdfWriter(clone_from=reader)
    writer.remove_text(font_names=["Arial"])
    text = writer.pages[2].extract_text()
    for heading in headings:
        assert heading in text


@pytest.mark.enable_socket
def test_late_iss1654():
    url = "https://github.com/py-pdf/pypdf/files/10935632/bid1.pdf"
    name = "bid1.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    writer = PdfWriter()
    writer.clone_document_from_reader(reader)
    for p in writer.pages:
        p.compress_content_streams()
    b = BytesIO()
    writer.write(b)


@pytest.mark.enable_socket
def test_iss1723():
    # test of an annotation(link) directly stored in the /Annots in the page
    url = "https://github.com/py-pdf/pypdf/files/11015242/inputFile.pdf"
    name = "iss1723.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    writer = PdfWriter()
    writer.append(reader, (3, 5))


@pytest.mark.enable_socket
def test_iss1767():
    # test with a pdf which is buggy because the object 389,0 exists 3 times:
    # twice to define catalog and one as an XObject inducing a loop when
    # cloning
    url = "https://github.com/py-pdf/pypdf/files/11138472/test.pdf"
    name = "iss1767.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    PdfWriter(clone_from=reader)


@pytest.mark.enable_socket
def test_named_dest_page_number():
    """
    append() keeps named destinations whose page is a page number.

    The numbers are offset by the pages already in the writer, and a destination
    to a null page is dropped. Issue #471.
    """
    url = "https://github.com/py-pdf/pypdf/files/10704333/central.pdf"
    name = "central.pdf"
    writer = PdfWriter()
    writer.add_blank_page(100, 100)
    writer.append(BytesIO(get_data_from_url(url=url, name=name)), pages=[0, 1, 2])
    assert len(writer.root_object["/Names"]["/Dests"]["/Names"]) == 2
    assert writer.root_object["/Names"]["/Dests"]["/Names"][-1][0] == (1 + 1)
    writer.append(BytesIO(get_data_from_url(url=url, name=name)))
    assert len(writer.root_object["/Names"]["/Dests"]["/Names"]) == 6
    writer2 = PdfWriter()
    writer2.add_blank_page(100, 100)
    dest = writer2.add_named_destination("toto", 0)
    dest.get_object()[NameObject("/D")][0] = NullObject()
    b = BytesIO()
    writer2.write(b)
    b.seek(0)
    writer.append(b)
    assert len(writer.root_object["/Names"]["/Dests"]["/Names"]) == 6


def test_update_form_fields(caplog, tmp_path):
    write_data_here = tmp_path / "out.pdf"
    writer = PdfWriter(clone_from=RESOURCE_ROOT / "FormTestFromOo.pdf")
    writer.update_page_form_field_values(
        writer.pages[0],
        {
            "CheckBox1": "/Yes",
            "Text1": "mon Text1",
            "Text2": "ligne1\nligne2",
            "RadioGroup1": "/2",
            "RdoS1": "/",
            "Combo1": "!!monCombo!!",
            "Liste1": "Liste2",
            "Liste2": ["Lst1", "Lst3"],
            "DropList1": "DropListe3",
        },
        auto_regenerate=False,
        flatten=True,
    )
    del writer.pages[0]["/Annots"][1].get_object()["/AP"]["/N"]
    del writer.pages[0]["/Resources"]["/Font"]
    writer.update_page_form_field_values(
        writer.pages[0],
        {"Text1": "my \\ your (Text1)", "Text2": "ligne1\nligne2\nligne3"},
        auto_regenerate=False,
    )
    writer.update_page_form_field_values(
        writer.pages[0],
        {"Text1": None, "Text2": None},
        auto_regenerate=False,
        flatten=True,
    )

    writer.write(write_data_here)
    reader = PdfReader(write_data_here)
    flds = reader.get_fields()
    assert flds["CheckBox1"]["/V"] == "/Yes"
    assert flds["CheckBox1"].indirect_reference.get_object()["/AS"] == "/Yes"
    assert (
        rb"(my \\ your \(Text1\))"
        in flds["Text1"].indirect_reference.get_object()["/AP"]["/N"].get_data()
    )
    assert flds["Text2"]["/V"] == "ligne1\nligne2\nligne3"
    assert (
        b"(ligne3)"
        in flds["Text2"].indirect_reference.get_object()["/AP"]["/N"].get_data()
    )
    assert flds["RadioGroup1"]["/V"] == "/2"
    assert flds["RadioGroup1"]["/Kids"][0].get_object()["/AS"] == "/Off"
    assert flds["RadioGroup1"]["/Kids"][1].get_object()["/AS"] == "/2"
    assert all(x in flds["Liste2"]["/V"] for x in ["Lst1", "Lst3"])

    assert all(x in flds["CheckBox1"]["/_States_"] for x in ["/Off", "/Yes"])
    assert all(x in flds["RadioGroup1"]["/_States_"] for x in ["/1", "/2", "/3"])
    assert all(x in flds["Liste1"]["/_States_"] for x in ["Liste1", "Liste2", "Liste3"])

    writer = PdfWriter(clone_from=RESOURCE_ROOT / "FormTestFromOo.pdf")
    writer.insert_blank_page(100, 100, 0)
    writer.add_annotation(
        page_number=0,
        annotation=Link(target_page_index=1, rect=RectangleObject([0, 0, 100, 100])),
    )
    del writer.root_object["/AcroForm"]["/Fields"][1].get_object()["/DA"]
    del writer.root_object["/AcroForm"]["/Fields"][1].get_object()["/DR"]["/Font"]
    writer.update_page_form_field_values(
        [writer.pages[0], writer.pages[1]],
        {"Text1": "!مرحبا بالعالم", "Text2": "ligne1\nligne2\nligne3"},
        auto_regenerate=False,
    )
    assert b"/Helvetica " in writer.pages[1]["/Annots"][1]["/AP"]["/N"].get_data()
    assert "Text string '!مرحبا بالعالم' contains characters not supported by font encoding." in caplog.text
    writer.update_page_form_field_values(
        None,
        {"Text1": "my Text1", "Text2": "ligne1\nligne2\nligne3"},
        auto_regenerate=False,
        flatten=True
    )

    Path(write_data_here).unlink()


def test_update_form_fields__flatten_only_keeps_btn_value():
    """
    Regression test for issue #4526.
    Flattening with value=None must leave the current button state
    untouched (/V and /AS preserved).
    """
    # Checkbox: tick it, then flatten without providing a new value.
    writer = PdfWriter(clone_from=RESOURCE_ROOT / "pdflatex-forms.pdf")
    writer.update_page_form_field_values(writer.pages[0], {"Check": "/Yes"}, auto_regenerate=False)
    stream = BytesIO()
    writer.write(stream)
    stream.seek(0)
    flds = PdfReader(stream).get_fields()
    assert flds["Check"]["/V"] == "/Yes"
    assert flds["Check"].indirect_reference.get_object()["/AS"] == "/Yes"
    stream.seek(0)

    writer = PdfWriter(clone_from=stream)
    writer.update_page_form_field_values(writer.pages[0], {"Check": None}, flatten=True)
    stream = BytesIO()
    writer.write(stream)
    stream.seek(0)
    flds = PdfReader(stream).get_fields()
    assert flds["Check"]["/V"] == "/Yes"
    assert flds["Check"].indirect_reference.get_object()["/AS"] == "/Yes"

    # Radio button: the selected option must be preserved as well.
    writer = PdfWriter(clone_from=RESOURCE_ROOT / "FormTestFromOo.pdf")
    writer.update_page_form_field_values(writer.pages[0], {"RadioGroup1": "/2"}, auto_regenerate=False)
    writer.update_page_form_field_values(writer.pages[0], {"RadioGroup1": None}, flatten=True)
    stream = BytesIO()
    writer.write(stream)
    stream.seek(0)
    flds = PdfReader(stream).get_fields()
    assert flds["RadioGroup1"]["/V"] == "/2"
    assert flds["RadioGroup1"]["/Kids"][0].get_object()["/AS"] == "/Off"
    assert flds["RadioGroup1"]["/Kids"][1].get_object()["/AS"] == "/2"


def test_add_apstream_object():
    writer = PdfWriter()
    page = writer.add_blank_page(1000, 1000)
    assert NameObject("/Contents") not in page
    apstream_object = DecodedStreamObject.initialize_from_dictionary(
        {
            NameObject("/Type"): NameObject("/XObject"),
            NameObject("/Subtype"): NameObject("/Form"),
            NameObject("/BBox"): RectangleObject([0.0, 0.0, 10.5, 10.5]),
            "__streamdata__": ByteStringObject(b"BT /F1 12 Tf (Hello World) Tj ET")
        }
    )
    writer._add_object(apstream_object)
    object_name = "AA2342!@#$% ^^##aa:-)"
    x_offset = 200
    y_offset = 200
    writer._add_apstream_object(page, apstream_object, object_name, x_offset, y_offset)
    assert NameObject("/XObject") in page[NameObject("/Resources")]
    assert "/Fm_AA2342__________aa_-_" in page[NameObject("/Resources")][NameObject("/XObject")]
    assert NameObject("/Contents") in page
    contents_obj = page[NameObject("/Contents")]
    stream = contents_obj.get_object()
    assert isinstance(stream, StreamObject)
    assert stream.get_data() == (
        b"q\n1.0000 0.0000 0.0000 1.0000 200.0000 200.0000 cm\n/Fm_AA2342__________aa_-_ Do\nQ"
    )


def test_merge_content_stream_to_page():
    """Test that new content data is correctly added to page contents
    in the form of an ArrayObject or StreamObject. The
    test_add_apstream_object code already correctly checks that
    _merge_content_stream_to_page works for an empty page.
    """
    writer = PdfWriter()
    page = writer.add_blank_page(100, 100)
    new_content = b"BT /F1 12 Tf (Hello World) Tj ET"
    # Call the method under test
    writer._merge_content_stream_to_page(page, new_content)
    more_content = b"BT /F1 12 Tf (Hello Again, World) Tj ET"
    writer._merge_content_stream_to_page(page, more_content)
    contents_obj = page[NameObject("/Contents")]
    stream = contents_obj.get_object()
    assert isinstance(stream, StreamObject)
    assert stream.get_data() == b"BT /F1 12 Tf (Hello World) Tj ET\nBT /F1 12 Tf (Hello Again, World) Tj ET"
    new_stream_obj = StreamObject()
    new_stream_obj.set_data(new_content)
    content = ArrayObject()
    content.append(new_stream_obj)
    page[NameObject("/Contents")] = writer._add_object(content)
    writer._merge_content_stream_to_page(page, more_content)
    contents_obj = page[NameObject("/Contents")]
    array = contents_obj.get_object()
    assert isinstance(array, ArrayObject)
    contents = page[NameObject("/Contents")].get_object()
    assert contents[0].get_object().get_data() == new_content
    assert contents[1].get_object().get_data() == more_content


@pytest.mark.enable_socket
def test_update_form_fields2(caplog):
    my_files = {
        "test1": {
            "name": "Test1 Form",
            "url": "https://github.com/py-pdf/pypdf/files/14817365/test1.pdf",
            "path": "iss2234a.pdf",
            "usage": {
                "fields": {
                    "First Name": "Reed",
                    "Middle Name": "R",
                    "MM": "04",
                    "DD": "21",
                    "YY": "24",
                    "Initial": "ąčęėįšųūž. ĄČĘĖĮŠŲŪŽ.",
                    # "I DO NOT Agree": null,
                    # "Last Name": null
                },
            },
        },
        "test2": {
            "name": "Test2 Form",
            "url": "https://github.com/py-pdf/pypdf/files/14817366/test2.pdf",
            "path": "iss2234b.pdf",
            "usage": {
                "fields": {
                    "p2 First Name": "Joe",
                    "p2 Middle Name": "S",
                    "p2 MM": "03",
                    "p2 DD": "31",
                    "p2 YY": "24",
                    "Initial": "JSS",
                    # "p2 I DO NOT Agree": "null",
                    "p2 Last Name": ("Smith", "/Helv", 12),
                    "p3 First Name": "شهرزاد",
                    "p3 Middle Name": "R",
                    "p3 MM": "01",
                    "p3 DD": "25",
                    "p3 YY": "21",
                },
            },
        },
    }
    merger = PdfWriter()

    for file in my_files:
        reader = PdfReader(
            BytesIO(get_data_from_url(url=my_files[file]["url"], name=my_files[file]["path"]))
        )
        reader.add_form_topname(file)
        writer = PdfWriter(clone_from=reader)

        writer.update_page_form_field_values(
            None, my_files[file]["usage"]["fields"], auto_regenerate=True, flatten=True
        )
        merger.append(writer)
    assert merger.get_form_text_fields(True) == {
        "test1.First Name": "Reed",
        "test1.Middle Name": "R",
        "test1.MM": "04",
        "test1.DD": "21",
        "test1.YY": "24",
        "test1.Initial": "ąčęėįšųūž. ĄČĘĖĮŠŲŪŽ.",
        "test1.I DO NOT Agree": None,
        "test1.Last Name": None,
        "test2.p2 First Name": "Joe",
        "test2.p2 Middle Name": "S",
        "test2.p2 MM": "03",
        "test2.p2 DD": "31",
        "test2.p2 YY": "24",
        "test2.Initial": "JSS",
        "test2.p2 I DO NOT Agree": None,
        "test2.p2 Last Name": "Smith",
        "test2.p3 First Name": "شهرزاد",
        "test2.p3 Middle Name": "R",
        "test2.p3 MM": "01",
        "test2.p3 DD": "25",
        "test2.p3 YY": "21",
    }
    # The value of a (value, font name, font size) tuple goes to the field, not to its widgets
    field = merger.get_fields()["test2.p2 Last Name"].indirect_reference.get_object()
    assert field["/V"] == "Smith"
    for kid in field["/Kids"]:
        widget = kid.get_object()
        assert "/V" not in widget
        assert b"(Smith) Tj" in widget["/AP"]["/N"].get_data()
    assert "/PYPDF1cp1257" in merger.pages[0]["/Resources"]["/Font"]
    assert "Text string 'شهرزاد' contains characters not supported by font encoding." in caplog.text


@pytest.mark.enable_socket
def test_update_form_fields3(caplog, tmp_path):
    url = "https://github.com/user-attachments/files/21073581/CERERE.INMATRICULARE.form.pdf"
    name = "iss3361.pdf"
    writer = PdfWriter()
    output = BytesIO()
    writer.append(BytesIO(get_data_from_url(url=url, name=name)))
    # First test for the case where fonttools is missing.
    with mock.patch("pypdf.generic._font.HAS_FONTTOOLS", False):
        writer.update_page_form_field_values(writer.pages[0], {"subsemnatul": "Σ"})
        assert "Unable to use embedded font for encoding" in caplog.text
        # Also test that an ImportError is raised by the Font class
        assert "The 'fontTools' library is required to use 'from_truetype_font_file'" in caplog.text

    # Test with fontTools
    pytest.importorskip("fontTools", reason="Requires fontTools")
    data = {
        "subsemnatul": "Σὲ γνωρίζω ἀπὸ τὴν κόψη",
        "localitatea": "شهرزاد",
        "strada": "Căpitan Nicolae Licăreț",
        "adresa_judet": "Конференция",
    }
    writer.update_page_form_field_values(writer.pages[0], data, flatten=True)
    # Test that we have changed the font resource from /Ubuntu to /PYPDF1
    new_font_resource = "/PYPDF1"
    assert new_font_resource in writer.pages[0]["/Annots"][0]["/DA"]
    assert new_font_resource in writer.pages[0]["/Resources"]["/Font"]
    assert new_font_resource in writer._root_object["/AcroForm"]["/DR"]["/Font"]
    # Assert that we couldn't encode the data with this font
    writer.write(output)
    output.seek(0)
    reader = PdfReader(output)
    extracted_text = reader.pages[0].extract_text()
    for expected_value in data.values():
        if expected_value != "شهرزاد":
            assert expected_value in extracted_text
    assert "Text string 'شهرزاد' contains characters not supported by font encoding." in caplog.text
    # Retry with the new font right away, to increase coverage in _appearance_stream.py
    writer.update_page_form_field_values(writer.pages[0], {"localitatea": ("شهرزاد", "/PYPDF1", 0)}, flatten=True)
    # Cripple the font's ToUnicode cmap, to increase can_encode coverage in _font.py
    del (writer.pages[0]["/Resources"]["/Font"]["/PYPDF1"]["/ToUnicode"])
    font = Font.from_font_resource(writer.pages[0]["/Resources"]["/Font"]["/PYPDF1"])
    assert not font.can_encode("Whatever text")


@pytest.mark.enable_socket
def test_iss1862():
    # The file here has "/B" entry to define the font in a object below the page
    # The excluded field shall be considered only at first level (page) and not
    # below
    url = "https://github.com/py-pdf/pypdf/files/11708801/intro.pdf"
    name = "iss1862.pdf"
    writer = PdfWriter()
    writer.append(BytesIO(get_data_from_url(url=url, name=name)))
    # check that "/B" is in the font
    writer.pages[0]["/Resources"]["/Font"]["/F1"]["/CharProcs"]["/B"].get_data()


def test_empty_objects_before_cloning():
    pdf_path = RESOURCE_ROOT / "crazyones.pdf"
    reader = PdfReader(pdf_path)
    writer = PdfWriter(clone_from=reader)
    nb_obj_reader = len(reader.xref_objStm) + sum(
        len(reader.xref[i]) for i in reader.xref
    )
    nb_obj_reader -= 1  # for trailer
    nb_obj_reader -= len(
        {x: 1 for x, y in reader.xref_objStm.values()}
    )  # to remove object streams
    assert len(writer._objects) == nb_obj_reader


@pytest.mark.enable_socket
def test_watermark():
    url = "https://github.com/py-pdf/pypdf/files/11985889/bg.pdf"
    name = "bgwatermark.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    url = "https://github.com/py-pdf/pypdf/files/11985888/source.pdf"
    name = "srcwatermark.pdf"
    writer = PdfWriter(clone_from=BytesIO(get_data_from_url(url=url, name=name)))
    for p in writer.pages:
        p.merge_page(reader.pages[0], over=False)

    assert isinstance(p["/Contents"], ArrayObject)
    assert isinstance(p["/Contents"][0], IndirectObject)

    b = BytesIO()
    writer.write(b)
    assert len(b.getvalue()) < 2.1 * 1024 * 1024


@pytest.mark.enable_socket
@pytest.mark.timeout(4)
def test_watermarking_speed():
    url = "https://github.com/py-pdf/pypdf/files/11985889/bg.pdf"
    name = "bgwatermark.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    url = "https://arxiv.org/pdf/2201.00214.pdf"
    name = "2201.00214.pdf"
    writer = PdfWriter(clone_from=BytesIO(get_data_from_url(url=url, name=name)))
    for p in writer.pages:
        p.merge_page(reader.pages[0], over=False)
    out_pdf_bytesio = BytesIO()
    writer.write(out_pdf_bytesio)
    pdf_size_in_mib = len(out_pdf_bytesio.getvalue()) / 1024 / 1024
    assert pdf_size_in_mib < 20


@pytest.mark.enable_socket
@pytest.mark.skipif(GHOSTSCRIPT_BINARY is None, reason="Requires Ghostscript")
def test_watermark_rendering(tmp_path):
    """Ensure the visual appearance of watermarking stays correct."""
    url = "https://github.com/py-pdf/pypdf/files/11985889/bg.pdf"
    name = "bgwatermark.pdf"
    watermark = PdfReader(BytesIO(get_data_from_url(url=url, name=name))).pages[0]
    url = "https://github.com/py-pdf/pypdf/files/11985888/source.pdf"
    name = "srcwatermark.pdf"
    page = PdfReader(BytesIO(get_data_from_url(url=url, name=name))).pages[0]
    writer = PdfWriter()
    page = writer.add_page(page)
    page.merge_page(watermark, over=False)

    target_png_path = tmp_path / "target.png"
    url = "https://github.com/py-pdf/pypdf/assets/96178532/d5c72d0e-7047-4504-bbf6-bc591c80d7c0"
    name = "dstwatermark.png"
    target_png_path.write_bytes(get_data_from_url(url=url, name=name))

    pdf_path = tmp_path / "out.pdf"
    png_path = tmp_path / "out.png"
    writer.write(pdf_path)

    # False positive: https://github.com/PyCQA/bandit/issues/333
    subprocess.run(  # noqa: S603
        [
            GHOSTSCRIPT_BINARY,
            "-sDEVICE=pngalpha",
            "-o",
            png_path,
            pdf_path,
        ]
    )
    assert png_path.is_file()
    assert image_similarity(png_path, target_png_path) >= 0.95


@pytest.mark.samples
@pytest.mark.skipif(GHOSTSCRIPT_BINARY is None, reason="Requires Ghostscript")
def test_watermarking_reportlab_rendering(tmp_path):
    """
    This test is showing a rotated+mirrored watermark in pypdf==3.15.4.

    Replacing the generate_base with e.g. the crazyones did not show the issue.
    """
    base_path = SAMPLE_ROOT / "022-pdfkit/pdfkit.pdf"
    watermark_path = SAMPLE_ROOT / "013-reportlab-overlay/reportlab-overlay.pdf"

    reader = PdfReader(base_path)
    base_page = reader.pages[0]
    watermark = PdfReader(watermark_path).pages[0]

    writer = PdfWriter()
    base_page = writer.add_page(base_page)
    base_page.merge_page(watermark)

    target_png_path = RESOURCE_ROOT / "test_watermarking_reportlab_rendering.png"
    pdf_path = tmp_path / "out.pdf"
    png_path = tmp_path / "test_watermarking_reportlab_rendering.png"

    writer.write(pdf_path)
    # False positive: https://github.com/PyCQA/bandit/issues/333
    subprocess.run(  # noqa: S603
        [
            GHOSTSCRIPT_BINARY,
            "-r120",
            "-sDEVICE=pngalpha",
            "-o",
            png_path,
            pdf_path,
        ]
    )
    assert png_path.is_file()
    assert image_similarity(png_path, target_png_path) >= 0.999


@pytest.mark.enable_socket
def test_da_missing_in_annot():
    url = "https://github.com/py-pdf/pypdf/files/12136285/Building.Division.Permit.Application.pdf"
    name = "BuildingDivisionPermitApplication.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    writer = PdfWriter(clone_from=reader)
    writer.update_page_form_field_values(
        writer.pages[0], {"PCN-1": "0"}, auto_regenerate=False
    )
    b = BytesIO()
    writer.write(b)
    reader = PdfReader(BytesIO(b.getvalue()))
    ff = reader.get_fields()
    # check for autosize processing
    assert (
        b" 0 Tf"
        not in ff["PCN-1"].indirect_reference.get_object()["/AP"]["/N"].get_data()
    )
    f2 = writer.get_object(ff["PCN-2"].indirect_reference.idnum)
    f2[NameObject("/Parent")] = writer.get_object(
        ff["PCN-1"].indirect_reference.idnum
    ).indirect_reference
    writer.update_page_form_field_values(
        writer.pages[0], {"PCN-2": "1"}, auto_regenerate=False
    )


def _create_writer_with_form_page(*, acro_form=None, annotations=None) -> PdfWriter:
    writer = PdfWriter()
    page = writer.add_blank_page(100, 100)
    if acro_form is not None:
        writer.root_object[NameObject("/AcroForm")] = acro_form(writer)
    if annotations is not None:
        page[NameObject("/Annots")] = annotations(writer)
    return writer


@pytest.mark.parametrize(
    "acro_form",
    [
        pytest.param(lambda _writer: NullObject(), id="null"),
        pytest.param(lambda writer: writer._add_object(NullObject()), id="reference-to-null"),
    ],
)
def test_update_page_form_field_values__null_acro_form(acro_form):
    """A null /AcroForm, or a reference to the null object, is read as missing."""
    writer = _create_writer_with_form_page(acro_form=acro_form)

    with pytest.raises(PyPdfError) as exc:
        writer.update_page_form_field_values(writer.pages[0], {"foo": "text"})
    assert exc.value.args[0] == "No /AcroForm dictionary in PDF of PdfWriter Object"
    with pytest.raises(PyPdfError) as exc:
        writer.update_page_form_field_values(None, {"foo": "text"})
    assert exc.value.args[0] == "No /AcroForm dictionary in PDF of PdfWriter Object"


@pytest.mark.parametrize(
    "annotations",
    [
        pytest.param(lambda _writer: NullObject(), id="null"),
        pytest.param(lambda writer: writer._add_object(NullObject()), id="reference-to-null"),
    ],
)
def test_update_page_form_field_values__null_annotations(caplog, annotations):
    """A null /Annots, or a reference to the null object, is read as missing."""
    writer = _create_writer_with_form_page(
        acro_form=lambda _writer: DictionaryObject({NameObject("/Fields"): ArrayObject()}),
        annotations=annotations,
    )

    writer.update_page_form_field_values(writer.pages[0], {"foo": "text"})
    assert "No fields to update on this page" in caplog.text

    # The pages without annotations are skipped without a warning, as when it is missing
    caplog.clear()
    writer.update_page_form_field_values(None, {"foo": "text"})
    assert caplog.text == ""


def test_missing_fields(pdf_file_path):
    reader = PdfReader(RESOURCE_ROOT / "form.pdf")

    writer = PdfWriter()
    writer.add_page(reader.pages[0])

    with pytest.raises(PyPdfError) as exc:
        writer.update_page_form_field_values(
            writer.pages[0], {"foo": "some filled in text"}, flags=FieldDictionaryAttributes.FfBits.ReadOnly
        )
    assert exc.value.args[0] == "No /AcroForm dictionary in PDF of PdfWriter Object"

    writer = PdfWriter()
    writer.append(reader, [0])
    del writer.root_object["/AcroForm"]["/Fields"]
    with pytest.raises(PyPdfError) as exc:
        writer.update_page_form_field_values(
            writer.pages[0], {"foo": "some filled in text"}, flags=FieldDictionaryAttributes.FfBits.ReadOnly
        )
    assert exc.value.args[0] == "No /Fields dictionary in PDF of PdfWriter Object"


def test_missing_info():
    reader = PdfReader(RESOURCE_ROOT / "missing_info.pdf")

    writer = PdfWriter(clone_from=reader)
    assert len(writer.pages) == len(reader.pages)
    assert writer.metadata is None
    b = BytesIO()
    writer.write(b)
    assert b"/Info" not in b.getvalue()

    reader = PdfReader(RESOURCE_ROOT / "crazyones.pdf")
    writer.metadata = reader.metadata
    assert dict(writer._info) == dict(reader._info)
    assert writer.metadata == reader.metadata
    b = BytesIO()
    writer.write(b)
    assert b"/Info" in b.getvalue()

    writer.metadata = {}
    writer._info = DictionaryObject()  # for code coverage
    b = BytesIO()
    writer.write(b)
    assert b"/Info" in b.getvalue()
    assert writer.metadata == {}

    writer.metadata = None
    writer.metadata = None  # for code coverage
    assert writer.metadata is None
    assert PdfWriter().metadata == {"/Producer": "pypdf"}
    b = BytesIO()
    writer.write(b)
    assert b"/Info" not in b.getvalue()


def test_clone_from__clone_indirect_info_values():
    writer = PdfWriter(clone_from=RESOURCE_ROOT / "crazyones.pdf")
    writer._info[NameObject("/Title")] = writer._add_object(TextStringObject("Indirect title"))
    source = BytesIO()
    writer.write(source)
    assert PdfReader(source).metadata.title == "Indirect title"

    writer = PdfWriter(clone_from=PdfReader(source))
    assert writer._info.raw_get("/Title").pdf is writer
    output = BytesIO()
    writer.write(output)
    assert PdfReader(output).metadata.title == "Indirect title"


def test_clone_from__tolerate_dangling_info_reference():
    writer = PdfWriter(clone_from=RESOURCE_ROOT / "crazyones.pdf")
    writer._info[NameObject("/Title")] = IndirectObject(999, 0, writer)
    source = BytesIO()
    writer.write(source)

    writer = PdfWriter(clone_from=PdfReader(source))
    writer.compress_identical_objects()
    assert writer._info["/Title"] == NullObject()


@pytest.mark.parametrize(
    "file_identifier",
    [
        # Decoded as UTF-16BE text due to the leading null byte.
        pytest.param(b"\x00\xa1\xb2\xc3\xd4\xe5\xf6\x07\x18\x29\x3a\x4b\x5c\x6d\x7e\x8f", id="leading-null-byte"),
        # Decoded as UTF-8 text due to the leading BOM.
        pytest.param(b"\xef\xbb\xbfAb\xe2\x82\xac\xc3\xa912\x00\x00\x00\x00", id="utf8-bom"),
    ],
)
def test_clone_from__keep_file_identifier_bytes(file_identifier):
    writer = PdfWriter(clone_from=RESOURCE_ROOT / "crazyones.pdf")
    writer._file_identifiers = ArrayObject([ByteStringObject(file_identifier), ByteStringObject(file_identifier)])
    source = BytesIO()
    writer.write(source)
    assert isinstance(PdfReader(source).trailer["/ID"][0], TextStringObject)

    writer = PdfWriter(clone_from=PdfReader(source))
    output = BytesIO()
    writer.write(output)
    file_identifiers = PdfReader(output).trailer["/ID"]
    assert file_identifiers[0].original_bytes == file_identifier
    assert file_identifiers[1].original_bytes == file_identifier


@pytest.mark.enable_socket
def test_germanfields():
    """
    Form values with æ, ø and å are written as single bytes in the field font.

    See #2035.
    """
    url = "https://github.com/py-pdf/pypdf/files/12194195/test.pdf"
    name = "germanfields.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    writer = PdfWriter(clone_from=reader)
    form_fields = {"Text Box 1": "test æ ø å"}
    writer.update_page_form_field_values(
        writer.pages[0], form_fields, auto_regenerate=False
    )
    bytes_stream = BytesIO()
    writer.write(bytes_stream)
    bytes_stream.seek(0)
    reader2 = PdfReader(bytes_stream)
    assert (
        b"test \xe6 \xf8 \xe5"
        in reader2.get_fields()["Text Box 1"]
        .indirect_reference.get_object()["/AP"]["/N"]
        .get_data()
    )


@pytest.mark.enable_socket
def test_no_t_in_articles():
    """Cf #2078"""
    url = "https://github.com/py-pdf/pypdf/files/12311735/bad.pdf"
    name = "iss2078.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    writer = PdfWriter()
    writer.append(reader)


@pytest.mark.enable_socket
def test_no_i_in_articles():
    """Cf #2089"""
    url = "https://github.com/py-pdf/pypdf/files/12352793/kim2002.pdf"
    name = "iss2089.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    writer = PdfWriter()
    writer.append(reader)


def test_no_p_in_articles():
    """A bead without the required /P entry names no page, so it is dropped."""
    source = PdfWriter()
    source.add_blank_page(100, 100)
    source.add_blank_page(100, 100)
    thread = source._add_object(
        DictionaryObject({NameObject("/I"): DictionaryObject({NameObject("/T"): TextStringObject("A")})})
    )
    rectangle = ArrayObject([NumberObject(0), NumberObject(0), NumberObject(100), NumberObject(100)])
    first = source._add_object(
        DictionaryObject({
            NameObject("/T"): thread,
            NameObject("/R"): rectangle,
            NameObject("/P"): source.pages[0].indirect_reference,
        })
    )
    second = source._add_object(
        DictionaryObject({
            NameObject("/T"): thread,
            NameObject("/R"): rectangle,
            NameObject("/V"): first,
            NameObject("/N"): first,
        })
    )
    first.get_object()[NameObject("/N")] = second
    first.get_object()[NameObject("/V")] = second
    thread.get_object()[NameObject("/F")] = first
    source.pages[0][NameObject("/B")] = ArrayObject([first])
    source.pages[1][NameObject("/B")] = ArrayObject([second])
    stream = BytesIO()
    source.write(stream)

    writer = PdfWriter()
    writer.append(PdfReader(stream))

    assert len(writer.pages) == 2
    assert len(writer.threads) == 1
    beads = writer.threads[0].get_object()["/F"]
    assert beads["/P"] == writer.pages[0]
    # The second bead names no page, so it is not carried over and the chain
    # closes on the one bead that could be remapped.
    assert beads["/N"] == beads
    assert "/B" not in writer.pages[1]


@pytest.mark.enable_socket
def test_damaged_pdf_length_returning_none():
    """
    Cf #140
    https://github.com/py-pdf/pypdf/issues/140#issuecomment-1685380549
    """
    url = "https://github.com/py-pdf/pypdf/files/12168578/bad_pdf_example.pdf"
    name = "iss140_bad_pdf.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    writer = PdfWriter()
    writer.append(reader)


@pytest.mark.enable_socket
def test_viewerpreferences():
    """Add Tests for ViewerPreferences"""
    url = "https://github.com/py-pdf/pypdf/files/9175966/2015._pb_decode_pg0.pdf"
    name = "2015._pb_decode_pg0.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    v = reader.viewer_preferences
    assert v.center_window == True  # noqa: E712
    writer = PdfWriter(clone_from=reader)
    v = writer.viewer_preferences
    assert v.center_window == True  # noqa: E712
    v.center_window = False
    assert (
        writer.root_object["/ViewerPreferences"]["/CenterWindow"] == False  # noqa: E712
    )
    assert v.print_area == "/CropBox"
    with pytest.raises(ValueError, match=r"^toto is an unacceptable value$"):
        v.non_fullscreen_pagemode = "toto"
    with pytest.raises(ValueError, match=r"^/toto is an unacceptable value$"):
        v.non_fullscreen_pagemode = "/toto"
    v.non_fullscreen_pagemode = "/UseOutlines"
    assert (
        writer.root_object["/ViewerPreferences"]["/NonFullScreenPageMode"]
        == "/UseOutlines"
    )
    writer = PdfWriter(clone_from=reader)
    v = writer.viewer_preferences
    assert v.center_window == True  # noqa: E712
    v.center_window = False
    assert (
        writer.root_object["/ViewerPreferences"]["/CenterWindow"] == False  # noqa: E712
    )

    writer = PdfWriter(clone_from=reader)
    writer.root_object[NameObject("/ViewerPreferences")] = writer._add_object(
        writer.root_object["/ViewerPreferences"]
    )
    v = writer.viewer_preferences
    v.center_window = False
    assert (
        writer.root_object["/ViewerPreferences"]["/CenterWindow"] == False  # noqa: E712
    )
    v.num_copies = 1
    assert v.num_copies == 1
    assert v.print_pagerange is None
    with pytest.raises(TypeError, match=r"^ArrayObject is expected$"):
        v.print_pagerange = "toto"
    v.print_pagerange = ArrayObject()
    assert len(v.print_pagerange) == 0

    writer.create_viewer_preferences()
    assert len(writer.root_object["/ViewerPreferences"]) == 0
    writer.viewer_preferences.direction = "/R2L"
    assert len(writer.root_object["/ViewerPreferences"]) == 1

    assert writer.viewer_preferences.enforce == []
    assert "/Enforce" not in writer.viewer_preferences
    writer.viewer_preferences.enforce += NameObject("/PrintScaling")
    assert writer.viewer_preferences["/Enforce"] == ["/PrintScaling"]
    writer.viewer_preferences.enforce = None
    assert "/Enforce" not in writer.viewer_preferences
    writer.viewer_preferences.enforce = None

    del reader.trailer["/Root"]["/ViewerPreferences"]
    assert reader.viewer_preferences is None
    writer = PdfWriter(clone_from=reader)
    assert writer.viewer_preferences is None


def test_extra_spaces_in_da_text(caplog):
    writer = PdfWriter(clone_from=RESOURCE_ROOT / "form.pdf")
    t = writer.pages[0]["/Annots"][0].get_object()["/DA"]
    t = t.replace("/Helv", "/Helv   ")
    writer.pages[0]["/Annots"][0].get_object()[NameObject("/DA")] = TextStringObject(t)
    writer.update_page_form_field_values(
        writer.pages[0], {"foo": "abcd"}, auto_regenerate=False
    )
    t = writer.pages[0]["/Annots"][0].get_object()["/AP"]["/N"].get_data()
    assert "Font dictionary for  not found." not in caplog.text
    assert b"/Helv" in t
    assert b"(abcd)" in t


@pytest.mark.enable_socket
def test_object_contains_indirect_reference_to_self():
    url = "https://github.com/py-pdf/pypdf/files/12389243/testbook.pdf"
    name = "iss2102.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    writer = PdfWriter()
    width, height = 595, 841
    outpage = writer.add_blank_page(width, height)
    outpage.merge_page(reader.pages[6])
    writer.append(reader)


def test_remove_image_per_type():
    writer = PdfWriter(clone_from=RESOURCE_ROOT / "reportlab-inline-image.pdf")
    writer.remove_images(ImageType.INLINE_IMAGES)

    assert all(
        x not in writer.pages[0].get_contents().get_data()
        for x in (b"BI", b"ID", b"EI")
    )

    writer.remove_images()

    writer = PdfWriter(clone_from=RESOURCE_ROOT / "GeoBase_NHNC1_Data_Model_UML_EN.pdf")
    writer.remove_images(ImageType.DRAWING_IMAGES)
    assert all(
        x not in writer.pages[1].get_contents().get_data()
        for x in (b" re\n", b"W*", b"f*")
    )
    assert all(
        x in writer.pages[1].get_contents().get_data() for x in (b" TJ\n", b"rg", b"Tm")
    )
    assert all(
        x not in writer.pages[9]["/Resources"]["/XObject"]["/Meta84"].get_data()
        for x in (b" re\n", b"W*", b"f*")
    )
    writer.remove_images(ImageType.XOBJECT_IMAGES)
    assert b"Do\n" not in writer.pages[0].get_contents().get_data()
    assert len(writer.pages[0]["/Resources"]["/XObject"]) == 0


@pytest.mark.enable_socket
def test_add_outlines_on_empty_dict():
    """Cf #2233"""

    def _get_parent_bookmark(current_indent, history_indent, bookmarks) -> Any:
        """The parent of A is the nearest bookmark whose indent is smaller than A's"""
        assert len(history_indent) == len(bookmarks)
        if current_indent == 0:
            return None
        for i in range(len(history_indent) - 1, -1, -1):
            # len(history_indent) - 1   ===>   0
            if history_indent[i] < current_indent:
                return bookmarks[i]
        return None

    bookmark_lines = """1 FUNDAMENTALS OF RADIATIVE TRANSFER 1
1.1 The Electromagnetic Spectrum; Elementary Properties of Radiation 1
1.2 Radiative Flux 2
    Macroscopic Description of the Propagation of Radiation 2
    Flux from an Isotropic Source-The Inverse Square Law 2
1.3 The Specific Intensity and Its Moments 3
    Definition of Specific Intensity or Brightness 3
    Net Flux and Momentum Flux 4
    Radiative Energy Density 5
    Radiation Pressure in an Enclosure Containing an Isotropic Radiation Field 6
    Constancy of Specific Zntensiw Along Rays in Free Space 7
    Proof of the Inverse Square Law for a Uniformly Bright Sphere 7
1.4 Radiative Transfer 8
    Emission 9
    Absorption 9
    The Radiative Transfer Equation 11
    Optical Depth and Source Function 12
    Mean Free Path 14
    Radiation Force 15
1.5 Thermal Radiation 15
    Blackbody Radiation 15
    Kirchhof's Law for Thermal Emission 16
    Thermodynamics of Blackbody Radiation 17
    The Planck Spectrum 20
    Properties of the Planck Law 23
    Characteristic Temperatures Related to Planck Spectrum 25
1.6 The Einstein Coefficients 27
    Definition of Coefficients 27
    Relations between Einstein Coefficients 29
    Absorption and Emission Coefficients in Terms of Einstein Coefficients 30
1.7 Scattering Effects; Random Walks 33
    Pure Scattering 33
    Combined Scattering and Absorption 36
1.8 Radiative Diffusion 39
    The Rosseland Approximation 39
    The Eddington Approximation; Two-Stream Approximation 42
PROBLEMS 45
REFERENCES 50
2 BASIC THEORY OF RADIATION FIELDS 51
2.1 Review of Maxwell’s Equations 51
2.2 Plane Electromagnetic Waves 55
2.3 The Radiation Spectrum 58
2.4 Polarization and Stokes Parameters 62
    Monochromatic Waves 62
    Quasi-monochromatic Waves 65
2.5 Electromagnetic Potentials 69
2.6 Applicability of Transfer Theory and the Geometrical Optics Limit 72
PROBLEMS 74
REFERENCES 76"""
    url = "https://github.com/py-pdf/pypdf/files/12797067/test-12.pdf"
    name = "iss2233.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    writer = PdfWriter(clone_from=reader)

    bookmarks, history_indent = [], []
    for line in bookmark_lines.split("\n"):
        line2 = re.split(r"\s+", line.strip())
        indent_size = len(line) - len(line.lstrip())
        parent = _get_parent_bookmark(indent_size, history_indent, bookmarks)
        history_indent.append(indent_size)
        title, page = " ".join(line2[:-1]), int(line2[-1]) - 1
        new_bookmark = writer.add_outline_item(title=title, page_number=page, parent=parent)
        bookmarks.append(new_bookmark)


def test_merging_many_temporary_files(caplog):
    def create_number_pdf(_n) -> BytesIO:
        pytest.importorskip("fpdf")
        from fpdf import FPDF  # noqa: PLC0415

        pdf = FPDF()
        pdf.add_page()
        pdf.set_font("helvetica", "B", 16)
        pdf.cell(40, 10, str(_n))
        byte_string = pdf.output()
        return BytesIO(byte_string)

    writer = PdfWriter()
    for n in range(100):
        reader = PdfReader(create_number_pdf(n))
        for page in reader.pages:
            # Should only be one page.
            writer.add_page(page)

    pg = PageObject.create_blank_page(writer, 1000, 1000)
    pg1 = writer.add_page(pg)
    assert len(writer.pages) == 101
    caplog.clear()
    writer.remove_page(pg)
    assert "Cannot find page in pages" in caplog.text
    assert len(writer.pages) == 101
    writer.remove_page(pg1)
    assert len(writer.pages) == 100

    out = BytesIO()
    writer.write(out)

    out.seek(0)
    reader = PdfReader(out)
    for n, page in enumerate(reader.pages):
        text = page.extract_text()
        assert text == str(n)
    # test completed to validate remove_page
    writer.remove_page(writer.pages[-1], True)

    writer2 = PdfWriter()
    writer2.remove_page(0)
    writer2.flattened_pages = None
    writer2.remove_page(0)

    caplog.clear()
    writer.remove_page(writer.pages[-1]["/Contents"].indirect_reference)
    assert "IndirectObject is not referencing a page" in caplog.text

    caplog.clear()
    pg = PageObject.create_blank_page(writer, 1000, 1000)
    writer.remove_page(pg)
    assert "Cannot find page in pages" in caplog.text

    caplog.clear()
    writer.remove_page(999999)
    assert "Page number is out of range" in caplog.text

    pg = PageObject.create_blank_page(writer, 1000, 1000)
    pg = writer._add_object(pg)
    writer.flattened_pages.append(pg)
    caplog.clear()
    writer.remove_page(pg)
    assert "Cannot find page in pages" in caplog.text


@pytest.mark.enable_socket
def test_reattach_fields():
    """
    Test Reattach function
    addressed in #2453
    """
    url = "https://github.com/py-pdf/pypdf/files/14241368/ExampleForm.pdf"
    name = "iss2453.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    writer = PdfWriter()
    for p in reader.pages:
        writer.add_page(p)
    assert len(writer.reattach_fields()) == 15
    assert len(writer.reattach_fields()) == 0  # nothing to append anymore
    assert len(writer.root_object["/AcroForm"]["/Fields"]) == 15
    writer = PdfWriter(clone_from=reader)
    assert len(writer.reattach_fields()) == 7
    writer.reattach_fields()
    assert len(writer.root_object["/AcroForm"]["/Fields"]) == 15

    writer = PdfWriter()
    for p in reader.pages:
        writer.add_page(p)
    ano = writer.pages[0]["/Annots"][0].get_object()
    del ano.indirect_reference
    writer.pages[0]["/Annots"][0] = ano
    assert isinstance(writer.pages[0]["/Annots"][0], DictionaryObject)
    assert len(writer.reattach_fields(writer.pages[0])) == 6
    assert isinstance(writer.pages[0]["/Annots"][0], IndirectObject)
    del writer.pages[1]["/Annots"]
    assert len(writer.reattach_fields(writer.pages[1])) == 0


def _create_null_object(_writer) -> NullObject:
    return NullObject()


def _create_empty_form(_writer) -> DictionaryObject:
    return DictionaryObject()


def _create_reference_to_null(writer) -> IndirectObject:
    return writer._add_object(NullObject())


@pytest.mark.parametrize(
    ("acro_form", "fields", "annotations"),
    [
        pytest.param(_create_null_object, None, None, id="acroform-null"),
        pytest.param(_create_reference_to_null, None, None, id="acroform-reference-to-null"),
        pytest.param(_create_empty_form, _create_null_object, None, id="fields-null"),
        pytest.param(_create_empty_form, _create_reference_to_null, None, id="fields-reference-to-null"),
        pytest.param(None, None, _create_null_object, id="annots-null"),
        pytest.param(None, None, _create_reference_to_null, id="annots-reference-to-null"),
    ],
)
def test_reattach_fields__null_entries(acro_form, fields, annotations):
    """
    A null /AcroForm, /Fields or /Annots, or a reference to the null object,
    is read as missing.

    The widget of the second page is reattached in all cases.
    """
    writer = PdfWriter()
    first_page = writer.add_blank_page(100, 100)
    second_page = writer.add_blank_page(100, 100)
    widget = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Annot"),
            NameObject("/Subtype"): NameObject("/Widget"),
            NameObject("/FT"): NameObject("/Tx"),
        }
    )
    second_page[NameObject("/Annots")] = ArrayObject([writer._add_object(widget)])
    if acro_form is not None:
        form = acro_form(writer)
        if fields is not None:
            form[NameObject("/Fields")] = fields(writer)
        writer.root_object[NameObject("/AcroForm")] = form
    if annotations is not None:
        first_page[NameObject("/Annots")] = annotations(writer)

    reattached = writer.reattach_fields()

    assert reattached == [widget]
    assert isinstance(reattached[0], DictionaryObject)
    # Whatever was null is replaced by a new form with a list of fields
    form = writer.root_object["/AcroForm"]
    assert isinstance(form, DictionaryObject)
    assert isinstance(form["/Fields"], ArrayObject)
    assert form["/Fields"] == [widget.indirect_reference]
    assert isinstance(form["/Fields"][0], IndirectObject)


@pytest.mark.enable_socket
@pytest.mark.parametrize(
    ("url", "name"),
    [
        pytest.param(
            "https://github.com/user-attachments/files/18381733/tika-961883.pdf",
            "tika-961883.pdf",
            id="acroform-refers-to-missing-object",
        ),
        pytest.param(
            "https://github.com/user-attachments/files/25507697/sample.pdf",
            "issue3656.pdf",
            id="annots-null",
        ),
    ],
)
def test_reattach_fields__real_files(url, name):
    writer = PdfWriter(clone_from=BytesIO(get_data_from_url(url=url, name=name)))

    assert writer.reattach_fields() == []

    assert writer.root_object["/AcroForm"]["/Fields"] == []


def test_get_pagenumber_from_indirectobject():
    """Test test_get_pagenumber_from_indirectobject"""
    pdf_path = RESOURCE_ROOT / "crazyones.pdf"
    writer = PdfWriter(clone_from=pdf_path)
    assert writer._get_page_number_by_indirect(None) is None
    assert writer._get_page_number_by_indirect(NullObject()) is None

    ind = writer.pages[0].indirect_reference
    assert writer._get_page_number_by_indirect(ind) == 0
    assert writer._get_page_number_by_indirect(ind.idnum) == 0
    assert writer._get_page_number_by_indirect(ind.idnum + 1) is None


def test_replace_object():
    pdf_path = RESOURCE_ROOT / "crazyones.pdf"
    reader = PdfReader(pdf_path)
    writer = PdfWriter(clone_from=reader)
    with pytest.raises(ValueError, match=r"^PDF must be self$"):
        writer._replace_object(reader.pages[0].indirect_reference, reader.pages[0])
    writer._replace_object(writer.pages[0].indirect_reference, reader.pages[0])
    pg = PageObject.create_blank_page(writer, 1000, 1000)
    writer._replace_object(writer.pages[0].indirect_reference, pg)

    # mainly for coverage
    reader = PdfReader(pdf_path)  # reload a new instance
    with pytest.raises(ValueError, match=r"^Cannot update PdfReader with external object$"):
        reader._replace_object(writer.pages[0].indirect_reference, reader.pages[0])
    with pytest.raises(ValueError, match=r"^Cannot find referenced object$"):
        reader._replace_object(IndirectObject(9999, 9999, reader), reader.pages[0])
    reader._replace_object(reader.pages[0].indirect_reference, reader.pages[0])
    pg = PageObject.create_blank_page(writer, 1000, 1000)
    reader._replace_object(reader.pages[0].indirect_reference, pg)
    pg = PageObject.create_blank_page(None, 1000, 1000)
    pg[NameObject("/Contents")] = writer.pages[0]["/Contents"]
    writer._add_object(pg)
    writer.add_page(pg)


def test_mime_jupyter():
    pdf_path = RESOURCE_ROOT / "crazyones.pdf"
    reader = PdfReader(pdf_path)
    writer = PdfWriter(clone_from=reader)
    assert reader._repr_mimebundle_(("include",), ("exclude",)) == {}
    assert writer._repr_mimebundle_(("include",), ("exclude",)) == {}


def test_mime_jupyter__bytes():
    """
    Reader and writer both show a document in Jupyter as the bytes of a PDF file.

    The bytes start with the file header of ISO 32000-2:2020, 7.5.2.
    """
    reader = PdfReader(RESOURCE_ROOT / "crazyones.pdf")
    writer = PdfWriter(clone_from=reader)

    for document in (reader, writer):
        pdf_data = document._repr_mimebundle_()["application/pdf"]
        assert isinstance(pdf_data, bytes)
        assert pdf_data.startswith(b"%PDF-")
        assert len(PdfReader(BytesIO(pdf_data)).pages) == 1


def test_init_without_named_arg():
    """Test to use file_obj argument and not clone_from"""
    pdf_path = RESOURCE_ROOT / "crazyones.pdf"
    reader = PdfReader(pdf_path)
    writer = PdfWriter(clone_from=reader)
    nb = len(writer._objects)
    writer = PdfWriter(reader)
    assert len(writer._objects) == nb
    with open(pdf_path, "rb") as f:
        writer = PdfWriter(f)
        f.seek(0, 0)
        by = BytesIO(f.read())
    assert len(writer._objects) == nb
    writer = PdfWriter(pdf_path)
    assert len(writer._objects) == nb
    writer = PdfWriter(str(pdf_path))
    assert len(writer._objects) == nb
    writer = PdfWriter(by)
    assert len(writer._objects) == nb


@pytest.mark.enable_socket
def test_i_in_choice_fields():
    """Cf #2611"""
    url = "https://github.com/py-pdf/pypdf/files/15176321/FRA.F.6180.150.pdf"
    name = "iss2611.pdf"
    writer = PdfWriter(BytesIO(get_data_from_url(url=url, name=name)))
    assert "/I" in writer.get_fields()["State"].indirect_reference.get_object()
    writer.update_page_form_field_values(
        writer.pages[0], {"State": "NY"}, auto_regenerate=False
    )
    assert "/I" not in writer.get_fields()["State"].indirect_reference.get_object()


def test_selfont():
    writer = PdfWriter(clone_from=RESOURCE_ROOT / "FormTestFromOo.pdf")
    writer.update_page_form_field_values(
        writer.pages[0],
        {"Text1": ("Text_1", "", 5), "Text2": ("Text_2", "/F3", 0)},
        auto_regenerate=False,
    )
    assert (
        b"/F3 5 Tf"
        in writer.pages[0]["/Annots"][1].get_object()["/AP"]["/N"].get_data()
    )
    assert (
        b"Text_1" in writer.pages[0]["/Annots"][1].get_object()["/AP"]["/N"].get_data()
    )
    assert (
        b"/F3 12.0 Tf"
        in writer.pages[0]["/Annots"][2].get_object()["/AP"]["/N"].get_data()
    )
    assert (
        b"Text_2" in writer.pages[0]["/Annots"][2].get_object()["/AP"]["/N"].get_data()
    )


@pytest.mark.enable_socket
def test_no_resource_for_14_std_fonts():
    """Cf #2670"""
    url = "https://github.com/py-pdf/pypdf/files/15405390/f1040.pdf"
    name = "iss2670.pdf"
    writer = PdfWriter(BytesIO(get_data_from_url(url=url, name=name)))
    p = writer.pages[0]
    for a in p["/Annots"]:
        a = a.get_object()
        if a["/FT"] == "/Tx":
            writer.update_page_form_field_values(
                p, {a["/T"]: "Brooks"}, auto_regenerate=False
            )
            assert "/Helvetica" in a["/AP"]["/N"]["/Resources"]["/Font"]


@pytest.mark.enable_socket
def test_field_box_upside_down():
    """
    A field whose /Rect gives its top edge first gets a positive size.

    The /Rect of the field FreightTrainMiles is
    [45.8728 496.338 152.168 484.503]. A rectangle may be given by any two
    diagonally opposite corners (ISO 32000-2:2020, 7.9.5), so the appearance
    has the /BBox [0 0 106.295 11.835], and its text is clipped to that box,
    as the field has no border. Reported in #2724, where such fields were not
    shown after filling them.
    """
    url = "https://github.com/user-attachments/files/15996356/FRA.F.6180.55.pdf"
    name = "iss2724.pdf"
    writer = PdfWriter(BytesIO(get_data_from_url(url=url, name=name)))
    writer.update_page_form_field_values(None, {"FreightTrainMiles": "0"})
    assert  (
        b"q\n/Tx BMC \nq\n0 0 106.295 11.835 re\n"
        b"W\nn\nBT\n/Arial 8.0 Tf 0 g\n2 3.046 Td\n(0) Tj\nET\n"
        b"Q\nEMC\nQ\n"
    ) in writer.pages[0]["/Annots"][13].get_object()["/AP"]["/N"].get_data()
    box = writer.pages[0]["/Annots"][13].get_object()["/AP"]["/N"]["/BBox"]
    assert box[2] > 0
    assert box[3] > 0


@pytest.mark.enable_socket
def test_matrix_entry_in_field_annots():
    """Cf #2731"""
    url = "https://github.com/user-attachments/files/16036514/template.pdf"
    name = "iss2731.pdf"
    writer = PdfWriter(BytesIO(get_data_from_url(url=url, name=name)))
    writer.update_page_form_field_values(
        writer.pages[0],
        {"Stellenbezeichnung_1": "some filled in text"},
        auto_regenerate=False,
    )
    assert "/Matrix" in writer.pages[0]["/Annots"][5].get_object()["/AP"]["/N"]


@pytest.mark.enable_socket
def test_compress_identical_objects():
    """Cf #2728 and #2794"""
    url = "https://github.com/user-attachments/files/16575458/tt2.pdf"
    name = "iss2794.pdf"
    in_bytes = BytesIO(get_data_from_url(url=url, name=name))
    writer = PdfWriter(in_bytes)
    writer.compress_identical_objects(remove_unreferenced=False)
    out1 = BytesIO()
    writer.write(out1)
    assert 0.5 * len(in_bytes.getvalue()) > len(out1.getvalue())
    writer.remove_page(
        1
    )  # page0 contains fields which keep reference to the deleted page
    out2 = BytesIO()
    writer.write(out2)
    assert len(out1.getvalue()) - 100 < len(out2.getvalue())
    writer.compress_identical_objects(remove_duplicates=False)
    out3 = BytesIO()
    writer.write(out3)
    assert len(out2.getvalue()) > len(out3.getvalue())


def test_compress_identical_objects__remove_unreferenced():
    writer = PdfWriter(clone_from=RESOURCE_ROOT / "crazyones.pdf")
    writer._add_object(DictionaryObject({}))
    dictionary_object = DictionaryObject({NameObject("/Testing"): NameObject("/UniqueNameForTesting")})
    reference = writer._add_object(dictionary_object)

    writer.compress_identical_objects(remove_unreferenced=False)
    assert writer.get_object(reference) == dictionary_object

    writer.compress_identical_objects(remove_unreferenced=True)
    with pytest.raises(
            expected_exception=PdfReadError,
            match=rf"^Object IndirectObject\({reference.idnum}, 0, \d+\) not found!$"
    ):
        writer.get_object(reference)


def test_compress_identical_objects__does_not_decode_streams():
    """
    compress_identical_objects() merges equal encoded streams without decoding them.

    A stream consists of its dictionary and its encoded bytes; /Filter says how
    to decode them (ISO 32000-2:2020, 7.3.8). Two streams whose dictionaries and
    encoded bytes are equal therefore decode to the same data, so they can be
    merged without decoding either of them.
    """
    writer = PdfWriter(clone_from=RESOURCE_ROOT / "crazyones.pdf")
    # Two indirect streams with the same dictionary and the same encoded bytes.
    # The bytes are not valid Flate data, so any attempt to decode them would
    # fail: the test only passes if the streams are compared as encoded bytes.
    streams = []
    for _ in range(2):
        stream = EncodedStreamObject()
        stream[NameObject("/Filter")] = NameObject("/FlateDecode")
        stream._data = b"This is not valid Flate data."
        streams.append(writer._add_object(stream))
    # Reference both streams from the catalog, so that they are reachable and
    # compress_identical_objects() keeps one of them.
    writer.root_object[NameObject("/TestStreams")] = ArrayObject(streams)

    writer.compress_identical_objects()

    kept = writer.root_object["/TestStreams"]
    # Both references now point to the same object: the streams were merged.
    assert kept[0] == kept[1]
    # The kept stream was never decoded; decoding would have cached the result here.
    assert kept[0].get_object().decoded_self is None
    # The second stream was removed from the writer.
    assert writer._objects[streams[1].idnum - 1] is None


@pytest.mark.parametrize(
    "pdf_name",
    [
        # The resources with the most objects that compress_identical_objects() merges.
        "issue-604.pdf",
        "SF424_page2.pdf",
        "imagemagick-images.pdf",
    ],
)
def test_compress_identical_objects__same_output_as_comparing_decoded_streams(pdf_name: str) -> None:
    """
    Comparing streams by their encoded bytes gives the same output as comparing their decoded data.

    The merged objects, and therefore the written file, do not depend on
    whether the streams were decoded for the comparison; only the time does.
    """
    def compress_and_write(*, compare_decoded_data: bool) -> bytes:
        writer = PdfWriter(clone_from=RESOURCE_ROOT / pdf_name)
        if compare_decoded_data:
            # Compare streams by their dictionary and decoded data, as
            # StreamObject does, which decodes every stream.
            with mock.patch.object(EncodedStreamObject, "hash_value_data", StreamObject.hash_value_data):
                writer.compress_identical_objects()
        else:
            writer.compress_identical_objects()
        output = BytesIO()
        writer.write(output)
        return output.getvalue()

    assert compress_and_write(compare_decoded_data=False) == compress_and_write(compare_decoded_data=True)


def test_compress_identical_objects__same_data_with_different_encoded_bytes() -> None:
    """
    compress_identical_objects() keeps streams whose encoded bytes differ, even if their decoded data is equal.

    The data of a stream is stored encoded by the filters in /Filter
    (ISO 32000-2:2020, 7.3.8). The same data compressed with different
    zlib levels gives different encoded bytes. Such streams are kept as
    separate objects; both still decode to the original data.
    """
    data = b"0 0 m 100 100 l S\n" * 200
    writer = PdfWriter()
    references = []
    for level in (1, 9):
        stream = EncodedStreamObject()
        stream[NameObject("/Filter")] = NameObject("/FlateDecode")
        stream._data = zlib.compress(data, level)
        references.append(writer._add_object(stream))
    # The two streams have equal dictionaries and equal decoded data, but different encoded bytes.
    assert references[0].get_object()._data != references[1].get_object()._data
    writer.root_object[NameObject("/TestStreams")] = ArrayObject(references)

    writer.compress_identical_objects()

    kept = writer.root_object["/TestStreams"]
    assert kept[0] != kept[1]
    assert kept[0].get_object().get_data() == data
    assert kept[1].get_object().get_data() == data


def test_compress_identical_objects__removes_what_only_unreferenced_objects_use():
    writer = PdfWriter(clone_from=RESOURCE_ROOT / "crazyones.pdf")
    last = writer._add_object(DictionaryObject({NameObject("/Name"): NameObject("/Last")}))
    first = writer._add_object(DictionaryObject({NameObject("/Next"): last}))
    circle = writer._add_object(DictionaryObject())
    circle.get_object()[NameObject("/Next")] = writer._add_object(DictionaryObject({NameObject("/Next"): circle}))
    objects_before = sum(obj is not None for obj in writer._objects)

    writer.compress_identical_objects(remove_duplicates=False)

    assert writer._objects[first.idnum - 1] is None
    assert writer._objects[last.idnum - 1] is None
    assert writer._objects[circle.idnum - 1] is None
    assert sum(obj is not None for obj in writer._objects) == objects_before - 4
    assert writer.pages[0].extract_text().startswith("The Crazy Ones")


def test_compress_identical_objects__keeps_encryption():
    writer = PdfWriter(clone_from=RESOURCE_ROOT / "crazyones.pdf")
    writer.encrypt("password", algorithm="RC4-40")
    writer.compress_identical_objects()
    output = BytesIO()
    writer.write(output)

    reader = PdfReader(output, password="password")
    assert reader.pages[0].extract_text().startswith("The Crazy Ones")


@pytest.mark.samples
@pytest.mark.parametrize(
    "pdf_path",
    [
        SAMPLE_ROOT / "001-trivial" / "minimal-document.pdf",
        SAMPLE_ROOT / "011-google-doc-document" / "google-doc-document.pdf",
    ],
    ids=["minimal-document", "google-doc-document"],
)
def test_compress_identical_objects__after_removing_an_appended_copy(pdf_path: Path) -> None:
    """
    Appending a document twice, removing the second copy and compressing keeps no more objects than one copy.

    Everything a PDF reader uses is reachable from the trailer (ISO 32000-2:2020,
    7.5.5), so the objects of the removed copy are not needed. This is the
    scenario of #3418.
    """
    single = PdfWriter()
    single.append(PdfReader(pdf_path))

    writer = PdfWriter()
    writer.append(PdfReader(pdf_path))
    writer.append(PdfReader(pdf_path))
    writer.remove_page(len(writer.pages) - 1, clean=True)
    writer.compress_identical_objects()

    assert len(writer.pages) == 1
    assert sum(obj is not None for obj in writer._objects) <= sum(obj is not None for obj in single._objects)


def test_compress_identical_objects__deprecation():
    writer = PdfWriter(clone_from=RESOURCE_ROOT / "crazyones.pdf")
    with pytest.raises(
        DeprecationError,
        match=(
            r"^remove_orphans is deprecated and was removed in pypdf 7\.0\.0\. "
            r"Use remove_unreferenced instead\.$"
        ),
    ):
        writer.compress_identical_objects(remove_orphans=True)

    with pytest.raises(
        DeprecationError,
        match=(
            r"^remove_identicals is deprecated and was removed in pypdf 7\.0\.0\. "
            r"Use remove_duplicates instead\.$"
        ),
    ):
        writer.compress_identical_objects(remove_identicals=True)


def test_set_need_appearances_writer():
    """set_need_appearances_writer() sets /NeedAppearances in a new form."""
    writer = PdfWriter()
    writer.set_need_appearances_writer()
    assert writer.root_object["/AcroForm"]["/NeedAppearances"]


def test_utf16_metadata():
    """See #2754"""
    writer = PdfWriter(RESOURCE_ROOT / "crazyones.pdf")
    writer.add_metadata(
        {
            "/Subject": "Invoice №AI_047",
        }
    )
    b = BytesIO()
    writer.write(b)
    b.seek(0)
    reader = PdfReader(b)
    assert reader.metadata.subject == "Invoice №AI_047"
    bb = b.getvalue()
    i = bb.find(b"/Subject")
    assert bb[i : i + 100] == (
        b"/Subject (\\376\\377\\000I\\000n\\000v\\000o\\000i\\000c\\000e"
        b"\\000 \\041\\026\\000A\\000I\\000\\137\\0000\\0004\\0007)"
    )


@pytest.mark.enable_socket
def test_increment_writer(caplog):
    """Tests for #2811"""
    writer = PdfWriter(
        RESOURCE_ROOT / "Seige_of_Vicksburg_Sample_OCR-crazyones-merged.pdf",
        incremental=True,
    )
    # Contains JBIG2 not decoded for the moment
    assert writer.list_objects_in_increment() == []  # no flowdown of properties

    # test writing with empty increment
    b = BytesIO()
    writer.write(b)
    with open(
        RESOURCE_ROOT / "Seige_of_Vicksburg_Sample_OCR-crazyones-merged.pdf", "rb"
    ) as f:
        assert b.getvalue() == f.read(-1)
    b.seek(0)
    writer2 = PdfWriter(b, incremental=True)
    assert len([x for x in writer2._objects if x is not None]) == len(
        [x for x in writer._objects if x is not None]
    )
    writer2.add_metadata({"/Author": "test"})
    assert len(writer2.list_objects_in_increment()) == 1
    b = BytesIO()
    writer2.write(b)

    # modify one object
    writer.pages[0][NameObject("/MediaBox")] = ArrayObject(
        [NumberObject(0), NumberObject(0), NumberObject(864), NumberObject(648)]
    )
    assert writer.list_objects_in_increment() == [IndirectObject(4, 0, writer)]
    b = BytesIO()
    writer.write(b)
    writer.pages[5][NameObject("/MediaBox")] = ArrayObject(
        [NumberObject(0), NumberObject(0), NumberObject(864), NumberObject(648)]
    )
    assert len(writer.list_objects_in_increment()) == 2
    # modify object IndirectObject(5,0) : for coverage
    writer.get_object(5)[NameObject("/ForTestOnly")] = NameObject("/ForTestOnly")

    b = BytesIO()
    writer.write(b)
    assert b.getvalue().startswith(writer._reader.stream.getvalue())
    b.seek(0)
    reader = PdfReader(b)
    assert reader.pages[0]["/MediaBox"] == ArrayObject(
        [NumberObject(0), NumberObject(0), NumberObject(864), NumberObject(648)]
    )
    assert "/ForTestOnly" in reader.get_object(5)
    with pytest.raises(PyPdfError):
        writer = PdfWriter(1, incremental=True)
    b.seek(0)
    writer = PdfWriter(b, incremental=True)
    assert writer.list_objects_in_increment() == []  # no flowdown of properties

    writer = PdfWriter(RESOURCE_ROOT / "crazyones.pdf", incremental=True)
    # 1 object is modified: page 0  inherits MediaBox so is changed
    assert len(writer.list_objects_in_increment()) == 1
    b = BytesIO()
    writer.write(b)

    writer = PdfWriter(RESOURCE_ROOT / "crazyones.pdf", incremental=False)
    # 1 object is modified: page 0  inherits MediaBox so is changed
    assert len(writer.list_objects_in_increment()) == len(writer._objects)

    # insert pages in a tree
    url = "https://github.com/py-pdf/pypdf/files/13946477/panda.pdf"
    name = "iss2343b.pdf"
    writer = PdfWriter(BytesIO(get_data_from_url(url=url, name=name)), incremental=True)
    reader = PdfReader(RESOURCE_ROOT / "crazyones.pdf")
    pg = writer.insert_page(reader.pages[0], 4)
    assert (
        pg.raw_get("/Parent")
        == writer.root_object["/Pages"]["/Kids"][0].get_object()["/Kids"][0]
    )
    assert pg["/Parent"]["/Count"] == 8
    assert writer.root_object["/Pages"]["/Count"] == 285
    assert len(writer.flattened_pages) == 285

    # clone without info
    writer = PdfWriter(RESOURCE_ROOT / "missing_info.pdf", incremental=True)
    assert len(writer.list_objects_in_increment()) == 0
    assert writer.metadata is None
    writer.metadata = {}
    assert writer.metadata == {}
    assert len(writer.list_objects_in_increment()) == 1
    writer.metadata = None
    assert len(writer.list_objects_in_increment()) == 0
    assert writer.metadata is None
    b = BytesIO()
    writer.write(b)


@pytest.mark.enable_socket
def test_append_pdf_with_dest_without_page(caplog):
    """Tests for #2842"""
    url = "https://github.com/user-attachments/files/16990834/test.pdf"
    name = "iss2842.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    writer = PdfWriter()
    writer.append(reader)
    assert "/__WKANCHOR_8" not in writer.named_destinations
    assert len(writer.named_destinations) == 3


@pytest.mark.enable_socket
def test_destination_is_nullobject():
    """Tests for #2958"""
    url = "https://github.com/user-attachments/files/17822279/C0.00.-.COVER.SHEET.pdf"
    name = "iss2958.pdf"
    source_data = BytesIO(get_data_from_url(url=url, name=name))
    writer = PdfWriter()
    writer.append(source_data)


@pytest.mark.enable_socket
def test_destination_page_is_none():
    """Tests for #2963"""
    url = "https://github.com/user-attachments/files/17879461/3.pdf"
    name = "iss2963.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    writer = PdfWriter()
    writer.append(reader)


def test_stream_not_closed():
    """Tests for #2905"""
    src = RESOURCE_ROOT / "pdflatex-outline.pdf"
    with NamedTemporaryFile(suffix=".pdf") as tmp:
        with PdfReader(src) as reader, PdfWriter() as writer:
            writer.add_page(reader.pages[0])
            writer.write(tmp)
        assert not tmp.file.closed

    with NamedTemporaryFile(suffix=".pdf") as target:
        with PdfWriter(target.file) as writer:
            writer.add_blank_page(100, 100)
        assert not target.file.closed

    with open(src, "rb") as fileobj:
        with PdfWriter(fileobj) as writer:
            pass
        assert not fileobj.closed


def test_auto_write(tmp_path):
    """Another test for #2905"""
    target = tmp_path / "out.pdf"
    with PdfWriter(target) as writer:
        writer.add_blank_page(100, 100)
    assert target.stat().st_size > 0


def test_context_manager_keeps_cloned_document():
    """A writer used with 'with' keeps the document given as clone_from."""
    reader = PdfReader(RESOURCE_ROOT / "crazyones.pdf")
    with PdfWriter(clone_from=reader) as writer:
        assert len(writer.pages) == 1
        assert writer.pages[0].extract_text() == reader.pages[0].extract_text()


def test_context_manager_keeps_constructor_arguments():
    """A writer used with 'with' keeps its constructor arguments."""
    with PdfWriter(strict=True) as writer:
        assert writer.strict

    with PdfWriter(RESOURCE_ROOT / "crazyones.pdf", incremental=True) as writer:
        assert writer.incremental
        assert len(writer.pages) == 1


def test_context_manager_writes_output_when_cloning_another_file(tmp_path):
    """With an output file and clone_from, leaving 'with' writes the clone to the output file."""
    target = tmp_path / "out.pdf"
    with PdfWriter(target, clone_from=RESOURCE_ROOT / "crazyones.pdf") as writer:
        writer.add_blank_page(100, 100)
    assert len(PdfReader(target).pages) == 2


def test_context_manager_keeps_file_it_cloned_from(tmp_path):
    """A writer that cloned a non-empty file has its pages and does not overwrite that file when leaving 'with'."""
    source = tmp_path / "source.pdf"
    shutil.copy(RESOURCE_ROOT / "crazyones.pdf", source)
    original = source.read_bytes()
    with PdfWriter(source) as writer:
        assert len(writer.pages) == 1
        writer.add_blank_page(100, 100)
    assert source.read_bytes() == original


@pytest.mark.skipif(GHOSTSCRIPT_BINARY is None, reason="Requires Ghostscript")
@pytest.mark.enable_socket
def test_inline_image_q_operator_handling(tmp_path):
    """Test for #2927"""
    pdf_url = "https://github.com/user-attachments/files/17614880/test_clean.pdf"
    pdf_name = "iss2927.pdf"
    pdf_data = BytesIO(get_data_from_url(url=pdf_url, name=pdf_name))

    png_url = "https://github.com/user-attachments/assets/abe16f48-9afa-4179-b1e8-62be27b95c26"
    png_name = "iss2927.png"
    expected_png_path = tmp_path / "expected.png"
    expected_png_path.write_bytes(get_data_from_url(url=png_url, name=png_name))

    writer = PdfWriter()
    writer.append(pdf_data)
    for page in writer.pages:
        page.transfer_rotation_to_content()

    pdf_path = tmp_path / "out.pdf"
    png_path = tmp_path / "actual.png"

    writer.write(pdf_path)
    # False positive: https://github.com/PyCQA/bandit/issues/333
    subprocess.run(  # noqa: S603
        [
            GHOSTSCRIPT_BINARY,
            "-r120",
            "-sDEVICE=pngalpha",
            "-o",
            png_path,
            pdf_path,
        ]
    )
    assert png_path.is_file()
    assert image_similarity(png_path, expected_png_path) >= 0.99999


def test_insert_filtered_annotations__annotations_are_none():
    writer = PdfWriter()
    writer.add_blank_page(72, 72)
    stream = BytesIO()
    writer.write(stream)
    reader = PdfReader(stream)
    assert writer._insert_filtered_annotations(
        annots=None, page=PageObject(), pages={}, reader=reader
    ) == []


def test_writer_reader_attribute_always_present():
    """
    `PdfWriterProtocol` declares `_reader`, but it used to be assigned only in
    the incremental branch, so a plain `PdfWriter()` did not satisfy the
    protocol it is passed as. It is `None` outside incremental mode.
    """
    writer = PdfWriter()
    assert writer._reader is None

    writer.add_blank_page(72, 72)
    stream = BytesIO()
    writer.write(stream)
    stream.seek(0)

    incremental = PdfWriter(stream, incremental=True)
    assert incremental._reader is not None


def test_id_translated_holds_the_source_document():
    """
    Each `_id_translated` entry keeps the source document alive under a
    "PreventGC" key alongside the `(idnum, generation)` mappings.
    """
    source = PdfWriter()
    source.add_blank_page(72, 72)
    stream = BytesIO()
    source.write(stream)
    stream.seek(0)

    writer = PdfWriter()
    writer.append(PdfReader(stream))

    assert writer._id_translated
    for translated in writer._id_translated.values():
        assert translated["PreventGC"] is not None
        assert all(
            isinstance(key, tuple) and len(key) == 2 and isinstance(value, int)
            for key, value in translated.items()
            if key != "PreventGC"
        )


def test_incremental_read():
    """
    An incremental writer reads all objects and adds nothing without changes.

    Issue #3116.
    """
    writer = PdfWriter()
    writer.add_blank_page(72, 72)
    stream0 = BytesIO()
    writer.write(stream0)

    reader = PdfReader(stream0)
    # 1 = Catalog, 2 = Pages, 3 = New Page, 4 = Info, Size == 5
    assert reader.trailer["/Size"] == 5

    stream0.seek(0, 0)
    writer = PdfWriter(stream0, incremental=True)
    assert len(writer._objects) == 4
    assert writer._objects[-1] is not None
    stream1 = BytesIO()
    writer.write(stream1)

    # nothing modified, so nothing added = ideal situation
    assert stream1.getvalue() == stream0.getvalue()

    stream0.seek(0, 0)
    writer = PdfWriter(stream0, incremental=True)
    assert len(writer._objects) == 4
    assert writer._objects[-1] is not None
    writer.add_blank_page(72, 72)
    assert len(writer._objects) == 5
    stream1 = BytesIO()
    writer.write(stream1)
    # 2 = Pages, 5 = New Page, 6 = XRef, Size == 7
    # XRef is created on write and not counted
    assert len(writer._objects) == 5


def test_compress_identical_objects__after_remove_images():
    """Test for #3237"""
    writer = PdfWriter(clone_from=RESOURCE_ROOT / "AutoCad_Diagram.pdf")
    writer.remove_images()
    writer.compress_identical_objects(remove_duplicates=True, remove_unreferenced=True)


def test_merge__process_named_dests__no_dests_in_source_file():
    """Test for #3279"""
    writer = PdfWriter(clone_from=RESOURCE_ROOT / "crazyones.pdf")

    # Hacky solution to avoid attribute errors.
    names = DictionaryObject()
    names.indirect_reference = names
    writer.root_object[NameObject("/Names")] = names

    reader = PdfReader(RESOURCE_ROOT / "hello-world.pdf")
    destination = Destination(title="test.pdf", page=reader.pages[0], fit=Fit("/Fit"))
    with mock.patch.object(reader, "_get_named_destinations", return_value={"test.pdf": destination}):
        writer.append(reader)
        # The page now points to the appended one.
        assert writer.named_destinations == {
            "test.pdf": Destination(title="test.pdf", page=writer.pages[1].indirect_reference, fit=Fit("/Fit"))
        }


def test_insert_filtered_annotations__link_without_destination():
    """Test for #3211"""
    writer = PdfWriter(clone_from=RESOURCE_ROOT / "crazyones.pdf")
    reader = PdfReader(RESOURCE_ROOT / "hello-world.pdf")

    annotations = [
        DictionaryObject({
            "/A": DictionaryObject({"/S": NameObject("/GoTo"), "/D": None}),
            "/BS": {"/S": "/S", "/Type": "/Border", "/W": 0},
            "/Border": [0, 0, 0],
            "/H": "/I",
            "/Rect": [68.6001, 653.405, 526.2, 671.054],
            "/StructParent": 9,
            "/Subtype": NameObject("/Link"),
            "/Type": NameObject("/Annot")
        })
    ]
    result = writer._insert_filtered_annotations(
        annots=annotations, page=writer.pages[0], pages={}, reader=reader
    )
    assert result == []

    writer = PdfWriter(clone_from=RESOURCE_ROOT / "crazyones.pdf")
    del annotations[0]["/A"]["/D"]
    result = writer._insert_filtered_annotations(
        annots=annotations, page=writer.pages[0], pages={}, reader=reader
    )
    assert result == []


@pytest.mark.enable_socket
def test_insert_filtered_annotations__annotations_are_no_list(caplog):
    """Tests for #3320"""
    url = "https://github.com/user-attachments/files/20818089/bugpdf.pdf"
    name = "issue3320.pdf"
    source_data = BytesIO(get_data_from_url(url=url, name=name))
    reader = PdfReader(source_data)
    writer = PdfWriter()
    writer.append(reader)
    font_file2 = reader.get_object(36).indirect_reference
    assert caplog.messages == [
        (
            f"Expected list of annotations, got {{'/FontFile2': {font_file2!r}, "
            "'/Descent': -269, '/CapHeight': 714, '/FontWeight': 300, '/FontName': '/JQJGLF+OpenSans-Light', "
            "'/ItalicAngle': 0, '/StemV': 48, '/Type': '/FontDescriptor', '/FontBBox': [-521, -269, 1140, 1048], "
            "'/FontFamily': 'Open Sans Light', '/Flags': 32, '/XHeight': 531, '/Ascent': 1048, '/FontStretch': "
            "'/Normal'} of type DictionaryObject."
        )
    ]


def test_unterminated_object__with_incremental_writer():
    """Test for #3118"""
    reader = PdfReader(RESOURCE_ROOT / "bytes.pdf")
    writer = PdfWriter(reader, incremental=True)

    writer.add_blank_page(72, 72)

    fi = BytesIO()
    writer.write(fi)
    b = fi.getvalue()
    assert b[-39:] == b"\nendstream\nendobj\nstartxref\n1240\n%%EOF\n"


def test_wrong_size_in_incremental_pdf(caplog):
    source_data = RESOURCE_ROOT.joinpath("crazyones.pdf").read_bytes()
    writer = PdfWriter(BytesIO(source_data), incremental=True)
    writer._add_object(DictionaryObject())

    incremental_data = BytesIO()
    writer.write(incremental_data)
    modified_data = incremental_data.getvalue().replace(b"/Size 25", b"/Size 2")

    writer = PdfWriter(BytesIO(modified_data), incremental=False)
    assert "Object count 19 exceeds defined trailer size 2" in caplog.text
    assert len(writer._objects) == 20

    caplog.clear()
    writer = PdfWriter(incremental=False, strict=True)
    with pytest.raises(expected_exception=PdfReadError, match=r"^Object count 19 exceeds defined trailer size 2$"):
        writer.clone_reader_document_root(reader=PdfReader(BytesIO(modified_data)))

    PdfWriter(BytesIO(modified_data), incremental=True)


@pytest.mark.enable_socket
def test_flatten_form_field_without_font_in_resources():
    """
    This test is a regression test for issue #3553.
    Flatten form field with /Resources lacking /Font.
    """
    reader = PdfReader(BytesIO(get_data_from_url(name="issue-3553.pdf")))
    writer = PdfWriter()
    writer.append(reader)
    writer.update_page_form_field_values(
        writer.pages[0],
        {"Unique reference numberRow1": "test"},
        flatten=True,
    )
    b = BytesIO()
    writer.write(b)

    reader = PdfReader(b)
    form_text_fields = reader.get_form_text_fields()
    assert form_text_fields["Unique reference numberRow1"] == "test"


@pytest.mark.enable_socket
def test_incremental__keeps_generation_of_updated_objects():
    """The appearance streams of these two fields are stored as `325 1 obj` and `326 1 obj`."""
    data = get_data_from_url(name="issue-3553.pdf")
    writer = PdfWriter(BytesIO(data), incremental=True)
    writer.update_page_form_field_values(
        writer.pages[0],
        {"Who is protectedPSC": "Jane Doe", "What is protectedPSC": "Flight"},
        auto_regenerate=False,
    )
    b = BytesIO()
    writer.write(b)
    increment = b.getvalue()[len(data):]
    assert b"\n325 1 obj\n" in increment
    assert b"\n326 1 obj\n" in increment

    reader = PdfReader(b)
    annotations = reader.pages[0]["/Annots"]
    for index, idnum, value in ((2, 325, b"(Jane Doe) Tj"), (3, 326, b"(Flight) Tj")):
        appearance = annotations[index]["/AP"]["/N"]
        assert appearance.indirect_reference.idnum == idnum
        assert appearance.indirect_reference.generation == 1
        assert value in appearance.get_data()


def test_merge_with_null_acroform_does_not_raise_typeerror():
    """
    Source PDFs may contain '/AcroForm null'.

    Test for issue #3598.
    """
    src_writer = PdfWriter()
    src_writer.add_blank_page(72, 72)
    src_writer.root_object[NameObject("/AcroForm")] = NullObject()

    src_bytes = BytesIO()
    src_writer.write(src_bytes)
    src_bytes.seek(0)

    source = PdfReader(src_bytes)

    target = PdfWriter()
    target.merge(0, source)

    assert "/AcroForm" not in target.root_object


@pytest.mark.parametrize(
    ("fields", "expected_messages"),
    [
        pytest.param(NumberObject(1), ["AcroForm /Fields is not an array: 1"], id="number"),
        pytest.param(NullObject(), ["AcroForm /Fields is not an array: NullObject"], id="null"),
        pytest.param(ArrayObject([NullObject(), TextStringObject("x"), DictionaryObject()]), [], id="direct-entries"),
    ],
)
def test_append__skips_acroform_fields_that_are_not_an_array_of_references(caplog, fields, expected_messages):
    reader = PdfReader(RESOURCE_ROOT / "form.pdf")
    reader.root_object["/AcroForm"][NameObject("/Fields")] = fields

    writer = PdfWriter()
    writer.append(reader)

    assert writer.root_object["/AcroForm"]["/Fields"] == []
    assert caplog.messages == expected_messages


def test_append__skips_acroform_that_is_not_a_dictionary(caplog):
    reader = PdfReader(RESOURCE_ROOT / "form.pdf")
    reader.root_object[NameObject("/AcroForm")] = NumberObject(1)

    writer = PdfWriter()
    writer.append(reader)

    assert len(writer.pages) == 1
    assert "/AcroForm" not in writer.root_object
    assert caplog.messages == ["AcroForm is not a dictionary: 1"]


def test_append__keeps_existing_acroform_fields():
    writer = PdfWriter()
    writer.append(RESOURCE_ROOT / "form.pdf")
    assert len(writer.root_object["/AcroForm"]["/Fields"]) == 1

    reader = PdfReader(RESOURCE_ROOT / "form.pdf")
    del reader.root_object["/AcroForm"]["/Fields"]
    writer.append(reader)
    assert len(writer.root_object["/AcroForm"]["/Fields"]) == 1

    del writer.root_object["/AcroForm"]["/Fields"]
    writer.append(RESOURCE_ROOT / "form.pdf")
    assert len(writer.root_object["/AcroForm"]["/Fields"]) == 1

    writer.root_object["/AcroForm"][NameObject("/Fields")] = NullObject()
    writer.append(RESOURCE_ROOT / "form.pdf")
    assert len(writer.root_object["/AcroForm"]["/Fields"]) == 1


def test_append__same_form_twice_does_not_duplicate_fields():
    reader = PdfReader(RESOURCE_ROOT / "form.pdf")
    writer = PdfWriter()
    writer.append(reader)
    writer.append(reader)
    assert len(writer.pages) == 2
    assert len(writer.root_object["/AcroForm"]["/Fields"]) == 1


def test_append__skips_duplicate_acroform_fields():
    reader = PdfReader(RESOURCE_ROOT / "form.pdf")
    fields = reader.root_object["/AcroForm"]["/Fields"]
    fields.append(fields[0])

    writer = PdfWriter()
    writer.append(reader)

    assert len(writer.root_object["/AcroForm"]["/Fields"]) == 1


def test_compress_identical_objects__info_is_none():
    writer = PdfWriter(clone_from=RESOURCE_ROOT / "crazyones.pdf")
    writer.compress_identical_objects()

    writer.metadata = None
    writer.compress_identical_objects()


@pytest.mark.enable_socket
def test_flatten_form_field_with_signature():
    """
    This test is a regression test for issue #3633.
    Flatten form field with /Sig.
    """
    writer = PdfWriter(BytesIO(get_data_from_url(name="issue-3633.pdf")))
    writer.update_page_form_field_values(
        writer.pages[0],
        {"signature": "test"},
        flatten=True,
    )
    b = BytesIO()
    writer.write(b)

    _ = PdfReader(b)


@pytest.mark.timeout(10)
def test_clone_reader_document_root__incremental__large_size():
    parts: list[bytes] = [b"%PDF-1.4\n"]
    offsets: dict[int, int] = {}

    for object_number, body in (
            (1, b"<< /Type /Catalog /Pages 2 0 R >>"),
            (2, b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>"),
            (3, b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 1 1] >>"),
    ):
        offsets[object_number] = sum(len(p) for p in parts)
        parts.append(f"{object_number} 0 obj\n".encode())
        parts.append(body + b"\n")
        parts.append(b"endobj\n")

    xref_offset = sum(len(p) for p in parts)
    parts.append(b"xref\n")
    parts.append(b"0 4\n")
    parts.append(b"0000000000 65535 f \n")
    parts.append(f"{offsets[1]:010d} 00000 n \n".encode())
    parts.append(f"{offsets[2]:010d} 00000 n \n".encode())
    parts.append(f"{offsets[3]:010d} 00000 n \n".encode())
    parts.append(b"trailer\n<< /Root 1 0 R /Size 5000000 >>\n")
    parts.append(f"startxref\n{xref_offset}\n%%EOF\n".encode())
    data = b"".join(parts)

    writer = PdfWriter(BytesIO(data), incremental=True)
    assert writer._objects == [
        DictionaryObject({
            NameObject("/Pages"): IndirectObject(2, 0, writer),
            NameObject("/Type"): NameObject("/Catalog")
        }),
        DictionaryObject({
            NameObject("/Count"): NumberObject(1),
            NameObject("/Kids"): ArrayObject([
                IndirectObject(3, 0, writer)
            ]),
            NameObject("/Type"): NameObject("/Pages")
        }),
        DictionaryObject({
            NameObject("/MediaBox"): ArrayObject([
                NumberObject(0), NumberObject(0), NumberObject(1), NumberObject(1)
            ]),
            NameObject("/Parent"): IndirectObject(2, 0, writer),
            NameObject("/Type"): NameObject("/Page")
        })
    ]


def test_collect_incremental_clone_object_ids():
    reader = PdfReader(RESOURCE_ROOT / "crazyones.pdf")

    # No limit.
    writer = PdfWriter()
    assert writer._collect_incremental_clone_object_ids(reader) == list(range(1, 23))

    # Size limit.
    writer = PdfWriter(incremental_clone_object_count_limit=13)
    with pytest.raises(
            expected_exception=LimitReachedError,
            match=r"^Incremental clone object count 22 exceeds maximum allowed count 13\.$"
    ):
        writer._collect_incremental_clone_object_ids(reader)

    # Number limit.
    writer = PdfWriter(incremental_clone_object_id_limit=17)
    with pytest.raises(
            expected_exception=LimitReachedError,
            match=r"^Incremental clone object ID 22 exceeds maximum allowed ID 17\.$"
    ):
        writer._collect_incremental_clone_object_ids(reader)


def test_clone_reader_document_root__incremental__unknown_object():
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    data = BytesIO()
    writer.write(data)
    data.flush()

    writer = PdfWriter(data, incremental=True)
    reader = PdfReader(RESOURCE_ROOT / "crazyones.pdf")
    with mock.patch.object(writer, "_collect_incremental_clone_object_ids", return_value=[*list(range(1, 23)), 42]):
        writer.clone_reader_document_root(reader)


def test_encrypt__incremental():
    writer = PdfWriter(RESOURCE_ROOT / "crazyones.pdf", incremental=True)
    writer.add_blank_page(width=10, height=10)

    with pytest.raises(NotImplementedError):
        writer.encrypt(user_password="dummy")


def test_write__incremental__encrypted_source():
    reader = PdfReader(RESOURCE_ROOT / "encryption" / "r3-user-password.pdf", password="asdfzxcv")
    writer = PdfWriter(reader, incremental=True)

    # Without modifications, the original file is written as-is.
    output = BytesIO()
    writer.write(output)
    assert output.getvalue() == reader.stream.getvalue()

    writer.add_metadata({"/Title": "Secret title"})
    output = BytesIO()
    with pytest.raises(
        NotImplementedError,
        match=r"^Writing incremental updates of encrypted PDF files is currently not supported\.$",
    ):
        writer.write(output)
    assert output.getvalue() == b""

    with pytest.raises(
        NotImplementedError,
        match=r"^Writing incremental updates of encrypted PDF files is currently not supported\.$",
    ):
        writer._write_increment(output)
    assert output.getvalue() == b""


@pytest.mark.timeout(5)
def test_get_filtered_outline__first__cyclic(caplog) -> None:
    writer = PdfWriter()
    reader = PdfReader(RESOURCE_ROOT / "crazyones.pdf")

    dictionary1 = DictionaryObject({
        NameObject("/Type"): NameObject("/Outlines")
    })
    reference1 = writer._add_object(dictionary1)
    dictionary2 = DictionaryObject({
        NameObject("/Type"): NameObject("/Outlines")
    })
    reference2 = writer._add_object(dictionary2)
    dictionary3 = DictionaryObject({
        NameObject("/First"): reference2,
        NameObject("/Type"): NameObject("/Outlines")
    })
    reference3 = writer._add_object(dictionary3)
    dictionary1[NameObject("/First")] = reference3
    dictionary2[NameObject("/First")] = reference1

    assert writer._get_filtered_outline(node=dictionary1, pages={}, reader=reader) == []
    assert caplog.messages == ["Detected cycle in outlines."]


@pytest.mark.timeout(5)
def test_get_filtered_outline__next_first__cyclic(caplog) -> None:
    writer = PdfWriter()
    reader = PdfReader(RESOURCE_ROOT / "crazyones.pdf")

    dictionary1 = DictionaryObject({
        NameObject("/Title"): TextStringObject("test")
    })
    _reference1 = writer._add_object(dictionary1)
    dictionary2 = DictionaryObject({
        NameObject("/Type"): NameObject("/Outlines")
    })
    reference2 = writer._add_object(dictionary2)
    dictionary1[NameObject("/Next")] = reference2
    dictionary2[NameObject("/First")] = reference2

    assert writer._get_filtered_outline(node=dictionary1, pages={}, reader=reader) == []
    assert caplog.messages == ["Detected cycle in outlines."]


@pytest.mark.timeout(5)
def test_get_filtered_outline__next_next__cyclic(caplog) -> None:
    writer = PdfWriter()
    reader = PdfReader(RESOURCE_ROOT / "crazyones.pdf")

    dictionary1 = DictionaryObject({
        NameObject("/Title"): TextStringObject("test")
    })
    reference1 = writer._add_object(dictionary1)
    dictionary2 = DictionaryObject({
        NameObject("/Title"): TextStringObject("test")
    })
    reference2 = writer._add_object(dictionary2)
    dictionary3 = DictionaryObject({
        NameObject("/Next"): reference2,
        NameObject("/Title"): TextStringObject("test")
    })
    reference3 = writer._add_object(dictionary3)
    dictionary1[NameObject("/Next")] = reference3
    dictionary2[NameObject("/Next")] = reference1

    assert writer._get_filtered_outline(node=dictionary1, pages={}, reader=reader) == []
    assert caplog.messages == ["Detected cycle in outlines."]


def test_get_filtered_outline__node_is_none() -> None:
    writer = PdfWriter()
    reader = PdfReader(RESOURCE_ROOT / "crazyones.pdf")

    assert writer._get_filtered_outline(node=None, pages={}, reader=reader) == []


def _create_outline_item(**entries: Any) -> DictionaryObject:
    item = DictionaryObject({NameObject("/Title"): TextStringObject("Chapter")})
    for key, value in entries.items():
        item[NameObject(f"/{key}")] = value
    return item


@pytest.mark.parametrize(
    ("outlines", "expected"),
    [
        pytest.param(NumberObject(1), "1", id="outlines-number"),
        pytest.param(ArrayObject(), "[]", id="outlines-array"),
        pytest.param(DictionaryObject({NameObject("/First"): NumberObject(1)}), "1", id="first-number"),
        pytest.param(
            DictionaryObject({NameObject("/First"): _create_outline_item(Next=TextStringObject("x"))}),
            "x",
            id="next-string",
        ),
        pytest.param(
            DictionaryObject({NameObject("/First"): _create_outline_item(First=ArrayObject())}), "[]", id="child-array"
        ),
    ],
)
def test_append__skips_outline_nodes_that_are_not_dictionaries(caplog, outlines, expected) -> None:
    source = PdfWriter()
    source.add_blank_page(width=72, height=72)
    source.root_object[NameObject("/Outlines")] = outlines
    stream = BytesIO()
    source.write(stream)
    stream.seek(0)
    reader = PdfReader(stream)

    writer = PdfWriter()
    writer.append(reader)

    assert len(writer.pages) == 1
    assert caplog.messages == [f"Outline node is not a dictionary: {expected}"]


@pytest.mark.parametrize(
    ("outlines", "expected"),
    [
        pytest.param(NumberObject(1), ["Outlines are not a dictionary: 1"], id="number"),
        pytest.param(ArrayObject(), ["Outlines are not a dictionary: []"], id="array"),
        pytest.param(TextStringObject("x"), ["Outlines are not a dictionary: x"], id="string"),
        pytest.param(NullObject(), [], id="null"),
        pytest.param(DictionaryObject(), [], id="direct-dictionary"),
    ],
)
def test_add_outline_item__outlines_not_an_indirect_dictionary(caplog, outlines, expected) -> None:
    """An outline item can be added when the existing /Outlines entry is not an indirect dictionary."""
    source = PdfWriter()
    source.add_blank_page(width=72, height=72)
    source.root_object[NameObject("/Outlines")] = outlines
    stream = BytesIO()
    source.write(stream)
    stream.seek(0)

    writer = PdfWriter(clone_from=PdfReader(stream))
    writer.add_outline_item(title="Title", page_number=0)
    stream = BytesIO()
    writer.write(stream)
    stream.seek(0)

    assert [item.title for item in PdfReader(stream).outline] == ["Title"]
    assert caplog.messages == expected


@pytest.mark.timeout(5)
def test_add_articles_thread__cyclic() -> None:
    writer = PdfWriter()
    reader = PdfReader(RESOURCE_ROOT / "crazyones.pdf")

    thread = DictionaryObject()
    writer._add_object(thread)
    article1 = DictionaryObject({
        NameObject("/P"): NullObject(),
    })
    reference1 = writer._add_object(article1)
    article2 = DictionaryObject({
        NameObject("/P"): NullObject(),
    })
    reference2 = writer._add_object(article2)
    article3 = DictionaryObject({
        NameObject("/P"): NullObject(),
    })
    reference3 = writer._add_object(article3)

    thread[NameObject("/F")] = reference1
    article1[NameObject("/N")] = reference2
    article2[NameObject("/N")] = reference3
    article3[NameObject("/N")] = reference3

    with pytest.raises(
            expected_exception=LimitReachedError,
            match=r"^Detected cyclic article structure\.$"
    ):
        writer._add_articles_thread(thread=thread, pages={}, reader=reader)


def test_page_layout_warning_lists_the_valid_layouts(caplog):
    """The warning built a set of an empty string and one concatenated blob."""
    writer = PdfWriter()
    writer.page_layout = "/Nonsense"
    assert (
        "Layout should be one of: /NoLayout, /SinglePage, /OneColumn, "
        "/TwoColumnLeft, /TwoColumnRight, /TwoPageLeft, /TwoPageRight"
    ) in caplog.text


def test_page_mode_warning_lists_the_valid_modes(caplog):
    writer = PdfWriter()
    writer.page_mode = "/Nonsense"
    assert (
        "Mode should be one of: /UseNone, /UseOutlines, /UseThumbs, "
        "/FullScreen, /UseOC, /UseAttachments"
    ) in caplog.text


@pytest.mark.parametrize("value", ["/None", "/AppDefault"])
def test_print_scaling_accepts_the_spec_values(value):
    writer = PdfWriter()
    writer.add_blank_page(100, 100)
    viewer_preferences = writer.create_viewer_preferences()
    viewer_preferences.print_scaling = value
    assert viewer_preferences.print_scaling == value


@pytest.mark.parametrize("value", ["/Nonsense", "/none", "/appdefault"])
def test_print_scaling_rejects_other_values(value):
    """/PrintScaling was declared without its allowed values, so nothing checked it."""
    writer = PdfWriter()
    writer.add_blank_page(100, 100)
    viewer_preferences = writer.create_viewer_preferences()
    with pytest.raises(ValueError, match="is an unacceptable value"):
        viewer_preferences.print_scaling = value


@pytest.mark.parametrize(
    "preference", ["view_area", "view_clip", "print_area", "print_clip"]
)
@pytest.mark.parametrize("value", BOX_NAMES)
def test_box_preferences_accept_the_page_boxes(preference, value):
    writer = PdfWriter()
    writer.add_blank_page(100, 100)
    viewer_preferences = writer.create_viewer_preferences()
    setattr(viewer_preferences, preference, value)
    assert getattr(viewer_preferences, preference) == value


@pytest.mark.parametrize(
    "preference", ["view_area", "view_clip", "print_area", "print_clip"]
)
def test_box_preferences_reject_other_names(preference):
    """These were declared without their allowed values, so nothing checked them."""
    writer = PdfWriter()
    writer.add_blank_page(100, 100)
    viewer_preferences = writer.create_viewer_preferences()
    with pytest.raises(ValueError, match="is an unacceptable value"):
        setattr(viewer_preferences, preference, "/Nonsense")


@pytest.mark.parametrize(
    "values",
    [
        pytest.param([1], id="one-value"),
        pytest.param([1, 2, 3], id="three-values"),
    ],
)
def test_print_pagerange_rejects_an_odd_length(values):
    """The array holds first/last page pairs, so an odd length is incomplete."""
    writer = PdfWriter()
    writer.add_blank_page(100, 100)
    viewer_preferences = writer.create_viewer_preferences()
    with pytest.raises(ValueError, match="/PrintPageRange holds page pairs"):
        viewer_preferences.print_pagerange = ArrayObject(
            [NumberObject(value) for value in values]
        )


@pytest.mark.parametrize(
    "values",
    [
        pytest.param([], id="no-pairs"),
        pytest.param([1, 10], id="one-pair"),
        pytest.param([1, 10, 20, 30], id="two-pairs"),
    ],
)
def test_print_pagerange_accepts_page_pairs(values):
    writer = PdfWriter()
    writer.add_blank_page(100, 100)
    viewer_preferences = writer.create_viewer_preferences()
    viewer_preferences.print_pagerange = ArrayObject(
        [NumberObject(value) for value in values]
    )
    assert list(viewer_preferences.print_pagerange) == values


@pytest.mark.parametrize("value", [-1, -5])
def test_num_copies_rejects_negative(value):
    """A negative copy count cannot be interpreted by a reader."""
    writer = PdfWriter()
    writer.add_blank_page(100, 100)
    viewer_preferences = writer.create_viewer_preferences()
    with pytest.raises(ValueError, match="is an unacceptable value for /NumCopies"):
        viewer_preferences.num_copies = value


@pytest.mark.parametrize("value", [0, 1, 2, 99])
def test_num_copies_accepts_zero_and_above(value):
    writer = PdfWriter()
    writer.add_blank_page(100, 100)
    viewer_preferences = writer.create_viewer_preferences()
    viewer_preferences.num_copies = value
    assert viewer_preferences.num_copies == value


@pytest.mark.parametrize("style", ["/D", "/R", "/r", "/A", "/a"])
def test_set_page_label_accepts_the_spec_styles(style):
    writer = PdfWriter()
    for _ in range(2):
        writer.add_blank_page(100, 100)
    writer.set_page_label(0, 1, style)


@pytest.mark.parametrize("style", ["/Nonsense", "/d", "D", ""])
def test_set_page_label_rejects_other_styles(style):
    """An unknown style was written through and then ignored when read back."""
    writer = PdfWriter()
    for _ in range(2):
        writer.add_blank_page(100, 100)
    with pytest.raises(ValueError, match="style must be one of"):
        writer.set_page_label(0, 1, style)


@pytest.mark.parametrize("page_number", [3, 99, -4, -99])
def test_add_named_destination_out_of_range(page_number):
    """An out-of-range page surfaced as an IndexError from the kids array."""
    writer = PdfWriter()
    for _ in range(3):
        writer.add_blank_page(100, 100)
    with pytest.raises(IndexError, match=f"Page number {page_number} is out of range"):
        writer.add_named_destination("destination", page_number)


@pytest.mark.parametrize("page_number", [3, 99, -4, -99])
def test_add_uri_out_of_range(page_number):
    writer = PdfWriter()
    for _ in range(3):
        writer.add_blank_page(100, 100)
    with pytest.raises(IndexError, match=f"Page number {page_number} is out of range"):
        writer.add_uri(page_number, "https://example.com", RectangleObject([0, 0, 1, 1]))


@pytest.mark.parametrize("page_number", [0, 1, 2, -1, -3])
def test_add_named_destination_in_range(page_number):
    writer = PdfWriter()
    for _ in range(3):
        writer.add_blank_page(100, 100)
    destination_reference = writer.add_named_destination("destination", page_number)
    assert destination_reference is not None
    destination_dictionary = writer.get_object(destination_reference)
    target_page_reference = destination_dictionary["/D"][0]
    assert writer.get_object(target_page_reference)["/Type"] == "/Page"
    assert target_page_reference == writer.pages[page_number].indirect_reference


@pytest.mark.parametrize("page_number", [0, 1, 2, -1, -3])
def test_add_uri_in_range(page_number):
    writer = PdfWriter()
    for _ in range(3):
        writer.add_blank_page(100, 100)
    writer.add_uri(page_number, "https://example.com", RectangleObject([0, 0, 1, 1]))
    assert "/Annots" in writer.pages[page_number]


def create_hierarchical_pdf_bytes() -> bytes:
    """A minimal 4-page PDF with a 2-level /Pages tree."""
    writer = PdfWriter()
    for _ in range(4):
        writer.add_blank_page(100, 100)
    root_pages_reference = writer._pages
    root_pages = root_pages_reference.get_object()
    (
        page_reference_0,
        page_reference_1,
        page_reference_2,
        page_reference_3,
    ) = root_pages["/Kids"]

    first_intermediate_node = DictionaryObject({
        NameObject("/Type"): NameObject("/Pages"),
        NameObject("/Count"): NumberObject(2),
        NameObject("/Kids"): ArrayObject([page_reference_0, page_reference_1]),
        NameObject("/Parent"): root_pages_reference,
    })
    first_node_reference = writer._add_object(first_intermediate_node)
    second_intermediate_node = DictionaryObject({
        NameObject("/Type"): NameObject("/Pages"),
        NameObject("/Count"): NumberObject(2),
        NameObject("/Kids"): ArrayObject([page_reference_2, page_reference_3]),
        NameObject("/Parent"): root_pages_reference,
    })
    second_node_reference = writer._add_object(second_intermediate_node)

    writer.pages[0][NameObject("/Parent")] = first_node_reference
    writer.pages[1][NameObject("/Parent")] = first_node_reference
    writer.pages[2][NameObject("/Parent")] = second_node_reference
    writer.pages[3][NameObject("/Parent")] = second_node_reference

    root_pages[NameObject("/Kids")] = ArrayObject([
        first_node_reference,
        second_node_reference,
    ])
    root_pages[NameObject("/Count")] = NumberObject(4)

    buffer = BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


@pytest.mark.parametrize("page_number", [0, 1, 2, 3, -1, -2, -4])
def test_add_named_destination__hierarchical_tree__valid_page_reference(page_number):
    pdf_bytes = create_hierarchical_pdf_bytes()
    reader = PdfReader(BytesIO(pdf_bytes))
    writer = PdfWriter(fileobj=BytesIO(pdf_bytes), clone_from=reader, incremental=True)

    destination_reference = writer.add_named_destination("destination", page_number)
    assert destination_reference is not None
    destination_dictionary = writer.get_object(destination_reference)
    target_page_reference = destination_dictionary["/D"][0]
    assert writer.get_object(target_page_reference)["/Type"] == "/Page"
    assert target_page_reference == writer.pages[page_number].indirect_reference


@pytest.mark.parametrize("page_number", [0, 1, 2, 3, -1, -2, -4])
def test_add_uri__hierarchical_tree__valid_page_reference(page_number):
    pdf_bytes = create_hierarchical_pdf_bytes()
    reader = PdfReader(BytesIO(pdf_bytes))
    writer = PdfWriter(fileobj=BytesIO(pdf_bytes), clone_from=reader, incremental=True)

    writer.add_uri(page_number, "https://example.com", RectangleObject([0, 0, 10, 10]))
    assert "/Annots" in writer.pages[page_number]

    for intermediate_node in writer._pages.get_object()["/Kids"]:
        assert "/Annots" not in intermediate_node.get_object()


@pytest.mark.parametrize("page_number", [4, 100, -5, -100])
def test_add_named_destination__hierarchical_tree__out_of_range_page_reference(page_number):
    pdf_bytes = create_hierarchical_pdf_bytes()
    reader = PdfReader(BytesIO(pdf_bytes))
    writer = PdfWriter(fileobj=BytesIO(pdf_bytes), clone_from=reader, incremental=True)

    with pytest.raises(IndexError, match=f"Page number {page_number} is out of range"):
        writer.add_named_destination("destination", page_number)


@pytest.mark.parametrize("page_number", [4, 100, -5, -100])
def test_add_uri__hierarchical_tree__out_of_range_page_reference(page_number):
    pdf_bytes = create_hierarchical_pdf_bytes()
    reader = PdfReader(BytesIO(pdf_bytes))
    writer = PdfWriter(fileobj=BytesIO(pdf_bytes), clone_from=reader, incremental=True)

    with pytest.raises(IndexError, match=f"Page number {page_number} is out of range"):
        writer.add_uri(page_number, "https://example.com", RectangleObject([0, 0, 10, 10]))


def test_update_page_form_field_values__warns_for_unannotated_page(caplog):
    # Arrange
    writer = PdfWriter(clone_from=RESOURCE_ROOT / "FormTestFromOo.pdf")
    page = writer.add_blank_page(width=100, height=100)

    # Act
    writer.update_page_form_field_values(
        page,
        {},
        auto_regenerate=False,
    )

    # Assert
    assert "No fields to update on this page" in caplog.text


def test_update_page_form_field_values__checkbox_without_appearance(caplog):
    """Regression test for issue #4528.

    A checkbox widget without an /AP dictionary keeps its value: the value
    is set (with a warning) and survives a write/read round-trip.
    """
    writer = PdfWriter(clone_from=RESOURCE_ROOT / "FormTestFromOo.pdf")
    checkbox = None
    for annot in writer.pages[0]["/Annots"]:
        obj = annot.get_object()
        if obj.get("/T") == "CheckBox1":
            checkbox = obj
            break
    assert checkbox is not None
    assert "/AP" in checkbox
    del checkbox["/AP"]

    stream = BytesIO()
    writer.write(stream)
    stream.seek(0)

    writer = PdfWriter(clone_from=stream)
    writer.update_page_form_field_values(
        writer.pages[0],
        {"CheckBox1": "/Yes"},
        auto_regenerate=False,
    )
    assert "No /AP dictionary in annotation" in caplog.text

    stream = BytesIO()
    writer.write(stream)
    stream.seek(0)
    flds = PdfReader(stream).get_fields()
    assert flds["CheckBox1"]["/V"] == "/Yes"
    assert "/AS" not in flds["CheckBox1"].indirect_reference.get_object()

    # Flatten-only mode and the default auto_regenerate=True: no crash, the
    # value is preserved and no stale appearance stream is stamped.
    stream.seek(0)
    writer = PdfWriter(clone_from=stream)
    writer.update_page_form_field_values(
        writer.pages[0],
        {"CheckBox1": None},
        flatten=True,
    )
    writer.update_page_form_field_values(writer.pages[0], {"CheckBox1": "/Yes"})
    stream = BytesIO()
    writer.write(stream)
    stream.seek(0)
    assert PdfReader(stream).get_fields()["CheckBox1"]["/V"] == "/Yes"


def test_update_page_form_field_values__skips_unannotated_page_in_list(caplog):
    writer = PdfWriter(clone_from=RESOURCE_ROOT / "FormTestFromOo.pdf")
    page = writer.add_blank_page(width=100, height=100)

    caplog.clear()

    writer.update_page_form_field_values(
        [page],
        {},
        auto_regenerate=False,
    )
    assert not [
        r for r in caplog.records
        if r.levelname == "WARNING"
    ]


@pytest.mark.parametrize("name", ["/Next", "/First"])
def test_find_outline_item__cyclic(name: str) -> None:
    writer = PdfWriter()
    writer.add_blank_page(width=10, height=10)

    entry1 = DictionaryObject()
    reference1 = writer._add_object(entry1)
    entry2 = DictionaryObject({
        NameObject(name): reference1
    })
    reference2 = writer._add_object(entry2)
    entry3 = DictionaryObject({
        NameObject(name): reference2
    })
    reference3 = writer._add_object(entry3)
    entry1[NameObject(name)] = reference3

    outlines = TreeObject(
        DictionaryObject({
            NameObject(name): reference3,
            NameObject("/Last"): NullObject(),
        })
    )
    writer.root_object[NameObject("/Outlines")] = writer._add_object(outlines)

    with pytest.raises(expected_exception=LimitReachedError, match=r"^Detected cyclic outline hierarchy\.$"):
        writer.find_outline_item("Dummy")


def test_generate_file_identifiers__non_deterministic() -> None:
    writer1 = PdfWriter(clone_from=RESOURCE_ROOT / "crazyones.pdf")
    writer2 = PdfWriter(clone_from=RESOURCE_ROOT / "crazyones.pdf")

    assert writer1._file_identifiers == writer2._file_identifiers

    writer1.generate_file_identifiers()
    writer2.generate_file_identifiers()

    assert writer1._file_identifiers[0] == writer2._file_identifiers[0]
    assert writer1._file_identifiers[1] != writer2._file_identifiers[1]


def test_generate_file_identifiers__initially_identical() -> None:
    writer = PdfWriter()
    writer.add_blank_page(width=10, height=10)

    writer.generate_file_identifiers()
    assert writer._file_identifiers[0] == writer._file_identifiers[1]


def test_generate_file_identifiers__update() -> None:
    writer = PdfWriter()
    writer.add_blank_page(width=10, height=10)

    writer.generate_file_identifiers()
    id_permanent, id_changing = writer._file_identifiers[:2]

    writer.generate_file_identifiers()
    assert writer._file_identifiers[0] == id_permanent
    assert writer._file_identifiers[1] != id_changing


def _get_outline_titles(writer: PdfWriter) -> list[str]:
    return [item["/Title"] for item in PdfReader(_write_to_bytes(writer)).outline]


def _write_to_bytes(writer: PdfWriter) -> BytesIO:
    output = BytesIO()
    writer.write(output)
    return output


@pytest.mark.parametrize(
    ("titles", "before", "expected"),
    [
        pytest.param(["first", "middle", "last"], None, ["first", "middle", "last", "new"], id="none"),
        pytest.param(["first", "middle", "last"], "last", ["first", "middle", "new", "last"], id="last"),
        pytest.param(["first", "middle", "last"], "middle", ["first", "new", "middle", "last"], id="middle"),
        pytest.param(["first", "middle", "last"], "first", ["new", "first", "middle", "last"], id="first"),
        pytest.param(["only"], "only", ["new", "only"], id="only"),
    ],
)
def test_add_outline_item__before(titles: list[str], before: str | None, expected: list[str]) -> None:
    """
    add_outline_item(before=...) inserts the new item in front of `before`, or at the end without it.

    The items of one outline level are displayed in the order of their linked
    list /First, /Next, ... (ISO 32000-2:2020, 12.3.3), which is the order in
    which PdfReader.outline returns them.
    """
    writer = PdfWriter()
    writer.add_blank_page(72, 72)
    items = {title: writer.add_outline_item(title=title, page_number=0) for title in titles}

    writer.add_outline_item(title="new", page_number=0, before=None if before is None else items[before])

    assert _get_outline_titles(writer) == expected


def test_add_outline_item__without_page() -> None:
    """
    add_outline_item() with page_number=None creates an item without an action.

    An outline item needs neither a destination nor an action, /Dest and /A are
    both optional (ISO 32000-2:2020, 12.3.3, Table 151).
    """
    writer = PdfWriter()
    writer.add_blank_page(72, 72)

    item = writer.add_outline_item(title="no destination", page_number=None).get_object()

    assert "/A" not in item
    assert "/Dest" not in item


def test_add_outline_item__page_object() -> None:
    """add_outline_item() accepts a PageObject of the writer as page."""
    writer = PdfWriter()
    page = writer.add_blank_page(72, 72)

    item = writer.add_outline_item(title="page object", page_number=page).get_object()

    # A go-to action (ISO 32000-2:2020, 12.6.4.2, Table 202) to the destination
    # [page /Fit], where page is an indirect reference to the page (12.3.2.2, Table 149).
    assert item["/A"]["/S"] == "/GoTo"
    assert item["/A"]["/D"] == [page.indirect_reference, "/Fit"]


def test_add_outline_item__before_nested_sibling():
    """Issue #4340: `before` must also work below the outline root."""
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    parent = writer.add_outline_item(title="parent", page_number=0)
    first_child = writer.add_outline_item(title="c1", page_number=0, parent=parent)
    writer.add_outline_item(title="c2", page_number=0, parent=parent)
    writer.add_outline_item(title="c1b", page_number=0, parent=parent, before=first_child)

    output = BytesIO()
    writer.write(output)

    def flatten(outline) -> list[str]:
        titles = []
        for entry in outline:
            if isinstance(entry, list):
                titles.extend(flatten(entry))
            else:
                titles.append(entry["/Title"])
        return titles

    assert flatten(PdfReader(output).outline) == ["parent", "c1b", "c1", "c2"]



def test_add_outline_item__positional_arguments() -> None:
    """
    add_outline_item() warns about, but still accepts, positional arguments in the order of its signature.

    That is the order (title, page_number, parent, before, color, bold, italic, fit, is_open).
    """
    writer = PdfWriter()
    # Two pages, so that the page number 1 differs from the default 0.
    writer.add_blank_page(72, 72)
    writer.add_blank_page(72, 72)
    parent = writer.add_outline_item(title="parent", page_number=0)
    first = writer.add_outline_item(title="first", page_number=0, parent=parent)
    last = writer.add_outline_item(title="last", page_number=0, parent=parent)

    with pytest.warns(
        DeprecationWarning,
        match=(
            r"^Passing positional arguments to PdfWriter\.add_outline_item\(\) is deprecated and will be "
            r"removed in pypdf 8\.0\.0\. Use keyword arguments instead\.$"
        ),
    ):
        item = writer.add_outline_item(
            "positional", 1, parent, last, (1, 0, 0), True, False, Fit.fit_horizontally(10), True
        )

    item = item.get_object()
    # ISO 32000-2:2020, 12.3.3, Table 151: the new item is a child of `parent`, in front of `last`.
    assert item["/Parent"].indirect_reference == parent
    assert item["/Prev"].indirect_reference == first
    assert item["/Next"].indirect_reference == last
    # /C is the DeviceRGB color of the text, /F holds the flags.
    assert item["/C"] == [1, 0, 0]
    # Table 152: bit 1 is italic, bit 2 is bold.
    assert item["/F"] == 2
    # Table 149: [page /FitH top].
    assert item["/A"]["/D"] == [writer.pages[1].indirect_reference, "/FitH", 10]


def test_remove_images__legacy_boolean_parameter() -> None:
    """remove_images() warns about a boolean, but still removes all images."""
    writer = PdfWriter(clone_from=RESOURCE_ROOT / "side-by-side-subfig.pdf")
    assert writer.pages[0].images

    with pytest.warns(
        DeprecationWarning,
        match=(
            r"^Passing a boolean to remove_images is deprecated and will be removed in pypdf 8\.0\.0\. "
            r"Use ImageType\.ALL instead\.$"
        ),
    ):
        writer.remove_images(True)

    assert not writer.pages[0].images


def test_page_mode__getter() -> None:
    """page_mode is None without a /PageMode entry and returns the mode that was set."""
    writer = PdfWriter()
    # /PageMode is optional (ISO 32000-2:2020, 7.7.2, Table 29). pypdf returns None
    # instead of the default /UseNone.
    assert writer.page_mode is None

    writer.page_mode = "/UseOutlines"

    assert writer.page_mode == "/UseOutlines"


def test_add_annotation__invalid_page_type() -> None:
    """add_annotation() raises a TypeError if the page is neither an index nor a PageObject."""
    writer = PdfWriter()
    writer.add_blank_page(72, 72)
    annotation = Link(rect=(0, 0, 10, 10), target_page_index=0)

    with pytest.raises(TypeError, match=r"^page: invalid type$"):
        writer.add_annotation("0", annotation)


def test_clean_page__named_destination_in_action() -> None:
    """
    clean_page() converts the name of a named destination in a go-to action to a string.

    A named destination can be referred to by a name object or by a byte string
    (ISO 32000-2:2020, 12.3.2.4). merge() writes all named destinations into the
    /Dests name tree, whose keys are strings, so the name has to become a string.
    The key keeps the leading slash, as merge() uses "/chapter1" as key for the
    name /chapter1 of a /Dests dictionary in the catalog.
    """
    writer = PdfWriter()
    page = writer.add_blank_page(72, 72)
    # A link to the named destination /chapter1 (12.6.4.2, Table 202).
    action = DictionaryObject({NameObject("/S"): NameObject("/GoTo"), NameObject("/D"): NameObject("/chapter1")})
    page[NameObject("/Annots")] = ArrayObject([DictionaryObject({NameObject("/A"): action})])

    writer.clean_page(page)

    assert isinstance(action["/D"], TextStringObject)
    assert action["/D"] == "/chapter1"


def _create_reader_with_article_thread() -> PdfReader:
    """A one-page document with an article thread of one bead (ISO 32000-2:2020, 12.4.3)."""
    writer = PdfWriter()
    page = writer.add_blank_page(72, 72)
    thread = DictionaryObject({NameObject("/I"): DictionaryObject({NameObject("/Title"): TextStringObject("story")})})
    thread_reference = writer._add_object(thread)
    bead = DictionaryObject()
    bead_reference = writer._add_object(bead)
    # Table 163: the only bead is its own next and previous bead.
    bead.update({
        NameObject("/T"): thread_reference,
        NameObject("/N"): bead_reference,
        NameObject("/V"): bead_reference,
        NameObject("/P"): page.indirect_reference,
        NameObject("/R"): RectangleObject((0, 0, 72, 72)),
    })
    thread[NameObject("/F")] = bead_reference
    page[NameObject("/B")] = ArrayObject([bead_reference])
    writer.root_object[NameObject("/Threads")] = writer._add_object(ArrayObject([thread_reference]))
    return PdfReader(_write_to_bytes(writer))


def test_merge__excluded_fields_none() -> None:
    """merge() with excluded_fields=None excludes nothing, so it copies the article threads."""
    reader = _create_reader_with_article_thread()
    writer = PdfWriter()

    writer.merge(None, reader, excluded_fields=None)

    assert len(writer.threads) == 1


def test_merge__form_field_without_merged_widget() -> None:
    """
    merge() does not add a form field to /AcroForm that is on none of the merged pages.

    merge() only takes over the fields whose widget annotations it copied with the pages.
    """
    source = PdfWriter()
    source.add_blank_page(72, 72)
    # A text field without widget annotation, so it is on no page. /Fields lists
    # the root fields of the form (ISO 32000-2:2020, 12.7.3, Table 224).
    field = source._add_object(
        DictionaryObject({NameObject("/FT"): NameObject("/Tx"), NameObject("/T"): TextStringObject("orphan")})
    )
    source.root_object[NameObject("/AcroForm")] = DictionaryObject({NameObject("/Fields"): ArrayObject([field])})

    writer = PdfWriter()
    writer.merge(None, PdfReader(_write_to_bytes(source)))

    assert writer.root_object["/AcroForm"]["/Fields"] == []


def test_reset_translation__other_reader() -> None:
    """
    reset_translation() for another reader, or an object of it, keeps the objects copied from the first reader.

    Appending the first reader again therefore reuses them.
    """
    reader = PdfReader(RESOURCE_ROOT / "crazyones.pdf")
    other = PdfReader(RESOURCE_ROOT / "crazyones.pdf")
    writer = PdfWriter()
    writer.append(reader)

    writer.reset_translation(other)
    writer.reset_translation(IndirectObject(1, 0, other))
    writer.append(reader)

    assert writer.pages[0].raw_get("/Resources") == writer.pages[1].raw_get("/Resources")


def test_reset_translation__indirect_object() -> None:
    """
    reset_translation() for an object of a reader makes the writer copy the objects of that reader again.

    Appending the reader again therefore creates new objects instead of reusing the copied ones.
    """
    reader = PdfReader(RESOURCE_ROOT / "crazyones.pdf")
    writer = PdfWriter()
    writer.append(reader)

    writer.reset_translation(IndirectObject(1, 0, reader))
    writer.append(reader)

    assert writer.pages[0].raw_get("/Resources") != writer.pages[1].raw_get("/Resources")


def test_append__annotations_maximum_per_page() -> None:
    """Appending a page with too many annotations must fail closed."""
    source = PdfWriter()
    source.add_blank_page(200, 200)
    for i in range(20):
        source.add_annotation(0, Text(rect=(0, 0, 10, 10), text=f"a{i}"))
    reader = PdfReader(_write_to_bytes(source))

    dest = PdfWriter()
    with apply_configuration(annotations_maximum_per_page=5), pytest.raises(
        LimitReachedError,
        match=r"^Maximum annotations per page exceeded: 20 > 5\.$",
    ):
        dest.append(reader)


def test_merge_page__annotations_maximum_per_page() -> None:
    """Page.merge_page must honor the annotations-per-page budget."""
    left = PdfWriter()
    left_page = left.add_blank_page(200, 200)
    right = PdfWriter()
    right.add_blank_page(200, 200)
    for i in range(15):
        right.add_annotation(0, Text(rect=(0, 0, 10, 10), text=f"a{i}"))

    with apply_configuration(annotations_maximum_per_page=5), pytest.raises(
        LimitReachedError,
        match=r"^Maximum annotations per page exceeded: 15 > 5\.$",
    ):
        left_page.merge_page(right.pages[0])


def _assemble_pdf(objects: list[bytes]) -> bytes:
    """Assemble objects (numbered from one) into a PDF with a cross-reference table."""
    parts = [b"%PDF-1.7\n"]
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(b"".join(parts)))
        parts.append(f"{number} 0 obj\n".encode() + body + b"\nendobj\n")
    xref_offset = len(b"".join(parts))
    parts.append(b"xref\n0 " + str(len(objects) + 1).encode() + b"\n")
    parts.append(b"0000000000 65535 f \n")
    parts.extend(f"{offset:010d} 00000 n \n".encode() for offset in offsets)
    parts.append(b"trailer\n<< /Size " + str(len(objects) + 1).encode() + b" /Root 1 0 R >>\n")
    parts.append(f"startxref\n{xref_offset}\n%%EOF".encode())
    return b"".join(parts)


def _content_stream(text: str) -> bytes:
    """Return a page description stream displaying text in Helvetica."""
    content = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode()
    return b"<< /Length " + str(len(content)).encode() + b" >>\nstream\n" + content + b"\nendstream"


def _build_pdf_with_direct_page_in_kids(
    *, named_destination: bool = False, link: bool = False, outline: bool = False
) -> bytes:
    """Build a PDF whose only page is a direct dictionary inside /Kids (issue #4523)."""
    names = b" /Names << /Dests << /Names [(dest1) [0 /Fit]] >> >>" if named_destination else b""
    outlines = b" /Outlines 6 0 R" if outline else b""
    annots = (
        b" /Annots [<< /Type /Annot /Subtype /Link /Rect [0 0 10 10] "
        b"/Dest [<< /Type /Page /Parent 2 0 R >> /Fit] >>]"
        if link
        else b""
    )
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R" + names + outlines + b" >>",
        (
            b"<< /Type /Pages /Count 1 /Kids [<< /Type /Page /Parent 2 0 R "
            b"/MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> "
            b"/Contents 5 0 R" + annots + b" >>] >>"
        ),
        b"% placeholder",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        _content_stream("Hello World"),
    ]
    if outline:
        objects.append(b"<< /Type /Outlines /First 7 0 R /Last 7 0 R /Count 1 >>")
        objects.append(b"<< /Title (Go to page) /Parent 6 0 R /Dest [0 /Fit] >>")
    return _assemble_pdf(objects)


def _build_pdf_with_nested_direct_page() -> bytes:
    """Build a PDF with a direct page below an intermediate /Pages node (issue #4523)."""
    direct_page = (
        b"<< /Type /Page /Parent 3 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 6 0 R >> >> /Contents 7 0 R >>"
    )
    return _assemble_pdf(
        [
            b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Count 2 /Kids [3 0 R] >>",
            b"<< /Type /Pages /Parent 2 0 R /Count 2 /Kids [4 0 R " + direct_page + b"] >>",
            (
                b"<< /Type /Page /Parent 3 0 R /MediaBox [0 0 612 792] "
                b"/Resources << /Font << /F1 6 0 R >> >> /Contents 5 0 R >>"
            ),
            _content_stream("Page B"),
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
            _content_stream("Page A"),
        ]
    )


def test_clone_from__direct_page_in_kids() -> None:
    """A page written as a direct object in /Kids is cloned.

    This test is a regression test for issue #4523.
    """
    writer = PdfWriter(clone_from=BytesIO(_build_pdf_with_direct_page_in_kids()))

    assert len(writer.pages) == 1
    assert writer.pages[0].extract_text() == "Hello World"

    output = BytesIO()
    writer.write(output)
    assert PdfReader(BytesIO(output.getvalue())).pages[0].extract_text() == "Hello World"


def test_append__direct_page_in_kids() -> None:
    """A page written as a direct object in /Kids is appended.

    This test is a regression test for issue #4523.
    """
    writer = PdfWriter()
    writer.append(BytesIO(_build_pdf_with_direct_page_in_kids()))

    assert len(writer.pages) == 1
    assert writer.pages[0].extract_text() == "Hello World"


def test_merge__direct_page_in_kids() -> None:
    """A page written as a direct object in /Kids is inserted.

    This test is a regression test for issue #4523.
    """
    writer = PdfWriter()
    writer.add_blank_page(100, 100)
    writer.merge(0, BytesIO(_build_pdf_with_direct_page_in_kids()))

    assert [page.extract_text() for page in writer.pages] == ["Hello World", ""]


def test_append__named_destination_to_direct_page() -> None:
    """A named destination with an integer page number to a direct page is merged.

    This test is a regression test for issue #4523.
    """
    writer = PdfWriter()
    writer.add_blank_page(100, 100)
    writer.append(BytesIO(_build_pdf_with_direct_page_in_kids(named_destination=True)))

    assert len(writer.pages) == 2
    # The named destination still points at the appended page, not at the first one.
    assert writer.named_destinations["dest1"]["/Page"] == 1


def test_append__link_annotation_to_direct_page() -> None:
    """A link annotation whose destination is an inline page dictionary is dropped.

    This test is a regression test for issue #4523: the annotation used to raise an
    AttributeError because the dictionary has no indirect reference, and it cannot be
    matched to a page of the merged document either.
    """
    writer = PdfWriter()
    writer.append(BytesIO(_build_pdf_with_direct_page_in_kids(link=True)))

    assert len(writer.pages) == 1
    assert writer.pages[0].extract_text() == "Hello World"
    assert "/Annots" not in writer.pages[0]


def test_append__outline_item_to_direct_page() -> None:
    """An outline item with an integer page number to a direct page keeps its target.

    This test is a regression test for issue #4523.
    """
    writer = PdfWriter()
    writer.add_blank_page(100, 100)
    writer.append(BytesIO(_build_pdf_with_direct_page_in_kids(outline=True)))

    assert len(writer.pages) == 2
    assert writer.get_destination_page_number(writer.outline[0]) == 1


def test_append__named_destination_by_page_index() -> None:
    """A named destination that selects its page by index is remapped.

    This test ensures that appending shifts such a destination to the appended page.
    """
    source = _assemble_pdf(
        [
            (
                b"<< /Type /Catalog /Pages 2 0 R "
                b"/Names << /Dests << /Names [(dest1) [1 /Fit]] >> >> >>"
            ),
            b"<< /Type /Pages /Count 2 /Kids [3 0 R 4 0 R] >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] >>",
        ]
    )
    writer = PdfWriter()
    writer.add_blank_page(100, 100)

    writer.append(BytesIO(source))

    assert len(writer.pages) == 3
    assert writer.named_destinations["dest1"]["/Page"] == 2


def test_merge__named_destination_to_unmerged_direct_page() -> None:
    """A destination to a direct page outside the merged range is dropped.

    This test ensures that merging part of a document does not raise for a
    destination that points at a direct page which is not part of that range.
    """
    source = _assemble_pdf(
        [
            (
                b"<< /Type /Catalog /Pages 2 0 R "
                b"/Names << /Dests << /Names [(dest1) [1 /Fit]] >> >> >>"
            ),
            (
                b"<< /Type /Pages /Count 2 /Kids [3 0 R "
                b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] >>] >>"
            ),
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] >>",
        ]
    )
    writer = PdfWriter()
    writer.add_blank_page(100, 100)

    writer.merge(0, BytesIO(source), pages=(0, 1))

    assert len(writer.pages) == 2
    assert "dest1" not in writer.named_destinations


def test_merge__outline_item_to_unmerged_page() -> None:
    """An outline item that points outside the merged page range is dropped.

    This test ensures that merging part of a document does not raise for an
    outline item whose target page is left out.
    """
    source = _assemble_pdf(
        [
            b"<< /Type /Catalog /Pages 2 0 R /Outlines 4 0 R >>",
            b"<< /Type /Pages /Count 2 /Kids [3 0 R 6 0 R] >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] >>",
            b"<< /Type /Outlines /First 5 0 R /Last 5 0 R /Count 1 >>",
            b"<< /Title (Second) /Parent 4 0 R /Dest [6 0 R /Fit] >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] >>",
        ]
    )
    writer = PdfWriter()
    writer.add_blank_page(100, 100)

    writer.merge(0, BytesIO(source), pages=(0, 1))

    assert len(writer.pages) == 2
    assert writer.outline == []


def test_clone_from__direct_page_in_kids_incremental(tmp_path: Path) -> None:
    """A page written as a direct object in /Kids can be changed incrementally.

    This test is a regression test for issue #4523: without an object number of its
    own, changes to the page were not written back at all.
    """
    source = tmp_path / "source.pdf"
    source.write_bytes(_build_pdf_with_direct_page_in_kids())

    writer = PdfWriter(source, incremental=True)
    writer.pages[0].rotate(90)
    output = tmp_path / "output.pdf"
    writer.write(output)

    reader = PdfReader(output)
    assert reader.pages[0].get("/Rotate") == 90
    assert reader.pages[0].extract_text() == "Hello World"


def test_clone_from__direct_page_in_nested_kids_incremental(tmp_path: Path) -> None:
    """An incremental update of a nested page tree keeps the tree consistent.

    This test is a regression test for issue #4523: the pages are flattened below the
    root node, so each of them has to point back to it.
    """
    source = tmp_path / "source.pdf"
    source.write_bytes(_build_pdf_with_nested_direct_page())

    writer = PdfWriter(source, incremental=True)
    writer.pages[1].rotate(90)
    output = tmp_path / "output.pdf"
    writer.write(output)

    reader = PdfReader(output)
    assert [page.extract_text() for page in reader.pages] == ["Page B", "Page A"]
    assert reader.pages[1].get("/Rotate") == 90
    root_pages = reader.root_object.raw_get("/Pages")
    for page in reader.pages:
        assert page.raw_get("/Parent").idnum == root_pages.idnum

    # Removing a page walks up from its /Parent to the node listing it.
    writer.remove_page(1)
    assert [page.extract_text() for page in writer.pages] == ["Page B"]


def test_direct_page_in_kids__sample_file() -> None:
    """A real-world document with direct page objects is handled by every entry point.

    This test is a regression test for issue #4523. The file is
    ``qpdf/qtest/qpdf/direct-pages.pdf`` from the qpdf test suite (Apache-2.0), which
    fixed the same input in qpdf/qpdf#164.
    """
    source = RESOURCE_ROOT / "issue-4523-direct-pages.pdf"
    expected = ["Potato", "Potato"]

    cloned = PdfWriter(clone_from=source)
    assert [page.extract_text() for page in cloned.pages] == expected
    output = BytesIO()
    cloned.write(output)
    reread = PdfReader(BytesIO(output.getvalue()))
    assert [page.extract_text() for page in reread.pages] == expected

    appended = PdfWriter()
    appended.append(source)
    assert [page.extract_text() for page in appended.pages] == expected

    merged = PdfWriter()
    merged.add_blank_page(100, 100)
    merged.merge(0, source)
    assert [page.extract_text() for page in merged.pages] == [*expected, ""]


def test_incremental__untouched_document_is_not_rewritten(tmp_path: Path) -> None:
    """An incremental update of a document without direct pages writes no new content."""
    stream = BytesIO()
    builder = PdfWriter()
    builder.add_blank_page(72, 72)
    builder.write(stream)

    source = tmp_path / "source.pdf"
    source.write_bytes(stream.getvalue())

    writer = PdfWriter(source, incremental=True)
    output = tmp_path / "output.pdf"
    writer.write(output)

    assert output.read_bytes() == stream.getvalue()
