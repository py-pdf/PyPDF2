"""Test the pypdf.generic._appearance_stream module."""
import re
import subprocess
import sys
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from typing import cast
from unittest import mock

import pytest

from pypdf import PdfWriter, Transformation
from pypdf.constants import FieldDictionaryAttributes
from pypdf.generic import (
    ArrayObject,
    ContentStream,
    DecodedStreamObject,
    DictionaryObject,
    FloatObject,
    NameObject,
    NumberObject,
    RectangleObject,
    TextStringObject,
    create_string_object,
)
from pypdf.generic._appearance_stream import (
    HAS_RTL_SUPPORT,
    TEXT_SPACE_TO_GLYPH_SPACE_FACTOR,
    BaseStreamAppearance,
    BaseStreamConfig,
    TextStreamAppearance,
)
from pypdf.generic._color import Color, DeviceCMYK, DeviceGray, DeviceRGB
from pypdf.generic._font import HAS_FONTTOOLS, Font

from .. import RESOURCE_ROOT, get_subprocess_environment


def test_comb() -> None:
    """
    A comb field centers each character in its own cell, up to /MaxLen.

    A comb field is divided into /MaxLen equally spaced cells, one per
    character (ISO 32000-2:2020, 12.7.5.3, Table 231, flag Comb). The first
    field is 197.285 points wide with 10 cells, so the characters are about
    19.73 points apart. The second field has a single cell, so of "AA" only
    the first A is drawn. Neither field has a border, so the text is clipped
    to the whole field.
    """
    layout=BaseStreamConfig(rectangle=RectangleObject((0.0, 0.0, 197.285, 18.455)))
    font_size = 10.0
    text = "01234567"
    max_length = 10
    is_comb = True
    appearance_stream = TextStreamAppearance(
        layout=layout, text=text, font_size=font_size, is_comb=is_comb, max_length=max_length
    )
    assert (
        b"q\n/Tx BMC \nq\n0 0 197.285 18.455 re\nW\nn\nBT\n/Helv 10.0 Tf 0 g\n"
        b"7.084 5.637 Td\n(0) Tj\n"
        b"19.729 0.0 Td\n(1) Tj\n19.729 0.0 Td\n(2) Tj\n"
        b"19.728 0.0 Td\n(3) Tj\n"
        b"19.728 0.0 Td\n(4) Tj\n"
        b"19.728 0.0 Td\n(5) Tj\n"
        b"19.729 0.0 Td\n(6) Tj\n"
        b"19.728 0.0 Td\n(7) Tj\nET\nQ\nEMC\nQ\n"
    ) in appearance_stream.get_data()

    layout.rectangle = RectangleObject((0.0, 0.0, 20.852, 20.84))
    text = "AA"
    max_length = 1
    appearance_stream = TextStreamAppearance(
        layout=layout, text=text, font_size=font_size, is_comb=is_comb, max_length=max_length
    )
    assert (
        b"q\n/Tx BMC \nq\n0 0 20.852 20.84 re\nW\nn\nBT\n/Helv 10.0 Tf 0 g\n7.091 6.83 Td\n(A) Tj\nET\nQ\nEMC\nQ\n"
    ) in appearance_stream.get_data()


