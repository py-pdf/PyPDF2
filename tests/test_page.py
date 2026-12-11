"""Test the pypdf._page module."""
import json
import math
import re
import shutil
import subprocess
import sys
from collections.abc import Callable
from copy import deepcopy
from io import BytesIO
from pathlib import Path
from random import shuffle
from typing import Any, cast
from unittest import mock

import pytest

from pypdf import PdfReader, PdfWriter, Transformation
from pypdf._page import PageObject, _get_fonts_walk
from pypdf.annotations import Highlight, Link, Polygon
from pypdf.constants import PageAttributes
from pypdf.errors import DeprecationError, PdfReadError, PdfReadWarning, PyPdfError
from pypdf.generic import (
    ArrayObject,
    ContentStream,
    DecodedStreamObject,
    DictionaryObject,
    FloatObject,
    IndirectObject,
    NameObject,
    NullObject,
    NumberObject,
    RectangleObject,
    TextStringObject,
)

from . import RESOURCE_ROOT, SAMPLE_ROOT, get_data_from_url, get_subprocess_environment, normalize_warnings
from .test_images import image_similarity
from .utils import extract_cell_text, extract_table, extract_text_and_rectangles

GHOSTSCRIPT_BINARY = shutil.which("gs")


def get_all_sample_files():
    meta_file = SAMPLE_ROOT / "files.json"
    if not Path(meta_file).is_file():
        return {"data": []}
    with open(meta_file) as fp:
        data = fp.read()
    return json.loads(data)


all_files_meta = get_all_sample_files()


@pytest.mark.samples
@pytest.mark.parametrize(
    "meta",
    [m for m in all_files_meta["data"] if not m["encrypted"]],
    ids=[m["path"] for m in all_files_meta["data"] if not m["encrypted"]],
)
@pytest.mark.filterwarnings("ignore::pypdf.errors.PdfReadWarning")
def test_read(meta):
    pdf_path = SAMPLE_ROOT / meta["path"]
    reader = PdfReader(pdf_path)
    try:
        reader.pages[0]
    except PdfReadError:
        return
    assert len(reader.pages) == meta["pages"]


@pytest.mark.samples
@pytest.mark.enable_socket
@pytest.mark.parametrize(
    ("pdf_path", "password"),
    [
        ("crazyones.pdf", None),
        ("attachment.pdf", None),
        (
            "libreoffice-writer-password.pdf",
            "openpassword",
        ),
        ("imagemagick-images.pdf", None),
        ("imagemagick-lzw.pdf", None),
        ("reportlab-inline-image.pdf", None),
        ("https://arxiv.org/pdf/2201.00029.pdf", None),
    ],
)
def test_page_operations(pdf_path, password):
    """
    This test just checks if the operation throws an exception.

    This should be done way more thoroughly: It should be checked if the output
    is as expected.
    """
    if pdf_path.startswith("http"):
        pdf_path = BytesIO(get_data_from_url(url=pdf_path, name=pdf_path.split("/")[-1]))
    else:
        pdf_path = RESOURCE_ROOT / pdf_path
    reader = PdfReader(pdf_path)
    writer = PdfWriter()

    if password:
        reader.decrypt(password)

    writer.clone_document_from_reader(reader)
    page: PageObject = writer.pages[0]

    t = Transformation().translate(50, 100).rotate(90)
    assert abs(t.ctm[4] + 100) < 0.01
    assert abs(t.ctm[5] - 50) < 0.01

    transformation = (
        Transformation()
        .rotate(90)
        .scale(1)
        .translate(1, 1)
        .transform(Transformation((1, 0, 0, -1, 0, 0)))
    )
    page.add_transformation(transformation, expand=True)
    page.add_transformation((1, 0, 0, 0, 0, 0))
    page.scale(2, 2)
    page.scale_by(0.5)
    page.scale_to(100, 100)
    page.compress_content_streams()
    page.extract_text()
    page.scale_by(0.5)
    page.scale_to(100, 100)
    page.extract_text()


@pytest.mark.parametrize(
    ("angle", "expected_width", "expected_height"),
    [
        (175, 680, 844),
        (45, 994, 994),
        (-80, 888, 742),
    ],
)
def test_mediabox_expansion_after_rotation(
    angle: float, expected_width: int, expected_height: int
):
    """
    Mediabox dimensions after rotation at a non-right angle with expansion are correct.

    The test was validated against pillow (see PR #2282)
    """
    pdf_path = RESOURCE_ROOT / "crazyones.pdf"
    writer = PdfWriter(clone_from=pdf_path)

    transformation = Transformation().rotate(angle)
    for page_box in writer.pages:
        page_box.add_transformation(transformation, expand=True)

    mediabox = writer.pages[0].mediabox

    # Deviation of up to 2 pixels is acceptable
    assert math.isclose(mediabox.width, expected_width, abs_tol=2)
    assert math.isclose(mediabox.height, expected_height, abs_tol=2)


def test_transformation_equivalence():
    pdf_path = RESOURCE_ROOT / "labeled-edges-center-image.pdf"
    writer_base = PdfWriter(clone_from=pdf_path)
    page_base = writer_base.pages[0]

    pdf_path = RESOURCE_ROOT / "box.pdf"
    writer_add = PdfWriter(clone_from=pdf_path)
    page_box = writer_add.pages[0]

    op = Transformation().scale(2).rotate(45)

    # Option 1: The new way
    page_box1 = deepcopy(page_box)
    page_base1 = deepcopy(page_base)
    page_box1.add_transformation(op, expand=True)
    page_base1.merge_page(page_box1, expand=False)

    # Option 2: The old way
    page_box2 = deepcopy(page_box)
    page_base2 = deepcopy(page_base)
    page_base2.merge_transformed_page(page_box2, op, expand=False)
    page_box2.add_transformation(op)
    page_base2.merge_page(page_box2)

    # Should be the same
    assert page_base1[NameObject(PageAttributes.CONTENTS)] == page_base2[NameObject(PageAttributes.CONTENTS)]
    assert page_base1.mediabox == page_base2.mediabox
    assert page_base1.trimbox == page_base2.trimbox
    assert page_base1.get(NameObject(PageAttributes.ANNOTS)) == page_base2.get(NameObject(PageAttributes.ANNOTS))
    compare_dict_objects(
        page_base1[NameObject(PageAttributes.RESOURCES)], page_base2[NameObject(PageAttributes.RESOURCES)]
    )


def test_transformation_equivalence2():
    pdf_path = RESOURCE_ROOT / "labeled-edges-center-image.pdf"
    reader_base = PdfReader(pdf_path)

    pdf_path = RESOURCE_ROOT / "box.pdf"
    reader_add = PdfReader(pdf_path)

    writer = PdfWriter()
    writer.append(reader_base)
    writer.pages[0].merge_transformed_page(
        reader_add.pages[0], Transformation().scale(2).rotate(-45), False, False
    )
    writer.pages[0].merge_transformed_page(
        reader_add.pages[0], Transformation().scale(2).translate(100, 100), True, False
    )
    # No special assert: the test should be visual in a viewer; 2 box with a arrow rotated and translated

    writer = PdfWriter()
    writer.append(reader_add)
    writer.pages[0].merge_transformed_page(
        reader_base.pages[0], Transformation(), True, True
    )
    # No special assert: Visual check the page has been increased and all is visible (box + graph)

    writer = PdfWriter()
    writer.append(reader_add)
    height = reader_add.pages[0].mediabox.height
    writer.pages[0].merge_transformed_page(
        reader_base.pages[0],
        Transformation().transform(Transformation((1, 0, 0, -1, 0, height))),
        False,
        False,
    )
    # No special assert: Visual check the page has been increased and all is visible (box + graph)

    pdf_path = RESOURCE_ROOT / "commented-xmp.pdf"
    reader_comments = PdfReader(pdf_path)

    writer = PdfWriter()
    writer.append(reader_base)
    writer.pages[0].merge_transformed_page(
        reader_comments.pages[0], Transformation().rotate(-15), True, True
    )
    nb_annots1 = len(writer.pages[0]["/Annots"])
    writer.pages[0].merge_transformed_page(
        reader_comments.pages[0], Transformation().rotate(-30), True, True
    )
    assert len(writer.pages[0]["/Annots"]) == 2 * nb_annots1
    # No special assert: Visual check the overlay has its comments at the good position


def test_get_user_unit_property():
    pdf_path = RESOURCE_ROOT / "crazyones.pdf"
    reader = PdfReader(pdf_path)
    assert reader.pages[0].user_unit == 1


def compare_dict_objects(d1, d2):
    assert sorted(d1.keys()) == sorted(d2.keys())
    for key in d1:
        if isinstance(d1[key], DictionaryObject):
            compare_dict_objects(d1[key], d2[key])
        else:
            assert d1[key] == d2[key]


@pytest.mark.slow
def test_page_transformations():
    pdf_path = RESOURCE_ROOT / "crazyones.pdf"
    writer = PdfWriter(clone_from=pdf_path)

    page: PageObject = writer.pages[0]
    page.merge_rotated_page(page, 90, expand=True)

    op = Transformation().rotate(90).scale(1, 1)
    page.merge_transformed_page(page, op, expand=True)

    op = Transformation().rotate(90).scale(1, 1).translate(1, 1)
    page.merge_transformed_page(page, op, expand=True)

    op = Transformation().translate(-100, -100).rotate(90).translate(100, 100)
    page.merge_transformed_page(page, op, expand=False)

    page.merge_scaled_page(page, 2, expand=False)

    op = Transformation().scale(1, 1).translate(1, 1)
    page.merge_transformed_page(page, op)

    page.merge_translated_page(page, 100, 100, expand=False)
    page.add_transformation((1, 0, 0, 0, 0, 0))


@pytest.mark.parametrize(
    ("pdf_path", "password"),
    [
        (RESOURCE_ROOT / "crazyones.pdf", None),
        (RESOURCE_ROOT / "attachment.pdf", None),
        (RESOURCE_ROOT / "side-by-side-subfig.pdf", None),
        (
            RESOURCE_ROOT / "libreoffice-writer-password.pdf",
            "openpassword",
        ),
    ],
)
def test_compress_content_streams(pdf_path, password):
    reader = PdfReader(pdf_path)

    writer = PdfWriter()
    if password:
        reader.decrypt(password)
    for i, page in enumerate(reader.pages):
        assert i == page.page_number

    assert isinstance(reader.pages[0].get_contents(), ContentStream)
    writer.clone_document_from_reader(reader)
    assert isinstance(writer.pages[0].get_contents(), ContentStream)
    for i, page in enumerate(writer.pages):
        assert i == page.page_number
        page.compress_content_streams()

    # test from reader should fail as adding_object out of
    # PdfWriter not possible
    with pytest.raises(ValueError, match=r"^Page must be part of a PdfWriter$"):
        reader.pages[0].compress_content_streams()


def test_page_number_of_identical_pages():
    """
    Pages which only differ in their object number must still report their
    own position in the document.

    `PageObject.page_number` used to look the page up with `list.index`, which
    compares with `==`. Two pages with identical content therefore compared
    equal, the first match won, and every page but the first reported 0.
    """
    writer = PdfWriter()
    for _ in range(3):
        writer.add_blank_page(width=200, height=200)

    for number, page in enumerate(writer.pages):
        assert number == page.page_number
        assert number == writer.get_page_number(page)

    # The same for a reader, where the pages are read back from the file.
    output = BytesIO()
    writer.write(output)
    output.seek(0)
    for number, page in enumerate(PdfReader(output).pages):
        assert number == page.page_number


def test_page_number_follows_inserted_and_removed_pages():
    """
    The page number of every page must stay right when pages are inserted
    in front of it, removed in front of it, or removed completely
    (ISO 32000-2:2020, 7.7.3.2, page tree nodes: the order of the leaf
    nodes defines the page numbers).
    """
    writer = PdfWriter()
    pages = [writer.add_blank_page(width=100 + i, height=200) for i in range(4)]
    assert [page.page_number for page in pages] == [0, 1, 2, 3]

    writer.insert_blank_page(width=300, height=300, index=0)
    assert writer.pages[0].page_number == 0
    assert [page.page_number for page in pages] == [1, 2, 3, 4]

    writer.remove_page(1)  # the first of the original pages
    assert [page.page_number for page in pages[1:]] == [1, 2, 3]
    assert pages[0].page_number is None
    assert writer.get_page_number(pages[2]) == 2

    last = writer.add_blank_page(width=50, height=50)
    assert last.page_number == 4
    assert [page.page_number for page in writer.pages] == [0, 1, 2, 3, 4]


def test_page_number_of_a_reader_follows_removed_pages():
    """After a page of a reader is removed, the pages behind it move up (ISO 32000-2:2020, 7.7.3.2)."""
    writer = PdfWriter()
    for i in range(4):
        writer.add_blank_page(width=100 + i, height=200)
    output = BytesIO()
    writer.write(output)
    reader = PdfReader(output)
    pages = list(reader.pages)
    assert [page.page_number for page in pages] == [0, 1, 2, 3]

    reader.remove_page(0)
    assert [page.page_number for page in pages[1:]] == [0, 1, 2]
    assert [reader.get_page_number(page) for page in pages[1:]] == [0, 1, 2]


