"""XMP updates preserve XML namespace bindings through PDF serialization."""

from io import BytesIO

import pytest

import pypdf.xmp
from pypdf import PdfReader, PdfWriter
from pypdf.errors import XmpDocumentError
from pypdf.generic import StreamObject
from pypdf.xmp import XmpInformation


def _roundtrip_xmp_metadata(xmp: XmpInformation) -> XmpInformation:
    writer = PdfWriter()
    writer.add_blank_page(100, 100)
    writer.xmp_metadata = xmp
    output = BytesIO()
    writer.write(output)
    reread = PdfReader(output, strict=True).xmp_metadata
    assert reread is not None
    return reread


def test_xmp_namespace_missing_owner_document(monkeypatch: pytest.MonkeyPatch) -> None:
    """A missing owner document raises the expected error without modifying the parent."""
    xmp = XmpInformation.create()
    parent = xmp.rdf_root
    original_xml = parent.toxml()
    monkeypatch.setattr(parent, "ownerDocument", None)

    with pytest.raises(XmpDocumentError, match=r"^XMP Document is None$"):
        xmp._create_element(parent, pypdf.xmp.PDF_NAMESPACE, "Producer")

    assert parent.toxml() == original_xml


@pytest.mark.parametrize(
    ("field", "expected"),
    [
        ("pdf_producer", "New <producer> & café"),
        ("dc_subject", ["First subject", "Second & last subject"]),
        ("dc_creator", ["First creator", "Second creator"]),
        ("dc_title", {"x-default": "New title", "ko": "새 제목"}),
    ],
)
@pytest.mark.parametrize("context", ["canonical", "alias", "missing", "conflict", "inherited", "shadowed"])
@pytest.mark.parametrize("rdf_context", ["canonical", "alias", "conflict"])
def test_xmp_namespace_bindings(field, expected, context, rdf_context):
    """XMP updates round-trip with namespace aliases, omissions, and shadowed bindings."""
    namespace = pypdf.xmp.PDF_NAMESPACE if field == "pdf_producer" else pypdf.xmp.DC_NAMESPACE
    prefix = "pdf" if field == "pdf_producer" else "dc"
    local_name = "Producer" if field == "pdf_producer" else field.removeprefix("dc_")
    rdf_prefix = "rdf" if rdf_context == "canonical" else "r"
    root_bindings = f'xmlns:{rdf_prefix}="{pypdf.xmp.RDF_NAMESPACE}" xmlns:keep="urn:example:unrelated"'
    if rdf_context == "conflict":
        root_bindings += ' xmlns:rdf="urn:example:other-rdf"'
    if context in {"inherited", "shadowed"}:
        root_bindings += f' xmlns:{prefix}="{namespace}"'
    elif context == "conflict":
        root_bindings += f' xmlns:{prefix}="urn:example:unrelated"'

    property_prefix = "custom" if context in {"alias", "conflict", "shadowed"} else prefix
    description_bindings = ""
    if context not in {"missing", "inherited"}:
        description_bindings = f' xmlns:{property_prefix}="{namespace}"'
    if context == "shadowed":
        description_bindings += f' xmlns:{prefix}="urn:example:unrelated"'
    marker_prefix = prefix if context in {"conflict", "shadowed"} else "keep"
    description_bindings += f' {marker_prefix}:marker="preserved"'
    if rdf_context == "conflict":
        description_bindings += ' rdf:marker="preserved-rdf"'

    if isinstance(expected, str):
        body = "original"
        before = "original"
    elif isinstance(expected, dict):
        body = (
            f'<{rdf_prefix}:Alt><{rdf_prefix}:li xml:lang="x-default">'
            f"original</{rdf_prefix}:li></{rdf_prefix}:Alt>"
        )
        before = {"x-default": "original"}
    else:
        kind = "Bag" if field == "dc_subject" else "Seq"
        body = f"<{rdf_prefix}:{kind}><{rdf_prefix}:li>original</{rdf_prefix}:li></{rdf_prefix}:{kind}>"
        before = ["original"]
    property_xml = f"<{property_prefix}:{local_name}>{body}</{property_prefix}:{local_name}>"
    if context == "missing":
        property_xml = ""
        before = None if isinstance(expected, str) else type(expected)()
    stream = StreamObject()
    stream.set_data(
        (
            f'<x:xmpmeta xmlns:x="adobe:ns:meta/"><{rdf_prefix}:RDF {root_bindings}>'
            f'<{rdf_prefix}:Description {rdf_prefix}:about=""{description_bindings}>'
            f"{property_xml}</{rdf_prefix}:Description></{rdf_prefix}:RDF></x:xmpmeta>"
        ).encode(),
    )
    xmp = _roundtrip_xmp_metadata(XmpInformation(stream))
    assert getattr(xmp, field) == before

    setattr(xmp, field, expected)
    reread = _roundtrip_xmp_metadata(xmp)
    assert getattr(reread, field) == expected
    description = reread.rdf_root.getElementsByTagNameNS(pypdf.xmp.RDF_NAMESPACE, "Description")[0]
    assert description.getAttributeNS("urn:example:unrelated", "marker") == "preserved"
    if rdf_context == "conflict":
        assert description.getAttributeNS("urn:example:other-rdf", "marker") == "preserved-rdf"


@pytest.mark.parametrize("rdf_context", ["canonical", "alias", "conflict"])
@pytest.mark.parametrize(
    ("field", "expected"),
    [
        ("pdf_producer", "Producer"),
        ("dc_subject", ["Subject"]),
        ("dc_creator", ["Creator"]),
        ("dc_title", {"en": "Title"}),
    ],
)
def test_xmp_namespace_new_description(field, expected, rdf_context):
    """Creating an RDF description declares the prefixes of its elements and attributes."""
    rdf_prefix = "rdf" if rdf_context == "canonical" else "r"
    bindings = f'xmlns:{rdf_prefix}="{pypdf.xmp.RDF_NAMESPACE}"'
    if rdf_context == "conflict":
        bindings += ' xmlns:rdf="urn:example:other-rdf"'
    stream = StreamObject()
    stream.set_data(f'<x:xmpmeta xmlns:x="adobe:ns:meta/"><{rdf_prefix}:RDF {bindings}/></x:xmpmeta>'.encode())
    xmp = XmpInformation(stream)

    setattr(xmp, field, expected)
    reread = _roundtrip_xmp_metadata(xmp)
    assert getattr(reread, field) == expected
    description = reread.rdf_root.getElementsByTagNameNS(pypdf.xmp.RDF_NAMESPACE, "Description")[0]
    assert description.hasAttributeNS(pypdf.xmp.RDF_NAMESPACE, "about")
