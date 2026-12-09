"""Test merging PDF functionality."""
from io import BytesIO
from pathlib import Path

import pytest

import pypdf
from pypdf import PdfReader, PdfWriter
from pypdf.generic import ArrayObject, Destination, DictionaryObject, Fit, NameObject, NullObject, TextStringObject

from . import RESOURCE_ROOT, get_data_from_url
from .test_encryption import HAS_AES


def merger_operate(merger):
    pdf_path = RESOURCE_ROOT / "crazyones.pdf"
    outline = RESOURCE_ROOT / "pdflatex-outline.pdf"
    pdf_forms = RESOURCE_ROOT / "pdflatex-forms.pdf"
    pdf_pw = RESOURCE_ROOT / "libreoffice-writer-password.pdf"

    merger.append(pdf_path)
    merger.append(outline)
    merger.append(pdf_path, pages=pypdf.pagerange.PageRange(slice(0, 0)))
    merger.append(pdf_forms)
    merger.merge(0, pdf_path, import_outline=False)
    with open(pdf_path, "rb") as fp:
        data = fp.read()
    with pytest.raises(NotImplementedError) as exc:
        merger.append(data)
    assert exc.value.args[0].startswith(
        "Merging requires an object that PdfReader can parse. "
        "Typically, that is a Path"
    )

    # Merging an encrypted file
    reader = pypdf.PdfReader(pdf_pw)
    reader.decrypt("openpassword")
    merger.append(reader)

    # PdfReader object:
    r = pypdf.PdfReader(pdf_path)
    merger.append(r, outline_item="foo", pages=list(range(len(r.pages))))

    # File handle
    with open(pdf_path, "rb") as fh:
        merger.append(fh)

    # to force to build outlines and ensure the add_outline_item is
    # at end of the list
    merger.write(BytesIO())
    outline_item = merger.add_outline_item(title="An outline item", page_number=0)
    oi2 = merger.add_outline_item(
        title="deeper", page_number=0, parent=outline_item, italic=True, bold=True
    )
    merger.add_outline_item(
        title="Let's see",
        page_number=2,
        parent=oi2,
        color=(255, 255, 0),
        bold=True,
        italic=True,
        fit=Fit.fit_box_vertically(left=12),
    )
    merger.add_outline_item(
        title="The XYZ fit",
        page_number=0,
        parent=outline_item,
        color=(255, 0, 15),
        bold=True,
        italic=True,
        fit=Fit.xyz(left=10, top=20, zoom=3),
    )
    merger.add_outline_item(
        title="The FitH fit",
        page_number=0,
        parent=outline_item,
        color=(255, 0, 15),
        bold=True,
        italic=True,
        fit=Fit.fit_horizontally(top=10),
    )
    merger.add_outline_item(
        title="The FitV fit",
        page_number=0,
        parent=outline_item,
        color=(255, 0, 15),
        bold=True,
        italic=True,
        fit=Fit.fit_vertically(left=10),
    )
    merger.add_outline_item(
        title="The FitR fit",
        page_number=0,
        parent=outline_item,
        color=(255, 0, 15),
        bold=True,
        italic=True,
        fit=Fit.fit_rectangle(left=10, bottom=20, right=30, top=40),
    )
    merger.add_outline_item(
        title="The FitB fit",
        page_number=0,
        parent=outline_item,
        color=(255, 0, 15),
        bold=True,
        italic=True,
        fit=Fit.fit_box(),
    )
    merger.add_outline_item(
        title="The FitBH fit",
        page_number=0,
        parent=outline_item,
        color=(255, 0, 15),
        bold=True,
        italic=True,
        fit=Fit.fit_box_horizontally(top=10),
    )
    merger.add_outline_item(
        title="The FitBV fit",
        page_number=0,
        parent=outline_item,
        color=(255, 0, 15),
        bold=True,
        italic=True,
        fit=Fit.fit_box_vertically(left=10),
    )

    found_oi = merger.find_outline_item("nothing here")
    assert found_oi is None

    found_oi = merger.find_outline_item("foo")
    assert found_oi == [9]

    merger.add_metadata({"/Author": "Martin Thoma"})
    merger.add_named_destination("/Title", 0)
    merger.set_page_layout("/SinglePage")
    merger.page_mode = "/UseThumbs"


def check_outline(tmp_path):
    # Check if outline is correct
    reader = pypdf.PdfReader(tmp_path)
    assert [el.title for el in reader.outline if isinstance(el, Destination)] == [
        "Foo",
        "Bar",
        "Baz",
        "Foo",
        "Bar",
        "Baz",
        "Foo",
        "Bar",
        "Baz",
        "foo",
        "An outline item",  # this has been moved to end normal???
    ]

    # TODO: There seem to be no destinations for those links?


