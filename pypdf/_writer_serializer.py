"""Serialization of a :class:`~pypdf.PdfWriter` into a complete PDF file."""

from typing import TYPE_CHECKING

from ._utils import StreamType
from .constants import TrailerKeys
from .generic import DictionaryObject, NameObject, NumberObject

if TYPE_CHECKING:
    from ._writer import PdfWriter


class PdfFileSerializer:
    """
    Write the objects of a :class:`~pypdf.PdfWriter` as a complete PDF file.

    A complete (non-incremental) PDF file consists of the header, the body with
    all indirect objects, the cross-reference table and the trailer. Incremental
    updates are written by the writer itself.
    """

    def __init__(self, writer: "PdfWriter") -> None:
        self._writer = writer

    def write(self, stream: StreamType) -> None:
        """Write the header, body, cross-reference table and trailer to the stream."""
        object_positions, free_objects = self._write_pdf_structure(stream)
        xref_location = self._write_xref_table(stream, object_positions, free_objects)
        self._write_trailer(stream, xref_location)

    def _write_pdf_structure(self, stream: StreamType) -> tuple[list[int], list[int]]:
        writer = self._writer
        object_positions = []
        free_objects = []
        stream.write(writer.pdf_header.encode() + b"\n")
        stream.write(b"%\xE2\xE3\xCF\xD3\n")

        for idnum, obj in enumerate(writer._objects, start=1):
            if obj is not None:
                object_positions.append(stream.tell())
                stream.write(f"{idnum} 0 obj\n".encode())
                if writer._encryption and obj != writer._encrypt_entry:
                    obj = writer._encryption.encrypt_object(obj, idnum, 0)
                obj.write_to_stream(stream)
                stream.write(b"\nendobj\n")
            else:
                object_positions.append(-1)
                free_objects.append(idnum)
        free_objects.append(0)  # add 0 to loop in accordance with specification
        return object_positions, free_objects

    def _write_xref_table(
        self, stream: StreamType, object_positions: list[int], free_objects: list[int]
    ) -> int:
        xref_location = stream.tell()
        stream.write(b"xref\n")
        stream.write(f"0 {len(self._writer._objects) + 1}\n".encode())
        stream.write(f"{free_objects[0]:0>10} {65535:0>5} f \n".encode())
        free_idx = 1
        for offset in object_positions:
            if offset > 0:
                stream.write(f"{offset:0>10} {0:0>5} n \n".encode())
            else:
                stream.write(f"{free_objects[free_idx]:0>10} {1:0>5} f \n".encode())
                free_idx += 1
        return xref_location

    def _write_trailer(self, stream: StreamType, xref_location: int) -> None:
        """
        Write the PDF trailer to the stream.

        To quote the PDF specification:
            [The] trailer [gives] the location of the cross-reference table and
            of certain special objects within the body of the file.
        """
        writer = self._writer
        stream.write(b"trailer\n")
        trailer = DictionaryObject(
            {
                NameObject(TrailerKeys.SIZE): NumberObject(len(writer._objects) + 1),
                NameObject(TrailerKeys.ROOT): writer.root_object.indirect_reference,
            }
        )
        if writer._info is not None:
            trailer[NameObject(TrailerKeys.INFO)] = writer._info.indirect_reference
        if writer._file_identifiers is not None:
            trailer[NameObject(TrailerKeys.ID)] = writer._file_identifiers
        if writer._encrypt_entry:
            trailer[NameObject(TrailerKeys.ENCRYPT)] = writer._encrypt_entry.indirect_reference
        trailer.write_to_stream(stream)
        stream.write(f"\nstartxref\n{xref_location}\n%%EOF\n".encode())  # eof
