"""Test the pypdf.generic._data_structures module."""
import subprocess
import sys
from collections.abc import Callable
from io import BytesIO
from pathlib import Path
from typing import Any, cast
from unittest import mock

import pytest

from pypdf import PdfReader, PdfWriter, apply_configuration
from pypdf.errors import LimitReachedError, PdfReadError
from pypdf.generic import (
    ArrayObject,
    ByteStringObject,
    ContentStream,
    DecodedStreamObject,
    Destination,
    DictionaryObject,
    Field,
    Fit,
    IndirectObject,
    NameObject,
    NullObject,
    NumberObject,
    OutlineItem,
    RectangleObject,
    StreamObject,
    StreamParsingBudget,
    TextStringObject,
    TreeObject,
)
from pypdf.types import OutlineType
from tests import RESOURCE_ROOT, get_data_from_url, get_subprocess_environment
from tests.utils import ReaderDummy

try:
    import resource
except ImportError:
    resource = None  # type: ignore[assignment]


@pytest.mark.parametrize("link", ["/Next", "/Prev", "/N", "/V"])
def test_dictionary_object__clone_linked_objects_with_constructor_arguments(link: str) -> None:
    """Linked dictionaries requiring constructor arguments can be cloned."""
    source = PdfWriter()
    destination = PdfWriter()
    first = OutlineItem("First", NumberObject(0), Fit.fit())
    second = OutlineItem("Second", NumberObject(0), Fit.fit())
    source._add_object(first)
    first[NameObject(link)] = source._add_object(second)

    cloned = first.clone(destination)
    cloned_second = cloned[link]

    assert isinstance(cloned, OutlineItem)
    assert isinstance(cloned_second, OutlineItem)
    assert cloned is not first
    assert cloned_second is not second
    assert cloned.title == first.title
    assert cloned_second.items() == second.items()
    assert cloned.indirect_reference is not None
    assert cloned.indirect_reference.pdf is destination
    assert cloned_second.indirect_reference is not None
    assert cloned_second.indirect_reference.pdf is destination
    assert first[link] is second
    assert second.indirect_reference is not None
    assert second.indirect_reference.pdf is source


def test_dictionary_object__get_next_object_position() -> None:
    reader = PdfReader(RESOURCE_ROOT / "crazyones.pdf")

    # reader.xref = {0: {7: 15, 9: 10245, 12: 939, 14: 2999, 16: 4982, 18: 9949, 22: 11160}}
    assert DictionaryObject._get_next_object_position(
        position_before=12345, position_end=999999, generations=list(reader.xref), pdf=reader
    ) == 999999  # No value after 12345 in dictionary
    assert DictionaryObject._get_next_object_position(
        position_before=11111, position_end=999999, generations=list(reader.xref), pdf=reader
    ) == 11160  # First value after 11111 in dictionary.
    assert DictionaryObject._get_next_object_position(
        position_before=42, position_end=999999, generations=list(reader.xref), pdf=reader
    ) == 939  # First value after 42 in dictionary.

    # New generation.
    reader.xref[1] = {7: 42, 24: 15000}
    assert DictionaryObject._get_next_object_position(
        position_before=10, position_end=999999, generations=list(reader.xref), pdf=reader
    ) == 15


def test_dictionary_object__duplicate_key_with_falsy_first_value__strict() -> None:
    stream = BytesIO(b"<< /Count 0 /Count 5 >>")

    with pytest.raises(
            expected_exception=PdfReadError,
            match=r"^Multiple definitions in dictionary"
    ):
        DictionaryObject.read_from_stream(stream, mock.Mock(strict=True))


def test_dictionary_object__duplicate_key_with_falsy_first_value__non_strict(
        caplog: pytest.LogCaptureFixture
) -> None:
    stream = BytesIO(b"<< /Count 0 /Count 5 >>")

    dictionary = DictionaryObject.read_from_stream(stream, mock.Mock(strict=False))

    assert caplog.messages == ["Multiple definitions in dictionary at byte 0x14 for key /Count"]
    # The first value wins, which is how a duplicate with a non-falsy first value
    # has always behaved. Before the fix this case kept 5 and logged nothing.
    assert dictionary == {NameObject("/Count"): NumberObject(0)}


def test_dictionary_object__duplicate_key_with_non_falsy_first_value__strict() -> None:
    stream = BytesIO(b"<< /Count 7 /Count 5 >>")

    with pytest.raises(
            expected_exception=PdfReadError,
            match=r"^Multiple definitions in dictionary"
    ):
        DictionaryObject.read_from_stream(stream, mock.Mock(strict=True))


def test_dictionary_object__different_keys_with_falsy_first_value() -> None:
    stream = BytesIO(b"<< /Count 0 /Size 5 >>")

    dictionary = DictionaryObject.read_from_stream(stream, mock.Mock(strict=True))

    assert dictionary == {
        NameObject("/Count"): NumberObject(0),
        NameObject("/Size"): NumberObject(5),
    }


def test_tree_object__cyclic_reference(caplog: pytest.LogCaptureFixture) -> None:
    writer = PdfWriter()
    child1_object = DictionaryObject()
    child1 = writer._add_object(child1_object)
    child2 = writer._add_object(DictionaryObject({NameObject("/Next"): child1}))
    child3 = writer._add_object(DictionaryObject({NameObject("/Next"): child2}))
    child1_object[NameObject("/Next")] = child3
    tree = TreeObject()
    tree[NameObject("/First")] = child2
    tree[NameObject("/Last")] = writer._add_object(DictionaryObject())

    assert list(tree.children()) == [child2.get_object(), child1.get_object(), child3.get_object()]
    assert "Detected cycle in outline structure for " in caplog.text


def test_tree_object__insert_child_without_next_key() -> None:
    """Regression test for TreeObject.insert_child without /Next."""
    writer = PdfWriter()
    tree = TreeObject()
    writer._add_object(tree)

    first_child_ref = writer._add_object(DictionaryObject())
    tree.add_child(first_child_ref, writer)

    fresh_child = DictionaryObject()
    fresh_child_ref = writer._add_object(fresh_child)
    assert "/Next" not in fresh_child

    # Must not raise KeyError("/Next") even though the new child has no /Next.
    tree.insert_child(fresh_child_ref, first_child_ref, writer)

    # The new child is linked before the existing one.
    first_child = first_child_ref.get_object()
    assert isinstance(first_child, DictionaryObject)
    assert fresh_child["/Next"] == first_child
    assert first_child["/Prev"] == fresh_child


def test_tree_object__insert_child_in_first_position_with_next() -> None:
    """Regression test: child with /Next inserted in first position."""
    writer = PdfWriter()
    tree = TreeObject()
    writer._add_object(tree)

    # Create a single child A as the /First (and /Last)
    child_a = DictionaryObject()
    child_a_ref = writer._add_object(child_a)
    tree.add_child(child_a_ref, writer)

    # Create child C with a /Next pointer pointing to something
    child_c = DictionaryObject()
    child_c[NameObject("/Next")] = child_a_ref  # C -> A
    child_c_ref = writer._add_object(child_c)
    assert "/Next" in child_c

    # Insert C before A (first position)
    tree.insert_child(child_c_ref, child_a_ref, writer)

    # C is now first, linked to A
    c_obj = child_c_ref.get_object()
    assert isinstance(c_obj, DictionaryObject)
    assert c_obj["/Next"] == child_a
    assert tree["/First"] == c_obj
    assert "/Prev" not in c_obj