def test_scale_text() -> None:
    layout=BaseStreamConfig(rectangle=RectangleObject((0, 0, 9.1, 55.4)))
    font_size = 10.1
    text = "Hello World"
    is_multiline = False
    appearance_stream = TextStreamAppearance(
        layout=layout, text=text, font_size=font_size, is_multiline=is_multiline
    )
    assert b"10.1 Tf" in appearance_stream.get_data()

    text = "This is a very very long sentence that probably will scale below the minimum font size"
    font_size = 0.0
    appearance_stream = TextStreamAppearance(
        layout=layout, text=text, font_size=font_size, is_multiline=is_multiline
    )
    assert b"4.0 Tf" in appearance_stream.get_data()

    layout.rectangle = RectangleObject((0, 0, 160, 360))
    font_size = 0.0
    text = """Welcome to pypdf!
أهلاً بكم في pypdf!
pypdf is a free and open source pure-python PDF library capable of splitting, merging, cropping, and
transforming the pages of PDF files. It can also add custom data, viewing options, and passwords to PDF
files. pypdf can retrieve text and metadata from PDFs as well.

See pdfly for a CLI application that uses pypdf to interact with PDFs.
    """
    is_multiline = True
    appearance_stream = TextStreamAppearance(
        layout=layout, text=text, font_size=font_size, is_multiline=is_multiline
    )
    assert b"12 Tf" in appearance_stream.get_data()
    assert b"pypdf is a free and open" in appearance_stream.get_data()
    assert b"/Span << /ActualText" in appearance_stream.get_data()

    layout.rectangle = RectangleObject((0, 0, 160, 160))
    appearance_stream = TextStreamAppearance(
        layout=layout, text=text, font_size=font_size, is_multiline=is_multiline
    )
    assert b"9.6 Tf" in appearance_stream.get_data()

    layout.rectangle = RectangleObject((0, 0, 160, 12))
    appearance_stream = TextStreamAppearance(
        layout=layout, text=text, font_size=font_size, is_multiline=is_multiline
    )
    text = """Option A
Option B
Option C
Option D
"""
    selection = ["Option A"]
    assert b"4.0 Tf" in appearance_stream.get_data()

    text = "pneumonoultramicroscopicsilicovolcanoconiosis"
    appearance_stream = TextStreamAppearance(
        layout=layout, text=text, selection=selection, font_size=font_size, is_multiline=is_multiline
    )
    assert b"7.3 Tf" in appearance_stream.get_data()

    layout.rectangle = RectangleObject((0, 0, 10, 100))
    text = "OneWord"
    appearance_stream = TextStreamAppearance(
        layout=layout, text=text, font_size=font_size, is_multiline=is_multiline
    )
    assert b"OneWord" in appearance_stream.get_data()

@pytest.mark.skipif(
    not HAS_RTL_SUPPORT or not HAS_FONTTOOLS,
    reason="Requires arabic-reshaper, python-bidi and fontTools"
)
def test_appearance_stream_rtl() -> None:
    writer = PdfWriter(RESOURCE_ROOT / "fontsampler.pdf")
    layout = BaseStreamConfig(
        rectangle=RectangleObject([0, 0, 250, 30]),
        border_width=0
    )
    test_string = "!مرحبا بالعالم Hello World!"
    font_name = "/F7"
    font_resource = cast(ArrayObject, writer.pages)[0]["/Resources"]["/Font"][font_name]
    font = Font.from_font_resource(font_resource)
    reverse_cmap, encoding_cmap = font._get_typographic_maps()
    unshaped_test_glyphs = [reverse_cmap[char] for char in test_string]
    hex_unshaped_test_glyphs = "".join(encoding_cmap[glyph_id].hex() for glyph_id in unshaped_test_glyphs)
    shaped_test_string = "!\ufee3\ufeae\ufea3\ufe92\ufe8e \ufe91\ufe8e\ufedf\ufecc\ufe8e\ufedf\ufee2 Hello World!"
    shaped_test_glyphs = [reverse_cmap[char] for char in shaped_test_string]
    # Reverse the arabic part of the test string to enable comparison with the RTL-supported case.
    hex_shaped_test_glyphs = "".join(
        encoding_cmap[glyph_id].hex()
        for glyph_id in shaped_test_glyphs[:1] + shaped_test_glyphs[1:14][::-1] + shaped_test_glyphs[14:]
    )
    appearance = TextStreamAppearance(
        layout=layout,
        text=test_string,
        font_resource=font_resource,
        font=font,
        font_name=font_name,
        font_size=12.0,
        is_multiline=False
    )
    # The regex returns two matches. The first matches the text in /Span << /ActualText <[group 0]> >> BDC
    # The second match concerns the encoded text data.
    [hex_actual_text, hex_glyphs_rtl_enabled] = re.findall("<([a-zA-Z0-9]+?)> ", appearance.get_data().decode())
    assert bytes.fromhex(hex_actual_text).decode("utf-16-be") == "\ufeff" + test_string
    assert hex_shaped_test_glyphs == hex_glyphs_rtl_enabled

    # RTL support disabled
    with mock.patch("pypdf.generic._appearance_stream.HAS_RTL_SUPPORT", False):
        appearance = TextStreamAppearance(
            layout=layout,
            text=test_string,
            font_resource=font_resource,
            font=font,
            font_name=font_name,
            font_size=12.0,
            is_multiline=False
        )
        [hex_glyphs_rtl_disabled] = re.findall("^<(.+?)>", appearance.get_data().decode(), re.MULTILINE)
    assert hex_unshaped_test_glyphs == hex_glyphs_rtl_disabled
    # The hex glyph sequences should be different when RTL support is enabled vs disabled
    assert hex_glyphs_rtl_enabled != hex_glyphs_rtl_disabled

    # fontTools support disabled
    with mock.patch("pypdf.generic._font.HAS_FONTTOOLS", False):
        appearance = TextStreamAppearance(
            layout=layout,
            text=test_string,
            font_resource=font_resource,
            font=font,
            font_name=font_name,
            font_size=12.0,
            is_multiline=False
        )
        [hex_glyphs_rtl_enabled_fonttools_disabled] = re.findall(
            "^<(.+?)>", appearance.get_data().decode(), re.MULTILINE
        )
    assert hex_shaped_test_glyphs != hex_glyphs_rtl_enabled_fonttools_disabled