def test_page_number_of_a_page_of_another_document():
    """
    A page that is not in the page tree of a writer has no page number in it
    (ISO 32000-2:2020, 7.7.3.2), even if the writer has a page at the same
    position or with the same object number.
    """
    first = PdfWriter()
    second = PdfWriter()
    for writer in (first, second):
        for i in range(4):
            writer.add_blank_page(width=100 + i, height=200)
    output = BytesIO()
    first.write(output)
    reader = PdfReader(output)

    assert second.get_page_number(first.pages[2]) is None
    assert second.get_page_number(reader.pages[2]) is None
    assert first.pages[2].page_number == 2
    assert second.get_page_number(second.pages[2]) == 2


def test_page_number_of_named_destination():
    """A named destination has to resolve to the page it points at."""
    writer = PdfWriter()
    for _ in range(3):
        writer.add_blank_page(width=200, height=200)
    writer.add_named_destination("chapter2", 2)

    destination = writer.named_destinations["chapter2"]
    assert writer.get_destination_page_number(destination) == 2


def test_compress_content_streams_releases_replaced_streams():
    """The streams being replaced must not be kept in the output. See #4085."""
    def create_stamped_writer() -> PdfWriter:
        writer = PdfWriter(clone_from=RESOURCE_ROOT / "crazyones.pdf")
        stamp = PdfReader(RESOURCE_ROOT / "crazyones.pdf").pages[0]
        for page in writer.pages:
            page.merge_page(stamp)
        return writer

    def write(writer: PdfWriter) -> bytes:
        output = BytesIO()
        writer.write(output)
        return output.getvalue()

    writer = create_stamped_writer()
    # Merging makes `/Contents` an indirect reference to an array, which is what
    # `replace_contents()` failed to resolve before checking its type.
    contents = writer.pages[0].raw_get(PageAttributes.CONTENTS)
    assert isinstance(contents, IndirectObject)
    assert isinstance(contents.get_object(), ArrayObject)
    replaced = [
        reference.idnum for page in writer.pages for reference in page[PageAttributes.CONTENTS]
    ]

    for page in writer.pages:
        page.compress_content_streams()

    # The streams the compressed one replaces have been released ...
    assert all(isinstance(writer._objects[idnum - 1], NullObject) for idnum in replaced)
    compressed, uncompressed = write(writer), write(create_stamped_writer())
    # ... thus the output is smaller than without compressing at all.
    assert len(compressed) < len(uncompressed)
    # The content itself is unchanged.
    assert PdfReader(BytesIO(compressed)).pages[0].extract_text() == (
        PdfReader(BytesIO(uncompressed)).pages[0].extract_text()
    )


def test_replace_contents_skips_direct_array_entries():
    """Entries of a `/Contents` array which are not indirect references must be skipped.

    Such entries are not part of the writer's object list, so handing one to
    `PdfWriter._replace_object()` raises `TypeError` rather than the `ValueError`
    the surrounding handler covers. See #4085.
    """
    writer = PdfWriter(clone_from=RESOURCE_ROOT / "crazyones.pdf")
    page = writer.pages[0]

    released = writer._add_object(ContentStream(None, writer))
    direct = ContentStream(None, writer)
    assert not isinstance(direct, IndirectObject)
    page[NameObject(PageAttributes.CONTENTS)] = ArrayObject([direct, released])

    page.replace_contents(ContentStream(None, writer))

    # The indirect entry has been released, the direct one silently ignored.
    assert isinstance(writer._objects[released.idnum - 1], NullObject)


def test_page_properties():
    reader = PdfReader(RESOURCE_ROOT / "crazyones.pdf")
    page = reader.pages[0]
    assert page.mediabox == RectangleObject((0, 0, 612, 792))
    assert page.cropbox == RectangleObject((0, 0, 612, 792))
    assert page.bleedbox == RectangleObject((0, 0, 612, 792))
    assert page.trimbox == RectangleObject((0, 0, 612, 792))
    assert page.artbox == RectangleObject((0, 0, 612, 792))

    page.bleedbox = RectangleObject((0, 1, 100, 101))
    assert page.bleedbox == RectangleObject((0, 1, 100, 101))


def test_page_rotation():
    writer = PdfWriter(clone_from=RESOURCE_ROOT / "crazyones.pdf")
    page = writer.pages[0]
    with pytest.raises(ValueError, match=r"^Rotation angle must be a multiple of 90$") as exc:
        page.rotate(91)
    assert exc.value.args[0] == "Rotation angle must be a multiple of 90"

    # test rotation
    assert page.rotation == 0
    page.rotation = 180
    assert page.rotation == 180
    page.rotation += 190
    assert page.rotation == 0

    # test transfer_rotate_to_content
    page.rotation -= 90
    page.transfer_rotation_to_content()
    assert math.isclose(page.mediabox.left, 0, abs_tol=0.1)
    assert math.isclose(page.mediabox.bottom, 0, abs_tol=0.1)
    assert math.isclose(page.mediabox.right, 792, abs_tol=0.1)
    assert math.isclose(page.mediabox.top, 612, abs_tol=0.1)


@pytest.mark.parametrize("indirect", [False, True], ids=["direct", "indirect"])
def test_page_rotation__null(indirect):
    """A null /Rotate is the same as a missing one, so the page is not rotated."""
    writer = PdfWriter()
    page = writer.add_blank_page(100, 200)
    null = NullObject()
    page[NameObject("/Rotate")] = writer._add_object(null) if indirect else null

    assert page.rotation == 0
    page.transfer_rotation_to_content()
    assert page.mediabox == RectangleObject((0, 0, 100, 200))

    page.rotate(90)
    assert page.rotation == 90


def test_page_indirect_rotation():
    reader = PdfReader(RESOURCE_ROOT / "indirect-rotation.pdf")
    page = reader.pages[0]

    # test rotation
    assert page.rotation == 0


def test_page_scale():
    op = Transformation()
    with pytest.raises(ValueError, match=r"^Either sx or sy must be specified$") as exc:
        op.scale()
    assert exc.value.args[0] == "Either sx or sy must be specified"

    assert op.scale(sx=2).ctm == (2, 0, 0, 2, 0, 0)
    assert op.scale(sy=3).ctm == (3, 0, 0, 3, 0, 0)


def test_add_transformation_on_page_without_contents():
    page = PageObject()
    assert page.get_contents() is None
    page.add_transformation(Transformation())
    page[NameObject("/Contents")] = ContentStream(None, None)
    assert isinstance(page.get_contents(), ContentStream)


@pytest.mark.enable_socket
def test_iss_1142():
    # check fix for problem of context save/restore (q/Q)
    url = "https://github.com/py-pdf/pypdf/files/9150656/ST.2019.PDF"
    name = "st2019.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    txt = reader.pages[3].extract_text()
    # The following text is contained in two different cells:
    assert txt.find("有限公司") > 0
    assert txt.find("郑州分公司") > 0
    # 有限公司 = limited company
    # 郑州分公司 = branch office in Zhengzhou
    # First cell (see page 4/254):
    assert txt.find("郑州药素电子商务有限公司") > 0
    # Next cell (first cell in next line):
    assert txt.find("郑州分公司") > 0


@pytest.mark.enable_socket
@pytest.mark.slow
@pytest.mark.parametrize(
    ("url", "name"),
    [
        # keyerror_potentially_empty_page
        (
            "https://github.com/user-attachments/files/18381736/tika-964029.pdf",
            "tika-964029.pdf",
        ),
        # 1140 / 1141:
        (
            "https://github.com/user-attachments/files/18381702/tika-932446.pdf",
            "tika-932446.pdf",
        ),
        # iss 1134:
        (
            "https://github.com/py-pdf/pypdf/files/9150656/ST.2019.PDF",
            "iss_1134.pdf",
        ),
        # iss 1:
        (
            "https://github.com/py-pdf/pypdf/files/9432350/Work.Flow.From.Check.to.QA.pdf",
            "WFCA.pdf",
        ),
        (
            "https://github.com/user-attachments/files/18381736/tika-964029.pdf",
            "tika-964029.pdf",
        ),  # single_quote_op
        (
            "https://github.com/py-pdf/pypdf/files/9428434/TelemetryTX_EM.pdf",
            "tika-964029.pdf",
        ),  # no_resources
        (
            # https://www.itu.int/rec/T-REC-X.25-199610-I/en
            "https://github.com/py-pdf/pypdf/files/12423313/T-REC-X.25-199610-I.PDF-E.pdf",
            "T-REC-X.25-199610-I!!PDF-E.pdf",
        ),
    ],
)
def test_extract_text(url, name):
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    for page in reader.pages:
        page.extract_text()


@pytest.mark.enable_socket
@pytest.mark.slow
def test_extract_text_page_pdf_impossible_decode_xform(caplog):
    url = "https://github.com/user-attachments/files/18381748/tika-972962.pdf"
    name = "tika-972962.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    for page in reader.pages:
        page.extract_text()
    warn_msgs = normalize_warnings(caplog.text)
    assert warn_msgs == [""]  # text extraction recognise no text


@pytest.mark.enable_socket
@pytest.mark.slow
def test_extract_text_operator_t_star():  # L1266, L1267
    url = "https://github.com/user-attachments/files/18381740/tika-967943.pdf"
    name = "tika-967943.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    for page in reader.pages:
        page.extract_text()


def test_extract_text_visitor_callbacks():
    """
    Extract text in rectangle-objects or simple tables.

    This test uses GeoBase_NHNC1_Data_Model_UML_EN.pdf.
    It extracts the labels of package-boxes in Figure 2.
    It extracts the texts in table "REVISION HISTORY".
    """
    # Test 1: We test the analysis of page 7 "2.1 LRS model".
    reader = PdfReader(RESOURCE_ROOT / "GeoBase_NHNC1_Data_Model_UML_EN.pdf")
    page_lrs_model = reader.pages[6]

    # We ignore the invisible large rectangles.
    def ignore_large_rectangles(r) -> bool:
        return r.w < 400 and r.h < 400

    (texts, rectangles) = extract_text_and_rectangles(
        page_lrs_model, rect_filter=ignore_large_rectangles
    )

    # We see ten rectangles (5 tabs, 5 boxes) but there are 64 rectangles
    # (including some invisible ones).
    assert len(rectangles) == 60
    rectangle2texts = {}
    for t in texts:
        for r in rectangles:
            if r.contains(t.x, t.y):
                texts = rectangle2texts.setdefault(r, [])
                texts.append(t.text.strip())
                break
    # Five boxes and the figure-description below.
    assert len(rectangle2texts) == 6
    box_texts = [" ".join(texts) for texts in rectangle2texts.values()]
    assert "Hydro Network" in box_texts
    assert "Hydro Events" in box_texts
    assert "Metadata" in box_texts
    assert "Hydrography" in box_texts
    assert "Toponymy (external model)" in box_texts

    # Test 2: Parse table "REVISION HISTORY" on page 3.
    page_revisions = reader.pages[2]
    # We ignore the second table, therefore: r.y > 350

    def filter_first_table(r) -> bool:
        return r.w > 1 and r.h > 1 and r.w < 400 and r.h < 400 and r.y > 350

    (texts, rectangles) = extract_text_and_rectangles(
        page_revisions, rect_filter=filter_first_table
    )
    rows = extract_table(texts, rectangles)

    assert len(rows) == 9
    assert extract_cell_text(rows[0][0]) == "Date"
    assert extract_cell_text(rows[0][1]) == "Version"
    assert extract_cell_text(rows[0][2]) == "Description"
    assert extract_cell_text(rows[1][0]) == "September 2002"
    # The line break between "English review;"
    # and "Remove" is not detected.
    assert (
        extract_cell_text(rows[6][2])
        == "English review;Remove the UML model for the Segmented view."
    )
    assert extract_cell_text(rows[7][2]) == "Update from the March Workshop comments."

    # Check the fonts. We check: /F2 9.96 Tf [...] [(Dat)-2(e)] TJ
    text_dat_of_date = rows[0][0][0]
    assert text_dat_of_date.font_dict is not None
    assert text_dat_of_date.font_dict["/Name"] == "/F2"
    assert text_dat_of_date.get_base_font() == "/Arial,Bold"
    assert text_dat_of_date.font_dict["/Encoding"] == "/WinAnsiEncoding"
    assert text_dat_of_date.font_size == 9.96
    # Check: /F1 9.96 Tf [...] [(S)4(ep)4(t)-10(em)-20(be)4(r)-3( 20)4(02)] TJ
    texts = rows[1][0][0]
    assert texts.font_dict is not None
    assert texts.font_dict["/Name"] == "/F1"
    assert texts.get_base_font() == "/Arial"
    assert texts.font_dict["/Encoding"] == "/WinAnsiEncoding"
    assert text_dat_of_date.font_size == 9.96

    # Test 3: Read a table in a document using a non-translating
    #         but scaling Tm-operand
    reader = PdfReader(RESOURCE_ROOT / "Sample_Td-matrix.pdf")
    page_td_model = reader.pages[0]
    # We store the translations of the Td-executions.
    list_td = []

    def visitor_td(op, args, cm, tm) -> None:
        if op == b"Td":
            list_td.append((tm[4], tm[5]))

    page_td_model.extract_text(visitor_operand_after=visitor_td)
    assert len(list_td) == 4
    # Check the translations of the four Td-executions.
    assert list_td[0] == (210.0, 110.0)
    assert list_td[1] == (410.0, 110.0)
    assert list_td[2] == (210.0, 210.0)
    assert list_td[3] == (410.0, 210.0)