tmp_filename = "dont_commit_merged.pdf"


def test_merger_operations_by_traditional_usage_with_writer(tmp_path):
    # Arrange
    merger = PdfWriter()
    merger_operate(merger)
    path = tmp_path / tmp_filename

    # Act
    merger.write(path)
    merger.close()
    # Assert
    check_outline(path)


def test_merger_operations_by_semi_traditional_usage_with_writer(tmp_path):
    path = tmp_path / tmp_filename

    with PdfWriter() as merger:
        merger_operate(merger)
        merger.write(path)  # Act

    # Assert
    assert Path(path).is_file()
    check_outline(path)


def test_merger_operation_by_new_usage_with_writer(tmp_path):
    path = tmp_path / tmp_filename
    with PdfWriter(fileobj=path) as merger:
        merger_operate(merger)

    # Assert
    assert Path(path).is_file()
    check_outline(path)


def test_merge_page_exception_with_writer():
    merger = pypdf.PdfWriter()
    pdf_path = RESOURCE_ROOT / "crazyones.pdf"
    with pytest.raises(TypeError) as exc:
        merger.merge(0, pdf_path, pages="a:b")
    assert (
        exc.value.args[0]
        == '"pages" must be a tuple of (start, stop[, step]) or a list'
    )
    merger.close()


def test_merge_page_tuple_with_writer():
    merger = pypdf.PdfWriter()
    pdf_path = RESOURCE_ROOT / "crazyones.pdf"
    merger.merge(0, pdf_path, pages=(0, 1))
    merger.close()


def test_merge_write_closed_fh_with_writer(pdf_file_path):
    merger = pypdf.PdfWriter()
    pdf_path = RESOURCE_ROOT / "crazyones.pdf"
    merger.append(pdf_path)

    merger.close()
    merger.write(pdf_file_path)
    merger.add_metadata({"author": "Martin Thoma"})
    merger.set_page_layout("/SinglePage")
    merger.page_mode = "/UseNone"
    merger.add_outline_item(title="An outline item", page_number=0)


@pytest.mark.enable_socket
def test_trim_outline_list_with_writer(pdf_file_path):
    url = "https://github.com/user-attachments/files/18381771/tika-995175.pdf"
    name = "tika-995175.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    merger = PdfWriter()
    merger.append(reader)
    merger.add_outline_item_dict(merger.outline[0])
    merger.write(pdf_file_path)
    merger.close()


@pytest.mark.enable_socket
def test_zoom_with_writer(pdf_file_path):
    url = "https://github.com/user-attachments/files/18381769/tika-994759.pdf"
    name = "tika-994759.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    merger = PdfWriter()
    merger.append(reader)
    merger.write(pdf_file_path)
    merger.close()


@pytest.mark.enable_socket
@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_zoom_xyz_no_left_with_add_page(pdf_file_path):
    url = "https://github.com/user-attachments/files/18381704/tika-933322.pdf"
    name = "tika-933322.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    merger = PdfWriter()
    for p in reader.pages:
        merger.add_page(p)
    merger.write(pdf_file_path)
    merger.close()


@pytest.mark.enable_socket
def test_zoom_xyz_no_left_with_writer(pdf_file_path):
    url = "https://github.com/user-attachments/files/18381704/tika-933322.pdf"
    name = "tika-933322.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    merger = PdfWriter()
    merger.append(reader)
    merger.write(pdf_file_path)
    merger.close()


@pytest.mark.enable_socket
@pytest.mark.slow
def test_outline_item_with_writer(pdf_file_path):
    url = "https://github.com/user-attachments/files/18381773/tika-997511.pdf"
    name = "tika-997511.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    merger = PdfWriter()
    merger.append(reader)
    merger.write(pdf_file_path)
    merger.close()


@pytest.mark.enable_socket
@pytest.mark.slow
def test_trim_outline_with_writer(pdf_file_path):
    url = "https://github.com/user-attachments/files/18381759/tika-982336.pdf"
    name = "tika-982336.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    merger = PdfWriter()
    merger.append(reader)
    merger.write(pdf_file_path)
    merger.close()


@pytest.mark.enable_socket
@pytest.mark.slow
def test1_with_writer(pdf_file_path):
    url = "https://github.com/user-attachments/files/18381696/tika-923621.pdf"
    name = "tika-923621.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    merger = PdfWriter()
    merger.append(reader)
    merger.write(pdf_file_path)
    merger.close()