@pytest.mark.enable_socket
def test_array_object__clone_same_object_multiple_times(caplog: pytest.LogCaptureFixture) -> None:
    url = "https://github.com/user-attachments/files/25412858/Draft_OSMF_financial_statement_2013.pdf"
    name = "issue2991.pdf"
    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))

    writer = PdfWriter()
    for page in reader.pages:
        page2 = writer.add_page(page)
        assert page2.mediabox == RectangleObject((0, 0, 595, 841))
    assert caplog.messages == []


def test_array_object__clone_same_stream_multiple_times() -> None:
    writer = PdfWriter()

    # Unique streams.
    stream1 = StreamObject()
    stream1.set_data(b"Hello World!")
    stream2 = StreamObject()
    stream2.set_data(b"Lorem ipsum!")

    # Shared streams.
    shared_streams = [StreamObject() for _ in range(3)]
    for index, shared_stream in enumerate(shared_streams):
        shared_stream.set_data(f"Shared stream {index}".encode())

    # Add to writer.
    writer._add_object(stream1)
    writer._add_object(stream2)
    shared_references = [writer._add_object(shared_stream) for shared_stream in shared_streams]

    # Arrays.
    array1 = ArrayObject([stream1.indirect_reference, *shared_references])
    array2 = ArrayObject([stream2.indirect_reference, *shared_references])

    # Cloned.
    cloned1 = array1.clone(pdf_dest=writer)
    cloned2 = array2.clone(pdf_dest=writer)

    # Nullify one shared object.
    writer._replace_object(shared_references[1].indirect_reference, NullObject())

    # The first entry is always different. The remaining shared entries should be dedicated copies.
    assert cloned1[1:] != cloned2[1:]

    assert ContentStream(stream=array1, pdf=None).get_data() == b"Hello World!\nShared stream 0\nShared stream 2\n"
    assert ContentStream(stream=array2, pdf=None).get_data() == b"Lorem ipsum!\nShared stream 0\nShared stream 2\n"
    assert (
        ContentStream(stream=cloned1, pdf=None).get_data() ==
        b"Hello World!\nShared stream 0\nShared stream 1\nShared stream 2\n"
    )
    assert (
        ContentStream(stream=cloned2, pdf=None).get_data() ==
        b"Lorem ipsum!\nShared stream 0\nShared stream 1\nShared stream 2\n"
    )


def test_array_object__to_lst_conversion() -> None:
    arr = ArrayObject()

    # str not starting with "/" -> TextStringObject
    arr += "hello"
    assert isinstance(arr[0], TextStringObject)

    # bytes -> ByteStringObject
    arr += b"data"
    assert isinstance(arr[1], ByteStringObject)

    # number (else branch) - should pass through unwrapped
    arr += 42
    assert arr[2] == 42
    assert type(arr[2]) is int


@pytest.mark.enable_socket
def test_dictionary_object__read_from_stream__limit() -> None:
    name = "read_from_stream__length_2gb.pdf"
    url = "https://github.com/user-attachments/files/25842437/read_from_stream__length_2gb.pdf"

    reader = PdfReader(BytesIO(get_data_from_url(url=url, name=name)))
    page = reader.pages[0]

    with pytest.raises(
            expected_exception=LimitReachedError,
            match=r"^Declared stream length of 2147483647 exceeds maximum allowed length\.$"
    ):
        page.extract_text()


def _prepare_test_dictionary_object__read_from_stream__no_limit(
        path: Path
) -> tuple[str, dict[str, str], Callable[[], None]]:
    name = "read_from_stream__length_2gb.pdf"
    url = "https://github.com/user-attachments/files/25842437/read_from_stream__length_2gb.pdf"
    data = get_data_from_url(url=url, name=name)
    pdf_path = path / name
    pdf_path.write_bytes(data)
    pdf_path_str = pdf_path.resolve().as_posix()

    def limit_virtual_memory() -> None:
        limit_kb = 1_000_000
        limit_bytes = limit_kb * 1024
        resource.setrlimit(resource.RLIMIT_AS, (limit_bytes, limit_bytes))

    return pdf_path_str, get_subprocess_environment(), limit_virtual_memory


@pytest.mark.enable_socket
@pytest.mark.skipif(condition=resource is None, reason="Does not have 'resource' module.")
@pytest.mark.skipif(sys.platform == "darwin", reason="RLIMIT_AS is unreliable.")
def test_dictionary_object__read_from_stream__no_limit(tmp_path: Path) -> None:
    pdf_path_str, env, limit_virtual_memory = _prepare_test_dictionary_object__read_from_stream__no_limit(tmp_path)

    source_file = tmp_path / "script.py"
    source_file.write_text(
        f"""
import sys
from pypdf import PdfReader, overwrite_configuration

overwrite_configuration(maximum_declared_stream_length=sys.maxsize)

with open({pdf_path_str!r}, mode="rb") as fd:
    reader = PdfReader(fd)
    print(reader.pages[0].extract_text())
"""
    )

    result = subprocess.run(  # noqa: S603  # We have the control here.
        [sys.executable, source_file],
        capture_output=True,
        env=env,
        text=True,
        preexec_fn=limit_virtual_memory,
    )
    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr.replace("\r", "").endswith("\nMemoryError\n")


@pytest.mark.enable_socket
@pytest.mark.skipif(condition=resource is None, reason="Does not have 'resource' module.")
@pytest.mark.skipif(sys.platform == "darwin", reason="RLIMIT_AS is unreliable.")
def test_dictionary_object__read_from_stream__no_limit__path(tmp_path: Path) -> None:
    pdf_path_str, env, limit_virtual_memory = _prepare_test_dictionary_object__read_from_stream__no_limit(tmp_path)

    source_file = tmp_path / "script.py"
    source_file.write_text(
        f"""
import sys
from pypdf import PdfReader, overwrite_configuration

overwrite_configuration(maximum_declared_stream_length=sys.maxsize)

reader = PdfReader({pdf_path_str!r})
print(reader.pages[0].extract_text())
"""
    )

    result = subprocess.run(  # noqa: S603  # We have the control here.
        [sys.executable, source_file],
        capture_output=True,
        env=env,
        text=True,
        preexec_fn=limit_virtual_memory,
    )
    assert result.returncode == 0
    assert result.stdout.replace("\r", "") == "Hello from pypdf\n"
    assert result.stderr == ""


def _get_array_based_buffer(stream_count: int, chunk_bytes: int) -> BytesIO:
    writer = PdfWriter()
    page = writer.add_blank_page(width=10, height=10)

    streams = [ContentStream(stream=None, pdf=writer) for _ in range(stream_count)]
    chunk = b"q\n" + (b"A" * chunk_bytes) + b"\nQ\n"
    for stream in streams:
        stream.set_data(chunk)
    contents = ArrayObject([writer._add_object(stream) for stream in streams])
    page[NameObject("/Contents")] = contents

    buffer = BytesIO()
    writer.write(buffer)
    buffer.flush()
    return buffer