@pytest.mark.parametrize("module", ["arabic_reshaper", "bidi"])
def test_appearance_stream__no_rtl_support(module: str, tmp_path: Path) -> None:
    source_file = tmp_path / "script.py"
    source_file.write_text(
        f"""
import sys
from io import BytesIO

import pytest

sys.modules["{module}"] = None
from pypdf.generic._appearance_stream import TextStreamAppearance, HAS_RTL_SUPPORT

assert HAS_RTL_SUPPORT is False
"""
    )

    result = subprocess.run(  # noqa: S603
        [sys.executable, source_file],
        capture_output=True,
        env=get_subprocess_environment(),
    )
    assert result.returncode == 0
    assert result.stdout == b""


@pytest.mark.parametrize(
    ("rotation", "outcome"),
    [
        (0, None),
        (90, [0.0, 1, -1, 0.0, 20, 0.0]),
        (180, [-1, 0.0, 0.0, -1, 400, 20]),
        (270, [0.0, -1, 1, 0.0, 0.0, 400]),
        (360, None),
    ]
)
def test_base_stream_config_rotation(rotation: int, outcome: list[float]) -> None:
    layout = BaseStreamConfig(
        rectangle=RectangleObject([0, 0, 400, 20]),
        border_width=1,
        rotation=rotation,
    )
    appearance = BaseStreamAppearance(layout=layout)
    assert appearance.get("/Matrix", None) == outcome


def test_merge_transformed_page_annotation_with_ap_but_no_normal_state() -> None:
    """/AP present but missing /N (malformed, but must not raise) is a no-op
    for the appearance transform -- /Rect still moves normally.
    """
    src_writer = PdfWriter()
    src_page = src_writer.add_blank_page(width=200, height=200)
    annotation = DictionaryObject()
    annotation[NameObject("/Type")] = NameObject("/Annot")
    annotation[NameObject("/Subtype")] = NameObject("/Square")
    annotation[NameObject("/Rect")] = RectangleObject((20, 20, 120, 70))
    annotation[NameObject("/AP")] = DictionaryObject()  # no /N key
    src_writer.add_annotation(0, annotation)

    dest_writer = PdfWriter()
    dest_page = dest_writer.add_blank_page(width=200, height=200)
    dest_page.merge_transformed_page(src_page, Transformation().translate(10, 5))
    merged = cast(ArrayObject, dest_page["/Annots"])[0].get_object()
    assert tuple(round(float(x), 6) for x in merged["/Rect"]) == (30.0, 25.0, 130.0, 75.0)


def test_merge_transformed_page_annotation_with_malformed_normal_state() -> None:
    """/N resolving to something other than a stream or a state dict (a
    malformed PDF) must be skipped, not raise.
    """
    src_writer = PdfWriter()
    src_page = src_writer.add_blank_page(width=200, height=200)
    annotation = DictionaryObject()
    annotation[NameObject("/Type")] = NameObject("/Annot")
    annotation[NameObject("/Subtype")] = NameObject("/Square")
    annotation[NameObject("/Rect")] = RectangleObject((20, 20, 120, 70))
    annotation[NameObject("/AP")] = DictionaryObject({NameObject("/N"): NumberObject(5)})
    src_writer.add_annotation(0, annotation)

    dest_writer = PdfWriter()
    dest_page = dest_writer.add_blank_page(width=200, height=200)
    dest_page.merge_transformed_page(src_page, Transformation().translate(10, 5))

    merged = cast(ArrayObject, dest_page["/Annots"])[0].get_object()
    assert tuple(round(float(x), 6) for x in merged["/Rect"]) == (30.0, 25.0, 130.0, 75.0)
    assert merged["/AP"]["/N"] == 5