@pytest.mark.parametrize(
    ("pdf_path", "password", "embedded", "unembedded"),
    [
        (
            RESOURCE_ROOT / "crazyones.pdf",
            None,
            {
                "/HHXGQB+SFTI1440",
                "/TITXYI+SFRM0900",
                "/YISQAD+SFTI1200",
            },
            set(),
        ),
        (
            RESOURCE_ROOT / "attachment.pdf",
            None,
            {
                "/HHXGQB+SFTI1440",
                "/TITXYI+SFRM0900",
                "/YISQAD+SFTI1200",
            },
            set(),
        ),
        (
            RESOURCE_ROOT / "libreoffice-writer-password.pdf",
            "openpassword",
            {"/BAAAAA+DejaVuSans"},
            set(),
        ),
        (
            RESOURCE_ROOT / "imagemagick-images.pdf",
            None,
            set(),
            {"/Helvetica"},
        ),
        (RESOURCE_ROOT / "imagemagick-lzw.pdf", None, set(), set()),
        (
            RESOURCE_ROOT / "reportlab-inline-image.pdf",
            None,
            set(),
            {"/Helvetica"},
        ),
        # fonts in annotations
        (
            RESOURCE_ROOT / "FormTestFromOo.pdf",
            None,
            {"/CAAAAA+LiberationSans", "/EAAAAA+SegoeUI", "/BAAAAA+LiberationSerif"},
            {"/LiberationSans", "/ZapfDingbats"},
        ),
    ],
)
def test_get_fonts(pdf_path, password, embedded, unembedded):
    reader = PdfReader(pdf_path, password=password)
    a = set()
    b = set()
    for page in reader.pages:
        a_tmp, b_tmp = page._get_fonts()
        a = a.union(a_tmp)
        b = b.union(b_tmp)
    assert (a, b) == (embedded, unembedded)


@pytest.mark.enable_socket
def test_get_fonts2():
    url = "https://github.com/py-pdf/pypdf/files/12618104/WS_T.483.8-2016.pdf"
    name = "WS_T.483.8-2016.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    assert reader.pages[1]._get_fonts() == (
        {
            "/E-HZ9-PK7483a5-Identity-H",
            "/SSJ-PK748200005d9-Identity-H",
            "/QGNGZS+FzBookMaker1DlFont10536872415",
            "/E-BZ9-PK748344-Identity-H",
            "/E-FZ9-PK74836f-Identity-H",
            "/O9-PK748464-Identity-H",
            "/QGNGZR+FzBookMaker0DlFont00536872414",
            "/SSJ-PK748200005db-Identity-H",
            "/F-BZ9-PK7483cb-Identity-H",
            "/SSJ-PK748200005da-Identity-H",
            "/H-SS9-PK748200005e0-Identity-H",
            "/H-HT9-PK748200005e1-Identity-H",
        },
        set(),
    )
    assert reader.pages[2]._get_fonts() == (
        {
            "/E-HZ9-PK7483a5-Identity-H",
            "/E-FZ9-PK74836f-Identity-H",
            "/E-BZ9-PK748344-Identity-H",
            "/QGNGZT+FzBookMaker0DlFont00536872418",
            "/O9-PK748464-Identity-H",
            "/F-BZ9-PK7483cb-Identity-H",
            "/H-SS9-PK748200005e0-Identity-H",
            "/QGNGZU+FzBookMaker1DlFont10536872420",
            "/H-HT9-PK748200005e1-Identity-H",
        },
        set(),
    )


def test_get_fonts__acroform_default_resources():
    """Fonts declared in the AcroForm /DR dictionary are collected too."""
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    })
    resources = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/Helv"): font})
    })
    acro_form = DictionaryObject({NameObject("/DR"): resources})

    assert _get_fonts_walk(acro_form, set(), set()) == ({"/Helvetica"}, set())


@pytest.mark.enable_socket
def test_get_fonts__appearance_stream_without_type():
    url = "https://github.com/py-pdf/pypdf/files/12194195/test.pdf"
    name = "germanfields.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    assert reader.pages[0]._get_fonts() == ({"(/Type3)"}, {"/Helvetica"})


def test_get_fonts__appearance_states():
    """The fonts of the appearance stream of each state of a check box are collected."""
    reader = PdfReader(RESOURCE_ROOT / "FormTestFromOo.pdf")
    check_box = reader.get_fields()["CheckBox1"].indirect_reference.get_object()
    embedded = {"/BAAAAA+LiberationSerif", "/CAAAAA+LiberationSans", "/EAAAAA+SegoeUI"}
    assert _get_fonts_walk(check_box, set(), set()) == (
        embedded | {"/LiberationSans", "/ZapfDingbats"},
        embedded,
    )


@pytest.mark.parametrize(
    ("appearance", "expected"),
    [
        pytest.param(DictionaryObject(), None, id="no-normal-appearance"),
        pytest.param(DictionaryObject({NameObject("/D"): DictionaryObject()}), None, id="down-appearance-only"),
        pytest.param(DictionaryObject({NameObject("/N"): NullObject()}), None, id="null"),
        pytest.param(
            DictionaryObject({NameObject("/N"): NumberObject(3)}),
            "The normal appearance is not a stream or a dictionary: 3",
            id="number",
        ),
    ],
)
def test_get_fonts__malformed_appearance(caplog, appearance, expected):
    """A missing, null or malformed normal appearance /N collects no font."""
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    })
    resources = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})})
    widget = DictionaryObject({NameObject("/Resources"): resources, NameObject("/AP"): appearance})

    # The font of the annotation itself is still collected
    assert _get_fonts_walk(widget, set(), set()) == ({"/Helvetica"}, set())
    if expected is None:
        assert caplog.text == ""
    else:
        assert expected in caplog.text


def test_get_fonts__appearance_stream():
    """The fonts of the normal appearance stream of an annotation are collected."""
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    })
    stream = DecodedStreamObject()
    stream[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})
    })
    widget = DictionaryObject({NameObject("/AP"): DictionaryObject({NameObject("/N"): stream})})

    assert _get_fonts_walk(widget, set(), set()) == ({"/Helvetica"}, set())


@pytest.mark.parametrize("state_dictionary", [False, True], ids=["stream", "state-dictionary"])
def test_get_fonts__indirect_normal_appearance(caplog, state_dictionary):
    """
    The fonts of a normal appearance /N given as an indirect reference are collected.

    The normal appearance is a stream or a dictionary of streams per state
    (ISO 32000-2:2020, 12.5.5), and any dictionary value may be an indirect
    reference (ISO 32000-2:2020, 7.3.10).
    """
    writer = PdfWriter()
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    })
    stream = DecodedStreamObject()
    stream[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})
    })
    normal = writer._add_object(stream)
    if state_dictionary:
        normal = writer._add_object(DictionaryObject({NameObject("/Yes"): normal}))
    widget = DictionaryObject({NameObject("/AP"): DictionaryObject({NameObject("/N"): normal})})

    assert _get_fonts_walk(widget, set(), set()) == ({"/Helvetica"}, set())
    assert caplog.text == ""


def test_annotation_getter():
    pdf_path = RESOURCE_ROOT / "commented.pdf"
    reader = PdfReader(pdf_path)
    annotations = reader.pages[0].annotations
    assert annotations is not None
    assert isinstance(annotations[0], IndirectObject)

    annot_dict = dict(annotations[0].get_object())
    assert "/P" in annot_dict
    assert isinstance(annot_dict["/P"], IndirectObject)
    del annot_dict["/P"]

    annot_dict["/Popup"] = annot_dict["/Popup"].get_object()
    del annot_dict["/Popup"]["/P"]
    del annot_dict["/Popup"]["/Parent"]
    assert annot_dict == {
        "/Type": "/Annot",
        "/Subtype": "/Text",
        "/Rect": ArrayObject(
            [
                270.75,
                596.25,
                294.75,
                620.25,
            ]
        ),
        "/Contents": "Note in second paragraph",
        "/C": ArrayObject([1, 1, 0]),
        "/M": "D:20220406191858+02'00",
        "/Popup": DictionaryObject(
            {
                "/M": "D:20220406191847+02'00",
                "/Rect": ArrayObject([294.75, 446.25, 494.75, 596.25]),
                "/Subtype": "/Popup",
                "/Type": "/Annot",
            }
        ),
        "/T": "moose",
    }


def test_annotation_setter(pdf_file_path):
    # Arrange
    pdf_path = RESOURCE_ROOT / "crazyones.pdf"
    reader = PdfReader(pdf_path)
    page = reader.pages[0]
    writer = PdfWriter()
    writer.add_page(page)
    with pytest.raises(ValueError, match=r"^Invalid page object$"):
        writer.add_page(DictionaryObject())

    # Act
    page_number = 0
    page_link = writer.get_object(writer._pages)["/Kids"][page_number]
    annot_dict = {
        NameObject("/P"): page_link,
        NameObject("/Type"): NameObject("/Annot"),
        NameObject("/Subtype"): NameObject("/Text"),
        NameObject("/Rect"): ArrayObject(
            [
                FloatObject(270.75),
                FloatObject(596.25),
                FloatObject(294.75),
                FloatObject(620.25),
            ]
        ),
        NameObject("/Contents"): TextStringObject("Note in second paragraph"),
        NameObject("/C"): ArrayObject([FloatObject(1), FloatObject(1), FloatObject(0)]),
        NameObject("/M"): TextStringObject("D:20220406191858+02'00"),
        NameObject("/Popup"): DictionaryObject(
            {
                NameObject("/M"): TextStringObject("D:20220406191847+02'00"),
                NameObject("/Rect"): ArrayObject(
                    [
                        FloatObject(294.75),
                        FloatObject(446.25),
                        FloatObject(494.75),
                        FloatObject(596.25),
                    ]
                ),
                NameObject("/Subtype"): NameObject("/Popup"),
                NameObject("/Type"): TextStringObject("/Annot"),
            }
        ),
        NameObject("/T"): TextStringObject("moose"),
    }
    arr = ArrayObject()
    page.annotations = arr

    # Delete Annotations
    page.annotations = None

    d = DictionaryObject(annot_dict)
    ind_obj = writer._add_object(d)
    arr.append(ind_obj)

    # Assert manually
    with open(pdf_file_path, "wb") as fp:
        writer.write(fp)


@pytest.mark.enable_socket
@pytest.mark.xfail(reason="#1091")
def test_text_extraction_issue_1091():
    url = "https://github.com/user-attachments/files/18381737/tika-966635.pdf"
    name = "tika-966635.pdf"
    stream = BytesIO(get_data_from_url(url=url, name=name))
    with pytest.warns(PdfReadWarning):
        reader = PdfReader(stream)
    for page in reader.pages:
        page.extract_text()


@pytest.mark.enable_socket
def test_empty_password_1088():
    url = "https://github.com/user-attachments/files/18381712/tika-941536.pdf"
    name = "tika-941536.pdf"
    stream = BytesIO(get_data_from_url(url=url, name=name))
    reader = PdfReader(stream)
    len(reader.pages)


@pytest.mark.samples
def test_old_habibi():
    # this habibi has multiple characters associated with the h
    reader = PdfReader(SAMPLE_ROOT / "015-arabic/habibi.pdf")
    txt = reader.pages[0].extract_text()  # very odd file
    # extract from acrobat reader "حَبيبي habibi􀀃􀏲􀎒􀏴􀎒􀎣􀋴
    assert "habibi" in txt
    assert "حَبيبي" in txt


@pytest.mark.samples
def test_read_link_annotation():
    reader = PdfReader(SAMPLE_ROOT / "016-libre-office-link/libre-office-link.pdf")
    assert len(reader.pages[0].annotations) == 1
    annot = dict(reader.pages[0].annotations[0].get_object())
    expected = {
        "/Type": "/Annot",
        "/Subtype": "/Link",
        "/A": DictionaryObject(
            {
                "/S": "/URI",
                "/Type": "/Action",
                "/URI": "https://martin-thoma.com/",
            }
        ),
        "/Border": ArrayObject([0, 0, 0]),
        "/Rect": [
            92.043,
            771.389,
            217.757,
            785.189,
        ],
    }

    assert set(expected.keys()) == set(annot.keys())
    del expected["/Rect"]
    del annot["/Rect"]
    assert annot == expected


@pytest.mark.enable_socket
def test_no_resources():
    url = "https://github.com/py-pdf/pypdf/files/9572045/108.pdf"
    name = "108.pdf"
    writer = PdfWriter(clone_from=BytesIO(get_data_from_url(url=url, name=name)))
    page_one = writer.pages[0]
    page_two = writer.pages[0]
    page_one.merge_page(page_two)


def test_merge_page_with_annotations():
    pdf_path = RESOURCE_ROOT / "two-different-pages.pdf"
    writer = PdfWriter(clone_from=pdf_path)
    page0 = writer.pages[0]
    page1 = writer.pages[1]

    page1[NameObject("/Annots")] = NullObject()
    page0.merge_page(page1)
    assert page0.annotations is None

    annotation = Polygon(
        vertices=[(55, 555), (205, 655), (75, 755), (55, 705)],
    )
    writer.add_annotation(page_number=0, annotation=annotation)

    page0.merge_page(page1)
    assert len(page0.annotations) == 1