@pytest.mark.timeout(10)
def test_content_stream__array_based__performance() -> None:
    buffer = _get_array_based_buffer(stream_count=10_000, chunk_bytes=7000)
    reader = PdfReader(buffer)
    _ = reader.pages[0].get_contents()


def test_content_stream__array_based__length() -> None:
    buffer = _get_array_based_buffer(stream_count=11_000, chunk_bytes=1)
    reader = PdfReader(buffer)
    with pytest.raises(
            expected_exception=LimitReachedError, match=r"^Array\-based stream has 11000 > 10000 elements\.$"
    ):
        _ = reader.pages[0].get_contents()


@pytest.mark.timeout(10)
def test_content_stream__array_based__output_length() -> None:
    buffer = _get_array_based_buffer(stream_count=10_000, chunk_bytes=8192)
    reader = PdfReader(buffer)
    with pytest.raises(
            expected_exception=LimitReachedError,
            match=r"^Array\-based stream has at least 75002550 > 75000000 output bytes\.$"
    ):
        _ = reader.pages[0].get_contents()


def test_content_stream__write_to_stream__encryption_key() -> None:
    """
    Passing an encryption key to ContentStream.write_to_stream() warns and writes the stream unchanged.

    The writer encrypts the streams of the indirect objects before it writes them
    (ISO 32000-2:2020, 7.6.2), so the parameter has no effect.
    """
    reader = PdfReader(RESOURCE_ROOT / "crazyones.pdf")
    content = reader.pages[0].get_contents()
    assert isinstance(content, ContentStream)
    expected = BytesIO()
    content.write_to_stream(expected)

    output = BytesIO()
    with pytest.warns(
        DeprecationWarning,
        match=(
            r"^The encryption_key parameter of ContentStream\.write_to_stream\(\) is deprecated "
            r"and will be removed in pypdf 8\.0\.0\.$"
        ),
    ):
        content.write_to_stream(output, b"key")
    assert output.getvalue() == expected.getvalue()


@pytest.mark.timeout(5)
def test_dictionary_object__read_from_stream__infinite_loop(caplog: pytest.LogCaptureFixture) -> None:
    data = b"""1 0 obj
<<
<</Length 1 0 R>>
stream
trailer
<< /Size 1 >>
startxref
0
%%EOF
"""
    buffer = BytesIO(data)

    reader = PdfReader(buffer, strict=False)
    with pytest.raises(expected_exception=PdfReadError, match=r"^Cannot find Root object in pdf$"):
        assert len(reader.pages) == 0


@pytest.mark.timeout(5)
def test_dictionary_object__get_inherited__cyclic() -> None:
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
            match=r"^Detected cycle in /Parent hierarchy when retrieving value for key '/FT'\.$"
    ):
        writer.get_pages_showing_field(reference1)