def test_merge_transformed_page_updates_annotation_appearance_matrix() -> None:
    """
    An annotation's /Rect is repositioned/resized by the merge transform, but
    per the appearance-stream algorithm (PDF 2.0, 12.5.5) a viewer fits the
    appearance's /BBox into /Rect with an axis-aligned scale only, never a
    rotation. Leaving /AP /N's /Matrix untouched under a rotating transform
    therefore stretches the original, unrotated appearance content into the
    new, differently-shaped /Rect instead of rotating it. The transform must
    be composed into the appearance's own /Matrix as well.
    """
    src_writer = PdfWriter()
    src_page = src_writer.add_blank_page(width=200, height=200)

    ap_stream = DecodedStreamObject()
    ap_stream.set_data(b"0 0 m 100 50 l S")
    ap_stream[NameObject("/Type")] = NameObject("/XObject")
    ap_stream[NameObject("/Subtype")] = NameObject("/Form")
    ap_stream[NameObject("/BBox")] = ArrayObject(
        [FloatObject(0), FloatObject(0), FloatObject(100), FloatObject(50)]
    )
    ap_ref = src_writer._add_object(ap_stream)

    annotation = DictionaryObject()
    annotation[NameObject("/Type")] = NameObject("/Annot")
    annotation[NameObject("/Subtype")] = NameObject("/Square")
    annotation[NameObject("/Rect")] = RectangleObject((20, 20, 120, 70))
    annotation[NameObject("/AP")] = DictionaryObject({NameObject("/N"): ap_ref})
    src_writer.add_annotation(0, annotation)

    dest_writer = PdfWriter()
    dest_page = dest_writer.add_blank_page(width=200, height=200)
    transform = Transformation().rotate(90).translate(200, 0)
    dest_page.merge_transformed_page(src_page, transform)

    merged_ap = cast(ArrayObject, dest_page["/Annots"])[0].get_object()["/AP"]["/N"].get_object()
    # A pure 90 degree rotation + translate composed onto an identity
    # starting matrix: (0, 1, -1, 0, 200, 0).
    matrix = tuple(round(float(x), 6) for x in merged_ap["/Matrix"])
    assert matrix == (0.0, 1.0, -1.0, 0.0, 200.0, 0.0)
    # The appearance stream's own local geometry (/BBox) is untouched; only
    # /Matrix carries the transform, consistent with how content streams and
    # /Rect are already handled elsewhere in this function.
    assert tuple(merged_ap["/BBox"]) == (0, 0, 100, 50)


def test_merge_transformed_page_composes_existing_annotation_matrix() -> None:
    """An annotation that already has its own /Matrix must have the merge
    transform composed on top of it, not overwrite it outright.
    """
    src_writer = PdfWriter()
    src_page = src_writer.add_blank_page(width=200, height=200)

    ap_stream = DecodedStreamObject()
    ap_stream.set_data(b"0 0 m 100 50 l S")
    ap_stream[NameObject("/Type")] = NameObject("/XObject")
    ap_stream[NameObject("/Subtype")] = NameObject("/Form")
    ap_stream[NameObject("/BBox")] = ArrayObject(
        [FloatObject(0), FloatObject(0), FloatObject(100), FloatObject(50)]
    )
    # Pre-existing 2x horizontal scale.
    ap_stream[NameObject("/Matrix")] = ArrayObject(
        [FloatObject(v) for v in (2, 0, 0, 1, 0, 0)]
    )
    ap_ref = src_writer._add_object(ap_stream)

    annotation = DictionaryObject()
    annotation[NameObject("/Type")] = NameObject("/Annot")
    annotation[NameObject("/Subtype")] = NameObject("/Square")
    annotation[NameObject("/Rect")] = RectangleObject((0, 0, 200, 50))
    annotation[NameObject("/AP")] = DictionaryObject({NameObject("/N"): ap_ref})
    src_writer.add_annotation(0, annotation)

    dest_writer = PdfWriter()
    dest_page = dest_writer.add_blank_page(width=200, height=200)
    # Translate-only this time, to isolate composition order from rotation.
    transform = Transformation().translate(10, 5)
    dest_page.merge_transformed_page(src_page, transform)

    merged_ap = cast(ArrayObject, dest_page["/Annots"])[0].get_object()["/AP"]["/N"].get_object()
    matrix = tuple(round(float(x), 6) for x in merged_ap["/Matrix"])
    # (2, 0, 0, 1, 0, 0) composed with a (10, 5) translation: the scale is
    # preserved and the translation is appended, not scaled by it.
    assert matrix == (2.0, 0.0, 0.0, 1.0, 10.0, 5.0)


