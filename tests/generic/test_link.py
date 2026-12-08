"""Test the pypdf.generic._link module."""
from collections.abc import Callable
from io import BytesIO
from unittest import mock

import pytest

from pypdf import PageObject, PdfReader, PdfWriter
from pypdf.generic import (
    ArrayObject,
    Destination,
    DictionaryObject,
    DirectReferenceLink,
    Fit,
    IndirectObject,
    NamedReferenceLink,
    NameObject,
    NullObject,
    NumberObject,
    TextStringObject,
    extract_links,
)
from tests import RESOURCE_ROOT, get_data_from_url


@pytest.mark.enable_socket
def test_extract_links__null_object_in_old_page() -> None:
    url = "https://github.com/user-attachments/files/25507697/sample.pdf"
    name = "issue3656.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))

    writer = PdfWriter()
    writer.append(reader)


def test_extract_links(caplog: pytest.LogCaptureFixture) -> None:
    page1 = PageObject()
    page2 = PageObject()

    # No annotations.
    assert extract_links(page1, page2) == []
    assert caplog.messages == []

    # Only old annotations.
    page1[NameObject("/Annots")] = NullObject()
    assert extract_links(page1, page2) == []
    assert caplog.messages == []
    caplog.clear()

    page1[NameObject("/Annots")] = ArrayObject([NullObject()])
    assert extract_links(page1, page2) == []
    assert caplog.messages == []
    caplog.clear()

    # Both old and new annotations.
    page2[NameObject("/Annots")] = ArrayObject([NullObject()])
    assert extract_links(page1, page2) == []
    assert caplog.messages == []  # Same size.
    caplog.clear()

    page2[NameObject("/Annots")] = NullObject()
    assert extract_links(page1, page2) == []
    assert caplog.messages == []
    caplog.clear()

    # Only new annotations.
    del page1[NameObject("/Annots")]
    page2[NameObject("/Annots")] = ArrayObject([NullObject()])
    assert extract_links(page1, page2) == []
    assert caplog.messages == []


def test_extract_links_ignores_non_link_annotation_offsets() -> None:
    old_page = PageObject()
    new_page = PageObject()

    old_link = DictionaryObject(
        {
            NameObject("/Subtype"): NameObject("/Link"),
            NameObject("/Dest"): ArrayObject([NumberObject(7)]),
        }
    )
    new_link = DictionaryObject(
        {
            NameObject("/Subtype"): NameObject("/Link"),
            NameObject("/Dest"): ArrayObject([NumberObject(11)]),
        }
    )

    old_page[NameObject("/Annots")] = ArrayObject([NullObject(), old_link])
    new_page[NameObject("/Annots")] = ArrayObject([new_link])

    links = extract_links(new_page, old_page)
    assert len(links) == 1
    assert isinstance(links[0][0], DirectReferenceLink)
    assert isinstance(links[0][1], DirectReferenceLink)


def test_extract_links_ignores_uri_annotation_offsets(caplog: pytest.LogCaptureFixture) -> None:
    old_page = PageObject()
    new_page = PageObject()

    goto_link = DictionaryObject(
        {
            NameObject("/Subtype"): NameObject("/Link"),
            NameObject("/Dest"): ArrayObject([NumberObject(7)]),
        }
    )
    uri_link = DictionaryObject(
        {
            NameObject("/Subtype"): NameObject("/Link"),
            NameObject("/A"): DictionaryObject(
                {
                    NameObject("/S"): NameObject("/URI"),
                    NameObject("/URI"): NameObject("https://example.com"),
                }
            ),
        }
    )

    old_page[NameObject("/Annots")] = ArrayObject([goto_link])
    new_page[NameObject("/Annots")] = ArrayObject([uri_link, goto_link])

    links = extract_links(new_page, old_page)

    assert len(links) == 1
    assert isinstance(links[0][0], DirectReferenceLink)
    assert isinstance(links[0][1], DirectReferenceLink)
    assert caplog.messages == []


def test_extract_links_warns_when_internal_links_are_missing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    old_page = PageObject()
    new_page = PageObject()
    old_page[NameObject("/Annots")] = ArrayObject([
        DictionaryObject({
            NameObject("/Subtype"): NameObject("/Link"),
            NameObject("/Dest"): ArrayObject([NumberObject(7)]),
        })
    ])

    assert extract_links(new_page, old_page) == []
    assert caplog.messages == ["Annotation sizes differ: 1 vs. 0"]


def test_direct_reference_link_empty_reference() -> None:
    # An empty destination array has no target page to resolve.
    assert DirectReferenceLink(ArrayObject([])).find_referenced_page() is None
    # A populated array still resolves to its first element.
    assert DirectReferenceLink(ArrayObject([NumberObject(7)])).find_referenced_page() == 7