def _make_pdf__read_from_stream__limit() -> bytes:
    offsets = []
    pdf = bytearray(b"%PDF-1.4\n")

    def add_obj(n: int, body: bytes) -> None:
        offsets.append((n, len(pdf)))
        pdf.extend(f"{n} 0 obj\n".encode())
        pdf.extend(body)
        pdf.extend(b"\nendobj\n")

    add_obj(1, b"<< /Type /Catalog /Pages 2 0 R >>")
    add_obj(2, b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>")
    add_obj(3, b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 10 10] /Contents 4 0 R /Resources << >> >>")
    offsets.append((4, len(pdf)))
    pdf.extend(b"4 0 obj\n")
    pdf.extend(b"<< >>\nstream\n")
    pdf.extend(b"A" * 75_000_001)
    pdf.extend(b"\nendstream\nendobj\n")
    xref_offset = len(pdf)
    pdf.extend(b"xref\n0 5\n0000000000 65535 f \n")
    offset_map = dict(offsets)
    for n in range(1, 5):
        pdf.extend(f"{offset_map[n]:010d} 00000 n \n".encode())
    pdf.extend(f"trailer\n<< /Size 5 /Root 1 0 R >>\nstartxref\n{xref_offset}\n%%EOF\n".encode())
    return bytes(pdf)


@pytest.mark.timeout(5)
def test_dictionary_object__read_from_stream__missing_length__limit() -> None:
    reader = PdfReader(BytesIO(_make_pdf__read_from_stream__limit()))
    page = reader.pages[0]

    with pytest.raises(
            expected_exception=LimitReachedError,
            match=r"^Read stream length of 75000187 exceeds maximum allowed length of 75000000\.$"
    ):
        page.get_contents()


def test_dictionary_object__read_from_stream__read_unsized__limit() -> None:
    reader = PdfReader(RESOURCE_ROOT / "issue-301.pdf")

    with mock.patch.object(DictionaryObject, "_read_unsized_from_stream", return_value=b"dummy") as read_mock:
        obj = reader.get_object(13)
        assert obj is not None
        assert obj == DictionaryObject({
            NameObject("/Filter"): NameObject("/FlateDecode"),
            NameObject("/Length1"): NumberObject(218)
        })
    read_mock.assert_called_once_with(stream=reader.stream, pdf=reader, length=75_000_000)


def test_dictionary_object__read_unsized_from_stream__limit() -> None:
    reader = PdfReader(RESOURCE_ROOT / "issue-301.pdf")

    reader.stream.seek(63101, 0)  # pstart value from the corresponding call
    with pytest.raises(
            expected_exception=LimitReachedError,
            match=r"^Requested length of 236 exceeds maximum allowed length\.$"
    ):
        DictionaryObject._read_unsized_from_stream(stream=reader.stream, pdf=reader, length=137)


@pytest.mark.parametrize(
    ("stream_data", "expected"),
    [
        pytest.param(b"", b"", id="empty"),
        pytest.param(b"BT ET\n", b"BT ET", id="line-feed"),
        pytest.param(b"BT ET\r", b"BT ET", id="carriage-return"),
        pytest.param(b"BT ET\r\n", b"BT ET", id="carriage-return-line-feed"),
        pytest.param(b"BT ET", b"BT ET", id="no-end-of-line"),
    ],
)
def test_dictionary_object__read_unsized_from_stream__end_of_line(
        stream_data: bytes, expected: bytes
) -> None:
    # The declared length is far too long, thus the data has to be recovered.
    body = b"stream\n" + stream_data + b"endstream\nendobj\n"
    stream = BytesIO(body + b"5 0 obj\n<< /Dummy 1 >>\nendobj\n")
    pdf = mock.Mock(strict=False, xref={0: {5: len(body)}})
    data: dict[Any, Any] = {NameObject("/Length"): NumberObject(500)}

    DictionaryObject._read_stream_data(stream=stream, pdf=pdf, data=data)

    assert data["__streamdata__"] == expected


def test_content_stream__parse_content_stream__limits() -> None:
    content_stream = ContentStream(stream=None, pdf=None)

    stream = BytesIO(b"/Do TESTING\n")
    content_stream._parse_content_stream(stream)
    assert content_stream.operations == [(["/Do"], b"TESTING")]

    stream = BytesIO(f"/Do {'TESTING' * 100}\n".encode())
    with pytest.raises(
            expected_exception=LimitReachedError,
            match=r"^Read stream length of 240 exceeds maximum allowed length of 128\.$"
    ):
        content_stream._parse_content_stream(stream)


@pytest.mark.parametrize(
    "data",
    [
        pytest.param(b"1 0 0 1 72 720 cm\nq 0.5 .5 -.5 +1. -0 +7 w Q", id="signed-and-decimal-numbers"),
        pytest.param(b"/F1 12 Tf /Name[1 2]0 d q[/A]TJ/B<</C 1>>BDC", id="tokens-next-to-delimiters"),
        pytest.param(b"1\x002\t3\f4\r5\n6 re f*", id="all-whitespace-characters"),
        pytest.param(b"0 0 1 RG 1 0 0 rg 12 0 Rx 3 4 l", id="integers-before-reference-lookalike"),
        pytest.param(b"1,5 1-2 1.2.3 - . +- 0 Td", id="malformed-numbers"),
        pytest.param(
            b"1234567890123456789012 12345.678901234567890123 w " + b"A" * 100 + b" " + b"B" * 101 + b" S",
            id="overlong-numbers-and-operators",
        ),
        pytest.param(b"/A#42 gs /\xc3\xa4 gs /\xff gs /" + b"N" * 101 + b" gs", id="names-requiring-decoding"),
        pytest.param(b"BT (Hello) Tj [(W) -120 (orld)] TJ ET % comment\n/Im1 Do", id="strings-arrays-and-comment"),
        pytest.param(b"q BI /W 1 /H 1 /CS /G /BPC 8 ID \x00 EI Q", id="inline-image"),
        pytest.param(b"1 2 m 3 4 l S", id="simple-path"),
        pytest.param(b"1 2 m 1 0 R 3 4 l", id="error-indirect-reference"),
        pytest.param(b"1 2 m 3\x0b4 l", id="error-vertical-tab"),
        pytest.param(b"1 2 m " + b"C" * 120 + b" S", id="operator-longer-than-simple-token"),
        pytest.param(b"1 2 m " + b"9" * 70 + b" w", id="error-integer-too-long"),
        pytest.param(b"1 2 m 0." + b"9" * 70 + b" w", id="error-decimal-too-long"),
        pytest.param(b"/" + b"N" * 5000 + b" gs", id="error-name-too-long"),
        pytest.param(b"/" + b"N" * 4079 + b" 1 1 1 1 1 1 1 1 1 gs", id="name-at-safe-length"),
        pytest.param(b"/" + b"N" * 4080 + b" 1 1 1 1 1 1 1 1 1 gs", id="error-name-above-safe-length"),
        pytest.param(b"A" * 111 + b" 1 1 1 1 1 1 1 1 1 S", id="operator-at-safe-length"),
        pytest.param(b"A" * 112 + b" 1 1 1 1 1 1 1 1 1 S", id="error-operator-above-safe-length"),
        pytest.param(b"9" * 47 + b" 1 1 1 1 1 1 1 1 1 w", id="integer-at-safe-length"),
        pytest.param(b"9" * 48 + b" 1 1 1 1 1 1 1 1 1 w", id="error-integer-above-safe-length"),
        pytest.param(b"-0." + b"9" * 44 + b" 1 1 1 1 1 1 1 1 1 w", id="decimal-at-safe-length"),
        pytest.param(b"-0." + b"9" * 45 + b" 1 1 1 1 1 1 1 1 1 w", id="error-decimal-above-safe-length"),
    ],
)
def test_content_stream__parse_content_stream__simple_tokens(data: bytes, caplog: pytest.LogCaptureFixture) -> None:
    """
    Content stream tokens are parsed the same with and without the regular expression for simple tokens.

    The operations, the operand types, the warnings and the exceptions are compared for
    snippets with tokens at the edge of what the regular expression accepts.
    ISO 32000-2:2020, 7.8.2 (content streams), 7.2.3 (white-space and delimiter
    characters), 7.3.3 (numbers) and 7.3.5 (names).
    """
    def parse() -> tuple[list[tuple[object, bytes]], str]:
        content_stream = ContentStream(stream=None, pdf=None)
        try:
            content_stream._parse_content_stream(BytesIO(data))
            error = ""
        except Exception as exception:
            error = repr(exception)
        operations = [
            (
                [(type(operand), operand) for operand in operands] if isinstance(operands, list) else operands,
                operator,
            )
            for operands, operator in content_stream._operations
        ]
        return operations, error

    operations = parse()
    warnings = caplog.text
    caplog.clear()
    never_matching = mock.Mock(match=mock.Mock(return_value=None))
    with mock.patch("pypdf.generic._data_structures._CONTENT_STREAM_SIMPLE_TOKEN", never_matching):
        assert parse() == operations
    never_matching.match.assert_called()
    assert caplog.text == warnings


def test_content_stream__bi_with_preceding_operands() -> None:
    content_stream = ContentStream(stream=None, pdf=None)
    with pytest.raises(
        PdfReadError,
        match=r"^Inline image operator BI must not be preceded by operands\.$",
    ):
        content_stream._parse_content_stream(
            BytesIO(b"0 BI /W 1 /H 1 /BPC 8 /CS /G ID \x00 EI")
        )


def test_content_stream__parse_content_stream__simple_tokens_without_read_object() -> None:
    """
    Numbers, names and operators of a content stream are parsed without the generic object parser.

    ISO 32000-2:2020, 7.8.2: a content stream is a sequence of operands and operators.
    """
    content_stream = ContentStream(stream=None, pdf=None)
    with mock.patch("pypdf.generic._data_structures.read_object", side_effect=AssertionError):
        content_stream._parse_content_stream(BytesIO(b"q 1 0 0 1 72 720 cm /F1 12.5 Tf T*\nQ"))
    assert content_stream._operations == [
        ([], b"q"), ([1, 0, 0, 1, 72, 720], b"cm"), (["/F1", 12.5], b"Tf"), ([], b"T*"), ([], b"Q")
    ]


def test_tree_object__insert_child__cycle() -> None:
    writer = PdfWriter()

    previous1 = TreeObject()
    previous2 = TreeObject()
    previous3 = TreeObject()
    previous1[NameObject("/Next")] = writer._add_object(previous2)
    previous2[NameObject("/Next")] = writer._add_object(previous3)
    previous3[NameObject("/Next")] = writer._add_object(previous1)

    tree = TreeObject()
    tree[NameObject("/Last")] = writer._add_object(previous1)
    tree[NameObject("/First")] = writer._add_object(DictionaryObject())
    writer._add_object(tree)

    with pytest.raises(LimitReachedError, match=r"^Detected cycle in tree structure\.$"):
        tree.insert_child(
            child=writer._add_object(DictionaryObject()),
            before=None,
            pdf=writer,
        )


def test_tree_object__insert_child__before_with_cycle() -> None:
    """insert_child() raises a LimitReachedError if the children it searches for `before` form a cycle."""
    writer = PdfWriter()
    tree = TreeObject()
    writer._add_object(tree)
    # /First -> first -> second -> first -> ...: the /Next links of the children form a cycle.
    first = DictionaryObject()
    second = DictionaryObject()
    first_reference = writer._add_object(first)
    first[NameObject("/Next")] = writer._add_object(second)
    second[NameObject("/Next")] = first_reference
    tree[NameObject("/First")] = first_reference
    tree[NameObject("/Last")] = first.raw_get("/Next")
    not_a_child = writer._add_object(DictionaryObject())

    with pytest.raises(LimitReachedError, match=r"^Detected cycle in tree structure\.$"):
        tree.insert_child(writer._add_object(DictionaryObject()), not_a_child, writer)


def test_tree_object__insert_child__before_is_not_a_child() -> None:
    """
    insert_child() appends the child at the end if `before` is not one of the children.

    The children are linked from /First to /Last by /Next and /Prev
    """
    writer = PdfWriter()
    tree = TreeObject()
    writer._add_object(tree)
    first = writer._add_object(DictionaryObject())
    last_item = DictionaryObject()
    last = writer._add_object(last_item)
    tree.add_child(first, writer)
    tree.add_child(last, writer)
    not_a_child = writer._add_object(DictionaryObject())
    new_item = DictionaryObject()
    new = writer._add_object(new_item)

    tree.insert_child(new, not_a_child, writer)

    assert tree.raw_get("/First") == first
    assert tree.raw_get("/Last") == new
    assert last_item.raw_get("/Next") == new
    assert new_item.raw_get("/Prev") == last
    assert "/Next" not in new_item


def test_tree_object__insert_child__first_child_drops_previous_links() -> None:
    """
    insert_child() removes the /Next and /Prev entries a child brings along when it becomes the only child.

    The first child has no /Prev and the last child no /Next.
    """
    writer = PdfWriter()
    tree = TreeObject()
    writer._add_object(tree)
    # A child that was linked into another list before.
    child = DictionaryObject({
        NameObject("/Next"): writer._add_object(DictionaryObject()),
        NameObject("/Prev"): writer._add_object(DictionaryObject()),
    })
    child_reference = writer._add_object(child)

    tree.insert_child(child_reference, None, writer)

    assert tree.raw_get("/First") == child_reference
    assert tree.raw_get("/Last") == child_reference
    assert "/Next" not in child
    assert "/Prev" not in child


def _outlined_pdf(nested: bool = False) -> BytesIO:
    writer = PdfWriter()
    for _ in range(4):
        writer.add_blank_page(200, 200)
    cover = writer.add_outline_item(title="Cover", page_number=0)
    writer.add_outline_item(title="Body", page_number=1)
    if nested:
        writer.add_outline_item(title="Sub", page_number=2, parent=cover)
    writer.add_outline_item(title="End", page_number=3)
    stream = BytesIO()
    writer.write(stream)
    stream.seek(0)
    return stream


def _flat_outline(outline: OutlineType) -> list[Destination]:
    """The outline items, asserting the outline holds no nested children."""
    items = []
    for entry in outline:
        assert isinstance(entry, Destination), f"unexpected nested entry: {entry!r}"
        items.append(entry)
    return items


@pytest.mark.parametrize(
    ("index", "expected"),
    [(0, ["Body", "End"]), (1, ["Cover", "End"]), (2, ["Cover", "Body"])],
)
def test_remove_from_tree_on_outline_item(index: int, expected: list[str]) -> None:
    """
    reader.outline and writer.outline yield detached copies which never carry
    /Parent, so removal has to act on the node they were built from.
    """
    writer = PdfWriter(clone_from=PdfReader(_outlined_pdf()))

    _flat_outline(writer.outline)[index].remove_from_tree()

    assert [item.title for item in _flat_outline(writer.outline)] == expected
    stream = BytesIO()
    writer.write(stream)
    stream.seek(0)
    assert [item.title for item in _flat_outline(PdfReader(stream).outline)] == expected


def test_remove_from_tree_on_outline_item_without_clone() -> None:
    writer = PdfWriter()
    for _ in range(3):
        writer.add_blank_page(200, 200)
    for page_number, title in enumerate(["Cover", "Body", "End"]):
        writer.add_outline_item(title=title, page_number=page_number)

    _flat_outline(writer.outline)[0].remove_from_tree()

    assert [item.title for item in _flat_outline(writer.outline)] == ["Body", "End"]


def test_remove_from_tree_on_nested_outline_item() -> None:
    writer = PdfWriter(clone_from=PdfReader(_outlined_pdf(nested=True)))
    children = writer.outline[1]
    assert isinstance(children, list)
    sub = children[0]
    assert isinstance(sub, Destination)
    assert sub.title == "Sub"

    sub.remove_from_tree()

    assert [item.title for item in _flat_outline(writer.outline)] == [
        "Cover",
        "Body",
        "End",
    ]


def test_remove_from_tree_on_destination_without_node() -> None:
    """A destination carrying no node falls back to the plain tree behaviour."""
    writer = PdfWriter(clone_from=PdfReader(_outlined_pdf()))
    item = _flat_outline(writer.outline)[0]
    item.node = None

    with pytest.raises(
        ValueError, match=r"^Removed child does not appear to be a tree item$"
    ):
        item.remove_from_tree()


def test_remove_from_tree_on_node_already_detached() -> None:
    """A node whose /Parent has gone is no longer part of any tree."""
    writer = PdfWriter(clone_from=PdfReader(_outlined_pdf()))
    item = _flat_outline(writer.outline)[0]
    assert item.node is not None
    del item.node[NameObject("/Parent")]

    with pytest.raises(
        ValueError, match=r"^Removed child does not appear to be a tree item$"
    ):
        item.remove_from_tree()


def test_tree_object__remove_child__cyclic() -> None:
    writer = PdfWriter()
    writer.add_blank_page(width=10, height=10)

    entry1 = DictionaryObject()
    reference1 = writer._add_object(entry1)
    entry2 = DictionaryObject({
        NameObject("/Next"): reference1
    })
    reference2 = writer._add_object(entry2)
    entry3 = DictionaryObject({
        NameObject("/Next"): reference2
    })
    reference3 = writer._add_object(entry3)
    entry1[NameObject("/Next")] = reference3

    tree = TreeObject(
        DictionaryObject({
            NameObject("/First"): reference3,
            NameObject("/Last"): NullObject(),
        })
    )
    child = DictionaryObject({
        NameObject("/Parent"): writer._add_object(tree)
    })
    writer._add_object(child)

    with pytest.raises(expected_exception=LimitReachedError, match=r"^Detected cyclic /Next hierarchy\.$"):
        tree.remove_child(child)


def test_content_stream__parse_content_stream__token_limit() -> None:
    # Ensure counting works correctly.
    # This stream has 36 tokens to consider.
    # `q` = 1 token
    # `[20 0 0 20 0 0] cm` = 8 tokens
    # Inline image top-level = 2 tokens
    # The inline image settings = 22 tokens
    # `0.0001 0.0001 Td` = 3 tokens
    data = (
        b"q 20 0 0 20 0 0 cm\n"
        b"\nBI\n  /W 16\n  /H 16\n  /CS /G\n  /BPC 1\n  /F [/CCF]\n"
        b"  /DP [ << /K -1 /BlackIs1 false /Columns 16 /Rows 16 >> ]\nID\n"
        b"&\xa0\xbf\xcc9\x14|G#\x1f\xff\xf1\xcc9\x18\xfe\xbbX\xfc\x00@\x04"
        b"\nEI\n"
        b"\n0.0001 0.0001 Td "
    )
    with apply_configuration(stream_parsing_work_maximum_count=36):
        content_stream = ContentStream(stream=None, pdf=None)
        content_stream._parse_content_stream(BytesIO(data))
        assert content_stream.operations == [
            ([], b"q"),
            ([20, 0, 0, 20, 0, 0], b"cm"),
            (
                {
                    "data": b"&\xa0\xbf\xcc9\x14|G#\x1f\xff\xf1\xcc9\x18\xfe\xbbX\xfc\x00@\x04\n",
                    "settings": {
                        "/BPC": 1,
                        "/CS": "/G",
                        "/DP": [{"/BlackIs1": False, "/Columns": 16, "/K": -1, "/Rows": 16}],
                        "/F": ["/CCF"],
                        "/H": 16,
                        "/W": 16
                    }
                },
                b"INLINE IMAGE"
            ),
            ([0.0001, 0.0001], b"Td")
        ]

    # Exceed the limit.
    data = b"\n0.0001 0.0001 Td " * 50
    with apply_configuration(stream_parsing_work_maximum_count=100):
        content_stream = ContentStream(stream=None, pdf=None)
        with pytest.raises(
                expected_exception=LimitReachedError, match=r"^Reached maximum number of tokens per stream\.$"
        ):
            content_stream._parse_content_stream(BytesIO(data))
        assert content_stream.operations == [
            ([0.0001, 0.0001], b"Td")
        ] * 33

    # Nested limit.
    data = b" [ " * 11 + b" /Name " + b" ] " * 11
    with apply_configuration(stream_parsing_work_maximum_count=10):
        content_stream = ContentStream(stream=None, pdf=None)
        with pytest.raises(
                expected_exception=LimitReachedError, match=r"^Reached maximum number of tokens\.$"
        ):
            content_stream._parse_content_stream(BytesIO(data))
        assert content_stream.operations == []


def test_array_object__read_from_stream__token_limit() -> None:
    pdf = ReaderDummy()
    data = b"[ null [ [ [ [ /SomeName 42 ] ] ] ] 13 ]"
    expected = [
        NullObject(),
        [[[[NameObject("/SomeName"), NumberObject(42)]]]],
        NumberObject(13)
    ]

    # No budget.
    assert ArrayObject.read_from_stream(BytesIO(data), pdf=pdf) == expected  # type: ignore[arg-type]

    # Enough budget.
    parsing_budget = StreamParsingBudget(remaining_budget=10)
    assert ArrayObject.read_from_stream(BytesIO(data), pdf=pdf, parsing_budget=parsing_budget) == expected  # type: ignore[arg-type]
    # Internal array with 2 objects + 4 arrays + `null` + `13` = 8
    assert parsing_budget.remaining_budget == 2

    # Too strict budget.
    with pytest.raises(expected_exception=LimitReachedError, match=r"^Reached maximum number of tokens\.$"):
        ArrayObject.read_from_stream(BytesIO(data), pdf=pdf, parsing_budget=parsing_budget)  # type: ignore[arg-type]
    assert parsing_budget.remaining_budget == -1

    # NullObject handling.
    null_data = b"[ " + b"null " * 11 + b"]"
    with pytest.raises(expected_exception=LimitReachedError, match=r"^Reached maximum number of tokens\.$"):
        ArrayObject.read_from_stream(
            BytesIO(null_data),
            pdf=pdf,  # type: ignore[arg-type]
            parsing_budget=StreamParsingBudget(remaining_budget=10)
        )


def test_array_object__read_from_stream__maximum_element_count() -> None:
    pdf = ReaderDummy()

    with apply_configuration(array_maximum_element_count=20):
        data = b"[ " + b"null " * 20 + b"]"
        assert ArrayObject.read_from_stream(BytesIO(data), pdf=pdf) == [NullObject()] * 20  # type: ignore[arg-type]

        data = b"[ " + b"null " * 21 + b"]"
        with pytest.raises(expected_exception=LimitReachedError, match=r"^Reached maximum array element count\.$"):
            ArrayObject.read_from_stream(BytesIO(data), pdf=pdf)  # type: ignore[arg-type]

        data = b"[ null null " + b" 42 " * 19 + b"]"
        with pytest.raises(expected_exception=LimitReachedError, match=r"^Reached maximum array element count\.$"):
            ArrayObject.read_from_stream(BytesIO(data), pdf=pdf)  # type: ignore[arg-type]


def test_array_object__read_from_stream__deeply_nested_array_raises_pdfreaderror() -> None:
    pdf = ReaderDummy()
    depth = sys.getrecursionlimit()
    data = b"[" * depth + b"]" * depth
    with pytest.raises(PdfReadError, match=r"^Error reading PDF file\.$"):
        ArrayObject.read_from_stream(BytesIO(data), pdf=pdf)  # type: ignore[arg-type]


def test_dictionary_object__read_from_stream__token_limit() -> None:
    pdf = ReaderDummy()
    data = b"<< /Key1 << /Key2 << /Key3 << /Key4 << /SomeName 42 >> >> >> >> /Key5 13 >>"
    expected = {
        NameObject("/Key1"): {
            NameObject("/Key2"): {
                NameObject("/Key3"): {
                    NameObject("/Key4"): {
                        NameObject("/SomeName"): NumberObject(42)
                    }
                }
            }
        },
        NameObject("/Key5"): NumberObject(13)
    }

    # No budget.
    assert DictionaryObject.read_from_stream(BytesIO(data), pdf=pdf) == expected  # type: ignore[arg-type]

    # Enough budget.
    parsing_budget = StreamParsingBudget(remaining_budget=14)
    assert DictionaryObject.read_from_stream(BytesIO(data), pdf=pdf, parsing_budget=parsing_budget) == expected  # type: ignore[arg-type]
    # 6 key-value pairs
    assert parsing_budget.remaining_budget == 2

    # Too strict budget.
    with pytest.raises(expected_exception=LimitReachedError, match=r"^Reached maximum number of tokens\.$"):
        DictionaryObject.read_from_stream(BytesIO(data), pdf=pdf, parsing_budget=parsing_budget)  # type: ignore[arg-type]
    assert parsing_budget.remaining_budget == -2  # Decrements of 2.


def test_dictionary_object__read_from_stream__maximum_element_count() -> None:
    pdf = ReaderDummy()

    with apply_configuration(dictionary_maximum_element_count=20):
        key_value_pairs = " ".join(f"/Key{index} {index}" for index in range(20))
        data = b"<< " + key_value_pairs.encode() + b" >>"
        assert DictionaryObject.read_from_stream(BytesIO(data), pdf=pdf) == {  # type: ignore[arg-type]
            NameObject(f"/Key{index}"): NumberObject(index) for index in range(20)
        }

        key_value_pairs = " ".join(f"/Key{index} {index}" for index in range(21))
        data = b"<< " + key_value_pairs.encode() + b" >>"
        with pytest.raises(
                expected_exception=LimitReachedError, match=r"^Reached maximum number of dictionary entries\.$"
        ):
            DictionaryObject.read_from_stream(BytesIO(data), pdf=pdf)  # type: ignore[arg-type]


def test_content_stream__parse_content_stream__dictionary_limit() -> None:
    key_value_pairs = " ".join(f"/Key{index} {index}" for index in range(20))
    data = b"<< " + key_value_pairs.encode() + b" >>"

    with apply_configuration(dictionary_maximum_element_count=10):
        content_stream = ContentStream(stream=None, pdf=None)
        with pytest.raises(
                expected_exception=LimitReachedError, match=r"^Reached maximum number of dictionary entries\.$"
        ):
            content_stream._parse_content_stream(BytesIO(data))


def test_content_stream__check_limits__read_inline_image_dictionary_limit() -> None:
    with pytest.raises(expected_exception=LimitReachedError, match=r"^Reached maximum number of tokens\.$"):
        ContentStream._check_limits(
            remaining_elements=0, parsing_budget=StreamParsingBudget(remaining_budget=10), token_decrement=1
        )


def test_dictionary_object__read_from_stream__error_handling() -> None:
    header = b"%PDF-1.4\n"
    obj1_offset = len(header)
    nested = b"<< /A " * 18  # never closed
    obj1 = b"1 0 obj\n" + nested + b"\nendobj\n"
    body = header + obj1
    xref_offset = len(body)
    xref = (
        b"xref\n0 2\n"
        b"0000000000 65535 f \n"
        + (b"%010d 00000 n \n" % obj1_offset)
    )
    trailer = (
        b"trailer\n<< /Size 2 /Root 1 0 R >>\nstartxref\n"
        + str(xref_offset).encode() + b"\n%%EOF"
    )
    data = body + xref + trailer

    reader = PdfReader(BytesIO(data), strict=True)
    with pytest.raises(expected_exception=PdfReadError, match=r"^Error reading PDF file\.$"):
        _ = reader.trailer["/Root"]  # forces resolution of the broken dictionary


@pytest.mark.timeout(5)
def test_dictionary_object__clone__cycle_detection() -> None:
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] /Contents [4 0 R] >>",
        b"<< /Length 0 /N 5 0 R >>\nstream\n\nendstream",
        b"<< /N 6 0 R /T (alpha) >>",
        b"<< /N 5 0 R /T (beta) >>",
    ]
    object_count = len(objects)
    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for num, obj in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % num + obj + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n" % (object_count + 1)
    out += b"0000000000 65535 f \n"
    for offset in offsets:
        out += b"%010d 00000 n \n" % offset
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (object_count + 1, xref)
    data = bytes(out)

    writer = PdfWriter()
    writer.append(BytesIO(data))
    assert len(writer.pages) == 1