def test_merge_transformed_page_annotation_without_appearance_stream() -> None:
    """Annotations with no /AP at all (the common case) must merge exactly
    as before -- only /Rect moves, and nothing raises.
    """
    src_writer = PdfWriter()
    src_page = src_writer.add_blank_page(width=200, height=200)
    annotation = DictionaryObject()
    annotation[NameObject("/Type")] = NameObject("/Annot")
    annotation[NameObject("/Subtype")] = NameObject("/Square")
    annotation[NameObject("/Rect")] = RectangleObject((20, 20, 120, 70))
    src_writer.add_annotation(0, annotation)

    dest_writer = PdfWriter()
    dest_page = dest_writer.add_blank_page(width=200, height=200)
    transform = Transformation().rotate(90).translate(200, 0)
    dest_page.merge_transformed_page(src_page, transform)

    merged = cast(ArrayObject, dest_page["/Annots"])[0].get_object()
    assert "/AP" not in merged
    assert tuple(round(float(x), 6) for x in merged["/Rect"]) == (130.0, 20.0, 180.0, 120.0)


def test_merge_transformed_page_annotation_with_multi_state_appearance() -> None:
    """Widget annotations with multiple states (e.g. checkboxes) store /AP /N
    as a dict of named sub-streams rather than a single stream. Every state's
    /Matrix must be updated, not just the first, and nothing should raise.
    """
    src_writer = PdfWriter()
    src_page = src_writer.add_blank_page(width=200, height=200)

    states = {}
    for name in ("/Off", "/Yes"):
        state_stream = DecodedStreamObject()
        state_stream.set_data(b"0 0 m 100 50 l S")
        state_stream[NameObject("/Type")] = NameObject("/XObject")
        state_stream[NameObject("/Subtype")] = NameObject("/Form")
        state_stream[NameObject("/BBox")] = ArrayObject(
            [FloatObject(0), FloatObject(0), FloatObject(100), FloatObject(50)]
        )
        states[NameObject(name)] = src_writer._add_object(state_stream)

    annotation = DictionaryObject()
    annotation[NameObject("/Type")] = NameObject("/Annot")
    annotation[NameObject("/Subtype")] = NameObject("/Widget")
    annotation[NameObject("/Rect")] = RectangleObject((20, 20, 120, 70))
    annotation[NameObject("/AP")] = DictionaryObject(
        {NameObject("/N"): DictionaryObject(states)}
    )
    src_writer.add_annotation(0, annotation)

    dest_writer = PdfWriter()
    dest_page = dest_writer.add_blank_page(width=200, height=200)
    transform = Transformation().rotate(90).translate(200, 0)
    dest_page.merge_transformed_page(src_page, transform)

    merged_states = cast(ArrayObject, dest_page["/Annots"])[0].get_object()["/AP"]["/N"]
    assert set(merged_states.keys()) == {"/Off", "/Yes"}
    for state in merged_states.values():
        matrix = tuple(round(float(x), 6) for x in state.get_object()["/Matrix"])
        assert matrix == (0.0, 1.0, -1.0, 0.0, 200.0, 0.0)


def test_base_stream_appearance() -> None:
    layout = BaseStreamConfig(
        rectangle=RectangleObject([0, 0, 400, 20]),
        border_width=3,
        rotation=90,
        border_color=Color.from_normalized_values((.2, .3, .5)),
        background_color=Color.from_normalized_values((.8, .5, .2))
    )
    appearance = BaseStreamAppearance(
        layout=layout,
    )
    assert appearance["/Matrix"] == ArrayObject([0.0, 1, -1, 0.0, 20, 0.0])
    assert appearance._ap_stream_data == (
        b"q\n0 0 400.0 20.0 re\n0.8 0.5 0.2 rg\nf\n"
        b"3 3 394.0 14.0 re\n3 w\n0.2 0.3 0.5 RG\ns\nQ\n"
    )