def test_merge_page_with_annotations_of_merged_page():
    """Annotations of the page passed to merge_page are cloned as well."""
    writer = PdfWriter()
    merged_writer = PdfWriter()
    writer.add_blank_page(100, 100)
    merged_writer.add_blank_page(100, 100)

    writer.add_annotation(
        page_number=0,
        annotation=Polygon(vertices=[(50, 550), (200, 650), (70, 750), (50, 700)]),
    )

    page = merged_writer.pages[0]
    page.merge_page(writer.pages[0])

    assert len(page.annotations) == 1
    assert page.annotations[0]["/Subtype"] == "/Polygon"

    buffer = BytesIO()
    merged_writer.write(buffer)

    reread_page = PdfReader(buffer).pages[0]
    assert len(reread_page.annotations) == 1
    assert reread_page.annotations[0]["/Subtype"] == "/Polygon"


@pytest.mark.parametrize(
    ("quad_count", "transformation", "expected"),
    [
        (1, None, [10, 70, 90, 70, 10, 60, 90, 60]),
        (2, None, [10, 70, 90, 70, 10, 60, 90, 60, 10, 50, 90, 50, 10, 40, 90, 40]),
        (
            2,
            Transformation().translate(200, 0),
            [210, 70, 290, 70, 210, 60, 290, 60, 210, 50, 290, 50, 210, 40, 290, 40],
        ),
        (
            2,
            Transformation().rotate(90).translate(200, 0),
            [130, 10, 130, 90, 140, 10, 140, 90, 150, 10, 150, 90, 160, 10, 160, 90],
        ),
    ],
    ids=["single-quad", "multiple-quads", "translated", "rotated"],
)
def test_merge_page_preserves_annotation_quad_points(quad_count, transformation, expected):
    quad_points = [10, 70, 90, 70, 10, 60, 90, 60, 10, 50, 90, 50, 10, 40, 90, 40][
        : 8 * quad_count
    ]
    source = PdfWriter()
    source.add_blank_page(width=200, height=200)
    source.add_annotation(
        0,
        Highlight(
            rect=(10, 40, 90, 70),
            quad_points=ArrayObject(FloatObject(value) for value in quad_points),
        ),
    )
    source_stream = BytesIO()
    source.write(source_stream)
    source_page = PdfReader(source_stream).pages[0]

    writer = PdfWriter()
    page = writer.add_blank_page(width=400, height=200)
    if transformation is None:
        page.merge_page(source_page)
    else:
        page.merge_transformed_page(source_page, transformation)

    output = BytesIO()
    writer.write(output)
    annotation = PdfReader(output).pages[0]["/Annots"][0].get_object()
    assert annotation["/QuadPoints"] == pytest.approx(expected)
    assert source_page["/Annots"][0].get_object()["/QuadPoints"] == quad_points


@pytest.mark.parametrize("read_source", [False, True], ids=["writer-source", "reader-source"])
@pytest.mark.parametrize(
    ("ctm", "expected"),
    [
        pytest.param(None, (0, 0, 10, 10), id="identity"),
        pytest.param((1, 0, 0, 1, 10, 20), (10, 20, 20, 30), id="translation"),
        pytest.param((2, 0, 0, 3, 0, 0), (0, 0, 20, 30), id="scaling"),
        pytest.param((-1, 0, 0, 1, 10, 0), (0, 0, 10, 10), id="reflection"),
        pytest.param((0, 1, -1, 0, 10, 0), (0, 0, 10, 10), id="quarter-turn"),
        # These integer matrices rotate by 45 degrees and scale by sqrt(2).
        pytest.param((1, 1, -1, 1, 10, 20), (0, 20, 20, 40), id="positive-45-degree-rotation"),
        pytest.param((1, -1, 1, 1, 10, 20), (10, 10, 30, 30), id="negative-45-degree-rotation"),
        pytest.param((1, 0, -1, 1, 10, 20), (0, 20, 20, 30), id="negative-x-shear"),
        pytest.param((1, -1, 0, 1, 10, 20), (10, 10, 20, 30), id="negative-y-shear"),
        pytest.param((1, 2, -3, 4, 10, 20), (-20, 20, 20, 80), id="combined-affine-transform"),
    ],
)
def test_merge_page__annotation__rectangle_bounds(read_source, ctm, expected) -> None:
    """The transformed rectangle must enclose all four corners, including after writing."""
    source = PdfWriter()
    source.add_blank_page(width=100, height=100)
    source.add_annotation(0, Link(rect=(0, 0, 10, 10), url="https://example.org"))
    if read_source:
        stream = BytesIO()
        source.write(stream)
        source_page = PdfReader(stream).pages[0]
    else:
        source_page = source.pages[0]

    writer = PdfWriter()
    page = writer.add_blank_page(width=200, height=200)
    if ctm is None:
        page.merge_page(source_page)
    else:
        page.merge_transformed_page(source_page, ctm)

    output = BytesIO()
    writer.write(output)
    reader = PdfReader(output)
    annotations = reader.pages[0]["/Annots"]
    assert len(annotations) == 1
    annotation = annotations[0].get_object()
    assert annotation["/Rect"] == pytest.approx(expected)
    assert annotation["/A"]["/URI"] == "https://example.org"
    assert annotation.raw_get("/P") == reader.pages[0].indirect_reference
    assert source_page["/Annots"][0].get_object()["/Rect"] == [0, 0, 10, 10]


def test_merge_rotated_page__annotation__rectangle_bounds() -> None:
    source = PdfWriter()
    source.add_blank_page(width=100, height=100)
    source.add_annotation(0, Link(rect=(0, 0, 10, 10), url="https://example.org"))
    writer = PdfWriter()
    page = writer.add_blank_page(width=200, height=200)
    page.merge_rotated_page(source.pages[0], 45)

    output = BytesIO()
    writer.write(output)
    annotation = PdfReader(output).pages[0]["/Annots"][0].get_object()
    diagonal = math.sqrt(50)
    assert annotation["/Rect"] == pytest.approx((-diagonal, 0, diagonal, 2 * diagonal))


def test_merge_page__annotation__rectangle_encloses_quad_points() -> None:
    source = PdfWriter()
    source.add_blank_page(width=100, height=100)
    source.add_annotation(
        0,
        Highlight(
            rect=(0, 0, 10, 10),
            quad_points=ArrayObject(FloatObject(value) for value in (0, 10, 10, 10, 0, 0, 10, 0)),
        ),
    )
    writer = PdfWriter()
    page = writer.add_blank_page(width=200, height=200)
    page.merge_transformed_page(source.pages[0], (1, 1, -1, 1, 10, 20))

    output = BytesIO()
    writer.write(output)
    annotation = PdfReader(output).pages[0]["/Annots"][0].get_object()
    assert annotation["/Rect"] == [0, 20, 20, 40]
    assert annotation["/QuadPoints"] == [0, 30, 10, 40, 10, 20, 20, 30]
    left, bottom, right, top = annotation["/Rect"]
    quads = annotation["/QuadPoints"]
    assert all(left <= x <= right and bottom <= y <= top for x, y in zip(quads[::2], quads[1::2], strict=True))


def test_merge_page__annotation__rectangle_repeated_merge() -> None:
    source = PdfWriter()
    source.add_blank_page(width=100, height=100)
    source.add_annotation(0, Link(rect=(0, 0, 10, 10), url="https://example.org"))
    writer = PdfWriter()
    page = writer.add_blank_page(width=200, height=200)
    page.merge_transformed_page(source.pages[0], (1, 1, -1, 1, 10, 20))
    page.merge_transformed_page(source.pages[0], Transformation().translate(50, 60))

    output = BytesIO()
    writer.write(output)
    annotations = PdfReader(output).pages[0]["/Annots"]
    assert len(annotations) == 2
    assert annotations[0].get_object()["/Rect"] == [0, 20, 20, 40]
    assert annotations[1].get_object()["/Rect"] == [50, 60, 60, 70]
    assert annotations[0] != annotations[1]
    assert source.pages[0]["/Annots"][0].get_object()["/Rect"] == [0, 0, 10, 10]


def test_merge_page_reproducible_with_proc_set():
    page1 = PageObject.create_blank_page(width=100, height=100)
    page2 = PageObject.create_blank_page(width=100, height=100)

    ordered = sorted(NameObject(f"/{x}") for x in range(20))

    shuffled = list(ordered)
    shuffle(shuffled)

    # each page has some overlap in their /ProcSet, and they're in a weird order
    page1[NameObject("/Resources")][NameObject("/ProcSet")] = ArrayObject(shuffled[:15])
    page2[NameObject("/Resources")][NameObject("/ProcSet")] = ArrayObject(shuffled[5:])
    page1.merge_page(page2)

    assert page1[NameObject("/Resources")][NameObject("/ProcSet")] == ordered


@pytest.mark.parametrize(
    ("apage1", "apage2", "expected_result", "expected_renames"),
    [
        # simple cases:
        pytest.param({}, {}, {}, {}, id="no resources"),
        pytest.param(
            {"/1": "/v1"},
            {"/2": "/v2"},
            {"/1": "/v1", "/2": "/v2"},
            {},
            id="no overlap",
        ),
        pytest.param(
            {"/x": "/v"}, {"/x": "/v"}, {"/x": "/v"}, {}, id="overlap, matching values"
        ),
        pytest.param(
            {"/x": "/v1"},
            {"/x": "/v2"},
            {"/x": "/v1", "/x-0": "/v2"},
            {"/x": "/x-0"},
            id="overlap, different values",
        ),
        # carefully crafted names that match the renaming pattern:
        pytest.param(
            {"/x": "/v1", "/x-0": "/v1", "/x-1": "/v1"},
            {"/x": "/v2"},
            {
                "/x": "/v1",
                "/x-0": "/v1",
                "/x-1": "/v1",
                "/x-2": "/v2",
            },
            {"/x": "/x-2"},
            id="crafted, different values",
        ),
        pytest.param(
            {"/x": "/v1", "/x-0": "/v1", "/x-1": "/v"},
            {"/x": "/v"},
            {"/x": "/v1", "/x-0": "/v1", "/x-1": "/v"},
            {"/x": "/x-1"},
            id="crafted, matching value in chain",
        ),
        pytest.param(
            {"/x": "/v1"},
            {"/x": "/v2.1", "/x-0": "/v2.2"},
            {"/x": "/v1", "/x-0": "/v2.1", "/x-0-0": "/v2.2"},
            {"/x": "/x-0", "/x-0": "/x-0-0"},
            id="crafted, overlaps with previous rename, different value",
        ),
        pytest.param(
            {"/x": "/v1"},
            {"/x": "/v2", "/x-0": "/v2"},
            {"/x": "/v1", "/x-0": "/v2"},
            {"/x": "/x-0"},
            id="crafted, overlaps with previous rename, matching value",
        ),
    ],
)
def test_merge_resources(apage1, apage2, expected_result, expected_renames):
    for new_res in (False, True):
        # Arrange
        page1 = PageObject()
        page1[NameObject(PageAttributes.RESOURCES)] = DictionaryObject()
        for k, v in apage1.items():
            page1[PageAttributes.RESOURCES][NameObject(k)] = NameObject(v)

        page2 = PageObject()
        page2[NameObject(PageAttributes.RESOURCES)] = DictionaryObject()
        for k, v in apage2.items():
            page2[PageAttributes.RESOURCES][NameObject(k)] = NameObject(v)

        # Act
        result, renames = page1._merge_resources(page1, page2, PageAttributes.RESOURCES, new_res)

        # Assert
        assert result == expected_result
        assert renames == expected_renames


def test_merge_page_resources_smoke_test():
    # Arrange
    page1 = PageObject.create_blank_page(width=100, height=100)
    page2 = PageObject.create_blank_page(width=100, height=100)

    # set up some dummy resources that overlap (or not) between the two pages
    # (note, all the edge cases are tested in test_merge_resources)
    props1 = page1[NameObject("/Resources")][NameObject("/Properties")] = DictionaryObject(
        {
            NameObject("/just1"): NameObject("/just1-value"),
            NameObject("/overlap-matching"): NameObject("/overlap-matching-value"),
            NameObject("/overlap-different"): NameObject("/overlap-different-value1"),
        }
    )
    props2 = page2[NameObject("/Resources")][NameObject("/Properties")] = DictionaryObject(
        {
            NameObject("/just2"): NameObject("/just2-value"),
            NameObject("/overlap-matching"): NameObject("/overlap-matching-value"),
            NameObject("/overlap-different"): NameObject("/overlap-different-value2"),
        }
    )
    # use these keys for some "operations", to validate renaming
    # (the operand name doesn't matter)
    contents1 = page1[NameObject("/Contents")] = ContentStream(None, None)
    contents1.operations = [(ArrayObject(props1.keys()), b"page1-contents")]
    contents2 = page2[NameObject("/Contents")] = ContentStream(None, None)
    contents2.operations = [(ArrayObject(props2.keys()), b"page2-contents")]

    expected_properties = {
        "/just1": "/just1-value",
        "/just2": "/just2-value",
        "/overlap-matching": "/overlap-matching-value",
        "/overlap-different": "/overlap-different-value1",
        "/overlap-different-0": "/overlap-different-value2",
    }
    expected_operations = [
        # no renaming
        (ArrayObject(props1.keys()), b"page1-contents"),
        # some renaming
        (
            ArrayObject(
                [
                    NameObject("/just2"),
                    NameObject("/overlap-matching"),
                    NameObject("/overlap-different-0"),
                ]
            ),
            b"page2-contents",
        ),
    ]

    # Act
    page1.merge_page(page2)

    # Assert
    assert page1[NameObject("/Resources")][NameObject("/Properties")] == expected_properties

    relevant_operations = [
        (op, name)
        for op, name in page1.get_contents().operations
        if name in (b"page1-contents", b"page2-contents")
    ]
    assert relevant_operations == expected_operations