def test_dictionary_object__read_from_stream__deeply_nested_dictionary_raises_pdfreaderror() -> None:
    """
    A dictionary nested deeper than Python's recursion limit raises a PdfReadError in strict mode.

    ISO 32000-2 sets no limit for the nesting of objects, so this checks how pypdf handles
    a malformed or hostile file.
    """
    depth = sys.getrecursionlimit()
    data = b"<</A " * depth + b"1" + b">>" * depth
    with pytest.raises(PdfReadError, match=r"^Error reading PDF file\.$"):
        DictionaryObject.read_from_stream(BytesIO(data), ReaderDummy(strict=True))  # type: ignore[arg-type]


def test_dictionary_object__read_from_stream__nul_bytes_are_whitespace() -> None:
    """
    A dictionary with NUL bytes between its entries is read.

    ISO 32000-2:2020, 7.2.3, Table 1: NUL is a white-space character.
    """
    stream = BytesIO(b"<<\x00/Key (Value)\x00>>")
    assert DictionaryObject.read_from_stream(stream, None) == {"/Key": "Value"}


def test_dictionary_object__read_from_stream__spaces_after_stream_keyword() -> None:
    """
    A stream whose keyword stream is followed by spaces before the line feed is read.

    ISO 32000-2:2020, 7.3.8.1: the keyword stream shall be followed by CR LF or LF.
    The spaces break that rule, and the stream data is read anyway.
    """
    stream = BytesIO(b"<< /Length 3 >>stream   \nabc\nendstream")
    result = DictionaryObject.read_from_stream(stream, None)
    assert isinstance(result, StreamObject)
    assert result.get_data() == b"abc"