def _build_acro_form_pdf(option_count: int, value_count: int) -> bytes:
    writer = PdfWriter()
    page = writer.add_blank_page(width=612, height=792)

    # Build the choice options and selected values.
    options = ArrayObject(TextStringObject(f"o{i:05d}") for i in range(option_count))
    values = ArrayObject(TextStringObject(f"v{i:05d}") for i in range(value_count))

    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    })

    # AcroForm dictionary.
    fields = ArrayObject()
    acro_form = DictionaryObject({
        NameObject("/Fields"): fields,
        NameObject("/DA"): TextStringObject("/Helv 10 Tf 0 g"),
        NameObject("/DR"): DictionaryObject({
            NameObject("/Font"): DictionaryObject({
                NameObject("/Helv"): writer._add_object(font),
            })
        }),
    })
    writer.root_object[NameObject("/AcroForm")] = writer._add_object(acro_form)

    # Choice-field widget annotation and add to AcroForm.
    field = DictionaryObject({
        NameObject("/Type"): NameObject("/Annot"),
        NameObject("/Subtype"): NameObject("/Widget"),
        NameObject("/FT"): NameObject("/Ch"),
        NameObject("/T"): TextStringObject("fld"),
        NameObject("/Rect"): ArrayObject(NumberObject(x) for x in (0, 0, 200, 100)),
        NameObject("/Ff"): NumberObject(0),
        NameObject("/DA"): TextStringObject("/Helv 10 Tf 0 g"),
        NameObject("/Opt"): options,
        NameObject("/V"): values,
    })
    fields.append(writer._add_object(field))

    # Add the widget to the page annotations.
    page[NameObject("/Annots")] = ArrayObject([writer._add_object(field)])

    output = BytesIO()
    writer.write(output)
    return output.getvalue()


@pytest.mark.timeout(10)
def test_generate_appearance_stream_data__selection__speed() -> None:
    data = _build_acro_form_pdf(option_count=1000, value_count=1000)
    writer = PdfWriter(clone_from=BytesIO(data))

    writer.update_page_form_field_values(
        writer.pages[0],
        {"fld": ["test"] * 1000},
        flatten=True,
    )


@pytest.mark.parametrize(
    ("default_appearance", "expected"),
    [
        pytest.param(b"/Helv 10 Tf 0 g", ("/Helv", 10, DeviceGray(0)), id="font-and-gray"),
        pytest.param(
            b"/a1.0 gs 0 0 0 rg /ESSOFH 10.2 Tf", ("/ESSOFH", 10.2, DeviceRGB(0, 0, 0)), id="graphics-state-operator"
        ),
        pytest.param(b"/Helv 10 Tf .5 g", ("/Helv", 10, DeviceGray(0.5)), id="number-with-leading-period"),
        pytest.param(b"1 0 0 rg /Helv 10 Tf 0 0 1 rg", ("/Helv", 10, DeviceRGB(0, 0, 1)), id="last-color-wins"),
        pytest.param(b"/Helv 10 Tf /Cour 12 Tf", ("/Cour", 12, None), id="last-font-wins"),
        pytest.param(
            b"/Helv 10 Tf 0 1 0 0 k 1 0 0 RG [1 2] 0 d",
            ("/Helv", 10, DeviceCMYK(0, 1, 0, 0)),
            id="stroking-color-and-other-operators-ignored",
        ),
        pytest.param(b"/Helv 10 Tf 0.5 g 0 0 g", ("/Helv", 10, DeviceGray(0.5)), id="color-with-wrong-operand-count"),
        pytest.param(b"0 g", (None, 0, DeviceGray(0)), id="no-tf"),
        pytest.param(b"/Helv Tf 0 g", (None, 0, DeviceGray(0)), id="tf-without-size"),
        pytest.param(b"10 Tf", (None, 0, None), id="tf-without-font-name"),
        pytest.param(b"/Helv (10) Tf", (None, 0, None), id="tf-with-non-numeric-size"),
        pytest.param(b"", (None, 0, None), id="empty"),
        pytest.param(b"/Helv 10 Tf (unterminated", (None, 0, None), id="unterminated-string"),
        pytest.param(b"/Helv 10 Tf 0 g >>", (None, 0, None), id="stray-delimiter"),
        pytest.param(
            b"/F\x951 10 Tf 0 g",
            (NameObject.read_from_stream(BytesIO(b"/F\x951 "), None), 10, DeviceGray(0)),
            id="non-ascii-font-name",
        ),
    ],
)
def test_parse_default_appearance(
    default_appearance: bytes, expected: tuple[str | None, float, Color | None]
) -> None:
    """
    The font name, font size and font color are read from the last complete Tf and non-stroking color
    operators of a default appearance, ignoring any other operator.
    """
    assert TextStreamAppearance._parse_default_appearance(create_string_object(default_appearance)) == expected