@pytest.mark.enable_socket
def test_merge_transformed_page_into_blank():
    url = "https://github.com/py-pdf/pypdf/files/10768334/badges_3vjrh_7LXDZ_1-1.pdf"
    name = "badges_3vjrh_7LXDZ_1.pdf"
    r1 = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    url = "https://github.com/py-pdf/pypdf/files/10768335/badges_3vjrh_7LXDZ_2-1.pdf"
    name = "badges_3vjrh_7LXDZ_2.pdf"
    r2 = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    writer = PdfWriter()
    writer.add_blank_page(100, 100)
    writer.pages[0].merge_translated_page(r1.pages[0], 0, 0, True, True)
    writer.pages[0].merge_translated_page(r2.pages[0], 1000, 1000, True, True)
    assert (
        writer.pages[0]["/Resources"]["/Font"].raw_get("/F2+0").idnum
        != writer.pages[0]["/Resources"]["/Font"].raw_get("/F2+0-0").idnum
    )
    writer.add_blank_page(100, 100)
    for x in range(4):
        for y in range(7):
            writer.pages[1].merge_translated_page(
                r1.pages[0],
                x * r1.pages[0].trimbox[2],
                y * r1.pages[0].trimbox[3],
                True,
                True,
            )
    blank = PageObject.create_blank_page(width=100, height=100)
    assert blank.page_number is None
    inserted_blank = writer.add_page(blank)
    assert blank.page_number is None  # the inserted page is a clone
    assert inserted_blank.page_number == len(writer.pages) - 1
    writer.remove_page(inserted_blank.indirect_reference)
    assert inserted_blank.page_number is None
    inserted_blank = writer.add_page(blank)
    del writer._pages.get_object()["/Kids"][-1]
    assert inserted_blank.page_number is not None


def test_pages_printing():
    pdf_path = RESOURCE_ROOT / "crazyones.pdf"
    reader = PdfReader(pdf_path)
    assert str(reader.pages) == "[PageObject(0)]"
    assert len(reader.pages[0].images) == 0
    with pytest.raises(KeyError):
        reader.pages[0].images["~1~"]


@pytest.mark.enable_socket
def test_del_pages():
    url = "https://github.com/user-attachments/files/18381712/tika-941536.pdf"
    name = "tika-941536.pdf"
    writer = PdfWriter(clone_from=BytesIO(get_data_from_url(url=url, name=name)))
    ll = len(writer.pages)
    pp = writer.pages[1].indirect_reference
    del writer.pages[1]
    assert len(writer.pages) == ll - 1
    pages = writer._pages.get_object()
    assert pages["/Count"] == ll - 1
    assert len(pages["/Kids"]) == ll - 1
    assert pp not in pages["/Kids"]
    del writer.pages[-2]
    with pytest.raises(TypeError):
        del writer.pages["aa"]
    with pytest.raises(IndexError):
        del writer.pages[9999]
    pp = tuple(p.indirect_reference for p in writer.pages[3:5])
    ll = len(writer.pages)
    del writer.pages[3:5]
    assert len(writer.pages) == ll - 2
    for p in pp:
        assert p not in pages["/Kids"]
    # del whole arborescence
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    # error case
    pp = reader.pages[2]
    i = pp["/Parent"].get_object()["/Kids"].index(pp.indirect_reference)
    del pp["/Parent"].get_object()["/Kids"][i]
    with pytest.raises(PdfReadError):
        del reader.pages[2]

    url = "https://github.com/py-pdf/pypdf/files/13946477/panda.pdf"
    name = "iss2343b.pdf"
    writer = PdfWriter(BytesIO(get_data_from_url(url=url, name=name)), incremental=True)
    node, idx = writer._get_page_in_node(53)
    assert (node.indirect_reference.idnum, idx) == (11776, 1)
    node, idx = writer._get_page_in_node(10000)
    assert (node.indirect_reference.idnum, idx) == (11769, -1)
    with pytest.raises(PyPdfError):
        writer._get_page_in_node(-1)

    del writer.pages[4]  # to propagate among /Pages
    del writer.pages[:]
    assert len(writer.pages) == 0
    assert len(writer.root_object["/Pages"]["/Kids"]) == 0
    assert len(writer.flattened_pages) == 0


def test_pdf_pages_missing_type():
    pdf_path = RESOURCE_ROOT / "crazyones.pdf"
    reader = PdfReader(pdf_path)
    del reader.trailer["/Root"]["/Pages"]["/Kids"][0].get_object()["/Type"]
    reader.pages[0]
    writer = PdfWriter(clone_from=reader)
    writer.pages[0]


@pytest.mark.enable_socket
def test_merge_with_stream_wrapped_in_save_restore():
    """Test for issue #2587"""
    url = "https://github.com/py-pdf/pypdf/files/14895914/blank_portrait.pdf"
    name = "blank_portrait.pdf"
    writer = PdfWriter(clone_from=BytesIO(get_data_from_url(url=url, name=name)))
    page_one = writer.pages[0]
    assert page_one.get_contents().get_data() == b"q Q"
    page_two = writer.pages[0]
    page_one.merge_page(page_two)
    assert b"QQ" not in page_one.get_contents().get_data()


@pytest.mark.samples
def test_compression():
    """Test for issue #1897"""

    def create_stamp_pdf() -> BytesIO:
        pytest.importorskip("fpdf")
        from fpdf import FPDF  # noqa: PLC0415

        pdf = FPDF()
        pdf.add_page()
        pdf.set_font("helvetica", "B", 16)
        pdf.cell(40, 10, "Hello World!")
        byte_string = pdf.output()
        return BytesIO(byte_string)

    template = PdfReader(create_stamp_pdf())
    template_page = template.pages[0]
    writer = PdfWriter()
    writer.append(SAMPLE_ROOT / "009-pdflatex-geotopo/GeoTopo.pdf", [1])
    nb1 = len(writer._objects)

    # 1 page only is modified
    for page in writer.pages:
        page.merge_page(template_page)
    # font is added; +1 streamobjects + 1 ArrayObject
    assert len(writer._objects) == nb1 + 1 + 2
    for page in writer.pages:
        page.compress_content_streams()
    # objects are recycled
    assert len(writer._objects) == nb1 + 1 + 2

    contents = writer.pages[0]["/Contents"]
    writer.pages[0].replace_contents(None)
    writer.pages[0].replace_contents(None)
    assert isinstance(
        writer._objects[contents.indirect_reference.idnum - 1], NullObject
    )


def test_merge_with_no_resources():
    """Test for issue #2147"""
    writer = PdfWriter()
    p0 = writer.add_blank_page(900, 1200)
    del p0["/Resources"]
    p1 = writer.add_blank_page(900, 1200)
    del p1["/Resources"]
    writer.pages[0].merge_page(p1)


@pytest.mark.parametrize(
    ("resources", "expected"),
    [
        pytest.param(NumberObject(3), "Page resources are not a dictionary: 3", id="number"),
        pytest.param(ArrayObject([NumberObject(1)]), "Page resources are not a dictionary: [1]", id="array"),
        pytest.param(TextStringObject("x"), "Page resources are not a dictionary: x", id="string"),
        pytest.param(NullObject(), None, id="null"),
    ],
)
@pytest.mark.parametrize("malformed", ["page", "merged page", "merged page from a reader"])
def test_merge_page__resources_are_not_a_dictionary(caplog, resources, expected, malformed):
    """Malformed /Resources on either page are treated as empty."""
    writer = PdfWriter()
    for _ in range(2):
        page = writer.add_blank_page(72, 72)
        font = DictionaryObject({NameObject("/Type"): NameObject("/Font")})
        page[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})}
        )
    writer.pages[0 if malformed == "page" else 1][NameObject("/Resources")] = resources
    page2 = writer.pages[1]
    if malformed == "merged page from a reader":
        stream = BytesIO()
        writer.write(stream)
        page2 = PdfReader(stream).pages[1]

    writer.pages[0].merge_page(page2)

    # The font of the page that has well-formed resources is kept
    assert list(writer.pages[0]["/Resources"]["/Font"]) == ["/F1"]
    if expected is None:
        assert caplog.text == ""
    else:
        assert expected in caplog.text


@pytest.mark.parametrize("category", ["/XObject", "/Font", "/ProcSet"])
@pytest.mark.parametrize("null_page", ["target", "merged"])
@pytest.mark.parametrize("attached", [True, False], ids=["writer page", "detached page"])
def test_merge_page__ignores_null_resource_category(category, null_page, attached):
    """A null resource category is the same as a missing one, so the other one is kept."""
    def resources() -> DictionaryObject:
        font = DictionaryObject({NameObject("/Type"): NameObject("/Font")})
        form = DictionaryObject({NameObject("/Type"): NameObject("/XObject")})
        return DictionaryObject(
            {
                NameObject("/Font"): DictionaryObject({NameObject("/F1"): font}),
                NameObject("/XObject"): DictionaryObject({NameObject("/X1"): form}),
                NameObject("/ProcSet"): ArrayObject([NameObject("/PDF")]),
            }
        )

    writer = PdfWriter()
    if attached:
        target = writer.add_blank_page(72, 72)
    else:
        target = PageObject.create_blank_page(None, 72, 72)
    merged = PdfWriter().add_blank_page(72, 72)
    target[NameObject("/Resources")] = resources()
    merged[NameObject("/Resources")] = resources()
    {"target": target, "merged": merged}[null_page]["/Resources"][NameObject(category)] = NullObject()

    target.merge_page(merged)

    result = target["/Resources"]
    assert "/F1" in result["/Font"]
    assert "/X1" in result["/XObject"]
    assert result["/ProcSet"] == ["/PDF"]


def test_get_contents_from_nullobject():
    """Issue #2157"""
    writer = PdfWriter()
    page1 = writer.add_blank_page(100, 100)
    page1[NameObject("/Contents")] = writer._add_object(NullObject())
    assert page1.get_contents() is None
    page2 = writer.add_blank_page(100, 100)
    page1.merge_page(page2, over=True)


@pytest.mark.parametrize(
    ("contents", "expected"),
    [
        pytest.param(NumberObject(3), "Page contents are not a stream or an array: 3", id="number"),
        pytest.param(TextStringObject("x"), "Page contents are not a stream or an array: x", id="string"),
        pytest.param(DictionaryObject(), "Page contents are not a stream or an array: {}", id="dictionary"),
    ],
)
def test_get_contents__not_a_stream_or_an_array(caplog, contents, expected):
    """A malformed /Contents is treated as missing, so the page can still be edited."""
    writer = PdfWriter()
    page = writer.add_blank_page(100, 100)
    page[NameObject("/Contents")] = contents

    assert page.get_contents() is None
    assert expected in caplog.text
    page.compress_content_streams()
    page.scale_by(2)
    page.merge_page(writer.add_blank_page(100, 100))
    writer.remove_text()


@pytest.mark.enable_socket
def test_pos_text_in_textvisitor():
    """See #2200"""
    url = "https://github.com/py-pdf/pypdf/files/12675974/page_178.pdf"
    name = "test_text_pos.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    p = ()

    def visitor_body2(text, cm, tm, fontdict, fontsize) -> None:
        nonlocal p
        if text.startswith("5425."):
            p = (tm[4], tm[5])

    reader.pages[0].extract_text(visitor_text=visitor_body2)
    assert abs(p[0] - 323.5) < 0.1
    assert abs(p[1] - 457.4) < 0.1