def _create_tree_with_writer() -> tuple[PdfWriter, TreeObject]:
    writer = PdfWriter()
    tree = TreeObject()
    writer._add_object(tree)
    return writer, tree


def _create_tree_node(writer: PdfWriter, **links: IndirectObject) -> DictionaryObject:
    node = DictionaryObject({NameObject(f"/{key}"): value for key, value in links.items()})
    writer._add_object(node)
    return node


def test_tree_object__insert_first_child_drops_stale_siblings() -> None:
    """
    The first child inserted into an empty tree has no /Next and /Prev entries.

    The child has /Next and /Prev entries pointing to a node that is not in the tree.
    ISO 32000-2:2020, 12.3.3, Table 151: /Prev and /Next link the items of one level.
    """
    writer, tree = _create_tree_with_writer()
    stale = writer._add_object(DictionaryObject())
    child = _create_tree_node(writer, Next=stale, Prev=stale)

    tree.insert_child(child, None, writer)

    assert tree["/First"] == child
    assert tree["/Last"] == child
    assert "/Next" not in child
    assert "/Prev" not in child


def test_tree_object__append_child_drops_stale_next() -> None:
    """
    A child appended as the last item of a tree has no /Next entry.

    The child has a /Next entry pointing to a node that is not in the tree.
    ISO 32000-2:2020, 12.3.3, Table 151: /Next is absent for the last item of a level.
    """
    writer, tree = _create_tree_with_writer()
    first = _create_tree_node(writer)
    tree.insert_child(first, None, writer)
    stale = writer._add_object(DictionaryObject())
    second = _create_tree_node(writer, Next=stale)

    tree.insert_child(second, None, writer)

    assert tree["/Last"] == second
    assert first["/Next"] == second
    assert second["/Prev"] == first
    assert "/Next" not in second