@pytest.mark.parametrize(
    ("get_page", "expected_page_index"),
    [
        pytest.param(lambda reader: reader.pages[1].indirect_reference, 1, id="page-reference"),
        pytest.param(lambda reader: reader.pages[1], 1, id="page-object"),
        pytest.param(lambda _: DictionaryObject({NameObject("/Type"): NameObject("/Page")}), None,
                     id="direct-page-dictionary"),
        pytest.param(lambda _: NumberObject(1), None, id="page-number"),
        pytest.param(lambda _: NullObject(), None, id="null"),
    ],
)
def test_named_reference_link_find_referenced_page(
    get_page: Callable[[PdfReader], NumberObject | IndirectObject | NullObject | DictionaryObject],
    expected_page_index: int | None,
) -> None:
    """
    A named link finds the page of its destination only when that page is an object of the source.

    A destination built with the page object keeps its reference. A page number, null or a
    direct dictionary cannot be one of the pages merged into a writer.
    ISO 32000-2:2020, 12.3.2.2, Table 149.
    """
    reader = PdfReader(RESOURCE_ROOT / "pdflatex-outline.pdf")
    destination = Destination("target", get_page(reader), Fit.fit())
    source_pdf = mock.Mock(named_destinations={"target": destination})

    page = NamedReferenceLink(TextStringObject("target"), source_pdf=source_pdf).find_referenced_page()

    if expected_page_index is None:
        assert page is None
    else:
        assert page == reader.pages[expected_page_index].indirect_reference


def test_named_reference_link_patch_reference() -> None:
    """
    A named link adds its name as a named destination to the given page,
    unless the name already exists. The existing names are read from the writer,
    or taken from `known_names` if given.
    """
    writer = PdfWriter()
    writer.add_blank_page(100, 100)
    writer.add_blank_page(100, 100)
    page = writer.pages[1].indirect_reference
    assert page is not None

    link = NamedReferenceLink(TextStringObject("first"), source_pdf=None)  # type: ignore[arg-type]
    link.patch_reference(writer, page)
    link.patch_reference(writer, page)
    assert list(writer.named_destinations) == ["first"]
    assert writer.named_destinations["first"].page == page

    # The given names are used instead of the ones of the writer, and kept up to date.
    known_names = {"second"}
    NamedReferenceLink(TextStringObject("second"), source_pdf=None).patch_reference(  # type: ignore[arg-type]
        writer, page, known_names=known_names
    )
    NamedReferenceLink(TextStringObject("third"), source_pdf=None).patch_reference(  # type: ignore[arg-type]
        writer, page, known_names=known_names
    )
    assert known_names == {"second", "third"}
    assert list(writer.named_destinations) == ["first", "third"]


def test_extract_links__non_array_annotations(caplog: pytest.LogCaptureFixture) -> None:
    """
    Links of a page whose /Annots is not an array are skipped with a warning.

    /Annots of a page must be an array (ISO 32000-2:2020, 7.7.3.3, Table 31).
    If one of the two pages has a dictionary there instead, extract_links()
    returns no pairs instead of raising.
    """
    old_page = PageObject()
    new_page = PageObject()
    new_page[NameObject("/Annots")] = DictionaryObject()

    assert extract_links(new_page, old_page) == []
    assert caplog.messages == ["Ignoring the links on a page: its /Annots is a DictionaryObject, not an array."]
    caplog.clear()

    # A page of a document is named by its index.
    writer = PdfWriter()
    writer.add_blank_page(72, 72)
    source_page = writer.add_blank_page(72, 72)
    source_page[NameObject("/Annots")] = DictionaryObject()

    assert extract_links(PageObject(), source_page) == []
    assert caplog.messages == [
        "Ignoring the links on the page with index 1: its /Annots is a DictionaryObject, not an array."
    ]


def test_extract_links__link_without_action_or_destination(caplog: pytest.LogCaptureFixture) -> None:
    """
    A link annotation without /A and /Dest is skipped without a warning.

    Both entries are optional (ISO 32000-2:2020, 12.5.6.5), so such a link
    points nowhere and there is nothing to pair. Both pages have the same
    annotations, so there is no warning about differing link counts.
    """
    old_page = PageObject()
    new_page = PageObject()
    link = DictionaryObject({NameObject("/Subtype"): NameObject("/Link")})
    old_page[NameObject("/Annots")] = ArrayObject([link])
    new_page[NameObject("/Annots")] = ArrayObject([link])

    assert extract_links(new_page, old_page) == []
    assert caplog.messages == []