@pytest.mark.parametrize(
    ("default_appearance", "expected_warning"),
    [
        pytest.param("/a1.0 gs 0 0 0 rg /Helv 10 Tf", "", id="graphics-state-operator"),
        pytest.param("/a1.0 gs 0 g", "Could not read a complete Tf operator", id="no-tf"),
    ],
)
def test_text_annotation_default_appearance_with_other_operators(
    default_appearance: str, expected_warning: str, caplog: pytest.LogCaptureFixture
) -> None:
    """
    Operators of a default appearance other than Tf and the font color are not copied into the
    generated appearance stream. This test is a regression test for issue #4143.
    """
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    widget = writer.add_annotation(0, DictionaryObject({
        NameObject("/Type"): NameObject("/Annot"),
        NameObject("/Subtype"): NameObject("/Widget"),
        NameObject("/FT"): NameObject("/Tx"),
        NameObject("/T"): TextStringObject("name"),
        NameObject("/Rect"): ArrayObject([FloatObject(v) for v in (72, 700, 272, 716)]),
        NameObject("/DA"): TextStringObject(default_appearance),
    }))
    writer.root_object[NameObject("/AcroForm")] = DictionaryObject({
        NameObject("/Fields"): ArrayObject([widget.indirect_reference]),
    })

    writer.update_page_form_field_values(writer.pages[0], {"name": "Jane"}, auto_regenerate=False)

    appearance = cast(DecodedStreamObject, cast(DictionaryObject, widget["/AP"])["/N"].get_object())
    assert b"gs" not in appearance.get_data()
    assert list(cast(DictionaryObject, appearance["/Resources"])) == ["/Font"]
    assert expected_warning in caplog.text


@pytest.mark.parametrize("flatten", [False, True])
def test_password_field_appearance_masks_value(flatten: bool) -> None:
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    widget = writer.add_annotation(
        0,
        DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Annot"),
                NameObject("/Subtype"): NameObject("/Widget"),
                NameObject("/FT"): NameObject("/Tx"),
                NameObject("/T"): TextStringObject("password"),
                NameObject("/Rect"): RectangleObject((72, 700, 272, 716)),
                NameObject("/DA"): TextStringObject("/Helv 12 Tf 0 g"),
                NameObject("/Ff"): NumberObject(
                    FieldDictionaryAttributes.FfBits.Password
                ),
            }
        ),
    )
    writer.root_object[NameObject("/AcroForm")] = DictionaryObject(
        {NameObject("/Fields"): ArrayObject([widget.indirect_reference])}
    )

    writer.update_page_form_field_values(
        writer.pages[0],
        {"password": "TOPSECRET"},
        auto_regenerate=False,
        flatten=flatten,
    )

    appearance = cast(
        DecodedStreamObject, cast(DictionaryObject, widget["/AP"])["/N"].get_object()
    ).get_data()
    assert b"TOPSECRET" not in appearance
    assert b"(*********) Tj" in appearance
    assert cast(TextStringObject, widget["/V"]) == "TOPSECRET"
    assert cast(int, widget["/Ff"]) == FieldDictionaryAttributes.FfBits.Password


@pytest.mark.parametrize("force_duplicate", [False, True])
def test_text_stream_appearance__clone(force_duplicate: bool) -> None:
    """The clone of an appearance stream has the entries and the content of its source."""
    source = TextStreamAppearance(
        BaseStreamConfig(rectangle=RectangleObject((0, 0, 100, 20))),
        text="Hello",
    )
    PdfWriter()._add_object(source)

    clone = source.clone(PdfWriter(), force_duplicate)

    assert isinstance(clone, TextStreamAppearance)
    assert clone is not source
    assert b"(Hello) Tj" in clone.get_data()
    assert clone.get_data() == source.get_data()
    assert clone["/BBox"] == source["/BBox"]
    assert clone == source