def test_stream_object__flate_encode__filter_array_with_non_array_decode_parms() -> None:
    """
    Flate encoding a stream with a /Filter array and a null /DecodeParms gives one null per filter.

    ISO 32000-2:2020, 7.3.8.2, Table 5: with several filters, /DecodeParms is an array
    with one entry per filter, null for a filter without parameters.
    """
    stream = DecodedStreamObject()
    stream.set_data(b"abc")
    stream[NameObject("/Filter")] = ArrayObject([NameObject("/ASCIIHexDecode")])
    stream[NameObject("/DecodeParms")] = NullObject()

    encoded = stream.flate_encode()

    assert encoded["/Filter"] == ArrayObject([NameObject("/FlateDecode"), NameObject("/ASCIIHexDecode")])
    assert encoded["/DecodeParms"] == ArrayObject([NullObject(), NullObject()])


def _create_field_with_stream_value(data: bytes) -> Field:
    stream = DecodedStreamObject()
    stream.set_data(data)
    value = stream.flate_encode()
    field = DictionaryObject({NameObject("/FT"): NameObject("/Tx"), NameObject("/V"): value})
    field.indirect_reference = None
    return Field(field)


def test_field__stream_value() -> None:
    """
    A text field whose /V is a stream has the text of the stream as its value.

    ISO 32000-2:2020, 12.7.5.3: since PDF 1.5, the text of a text field may be held
    in a stream in /V.
    """
    assert _create_field_with_stream_value(b"text")["/V"] == TextStringObject("text")