@pytest.mark.enable_socket
@pytest.mark.slow
def test_sweep_recursion1_with_writer(pdf_file_path):
    # TODO: This test looks like an infinite loop.
    url = "https://github.com/user-attachments/files/18381697/tika-924546.pdf"
    name = "tika-924546.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    merger = PdfWriter()
    merger.append(reader)
    merger.write(pdf_file_path)
    merger.close()

    reader2 = PdfReader(pdf_file_path)
    reader2.pages


@pytest.mark.enable_socket
@pytest.mark.slow
@pytest.mark.parametrize(
    ("url", "name"),
    [
        (
            # TODO: This test looks like an infinite loop.
            "https://github.com/user-attachments/files/18381700/tika-924794.pdf",
            "tika-924794.pdf",
        ),
        (
            "https://github.com/user-attachments/files/18381697/tika-924546.pdf",
            "tika-924546.pdf",
        ),
    ],
)
def test_sweep_recursion2_with_writer(url, name, pdf_file_path):
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    merger = PdfWriter()
    merger.append(reader)
    merger.write(pdf_file_path)
    merger.close()

    reader2 = PdfReader(pdf_file_path)
    reader2.pages


@pytest.mark.enable_socket
def test_sweep_indirect_list_newobj_is_none_with_writer(caplog, pdf_file_path):
    url = "https://github.com/user-attachments/files/18381681/tika-906769.pdf"
    name = "tika-906769.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    merger = PdfWriter()
    merger.append(reader)
    merger.write(pdf_file_path)
    merger.close()
    # used to be: assert "Object 21 0 not defined." in caplog.text

    reader2 = PdfReader(pdf_file_path)
    reader2.pages


@pytest.mark.enable_socket
def test_iss1145_with_writer():
    # issue with FitH destination with null param
    url = "https://github.com/py-pdf/pypdf/files/9164743/file-0.pdf"
    name = "iss1145.pdf"
    merger = PdfWriter()
    merger.append(PdfReader(BytesIO(get_data_from_url(url=url, name=name))))
    merger.close()


@pytest.mark.enable_socket
def test_iss1344_with_writer(caplog):
    url = "https://github.com/py-pdf/pypdf/files/9549001/input.pdf"
    name = "iss1344.pdf"
    m = PdfWriter()
    m.append(PdfReader(BytesIO(get_data_from_url(url=url, name=name))))
    b = BytesIO()
    m.write(b)
    p = PdfReader(b).pages[0]
    assert "/DIJMAC+Arial Black" in p._debug_for_extract()
    assert "adresse où le malade peut être visité" in p.extract_text()


@pytest.mark.enable_socket
def test_articles_with_writer(caplog):
    url = "https://github.com/user-attachments/files/18381699/tika-924666.pdf"
    name = "924666.pdf"
    m = PdfWriter()
    m.append(PdfReader(BytesIO(get_data_from_url(url=url, name=name))), (2, 10))
    b = BytesIO()
    m.write(b)
    r = PdfReader(b)
    assert len(r.threads) == 4
    assert r.threads[0].get_object()["/F"]["/P"] == r.pages[0]


@pytest.mark.skipif(not HAS_AES, reason="No AES implementation")
@pytest.mark.enable_socket
def test_null_articles_with_writer():
    data = get_data_from_url(name="issue-3508.pdf")
    merger = PdfWriter()
    merger.append(BytesIO(data))
    assert len(merger.pages) == 98


def test_get_reference():
    writer = PdfWriter(RESOURCE_ROOT / "crazyones.pdf")
    assert writer.get_reference(writer.pages[0]) == writer.pages[0].indirect_reference


@pytest.mark.enable_socket
def test_direct_link_preserved(pdf_file_path):
    # this could be any PDF -- we don't care which
    reader = PdfReader(BytesIO(get_data_from_url(name="iss3268.pdf")))
    writer = PdfWriter(clone_from=reader)

    # this PDF has a direct link from p1 to p2
    merger = PdfReader(BytesIO(get_data_from_url(name="direct-link.pdf")))
    for p in merger.pages:
        writer.add_page(p)

    writer.write(pdf_file_path)

    check = PdfReader(pdf_file_path)
    page3 = check.pages[2]
    link = page3["/Annots"][0].get_object()
    assert link["/Subtype"] == "/Link"
    dest = link["/Dest"][0]  # indirect reference of page referred to

    page4 = check.flattened_pages[3]
    assert dest == page4.indirect_reference, "Link from page 3 to page 4 is broken"