@pytest.mark.parametrize(
    ("font_name", "escaped_font_name"),
    [
        pytest.param("/Times New", b"/Times#20New", id="whitespace"),
        pytest.param("/Times(New", b"/Times#28New", id="delimiter"),
    ],
)
def test_text_annotation_font_name_is_escaped(font_name: str, escaped_font_name: bytes) -> None:
    """A font name holding whitespace or a delimiter is written to the appearance stream in escaped form."""
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    font = writer._add_object(DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    }))
    widget = writer.add_annotation(0, DictionaryObject({
        NameObject("/Type"): NameObject("/Annot"),
        NameObject("/Subtype"): NameObject("/Widget"),
        NameObject("/FT"): NameObject("/Tx"),
        NameObject("/T"): TextStringObject("name"),
        NameObject("/Rect"): ArrayObject([FloatObject(v) for v in (72, 700, 272, 716)]),
        NameObject("/DA"): TextStringObject(f"{escaped_font_name.decode()} 12 Tf 0 g"),
    }))
    writer.root_object[NameObject("/AcroForm")] = DictionaryObject({
        NameObject("/Fields"): ArrayObject([widget.indirect_reference]),
        NameObject("/DR"): DictionaryObject({
            NameObject("/Font"): DictionaryObject({NameObject(font_name): font}),
        }),
    })

    writer.update_page_form_field_values(writer.pages[0], {"name": "Jane"}, auto_regenerate=False)

    appearance = cast(DecodedStreamObject, cast(DictionaryObject, widget["/AP"])["/N"].get_object())
    assert escaped_font_name + b" 12.0 Tf 0 g\n" in appearance.get_data()
    content = ContentStream(None, None)
    content.set_data(appearance.get_data())
    tf_operands = [operands for operands, operator in content.operations if operator == b"Tf"]
    assert tf_operands == [[NameObject(font_name), 12]]


def test_text_stream_appearance_clips_text_inside_border() -> None:
    """
    Generated text is clipped to the area inside the border.

    W makes the current path the clipping path at the path-painting operator
    that ends the path, which is n for a path that only clips
    (ISO 32000-2:2020, 8.5.4).
    """
    layout = BaseStreamConfig(
        rectangle=RectangleObject((0, 0, 200, 30)), border_width=3, border_color=DeviceRGB(1, 0, 0)
    )
    appearance = TextStreamAppearance(layout, "W" * 14, font_name="/Helv", font_size=20)
    assert b"q\n3 3 194.0 24.0 re\nW\nn\nBT\n" in appearance.get_data()


def test_text_stream_appearance_highlights_selected_options() -> None:
    """
    Selected list box options are highlighted by gray rectangles behind them.

    A text object contains no path construction or path-painting operators
    (ISO 32000-2:2020, 8.2, Figure 9), so the highlights are filled before it.
    """
    layout = BaseStreamConfig(rectangle=RectangleObject((0, 0, 200, 50)))
    appearance = TextStreamAppearance(layout, "a\nb\nc", selection=["a", "c"], font_name="/Helv", font_size=12)
    data = appearance.get_data()
    assert data.startswith(
        b"q\n/Tx BMC \nq\n0 0 200.0 50.0 re\nW\nn\n"
        b"1 19.692 198.0 14 re\n1 -8.052 198.0 14 re\n0.5 0.5 0.5 rg\nf\n"
        b"BT\n"
    )
    assert b" re\n" not in data.split(b"BT\n", 1)[1]


def test_scale_text__multiline_descenders_stay_inside_field() -> None:
    """
    Auto-sized multiline text keeps the descenders of the last line inside the field.

    Regression test for #4627.
    """
    height = 60
    text = ("The quick brown fox jumps over the lazy dog, gypsy. " * 5)[:250]
    appearance_stream = TextStreamAppearance(
        layout=BaseStreamConfig(rectangle=RectangleObject((0, 0, 300, height)), border_width=0),
        text=text,
        is_multiline=True,
    )
    operations = ContentStream(appearance_stream, None).operations
    font_size = next(float(operands[1]) for operands, operator in operations if operator == b"Tf")
    baseline = 0.0
    last_baseline = 0.0
    for operands, operator in operations:
        if operator == b"Td":
            baseline += float(operands[1])
        elif operator == b"Tj":
            last_baseline = baseline
    descent = Font.from_core_font_name().font_descriptor.bbox[1]
    assert last_baseline + descent * font_size / TEXT_SPACE_TO_GLYPH_SPACE_FACTOR >= 0


def test_scale_text__multiline_with_degenerate_font_bbox() -> None:
    """A font without a usable bounding box still shrinks multiline text to fit the height."""
    font = Font.from_core_font_name()
    # The descriptor is shared with the core font metrics, so replace it instead of mutating it.
    font.font_descriptor = replace(font.font_descriptor, bbox=(0.0, 0.0, 0.0, 0.0))
    appearance_stream = TextStreamAppearance(
        layout=BaseStreamConfig(rectangle=RectangleObject((0, 0, 100, 10)), border_width=0),
        text="word " * 40,
        font=font,
        font_resource=font.as_font_resource(),
        is_multiline=True,
    )
    assert b"/Helv 12 Tf" not in appearance_stream.get_data()