def test_field__stream_value_without_data() -> None:
    """
    A text field whose /V is a stream without data has an empty value.

    ISO 32000-2:2020, 12.7.5.3: since PDF 1.5, the text of a text field may be held
    in a stream in /V.
    """
    assert _create_field_with_stream_value(b"")["/V"] == TextStringObject("")


@pytest.mark.parametrize(
    ("fit", "expected"),
    [
        (Fit(fit_type="/FitH", fit_args=(1, 2)), {"/Top": NullObject()}),
        (Fit(fit_type="/FitBH", fit_args=(1, 2)), {"/Top": NullObject()}),
        (Fit(fit_type="/FitV", fit_args=(1, 2)), {"/Left": NullObject()}),
        (Fit(fit_type="/FitBV", fit_args=(1, 2)), {"/Left": NullObject()}),
        (Fit(fit_type="/Fit", fit_args=(1,)), {}),
        (Fit(fit_type="/FitB", fit_args=(1,)), {}),
    ],
)
def test_destination__unexpected_number_of_fit_arguments(fit: Fit, expected: dict[str, NullObject]) -> None:
    """
    A destination with too many fit arguments has a null coordinate instead of a wrong one.

    /FitH and /FitBH take one top coordinate and /FitV and /FitBV one left coordinate;
    given two, the coordinate is null, which keeps the current one. /Fit and /FitB take
    none, so they get no coordinate. ISO 32000-2:2020, 12.3.2.2, Table 149.
    """
    destination = Destination("title", NumberObject(0), fit)
    assert {key: destination[key] for key in ("/Left", "/Top") if key in destination} == expected


def test_destination__page_object_is_written_as_reference(caplog: pytest.LogCaptureFixture) -> None:
    """
    A destination built with a page object refers to the page instead of copying it.

    The page of a destination in the same document is an indirect reference to the page
    object, so a page object is replaced by its reference, and written as such: before, the
    whole page dictionary was written inline and the destination lost its page.
    ISO 32000-2:2020, 12.3.2.2, Table 149.
    """
    writer = PdfWriter()
    writer.add_blank_page(100, 100)
    writer.add_blank_page(100, 100)
    page = writer.pages[1]
    assert page.indirect_reference is not None

    destination = Destination("Second page", page, Fit.fit())
    writer.open_destination = destination
    output = BytesIO()
    writer.write(output)

    assert destination.page == page.indirect_reference
    assert caplog.messages == []
    reader = PdfReader(output)
    open_destination = reader.open_destination
    assert isinstance(open_destination, Destination)
    assert open_destination.page == reader.pages[1].indirect_reference
    assert reader.get_destination_page_number(open_destination) == 1


def test_destination__direct_page_dictionary_becomes_null(caplog: pytest.LogCaptureFixture) -> None:
    """
    A destination built with a page dictionary that is no indirect object points to null.

    Such a dictionary has no reference to write, and an inline copy is no valid page
    entry, so the destination gets null, which viewers treat as no page, and a warning.
    ISO 32000-2:2020, 12.3.2.2, Table 149.
    """
    destination = Destination("Lost page", DictionaryObject({NameObject("/Type"): NameObject("/Page")}), Fit.fit())

    assert isinstance(destination.page, NullObject)
    assert caplog.messages == [
        "The page of destination 'Lost page' is not an indirect object; the destination points to null"
    ]


@pytest.mark.parametrize(
    ("annotation_objects", "cycle"),
    [
        # The direct appearance dictionary links back to the annotation.
        (
            [b"<< /Type /Annot /Subtype /Widget /Rect [0 0 10 10] /AP << /N 4 0 R >> >>"],
            ["/AP", "/N"],
        ),
        # The same, but going through another dictionary first.
        (
            [
                b"<< /Type /Annot /Subtype /Widget /Rect [0 0 10 10] /AP << /N 5 0 R >> >>",
                b"<< /N 4 0 R >>",
            ],
            ["/AP", "/N", "/N"],
        ),
    ],
    ids=["self-reference", "two-node-cycle"],
)
def test_dictionary_object__clone__cycle_through_direct_dictionary(
    annotation_objects: list[bytes], cycle: list[str]
) -> None:
    """A cycle of /N links through a direct dictionary is cloned without recursing endlessly."""
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] /Annots [4 0 R] >>",
        *annotation_objects,
    ]
    object_count = len(objects)
    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for num, obj in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % num + obj + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n" % (object_count + 1)
    out += b"0000000000 65535 f \n"
    for offset in offsets:
        out += b"%010d 00000 n \n" % offset
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (object_count + 1, xref)
    data = bytes(out)

    def get_annotation(page: DictionaryObject) -> DictionaryObject:
        annotations = cast(ArrayObject, page["/Annots"])
        assert len(annotations) == 1
        return cast(DictionaryObject, annotations[0].get_object())

    def follow_cycle(start: DictionaryObject) -> DictionaryObject:
        target = start
        for key in cycle:
            target = cast(DictionaryObject, target[key])
        return target

    writer = PdfWriter()
    writer.append(BytesIO(data))
    assert len(writer.pages) == 1
    # The cycle is kept: following it leads back to the annotation itself.
    annotation = get_annotation(writer.pages[0])
    assert follow_cycle(annotation) is annotation

    # Merging a page clones its annotations with force_duplicate=True. The
    # annotation of the page may then be another copy than the one within the
    # cycle, but the cycle itself is kept within the destination writer.
    destination = PdfWriter()
    page = destination.add_blank_page(200, 200)
    page.merge_page(PdfReader(BytesIO(data)).pages[0])
    target = follow_cycle(get_annotation(page))
    assert target["/Subtype"] == NameObject("/Widget")
    assert target.indirect_reference is not None
    assert target.indirect_reference.pdf is destination
    assert follow_cycle(target) is target


def test_dictionary_object__clone__chain_with_direct_dictionary() -> None:
    """A chain of /Next links can continue with a direct dictionary and end with any object."""
    source = PdfWriter()
    last = DictionaryObject({NameObject("/Title"): TextStringObject("last"), NameObject("/Next"): NullObject()})
    middle = source._add_object(
        DictionaryObject({NameObject("/Title"): TextStringObject("middle"), NameObject("/Next"): last})
    )
    first = source._add_object(
        DictionaryObject({NameObject("/Title"): TextStringObject("first"), NameObject("/Next"): middle})
    )

    destination = PdfWriter()
    clone = cast(DictionaryObject, first.get_object()).clone(destination)

    assert clone["/Title"] == TextStringObject("first")
    assert clone.indirect_reference is not None
    assert clone.indirect_reference.pdf is destination
    middle_clone = cast(DictionaryObject, clone["/Next"])
    assert middle_clone["/Title"] == TextStringObject("middle")
    assert middle_clone.indirect_reference is not None
    assert middle_clone.indirect_reference.pdf is destination
    last_clone = cast(DictionaryObject, middle_clone["/Next"])
    assert last_clone == last
    assert last_clone is not last
    assert getattr(last_clone, "indirect_reference", None) is None