@pytest.mark.enable_socket
def test_direct_link_preserved_reordering(pdf_file_path):
    # this could be any PDF -- we don't care which
    reader = PdfReader(BytesIO(get_data_from_url(name="iss3268.pdf")))
    writer = PdfWriter(clone_from=reader)

    # this PDF has a direct link from p1 to p2
    merger = PdfReader(BytesIO(get_data_from_url(name="direct-link.pdf")))
    for p in merger.pages:
        writer.add_page(p)

    # let's insert a page to mess up the page order
    writer.insert_page(reader.pages[0], 3)

    writer.write(pdf_file_path)

    check = PdfReader(pdf_file_path)
    page3 = check.pages[2]
    link = page3["/Annots"][0].get_object()
    assert link["/Subtype"] == "/Link"
    dest = link["/Dest"][0]  # indirect reference of page referred to

    page5 = check.flattened_pages[4]  # it moved one out
    assert dest == page5.indirect_reference, "Link from page 3 to page 5 is broken"


@pytest.mark.enable_socket
def test_direct_link_page_missing(pdf_file_path):
    # this could be any PDF -- we don't care which
    reader = PdfReader(BytesIO(get_data_from_url(name="iss3268.pdf")))
    writer = PdfWriter(clone_from=reader)

    # this PDF has a direct link from p1 to p2
    merger = PdfReader(BytesIO(get_data_from_url(name="direct-link.pdf")))
    writer.add_page(merger.pages[0])
    # but we're not adding page 2

    writer.write(pdf_file_path)  # verify nothing crashes


@pytest.mark.enable_socket
def test_named_reference_preserved(pdf_file_path):
    # this could be any PDF -- we don't care which
    reader = PdfReader(BytesIO(get_data_from_url(name="iss3268.pdf")))
    writer = PdfWriter(clone_from=reader)

    # this PDF has a named reference from from p3 to p5
    merger = PdfReader(BytesIO(get_data_from_url(name="named-reference.pdf")))
    for p in merger.pages:
        writer.add_page(p)

    writer.write(pdf_file_path)

    check = PdfReader(pdf_file_path)
    page5 = check.pages[4]
    page7 = check.flattened_pages[6]
    for link in page5["/Annots"]:
        action = link["/A"]
        assert action.get("/S") == "/GoTo"
        dest = str(action["/D"])
        assert dest in check.named_destinations
        pref = check.named_destinations[dest].page

        assert pref == page7.indirect_reference, "Link from page 5 to page 7 is broken"


@pytest.mark.enable_socket
def test_named_ref_to_page_that_is_gone(pdf_file_path):
    source = PdfReader(BytesIO(get_data_from_url(name="named-reference.pdf")))
    buf = BytesIO()
    tmp = PdfWriter()
    tmp.add_page(source.pages[2])  # we add only the page with the reference
    tmp.write(buf)

    source = PdfReader(buf)

    writer = PdfWriter()
    writer.add_page(source.pages[0])  # now references to non-existent page
    writer.write(pdf_file_path)  # don't crash


def test_merge__null_destination():
    """Tests for issue #3444."""
    writer = PdfWriter(clone_from=RESOURCE_ROOT / "crazyones.pdf")
    writer2 = PdfWriter(clone_from=RESOURCE_ROOT / "crazyones.pdf")

    annotation = DictionaryObject()
    annotation[NameObject("/Subtype")] = NameObject("/Link")
    a = DictionaryObject()
    annotation[NameObject("/A")] = a
    a[NameObject("/S")] = NameObject("/GoTo")

    target = NullObject()
    a[NameObject("/D")] = writer._add_object(target)

    annots = ArrayObject([annotation])
    page = writer2.pages[0]
    page[NameObject("/Annots")] = annots

    data = BytesIO()
    writer2.write(data)
    data.seek(0)

    writer.merge(position=1, fileobj=data)
    assert writer.pages[0].annotations is None


def test_merge_annotation_without_subtype():
    """Regression test for #3356."""
    src = PdfWriter()
    src.add_blank_page(width=612, height=792)
    annot = DictionaryObject()
    src.pages[0][NameObject("/Annots")] = ArrayObject([src._add_object(annot)])

    source = BytesIO()
    src.write(source)
    source.seek(0)

    writer = PdfWriter()
    writer.append(PdfReader(source), import_outline=False)

    merged = BytesIO()
    writer.write(merged)
    merged.seek(0)

    reread = PdfReader(merged)
    merged_annot = reread.pages[0]["/Annots"][0].get_object()
    assert "/Subtype" not in merged_annot