@pytest.mark.enable_socket
def test_pos_text_in_textvisitor2():
    """See #2075"""
    url = "https://github.com/py-pdf/pypdf/files/12318042/LegIndex-page6.pdf"
    name = "LegIndex-page6.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    x_lvl = 26
    lst = []

    def visitor_lvl(text, cm, tm, fontdict, fontsize) -> None:
        nonlocal x_lvl, lst
        if abs(tm[4] - x_lvl) < 2 and tm[5] < 740 and tm[5] > 210:
            lst.append(text.strip(" \n"))

    reader.pages[0].extract_text(visitor_text=visitor_lvl)
    assert lst == [
        "ACUPUNCTURE BOARD",
        "ACUPUNCTURISTS AND ACUPUNCTURE",
        "ADMINISTRATIVE LAW AND PROCEDURE",
        "ADMINISTRATIVE LAW, OFFICE OF",
        "ADOPTION",
        "ADULT EDUCATION",
        "ADVERTISING. See also MARKETING; and particular subject matter (e.g.,",
    ]
    x_lvl = 35
    lst = []
    reader.pages[0].extract_text(visitor_text=visitor_lvl)
    assert lst == [
        "members,  AB 1264",
        "assistants, acupuncture,  AB 1264",
        "complaints, investigations, etc.,  AB 1264",
        "day, california acupuncture,  HR 48",
        "massage services, asian,  AB 1264",
        "supervising acupuncturists,  AB 1264",
        "supportive acupuncture services, basic,  AB 1264",
        "rules and regulations—",
        "professional assistants and employees: employment and compensation,  AB 916",
        "adults, adoption of,  AB 1756",
        "agencies, organizations, etc.: requirements, prohibitions, etc.,  SB 807",
        "assistance programs, adoption: nonminor dependents,  SB 9",
        "birth certificates,  AB 1302",
        "contact agreements, postadoption—",
        "facilitators, adoption,  AB 120",
        "failed adoptions: reproductive loss leave,  SB 848",
        "hearings, adoption finalization: remote proceedings, technology, etc.,  SB 21",
        "native american tribes,  AB 120",
        "parental rights, reinstatement of,  AB 20",
        "parents, prospective adoptive: criminal background checks,  SB 824",
        "services, adult educational,  SB 877",
        "week, adult education,  ACR 31",
        "alcoholic beverages: tied-house restrictions,  AB 546",
        "campaign re social equity, civil rights, etc.,  SB 447",
        "cannabis,  AB 794",
        "elections. See ELECTIONS.",
        "false, misleading, etc., advertising—",
        "hotels, short-term rentals, etc., advertised rates: mandatory fee disclosures,  SB 683",
        "housing rental properties advertised rates: disclosures,  SB 611",
    ]


@pytest.mark.enable_socket
def test_missing_basefont_in_type3():
    """Cf #2289"""
    url = "https://github.com/py-pdf/pypdf/files/13307713/missing-base-font.pdf"
    name = "missing-base-font.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    reader.pages[0]._get_fonts()


def test_invalid_index():
    src_abs = RESOURCE_ROOT / "git.pdf"
    reader = PdfReader(src_abs)
    with pytest.raises(TypeError):
        _ = reader.pages["0"]


def test_negative_index():
    src_abs = RESOURCE_ROOT / "git.pdf"
    reader = PdfReader(src_abs)
    assert reader.pages[0] == reader.pages[-1]


def test_get_contents_as_bytes():
    writer = PdfWriter(RESOURCE_ROOT / "crazyones.pdf")
    co = writer.pages[0]["/Contents"][0]
    expected = co.get_data()
    assert writer.pages[0]._get_contents_as_bytes() == expected
    writer.pages[0][NameObject("/Contents")] = writer.pages[0]["/Contents"][0]
    assert writer.pages[0]._get_contents_as_bytes() == expected
    del writer.pages[0]["/Contents"]
    assert writer.pages[0]._get_contents_as_bytes() is None


def test_recursive_get_page_from_node():
    writer = PdfWriter(RESOURCE_ROOT / "crazyones.pdf", incremental=True)
    writer.root_object["/Pages"].get_object()[
        NameObject("/Parent")
    ] = writer.root_object["/Pages"].indirect_reference
    with pytest.raises(PyPdfError):
        writer.add_page(writer.pages[0])
    writer = PdfWriter(RESOURCE_ROOT / "crazyones.pdf", incremental=True)
    writer.insert_page(writer.pages[0], -1)
    with pytest.raises(ValueError, match=r"^Invalid index value$"):
        writer.insert_page(writer.pages[0], -10)


def test_get_contents__none_type():
    # We can observe this in reality as well, but these documents might be
    # confidential. Thus use a more complex dummy implementation here while
    # assigning a value of `None` is not possible from code, but from PDFs
    # itself.
    class MyPage(PageObject):
        def __contains__(self, item) -> bool:
            assert item == "/Contents"
            return True

        def __getitem__(self, item) -> Any:
            assert item == "/Contents"

    page = MyPage()
    assert page.get_contents() is None


def test_extract_text__none_type():
    class MyPage(PageObject):
        def __getitem__(self, item) -> Any:
            if item == "/Contents":
                return None
            return super().__getitem__(item)

    page = MyPage()
    resources = DictionaryObject()
    none_reference = IndirectObject(1, 0, None)
    resources[NameObject("/Font")] = none_reference
    page[NameObject("/Resources")] = resources
    with mock.patch.object(none_reference, "get_object", return_value=None):
        assert page.extract_text() == ""


@pytest.mark.enable_socket
def test_scale_by():
    """Tests for #3487"""
    url = "https://github.com/user-attachments/files/22685841/input.pdf"
    name = "issue3487.pdf"
    writer = PdfWriter(clone_from=BytesIO(get_data_from_url(url=url, name=name)))

    original_box = RectangleObject((0, 0, 595.275604, 841.88974))
    expected_box = RectangleObject((0.0, 0.0, 297.637802, 420.94487))
    for page in writer.pages:
        assert page.artbox == original_box
        assert page.bleedbox == original_box
        assert page.cropbox == original_box
        assert page.mediabox == original_box
        assert page.trimbox == original_box

        page.scale_by(0.5)
        assert page.artbox == expected_box
        assert page.bleedbox == expected_box
        assert page.cropbox == expected_box
        assert page.mediabox == expected_box
        assert page.trimbox == expected_box


@pytest.mark.enable_socket
@pytest.mark.skipif(GHOSTSCRIPT_BINARY is None, reason="Requires Ghostscript")
def test_box_rendering(tmp_path):
    """Tests for issue #3487."""
    url = "https://github.com/user-attachments/files/22685841/input.pdf"
    name = "issue3487.pdf"
    writer = PdfWriter(clone_from=BytesIO(get_data_from_url(url=url, name=name)))

    for page in writer.pages:
        page.scale_by(0.5)

    target_png_path = tmp_path / "target.png"
    url = "https://github.com/user-attachments/assets/e9c2271c-bfc3-4a6f-8c91-ffefa24502e2"
    name = "issue3487.png"
    target_png_path.write_bytes(get_data_from_url(url=url, name=name))

    pdf_path = tmp_path / "out.pdf"
    writer.write(pdf_path)

    for box in ["Art", "Bleed", "Crop", "Media", "Trim"]:
        png_path = tmp_path / f"{box}.png"
        # False positive: https://github.com/PyCQA/bandit/issues/333
        subprocess.run(  # noqa: S603
            [
                GHOSTSCRIPT_BINARY,
                f"-dUse{box}Box",
                "-dFirstPage=1",
                "-dLastPage=1",
                "-sDEVICE=pngalpha",
                "-o",
                png_path,
                pdf_path,
            ]
        )
        assert png_path.is_file(), box
        assert image_similarity(png_path, target_png_path) >= 0.95, box


def test_delete_non_existent_annotations():
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    page = writer.pages[0]
    assert page.annotations is None
    page.annotations = None
    assert page.annotations is None


def test_replace_contents_on_reader():
    pdf_path = RESOURCE_ROOT / "crazyones.pdf"
    reader = PdfReader(pdf_path)
    page = reader.pages[0]
    content_stream = ContentStream(stream=None, pdf=reader)
    content_stream.set_data(b"Test data")

    expected_message = (
        "Calling `PageObject.replace_contents()` for pages not assigned to a writer is deprecated and "
        "has been removed in pypdf 7.0.0. Attach the page to the writer first or use `PdfWriter(clone_from=...)` "
        "directly. The existing approach has proved being unreliable."
    )
    with pytest.raises(DeprecationError, match=rf"^{re.escape(expected_message)}$"):
        page.replace_contents(content_stream)


@pytest.mark.enable_socket
def test_replace_contents_on_reader__indirect_reference():
    url = "https://github.com/user-attachments/files/24195534/test.pdf"
    name = "issue3568.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    writer = PdfWriter()

    lhs = reader.get_page(3)
    writer.add_page(lhs)

    lhs = reader.get_page(1)

    expected_message = (
        "Calling `PageObject.replace_contents()` for pages not assigned to a writer is deprecated and "
        "has been removed in pypdf 7.0.0. Attach the page to the writer first or use `PdfWriter(clone_from=...)` "
        "directly. The existing approach has proved being unreliable."
    )
    with pytest.raises(DeprecationError, match=rf"^{re.escape(expected_message)}$"):
        lhs.merge_page(PageObject.create_blank_page(reader))


def test_merge_page__coverage():
    # Test with some otherwise untested cases.

    # Own resources are missing.
    page = PageObject.create_blank_page(width=10, height=10)
    del page[PageAttributes.RESOURCES]
    page.merge_page(PageObject.create_blank_page(width=10, height=10))

    # Other resources are missing.
    page = PageObject.create_blank_page(width=10, height=10)
    del page[PageAttributes.RESOURCES]
    PageObject.create_blank_page(width=10, height=10).merge_page(page)

    # No expansion.
    page = PageObject.create_blank_page(width=10, height=10)
    page.merge_page(PageObject.create_blank_page(width=20, height=30))
    assert page.mediabox == RectangleObject((0.0, 0.0, 10, 10))

    # With expansion.
    page = PageObject.create_blank_page(width=10, height=10)
    page.merge_page(PageObject.create_blank_page(width=20, height=5), expand=True)
    assert page.mediabox == RectangleObject((0.0, 0.0, 20, 10))

    # With transformation.
    path = RESOURCE_ROOT / "crazyones.pdf"
    page = PdfWriter(clone_from=path).pages[0]
    page.indirect_reference = None
    page2 = PageObject.create_blank_page(width=20, height=5)
    transformation = Transformation().rotate(90)
    page2.merge_transformed_page(page, ctm=transformation, expand=True)
    assert page2.mediabox == RectangleObject((-792, 0.0, 20, 612))

    page2 = PageObject.create_blank_page(width=20, height=5)
    page2.merge_transformed_page(page, ctm=transformation.ctm, expand=True)
    assert page2.mediabox == RectangleObject((-792, 0.0, 20, 612))

    # Not over.
    page = PdfWriter(clone_from=path).pages[0]
    page.indirect_reference = None
    page2 = PageObject.create_blank_page(width=20, height=5)
    page2.merge_page(page, over=False)


@pytest.mark.enable_socket
def test_importing_without_pillow(tmp_path):
    source_file = tmp_path / "script.py"
    source_file.write_text(
        """
import sys
sys.modules["PIL"] = None

from pypdf import PageObject
from pypdf._page import pil_not_imported

print(pil_not_imported)
"""
    )

    result = subprocess.run(  # noqa: S603  # We have the control here.
        [sys.executable, source_file],
        capture_output=True,
        env=get_subprocess_environment(),
    )
    assert result.returncode == 0
    assert result.stdout.replace(b"\r\n", b"\n") == b"True\n"
    assert result.stderr == b""


@pytest.mark.enable_socket
def test_replace_contents__null_object_cloning_error():
    url = "https://github.com/user-attachments/files/25240822/ML-4.30.24.pdf"
    name = "issue3632.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    writer = PdfWriter()

    for page in reader.pages:
        new_page = writer.add_page(page)
        new_page.scale_by(1)

    page4_idnum = writer.pages[3].indirect_reference.idnum
    assert isinstance(writer.get_object(page4_idnum)["/Contents"], ContentStream)
    assert isinstance(writer.get_object(page4_idnum + 1), NullObject)

    data = BytesIO()
    writer.write(data)

    reader = PdfReader(data)
    assert len(reader.pages) == 10


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        pytest.param(NumberObject(1), "got 1", id="number"),
        pytest.param(TextStringObject("x"), "got x", id="string"),
        pytest.param(DictionaryObject(), "got {}", id="dictionary"),
    ],
)
def test_get_rectangle__value_is_not_an_array(value, expected):
    """A page box that is not an array raised a TypeError from len()."""
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.pages[0][NameObject("/MediaBox")] = value
    stream = BytesIO()
    writer.write(stream)
    stream.seek(0)

    with pytest.raises(
        TypeError, match=f"Expected an array of four values for /MediaBox, {expected}"
    ):
        _ = PdfReader(stream).pages[0].mediabox


def test_get_rectangle__indirect_box_on_a_writer_page():
    """An indirect page box on a writer page can be read and scaled."""
    writer = PdfWriter()
    page = writer.add_blank_page(width=100, height=200)
    page[NameObject("/MediaBox")] = writer._add_object(RectangleObject([0, 0, 100, 200]))
    stream = BytesIO()
    writer.write(stream)
    stream.seek(0)

    writer = PdfWriter()
    writer.append(PdfReader(stream))
    page = writer.pages[0]
    assert page.mediabox == RectangleObject([0, 0, 100, 200])

    page.scale_by(0.5)
    assert page.mediabox == RectangleObject([0, 0, 50, 100])


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        pytest.param(NumberObject(4), "Annotations are not an array: 4", id="number"),
        pytest.param(TextStringObject("x"), "Annotations are not an array: x", id="string"),
        pytest.param(DictionaryObject(), "Annotations are not an array: {}", id="dictionary"),
    ],
)
def test_annotations__is_not_an_array(caplog, value, expected):
    """An /Annots entry that is not an array raised a TypeError when iterated."""
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.pages[0][NameObject("/Annots")] = value
    stream = BytesIO()
    writer.write(stream)
    stream.seek(0)

    assert PdfReader(stream).pages[0].annotations is None
    assert expected in caplog.text


def test_get_rectangle__fallback_skips_null_entries():
    """A "/CropBox null" entry must not stop the fallback chain of the other boxes."""
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=200)
    writer.pages[0][NameObject("/CropBox")] = NullObject()
    stream = BytesIO()
    writer.write(stream)
    stream.seek(0)

    # Read the dependent boxes first: reading the crop box resolves and stores
    # the fallback value, which used to hide the null entry.
    page = PdfReader(stream).pages[0]
    assert page.trimbox == RectangleObject([0, 0, 100, 200])
    assert page.artbox == RectangleObject([0, 0, 100, 200])
    assert page.bleedbox == RectangleObject([0, 0, 100, 200])
    # The crop box itself resolves to the media box as well.
    assert page.cropbox == RectangleObject([0, 0, 100, 200])


def test_get_rectangle__fallback_skips_indirect_null_entry():
    """An indirect null page box is treated like a direct null entry."""
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=200)
    null_reference = writer._add_object(NullObject())
    writer.pages[0][NameObject("/CropBox")] = null_reference
    stream = BytesIO()
    writer.write(stream)
    stream.seek(0)

    assert PdfReader(stream).pages[0].trimbox == RectangleObject([0, 0, 100, 200])


def test_scale_by__with_null_crop_box():
    """scale_by() reads every box, so a null /CropBox used to break it."""
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=200)
    writer.pages[0][NameObject("/CropBox")] = NullObject()
    stream = BytesIO()
    writer.write(stream)
    stream.seek(0)

    writer = PdfWriter()
    page = writer.add_page(PdfReader(stream).pages[0])
    page.scale_by(0.5)
    assert page.mediabox == RectangleObject([0, 0, 50, 100])


def test_get_rectangle__size_handling(caplog):
    """
    See issue #2991 and related ones. We would previously generate invalid page boxes when they
    were part of the `/Pages` instead of the `/Page` due to re-using the same target object,
    while appending to the existing "full" object. To keep compatibility with our old code,
    allow these boxes to have more than four entries.
    """
    reader = PdfReader(RESOURCE_ROOT / "crazyones.pdf")
    page = reader.pages[0]
    assert page.mediabox == RectangleObject((0, 0, 612, 792))
    assert caplog.messages == []

    reader = PdfReader(RESOURCE_ROOT / "crazyones.pdf")
    page = reader.pages[0]
    page[NameObject("/MediaBox")] = ArrayObject([0, 0, 13, 37, 0, 0, 13, 37])
    assert page.mediabox == RectangleObject((0, 0, 13, 37))
    assert "Expected four values, got 8: [0, 0, 13, 37, 0, 0, 13, 37]\n" in caplog.text

    reader = PdfReader(RESOURCE_ROOT / "crazyones.pdf")
    page = reader.pages[0]
    page[NameObject("/MediaBox")] = ArrayObject([0, 0, 13])
    with pytest.raises(
        ValueError, match=r"Expected four values for /MediaBox, got 3: \[0, 0, 13\]"
    ):
        _ = page.mediabox


@pytest.mark.parametrize(
    ("box", "pdf_name"),
    [
        ("mediabox", "/MediaBox"),
        ("cropbox", "/CropBox"),
        ("trimbox", "/TrimBox"),
        ("artbox", "/ArtBox"),
        ("bleedbox", "/BleedBox"),
    ],
)
@pytest.mark.parametrize("values", [[0, 0], [0, 0, 13]])
def test_box_setter_rejects_too_few_values(box, pdf_name, values):
    """
    The getter cannot build a rectangle from fewer than four values, so writing
    them through the property would produce a box that cannot be read back.
    """
    writer = PdfWriter()
    writer.add_blank_page(100, 100)
    page = writer.pages[0]
    with pytest.raises(
        ValueError, match=f"Expected four values for {pdf_name}, got {len(values)}"
    ):
        setattr(page, box, ArrayObject(values))


@pytest.mark.parametrize("box", ["mediabox", "cropbox"])
def test_box_setter_allows_extra_values(box):
    """More than four entries stays accepted, matching what the getter tolerates."""
    writer = PdfWriter()
    writer.add_blank_page(100, 100)
    page = writer.pages[0]
    setattr(page, box, ArrayObject([0, 0, 13, 37, 0, 0]))
    assert getattr(page, box) == RectangleObject((0, 0, 13, 37))


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        pytest.param(NumberObject(1), "Page resources are not a dictionary: 1", id="number"),
        pytest.param(TextStringObject("x"), "Page resources are not a dictionary: x", id="string"),
        pytest.param(ArrayObject(), "Page resources are not a dictionary: []", id="array"),
    ],
)
def test_extract_text__resources_not_a_dictionary(caplog, value, expected):
    """A /Resources entry that is not a dictionary raised a TypeError on the /Font lookup."""
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.pages[0][NameObject("/Resources")] = value
    stream = BytesIO()
    writer.write(stream)
    stream.seek(0)

    assert PdfReader(stream).pages[0].extract_text() == ""
    assert expected in caplog.text


def test_extract_text__resources_is_null(caplog):
    """A null /Resources is missing rather than malformed: no text, no warning."""
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.pages[0][NameObject("/Resources")] = NullObject()
    stream = BytesIO()
    writer.write(stream)
    stream.seek(0)

    assert PdfReader(stream).pages[0].extract_text() == ""
    assert caplog.text == ""


@pytest.mark.parametrize("extraction_mode", ["plain", "layout"])
@pytest.mark.parametrize(
    ("value", "expected"),
    [
        pytest.param(NumberObject(1), "Font resources are not a dictionary: 1", id="number"),
        pytest.param(TextStringObject("x"), "Font resources are not a dictionary: x", id="string"),
        pytest.param(ArrayObject(), "Font resources are not a dictionary: []", id="array"),
    ],
)
def test_extract_text__font_resources_not_a_dictionary(caplog, value, expected, extraction_mode):
    """A /Font entry that is not a dictionary is malformed: no text, and a warning."""
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.pages[0].replace_contents(ContentStream(None, writer))
    writer.pages[0][NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): value})
    stream = BytesIO()
    writer.write(stream)
    stream.seek(0)

    assert PdfReader(stream).pages[0].extract_text(extraction_mode=extraction_mode) == ""
    assert expected in caplog.text


@pytest.mark.parametrize("extraction_mode", ["plain", "layout"])
def test_extract_text__font_resources_is_null(caplog, extraction_mode):
    """A null /Font is missing rather than malformed: no text, no warning."""
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.pages[0].replace_contents(ContentStream(None, writer))
    writer.pages[0][NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): NullObject()})
    stream = BytesIO()
    writer.write(stream)
    stream.seek(0)

    assert PdfReader(stream).pages[0].extract_text(extraction_mode=extraction_mode) == ""
    assert caplog.text == ""


def test_extract_text__resources_is_a_dictionary():
    """The regular path: a proper /Resources still yields its text."""
    reader = PdfReader(RESOURCE_ROOT / "crazyones.pdf")
    page = reader.pages[0]

    assert isinstance(page["/Resources"].get_object(), DictionaryObject)
    assert "crazy ones" in page.extract_text()


@pytest.mark.parametrize(
    "resources",
    [
        # /Resources present but ColorSpace entry missing for the custom name
        pytest.param(
            DictionaryObject({NameObject("/ColorSpace"): DictionaryObject({})}),
            id="with-resources-no-colorspace",
        ),
        # /Resources absent entirely
        pytest.param(None, id="without-resources"),
    ],
)
def test_translate_value_inline_image_colorspace_not_found(resources):
    """Raise PdfReadError when a custom NameObject ColorSpace can't be resolved."""
    page = PageObject()
    if resources is not None:
        page[NameObject("/Resources")] = resources
    custom_name = NameObject("/CustomCS")
    with pytest.raises(PdfReadError, match=r"^Cannot find resource entry .+ for .+$"):
        page._translate_value_inline_image("/CS", custom_name)


def test_content_stream_rename__device_color_space_abbreviation_in_inline_image_is_not_renamed() -> None:
    """
    Renaming a resource called /G does not change /CS /G in an inline image.

    In an inline image, /G always means DeviceGray and never refers to a
    resource in the ColorSpace subdictionary (ISO 32000-2:2020, 8.9.7, NOTE 3).
    Renaming it to /G-0 would leave the image with an unknown color space.
    """
    content = ContentStream(None, None)
    # The same name /G appears twice:
    # * "/G cs" is the control. The operand of cs is a resource in the
    #   ColorSpace subdictionary unless it is DeviceGray, DeviceRGB, DeviceCMYK
    #   or Pattern (8.6.8, Table 73), and the abbreviation G is only valid in
    #   inline images (8.9.7). So this /G is the resource and is renamed.
    # * In the inline image (BI ... ID ... EI), /G means DeviceGray and is kept.
    #   The image is 1x1 gray (8.9.7, Table 91 for the abbreviations): one byte
    #   of data, \x80.
    content.set_data(b"/G cs BI /W 1 /H 1 /CS /G /BPC 8 ID \x80 EI")
    rename = {NameObject("/G"): NameObject("/G-0")}

    renamed = PageObject._content_stream_rename(content, rename, None)

    (cs_operands, cs_operator), (image_operands, image_operator) = renamed.operations
    assert (cs_operands, cs_operator) == ([NameObject("/G-0")], b"cs")
    assert image_operator == b"INLINE IMAGE"
    assert image_operands["settings"]["/CS"] == "/G"
    assert image_operands["data"] == b"\x80"


@pytest.mark.parametrize("as_array", [True, False])
def test_scale__viewport_bounding_box(as_array: bool) -> None:
    """
    scale() scales the bounding box of a viewport together with the page.

    The /BBox of a viewport is given in default user space (ISO 32000-2:2020,
    12.9.1, Table 265), so it has to follow the page content. /VP has to be an
    array of viewport dictionaries (Table 31); a single dictionary is malformed,
    but is scaled as well.
    """
    page = PageObject.create_blank_page(None, 100, 100)
    viewport = DictionaryObject({NameObject("/BBox"): RectangleObject((0, 0, 10, 20))})
    page[NameObject("/VP")] = ArrayObject([viewport]) if as_array else viewport

    # Different factors for x and y, so swapped axes would be noticed.
    page.scale(2, 3)

    scaled_viewport = page["/VP"][0] if as_array else page["/VP"]
    assert scaled_viewport["/BBox"] == RectangleObject((0, 0, 20, 60))


def create_viewport(*box: float) -> DictionaryObject:
    return DictionaryObject({NameObject("/BBox"): RectangleObject(box)})


@pytest.mark.parametrize(
    ("viewports", "expected", "warns"),
    [
        pytest.param(lambda _writer: ArrayObject(), [], False, id="empty-array"),
        pytest.param(
            lambda writer: ArrayObject([writer._add_object(create_viewport(0, 0, 10, 20))]),
            [(0, 0, 20, 60)],
            False,
            id="indirect-viewport",
        ),
        pytest.param(
            lambda writer: writer._add_object(ArrayObject([create_viewport(0, 0, 10, 20)])),
            [(0, 0, 20, 60)],
            False,
            id="indirect-array",
        ),
        pytest.param(
            lambda writer: ArrayObject(
                [DictionaryObject({NameObject("/BBox"): writer._add_object(RectangleObject((0, 0, 10, 20)))})]
            ),
            [(0, 0, 20, 60)],
            False,
            id="indirect-bbox",
        ),
        pytest.param(
            lambda _writer: ArrayObject([create_viewport(0, 0, 10, 20), create_viewport(5, 5, 15, 25)]),
            [(0, 0, 20, 60), (10, 15, 30, 75)],
            False,
            id="two-viewports",
        ),
        pytest.param(
            lambda _writer: ArrayObject([DictionaryObject(), create_viewport(0, 0, 10, 20)]),
            [(0, 0, 20, 60)],
            True,
            id="viewport-without-bbox",
        ),
        pytest.param(
            lambda _writer: ArrayObject(
                [DictionaryObject({NameObject("/BBox"): ArrayObject([NumberObject(1), NumberObject(2)])})]
            ),
            [(1, 2)],
            True,
            id="bbox-with-two-values",
        ),
        pytest.param(
            lambda _writer: ArrayObject([NullObject(), create_viewport(0, 0, 10, 20)]),
            [(0, 0, 20, 60)],
            True,
            id="null-viewport",
        ),
    ],
)
def test_scale__viewports(caplog, viewports, expected, warns) -> None:
    """
    scale() scales the /BBox of every viewport and leaves other viewports alone.

    Bluebeam Revu writes an empty /VP array on every page; the viewports of
    other writers are indirect objects, and a page can have several of them.
    """
    writer = PdfWriter()
    page = writer.add_blank_page(100, 100)
    page[NameObject("/VP")] = viewports(writer)

    page.scale(2, 3)

    boxes = [
        tuple(entry.get_object()["/BBox"])
        for entry in page["/VP"]
        if isinstance(entry.get_object(), DictionaryObject) and "/BBox" in entry.get_object()
    ]
    assert boxes == expected
    assert ("Not scaling the viewport without a valid /BBox" in caplog.text) is warns