@pytest.mark.enable_socket
def test_append_page_with_non_terminal_fields():
    """
    This test is a regression test for issue #3736.
    Appending a single page must not pull in the other pages through fields
    sharing a non-terminal parent field.
    """
    reader = PdfReader(BytesIO(get_data_from_url(name="issue-3736.pdf")))
    writer = PdfWriter()
    writer.append(reader, pages=[0])

    output = BytesIO()
    writer.write(output)
    output.seek(0)

    # Only the appended page and its page tree may be written.
    page_types = [
        obj.get("/Type")
        for obj in writer._objects
        if isinstance(obj, DictionaryObject)
    ]
    assert page_types.count("/Page") == 1
    assert page_types.count("/Pages") == 1

    result = PdfReader(output)
    assert len(result.pages) == 1
    assert list(result.get_fields()) == [
        "common", "common.Text1", "common.Text2", "common.Button1"
    ]
    page_reference = result.pages[0].indirect_reference
    for annotation in result.pages[0]["/Annots"]:
        assert annotation.get_object().raw_get("/P") == page_reference

    # Appending the whole document keeps all fields in their original order.
    writer = PdfWriter()
    writer.append(reader)
    assert list(writer.get_fields()) == list(reader.get_fields())


def test_merge_widget_with_non_dictionary_parent():
    """
    A ``/Widget`` whose ``/Parent`` does not resolve to a dictionary must not
    abort the merge. The malformed reference is dropped and the widget itself
    is still carried over.
    """
    input_writer = PdfWriter()
    input_writer.add_blank_page(width=612, height=792)
    annotation = DictionaryObject()
    annotation[NameObject("/Subtype")] = NameObject("/Widget")
    # An indirect reference to something that is not a dictionary.
    annotation[NameObject("/Parent")] = input_writer._add_object(NullObject())
    input_writer.pages[0][NameObject("/Annots")] = ArrayObject([input_writer._add_object(annotation)])

    input_pdf = BytesIO()
    input_writer.write(input_pdf)
    input_pdf.seek(0)

    writer = PdfWriter()
    writer.append(PdfReader(input_pdf), import_outline=False)

    merged = BytesIO()
    writer.write(merged)
    merged.seek(0)

    reader = PdfReader(merged)
    assert len(reader.pages) == 1
    merged_annotation = reader.pages[0]["/Annots"][0].get_object()
    assert merged_annotation["/Subtype"] == "/Widget"
    assert "/Parent" not in merged_annotation


def test_merge_widget_with_cyclic_parent_chain():
    """
    A ``/Parent`` chain that loops back on itself must not hang the merge.
    Every field in the loop is cloned once and keeps its ``/Parent`` and ``/Kids``.
    """
    input_writer = PdfWriter()
    input_writer.add_blank_page(width=612, height=792)
    first_field = DictionaryObject({NameObject("/T"): TextStringObject("first")})
    second_field = DictionaryObject({NameObject("/T"): TextStringObject("second")})
    first_reference = input_writer._add_object(first_field)
    second_reference = input_writer._add_object(second_field)
    widget = DictionaryObject({
        NameObject("/Subtype"): NameObject("/Widget"),
        NameObject("/Parent"): first_reference,
    })
    widget_reference = input_writer._add_object(widget)
    first_field[NameObject("/Parent")] = second_reference
    first_field[NameObject("/Kids")] = ArrayObject([widget_reference])
    second_field[NameObject("/Parent")] = first_reference
    second_field[NameObject("/Kids")] = ArrayObject([first_reference])
    input_writer.pages[0][NameObject("/Annots")] = ArrayObject([widget_reference])

    input_pdf = BytesIO()
    input_writer.write(input_pdf)
    input_pdf.seek(0)

    writer = PdfWriter()
    writer.append(PdfReader(input_pdf), import_outline=False)

    merged_widget = writer.pages[0]["/Annots"][0].get_object()
    merged_first = merged_widget["/Parent"].get_object()
    merged_second = merged_first["/Parent"].get_object()
    assert merged_first["/T"] == "first"
    assert merged_second["/T"] == "second"
    assert merged_second.raw_get("/Parent") == merged_widget.raw_get("/Parent")
    assert merged_first["/Kids"] == [merged_widget.indirect_reference]
    assert merged_second["/Kids"] == [merged_widget.raw_get("/Parent")]
    fields = [obj for obj in writer._objects if isinstance(obj, DictionaryObject) and "/T" in obj]
    assert len(fields) == 2