@pytest.mark.enable_socket
def test_scale__page_with_empty_viewport_array() -> None:
    """A plan set page with /VP [] (see #2958) can be scaled."""
    url = "https://github.com/user-attachments/files/17822279/C0.00.-.COVER.SHEET.pdf"
    name = "iss2958.pdf"
    page = PdfWriter(clone_from=BytesIO(get_data_from_url(url=url, name=name))).pages[0]
    assert page["/VP"] == []
    width = page.mediabox.width

    page.scale_by(0.5)

    assert page.mediabox.width == width / 2
    assert page["/VP"] == []


def test_extract_text__visitor_receives_text_without_end_operator() -> None:
    """
    visitor_text receives the text of a text object that is not closed.

    A text object ends with ET (ISO 32000-2:2020, 9.4.1). Without it, the text
    is still pending when the content stream ends, and has to be passed to the
    visitor then.
    """
    from .test_text_extraction import _page_with_helvetica  # noqa: PLC0415

    # A text object with BT, but without ET.
    page = PdfReader(_page_with_helvetica(b"BT /F1 12 Tf (Hello) Tj")).pages[0]
    parts = []
    assert page.extract_text(visitor_text=lambda text, *_: parts.append(text)) == "Hello"
    assert "".join(parts) == "Hello"
    assert parts[-1] == "Hello"


def test_merge_page__target_with_non_array_annotations(caplog) -> None:
    """
    merge_page() replaces an /Annots entry of the target page that is not an
    array, and reports it, so the annotations of the merged page are kept.
    """
    source = PdfWriter()
    source.add_blank_page(100, 100)
    source.add_annotation(0, Polygon(vertices=[(10, 10), (20, 10), (20, 20)]))
    writer = PdfWriter()
    target = writer.add_blank_page(100, 100)
    target[NameObject("/Annots")] = NumberObject(4)

    target.merge_page(source.pages[0])

    assert "Annotations are not an array: 4" in caplog.text
    output = BytesIO()
    writer.write(output)
    annotations = PdfReader(output).pages[0]["/Annots"]
    assert len(annotations) == 1
    assert annotations[0].get_object()["/Subtype"] == "/Polygon"


def test_merge_page__target_with_null_annotations(caplog) -> None:
    """
    merge_page() adds the annotations of the merged page to a target page with
    /Annots null.

    A null value is the same as a missing entry (ISO 32000-2:2020, 7.3.9), so
    the target page has no annotations yet (/Annots, Table 31). After the merge,
    it has an /Annots array with the merged annotation.
    """
    source = PdfWriter()
    source.add_blank_page(100, 100)
    # ISO 32000-2:2020, Table 182: the four vertices in counterclockwise order.
    quad_points = ArrayObject(FloatObject(value) for value in (10, 10, 20, 10, 20, 20, 10, 20))
    source.add_annotation(0, Highlight(rect=(10, 10, 20, 20), quad_points=quad_points))
    # Write and read the source, so the annotation is a plain dictionary
    # rather than the Highlight instance.
    source_data = BytesIO()
    source.write(source_data)
    writer = PdfWriter()
    target = writer.add_blank_page(100, 100)
    target[NameObject("/Annots")] = NullObject()

    target.merge_page(PdfReader(source_data).pages[0])

    assert "Annotations are not an array" not in caplog.text

    assert len(target["/Annots"]) == 1


def test_merge_page__annotation_added_by_writer() -> None:
    """
    merge_page() copies an annotation that was added with
    PdfWriter.add_annotation() and not yet written.

    The writer keeps the Highlight object itself, so it is cloned directly
    rather than read back as a plain dictionary first.
    """
    source = PdfWriter()
    source.add_blank_page(100, 100)
    # ISO 32000-2:2020, Table 182: the four vertices in counterclockwise order.
    quad_points = ArrayObject(FloatObject(value) for value in (10, 10, 20, 10, 20, 20, 10, 20))
    source.add_annotation(0, Highlight(rect=(10, 10, 20, 20), quad_points=quad_points))
    target = PdfWriter().add_blank_page(100, 100)

    target.merge_page(source.pages[0])

    assert len(target["/Annots"]) == 1


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        pytest.param(NumberObject(1), "Resources are not a dictionary: 1", id="number"),
        pytest.param(ArrayObject(), "Resources are not a dictionary: []", id="array"),
        pytest.param(
            TextStringObject("x"), "Resources are not a dictionary: x", id="string"
        ),
    ],
)
def test_get_fonts__resources_are_not_a_dictionary(caplog, value, expected):
    """Resources which are not a dictionary yield no fonts and a warning."""
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.pages[0][NameObject("/Resources")] = value
    stream = BytesIO()
    writer.write(stream)
    stream.seek(0)

    embedded, unembedded = PdfReader(stream).pages[0]._get_fonts()

    assert embedded == set()
    assert unembedded == set()
    assert expected in caplog.text


def test_get_fonts__resources_are_null(caplog):
    """Null /Resources yields no fonts and no warning."""
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.pages[0][NameObject("/Resources")] = NullObject()
    stream = BytesIO()
    writer.write(stream)
    stream.seek(0)

    embedded, unembedded = PdfReader(stream).pages[0]._get_fonts()

    assert embedded == set()
    assert unembedded == set()
    assert "Resources are not a dictionary" not in caplog.text


def _get_kid_widths(node: DictionaryObject) -> list[int]:
    widths = []
    for kid in cast(ArrayObject, node["/Kids"]):
        kid = cast(DictionaryObject, kid.get_object())
        if kid["/Type"] == "/Pages":
            widths.extend(_get_kid_widths(kid))
        else:
            widths.append(int(kid["/MediaBox"][2]))
    return widths


def _create_nested_reader(mutate: Callable[[DictionaryObject, DictionaryObject], None]) -> PdfReader:
    """Pages C, A, B: the root's /Kids are page C and a /Pages node holding A and B."""
    writer = PdfWriter()
    for width in (100, 200, 300):
        writer.add_blank_page(width, 10)
    root = cast(DictionaryObject, writer.root_object["/Pages"].get_object())
    a, b, c = cast(ArrayObject, root["/Kids"])
    child = writer._add_object(DictionaryObject({
        NameObject("/Type"): NameObject("/Pages"),
        NameObject("/Kids"): ArrayObject([a, b]),
        NameObject("/Count"): NumberObject(2),
        NameObject("/Parent"): root.indirect_reference,
    }))
    a.get_object()[NameObject("/Parent")] = child
    b.get_object()[NameObject("/Parent")] = child
    root[NameObject("/Kids")] = ArrayObject([c, child])
    mutate(root, cast(DictionaryObject, child.get_object()))
    stream = BytesIO()
    writer.write(stream)
    return PdfReader(stream)


def test_delete_page__inconsistent_count_falls_back_to_search():
    def set_bogus_count_on_page_c(root: DictionaryObject, child: DictionaryObject) -> None:
        root["/Kids"][0].get_object()[NameObject("/Count")] = NumberObject(5)

    reader = _create_nested_reader(set_bogus_count_on_page_c)

    del reader.pages[2]

    assert _get_kid_widths(reader.trailer["/Root"]["/Pages"].get_object()) == [300, 100]


@pytest.mark.parametrize("broken", ["missing", "without-kids", "not-listing-the-node"])
def test_delete_page__broken_grandparent_falls_back_to_search(broken):
    """
    Deleting a page from a nested tree works.

    Even when the root page tree node has an invalid /Parent.
    """
    def break_root_parent(root: DictionaryObject, child: DictionaryObject) -> None:
        writer = root.indirect_reference.pdf
        parent = {
            "missing": IndirectObject(999, 0, writer),
            "without-kids": writer._add_object(DictionaryObject()),
            "not-listing-the-node": writer._add_object(
                DictionaryObject({NameObject("/Kids"): ArrayObject([root["/Kids"][0]])})
            ),
        }[broken]
        root[NameObject("/Parent")] = parent

    reader = _create_nested_reader(break_root_parent)

    del reader.pages[1]

    assert _get_kid_widths(reader.trailer["/Root"]["/Pages"].get_object()) == [300, 200]


def test_delete_page__parent_cycle_falls_back_to_search():
    """
    Deleting a page removes only that page.

    Even when /Parent entries form a cycle.
    """
    def set_root_parent_to_child(root: DictionaryObject, child: DictionaryObject) -> None:
        root[NameObject("/Parent")] = child.indirect_reference

    reader = _create_nested_reader(set_root_parent_to_child)

    del reader.pages[1]

    assert _get_kid_widths(reader.trailer["/Root"]["/Pages"].get_object()) == [300, 200]


@pytest.mark.parametrize(
    ("root_kids", "child_kids", "index", "expected"),
    [
        pytest.param("ABA", "", 2, [100, 200], id="flat"),
        pytest.param("C", "ABA", 3, [300, 100, 200], id="nested"),
        pytest.param("CD", "AABA", 3, [300, 400, 100, 200, 100], id="nested-index-matches-other-reference"),
    ],
)
def test_delete_page__page_referenced_twice(root_kids, child_kids, index, expected):
    """Deleting one of two references to the same page removes that reference."""
    writer = PdfWriter()
    for width in (100, 200, 300, 400):
        writer.add_blank_page(width, 10)
    root = cast(DictionaryObject, writer.root_object["/Pages"].get_object())
    refs = dict(zip("ABCD", cast(ArrayObject, root["/Kids"]), strict=True))
    kids = ArrayObject([refs[name] for name in root_kids])
    if child_kids:
        child = writer._add_object(DictionaryObject({
            NameObject("/Type"): NameObject("/Pages"),
            NameObject("/Kids"): ArrayObject([refs[name] for name in child_kids]),
            NameObject("/Count"): NumberObject(len(child_kids)),
            NameObject("/Parent"): root.indirect_reference,
        }))
        for name in set(child_kids):
            refs[name].get_object()[NameObject("/Parent")] = child
        kids.append(child)
    root[NameObject("/Kids")] = kids
    root[NameObject("/Count")] = NumberObject(len(root_kids) + len(child_kids))
    stream = BytesIO()
    writer.write(stream)
    reader = PdfReader(stream)

    del reader.pages[index]

    assert [int(page.mediabox.width) for page in reader.pages] == expected
    assert _get_kid_widths(reader.trailer["/Root"]["/Pages"].get_object()) == expected


@pytest.mark.parametrize(
    "sibling",
    [
        pytest.param("indirect-count", id="count-is-indirect-reference"),
        pytest.param("name-count", id="count-is-a-name"),
        pytest.param("fractional-count", id="count-is-fractional"),
        pytest.param("missing", id="sibling-is-missing"),
    ],
)
def test_delete_page__unusual_sibling_before_parent(sibling):
    """Deleting a page works when a node before its parent has an unusual or missing /Count."""
    writer = PdfWriter()
    for width in (100, 200, 300):
        writer.add_blank_page(width, 10)
    root = cast(DictionaryObject, writer.root_object["/Pages"].get_object())
    a, b, c = cast(ArrayObject, root["/Kids"])
    child = writer._add_object(DictionaryObject({
        NameObject("/Type"): NameObject("/Pages"),
        NameObject("/Kids"): ArrayObject([a, b]),
        NameObject("/Count"): NumberObject(2),
        NameObject("/Parent"): root.indirect_reference,
    }))
    a.get_object()[NameObject("/Parent")] = child
    b.get_object()[NameObject("/Parent")] = child
    if sibling == "missing":
        kids = ArrayObject([IndirectObject(999, 0, writer), c, child])
    else:
        count = {
            "indirect-count": writer._add_object(NumberObject(1)),
            "name-count": NameObject("/One"),
            "fractional-count": FloatObject(1.5),
        }[sibling]
        node = writer._add_object(DictionaryObject({
            NameObject("/Type"): NameObject("/Pages"),
            NameObject("/Kids"): ArrayObject([c]),
            NameObject("/Count"): count,
            NameObject("/Parent"): root.indirect_reference,
        }))
        c.get_object()[NameObject("/Parent")] = node
        kids = ArrayObject([node, child])
    root[NameObject("/Kids")] = kids
    stream = BytesIO()
    writer.write(stream)
    reader = PdfReader(stream)

    del reader.pages[2]

    assert [int(page.mediabox.width) for page in reader.pages] == [300, 100]


def test_add_transformation__content_is_not_parsed():
    """The transformation is put in front of the content, which is neither parsed nor written again."""
    writer = PdfWriter()
    page = writer.add_blank_page(100, 100)
    content = DecodedStreamObject()
    content.set_data(b"BT  /F1 12 Tf   (a)Tj ET")
    page[NameObject("/Contents")] = writer._add_object(content)

    with mock.patch.object(ContentStream, "_parse_content_stream", side_effect=AssertionError("parsed")):
        page.add_transformation((2, 0, 0, 2, 5, 6))

    assert page.get_contents().get_data() == b"q\n2 0.0 0.0 2 5 6 cm\nBT  /F1 12 Tf   (a)Tj ET\nQ\n"


def test_add_transformation__parsed_content():
    """A content stream whose operations were parsed gets the transformation as an operation."""
    stream = ContentStream(None, None)
    stream.set_data(b"0 0 10 10 re f")
    assert stream.operations

    result = PageObject._add_transformation_matrix(stream, None, (1, 0, 0, 1, 3, 4))

    assert result is stream
    operands, operator = result.operations[0]
    assert operator == b"cm"
    assert [float(operand) for operand in operands] == [1, 0, 0, 1, 3, 4]
    assert result.operations[1][1] == b"re"
