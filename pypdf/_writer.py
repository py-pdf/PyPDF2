# Copyright (c) 2006, Mathieu Fenniak
# Copyright (c) 2007, Ashish Kulkarni <kulkarni.ashish@gmail.com>
#
# All rights reserved.
#
# Redistribution and use in source and binary forms, with or without
# modification, are permitted provided that the following conditions are
# met:
#
# * Redistributions of source code must retain the above copyright notice,
# this list of conditions and the following disclaimer.
# * Redistributions in binary form must reproduce the above copyright notice,
# this list of conditions and the following disclaimer in the documentation
# and/or other materials provided with the distribution.
# * The name of the author may not be used to endorse or promote products
# derived from this software without specific prior written permission.
#
# THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS"
# AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
# IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE
# ARE DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT OWNER OR CONTRIBUTORS BE
# LIABLE FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR
# CONSEQUENTIAL DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF
# SUBSTITUTE GOODS OR SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS
# INTERRUPTION) HOWEVER CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN
# CONTRACT, STRICT LIABILITY, OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE)
# ARISING IN ANY WAY OUT OF THE USE OF THIS SOFTWARE, EVEN IF ADVISED OF THE
# POSSIBILITY OF SUCH DAMAGE.

import contextlib
import decimal
import enum
import re
import secrets
import struct
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from io import BytesIO, FileIO, IOBase
from itertools import pairwise
from pathlib import Path
from re import Pattern
from types import TracebackType
from typing import (
    IO,
    Any,
    Literal,
    NoReturn,
    cast,
)

if sys.version_info >= (3, 11):
    from typing import Self
else:
    from typing_extensions import Self

from ._configuration import get_configuration
from ._doc_common import DocumentInformation, PdfDocCommon
from ._encryption import EncryptAlgorithm, Encryption
from ._page import PageObject, Transformation
from ._page_labels import _collect_page_label_nums, nums_clear_range, nums_insert, nums_next
from ._reader import PdfReader
from ._utils import (
    StrByteType,
    StreamType,
    _get_max_pdf_version_header,
    deprecate_positional_arguments,
    deprecate_with_replacement,
    deprecation_with_replacement,
    logger_warning,
)
from .actions import Action
from .constants import (
    AnnotationDictionaryAttributes,
    CatalogAttributes,
    Core,
    FieldDictionaryAttributes,
    GoToActionArguments,
    ImageType,
    InteractiveFormDictEntries,
    OutlineFontFlag,
    PageAttributes,
    PageLabelStyle,
    PagesAttributes,
    TrailerKeys,
    UserAccessPermissions,
)
from .errors import LimitReachedError, PdfReadError, PyPdfError
from .generic import (
    PAGE_FIT,
    ArrayObject,
    BooleanObject,
    ByteStringObject,
    ContentStream,
    Destination,
    DictionaryObject,
    EmbeddedFile,
    Fit,
    FloatObject,
    IndirectObject,
    NamedReferenceLink,
    NameObject,
    NullObject,
    NumberObject,
    PdfObject,
    RectangleObject,
    ReferenceLink,
    StreamObject,
    TextStringObject,
    TreeObject,
    ViewerPreferences,
    create_string_object,
    extract_links,
    hex_to_rgb,
    is_null_or_none,
)
from .generic._appearance_stream import TextStreamAppearance
from .pagerange import PageRange, PageRangeSpec
from .types import (
    AnnotationSubtype,
    BorderArrayType,
    LayoutType,
    OutlineItemType,
    OutlineType,
    PagemodeType,
)
from .xmp import XmpInformation

ALL_DOCUMENT_PERMISSIONS = UserAccessPermissions.all()


class ObjectDeletionFlag(enum.IntFlag):
    NONE = 0
    TEXT = enum.auto()
    LINKS = enum.auto()
    ATTACHMENTS = enum.auto()
    OBJECTS_3D = enum.auto()
    ALL_ANNOTATIONS = enum.auto()
    XOBJECT_IMAGES = enum.auto()
    INLINE_IMAGES = enum.auto()
    DRAWING_IMAGES = enum.auto()
    IMAGES = XOBJECT_IMAGES | INLINE_IMAGES | DRAWING_IMAGES


_TEXT_SHOWING_OPERATORS = (b"Tj", b"TJ", b"'", b'"')


# Building the index reads the whole /Names array, which costs more than it saves
# when a document adds only a few named destinations.
_NAMED_DESTINATION_INDEX_MINIMUM = 32


class _NamedDestinationIndex:
    """
    Look up and insert named destinations in a ``/Names`` array without scanning it.

    ``PdfWriter.merge`` adds the named destinations of a document one by one, and both
    looking each one up in the growing array and inserting it there take quadratic time.
    The string entries are kept in a set instead, as only strings compare equal to a title.
    If the keys are sorted strings, the new destinations are collected and sorted into the
    array once by ``flush``: inserting each one before the first greater key gives the same
    order as this stable sort. Other arrays are scanned as before.
    """

    def __init__(self, *, is_enabled: bool) -> None:
        self._is_enabled = is_enabled
        self._names: list[Any] | None = None
        self._length = 0
        self._strings: set[str] = set()
        self._is_sorted = False
        self._pending: list[tuple[str, Any]] = []

    def _update(self, names: list[Any]) -> None:
        if names is self._names and len(names) == self._length:
            return
        self.flush()
        self._names = names
        self._length = len(names)
        self._strings = {entry for entry in names if isinstance(entry, str)}
        keys = names[::2]
        self._is_sorted = (
            self._length % 2 == 0
            and all(isinstance(key, str) for key in keys)
            and all(previous <= key for previous, key in pairwise(keys))
        )

    def contains(self, container: Any, title: Any) -> bool:
        if isinstance(container, IndirectObject):
            container = container.get_object()
        if not self._is_enabled or not isinstance(container, list) or not isinstance(title, str):
            return title in container
        self._update(container)
        return title in self._strings

    def insert(self, names: list[Any], title: Any, destination: Any) -> bool:
        """Insert like ``PdfWriter.add_named_destination_array``; return False if the array has to be scanned."""
        if not self._is_enabled:
            return False
        self._update(names)
        if not self._is_sorted or not isinstance(title, str):
            self.flush()
            return False
        self._pending.append((title, destination))
        self._strings.add(title)
        return True

    def record_insertion(self, names: list[Any], title: Any) -> None:
        """Update the index after ``add_named_destination_array`` inserted ``title`` into ``names``."""
        if names is self._names and isinstance(title, str):
            self._strings.add(title)
            self._length = len(names)

    def flush(self) -> None:
        if not self._pending:
            return
        names = self._names
        assert names is not None, "mypy"
        pairs = [(names[i], names[i + 1]) for i in range(0, len(names), 2)]
        pairs += [(TextStringObject(title), destination) for title, destination in self._pending]
        pairs.sort(key=lambda pair: pair[0])
        names[:] = [entry for pair in pairs for entry in pair]
        self._pending = []
        self._length = len(names)


class _RootPagePrefix:
    """
    Track how many of the first kids of the root ``/Pages`` node are pages, each of them once.

    For a page number below that count, the tree walk in ``PdfDocCommon._get_page_in_node``
    stops at the root's kid with the same index, so ``PdfWriter`` can skip it. The kids are
    checked only as far as needed and only once while the same ``/Kids`` array keeps its
    length. ``PdfWriter._add_page`` reports the pages it inserts; any other change to the
    length of the array makes the next lookup check the kids again.
    """

    def __init__(self) -> None:
        self._kids: ArrayObject | None = None
        self._length = 0
        self._page_numbers: set[int] = set()
        self._has_other_kid = False

    def reset(self) -> None:
        self._kids = None

    def _update(self, kids: ArrayObject) -> None:
        if kids is self._kids and len(kids) == self._length:
            return
        self._kids = kids
        self._length = len(kids)
        self._page_numbers = set()
        self._has_other_kid = False

    def _is_new_page(self, kid: PdfObject) -> bool:
        """Check whether the kid is a page that is not in the prefix yet."""
        # Same checks as in the tree walk, which also rejects an object seen before.
        # The writer resolves a reference by its object number only.
        if not isinstance(kid, IndirectObject) or kid.idnum in self._page_numbers:
            return False
        page = kid.get_object()
        return isinstance(page, DictionaryObject) and page.get("/Type") == "/Page"

    def contains(self, kids: ArrayObject, page_number: int) -> bool:
        self._update(kids)
        while not self._has_other_kid and len(self._page_numbers) <= page_number < len(kids):
            kid = kids[len(self._page_numbers)]
            if self._is_new_page(kid):
                self._page_numbers.add(kid.idnum)
            else:
                self._has_other_kid = True
        return page_number < len(self._page_numbers)

    def record_insertion(self, kids: ArrayObject, index: int) -> None:
        """Update the count after ``PdfWriter._add_page`` inserted a page at this index of the kids."""
        if kids is not self._kids or len(kids) != self._length + 1:
            self.reset()
            return
        self._length += 1
        if index > len(self._page_numbers):
            return
        kid = kids[index]
        if not self._is_new_page(kid):
            self.reset()
            return
        self._page_numbers.add(kid.idnum)


class PdfWriter(PdfDocCommon):
    """
    Write a PDF file out, given pages produced by another class or through
    cloning a PDF file during initialization.

    Typically data is added from a :class:`PdfReader<pypdf.PdfReader>`.

    Args:
        clone_from: identical to fileobj (for compatibility)

        incremental: If true, loads the document and set the PdfWriter in incremental mode.

            When writing incrementally, the original document is written first and new/modified
            content is appended. To be used for signed document/forms to keep signature valid.
            Encryption is not supported in this mode: calling ``encrypt`` or writing changes to an
            encrypted document raises a ``NotImplementedError``.

        full: If true, loads all the objects (always full if incremental = True).
            This parameter may allow loading large PDFs.

        strict: If true, pypdf will raise an exception if a PDF does not follow the specification.
            If false, pypdf will try to be forgiving and do something reasonable, but it will log
            a warning message. It is a best-effort approach.

        keep_initial_header: If true, the PDF header of the cloned document is kept
            when using ``clone_from`` in non-incremental mode.

    """

    incremental: bool
    """
    Returns if the PdfWriter object has been started in incremental mode.
    """

    _objects: list[PdfObject | None]
    """
    The indirect objects in the PDF.
    For the incremental case, it will be filled with None
    in clone_reader_document_root.
    """

    _id_translated: dict[int, dict[tuple[int, int] | Literal["PreventGC"], Any]]
    """
    List of already translated IDs.
    dict[id(pdf)][(idnum, generation)]
    """

    _reader: PdfReader | None
    """
    The document being appended to, in incremental mode only.
    """

    def __init__(
        self,
        fileobj: PdfReader | StrByteType | Path | None = "",
        clone_from: PdfReader | StrByteType | Path | None = None,
        incremental: bool = False,
        full: bool = False,
        strict: bool = False,
        *,
        keep_initial_header: bool = False,
        incremental_clone_object_count_limit: int | None = 500_000,
        incremental_clone_object_id_limit: int | None = 1_000_000,
    ) -> None:
        self.strict = strict
        """
        If true, pypdf will raise an exception if a PDF does not follow the specification.
        If false, pypdf will try to be forgiving and do something reasonable, but it will log
        a warning message. It is a best-effort approach.
        """

        self.incremental = incremental or full

        self._objects = []

        self._original_hash: list[int] = []
        """
        List of hashes after import; used to identify changes.
        """

        self._idnum_hash: dict[bytes, tuple[IndirectObject, list[IndirectObject]]] = {}
        """
        Maps hash values of indirect objects to the list of IndirectObjects.
        This is used for compression.
        """

        self._id_translated = {}

        self._info_obj: PdfObject | None
        """The PDF files's document information dictionary,
        defined by Info in the PDF file's trailer dictionary."""

        self._reader = None

        self._file_identifiers: ArrayObject | None = None
        """The PDF file identifier,
        defined by the ID in the PDF file's trailer dictionary."""

        self._unresolved_links: list[tuple[ReferenceLink, ReferenceLink]] = []
        "Tracks links in pages added to the writer for resolving later."
        self._merged_in_pages: dict[IndirectObject | None, IndirectObject | None] = {}
        "Tracks pages added to the writer and what page they turned into."

        # Security parameters.
        self._incremental_clone_object_count_limit = (
            incremental_clone_object_count_limit
            if isinstance(incremental_clone_object_count_limit, int)
            else sys.maxsize
        )
        self._incremental_clone_object_id_limit = (
            incremental_clone_object_id_limit if isinstance(incremental_clone_object_id_limit, int) else sys.maxsize
        )

        if self.incremental:
            if isinstance(fileobj, (str, Path)):
                with open(fileobj, "rb") as f:
                    fileobj = BytesIO(f.read(-1))
            if isinstance(fileobj, BytesIO):
                fileobj = PdfReader(fileobj)
            if not isinstance(fileobj, PdfReader):
                raise PyPdfError("Invalid type for incremental mode")
            self._reader = fileobj  # prev content is in _reader.stream
            self._header = fileobj.pdf_header.encode()
            self._readonly = True  # TODO: to be analysed
        else:
            self._header = b"%PDF-1.3"
            self._info_obj = self._add_object(
                DictionaryObject(
                    {NameObject("/Producer"): create_string_object("pypdf")}
                )
            )

        def _get_clone_from(
            fileobj: PdfReader | str | Path | IO[Any] | BytesIO | None,
            clone_from: PdfReader | str | Path | IO[Any] | BytesIO | None,
        ) -> PdfReader | str | Path | IO[Any] | BytesIO | None:
            if isinstance(fileobj, (str, Path, IO, BytesIO)) and (
                fileobj == "" or clone_from is not None
            ):
                return clone_from
            cloning = True
            if isinstance(fileobj, (str, Path)):
                fileobj_path = Path(fileobj)
                if not fileobj_path.exists() or fileobj_path.stat().st_size == 0:
                    cloning = False
            elif isinstance(fileobj, (IOBase, BytesIO)):
                t = fileobj.tell()
                if fileobj.seek(0, 2) == 0:
                    cloning = False
                fileobj.seek(t, 0)
            if cloning:
                clone_from = fileobj
            return clone_from

        clone_from = _get_clone_from(fileobj, clone_from)
        # To prevent overwriting
        self.temp_fileobj = fileobj
        self.fileobj = ""
        self._with_as_usage = False
        # A document cloned from fileobj is not written back to it by __exit__.
        self._is_cloned_from_fileobj = clone_from is not None and clone_from is fileobj
        # The root of our page tree node
        pages = DictionaryObject(
            {
                NameObject(PagesAttributes.TYPE): NameObject("/Pages"),
                NameObject(PagesAttributes.COUNT): NumberObject(0),
                NameObject(PagesAttributes.KIDS): ArrayObject(),
            }
        )
        self.flattened_pages = []
        self._root_page_prefix = _RootPagePrefix()
        self._page_id2num: dict[int, int] = {}
        self._encryption: Encryption | None = None
        self._encrypt_entry: DictionaryObject | None = None

        if clone_from is not None:
            if not isinstance(clone_from, PdfReader):
                clone_from = PdfReader(clone_from)
            self.clone_document_from_reader(clone_from)
            if keep_initial_header and not self.incremental:
                self._header = clone_from.pdf_header.encode()
        else:
            self._pages = self._add_object(pages)
            self._root_object = DictionaryObject(
                {
                    NameObject(PagesAttributes.TYPE): NameObject(Core.CATALOG),
                    NameObject(Core.PAGES): self._pages,
                }
            )
            self._add_object(self._root_object)
        if full and not incremental:
            self.incremental = False
        if isinstance(self._file_identifiers, list):
            if isinstance(self._file_identifiers[0], TextStringObject):
                self._file_identifiers[0] = ByteStringObject(self._file_identifiers[0].original_bytes)
            if isinstance(self._file_identifiers[1], TextStringObject):
                self._file_identifiers[1] = ByteStringObject(self._file_identifiers[1].original_bytes)

    # for commonality
    @property
    def is_encrypted(self) -> bool:
        """
        Read-only boolean property showing whether this PDF file is encrypted.

        Note that this property, if true, will remain true even after the
        :meth:`decrypt()<pypdf.PdfReader.decrypt>` method is called.
        """
        return False

    @property
    def root_object(self) -> DictionaryObject:
        """
        Provide direct access to PDF Structure.

        Note:
            Recommended only for read access.

        """
        return self._root_object

    @property
    def _info(self) -> DictionaryObject | None:
        """
        Provide access to "/Info". Standardized with PdfReader.

        Returns:
            /Info Dictionary; None if the entry does not exist

        """
        return (
            None
            if self._info_obj is None
            else cast(DictionaryObject, self._info_obj.get_object())
        )

    @_info.setter
    def _info(self, value: IndirectObject | DictionaryObject | None) -> None:
        if value is None:
            with contextlib.suppress(KeyError, AttributeError):
                self._objects[self._info_obj.indirect_reference.idnum - 1] = None  # type: ignore[union-attr]
            self._info_obj = None
        else:
            if self._info_obj is None:
                self._info_obj = self._add_object(DictionaryObject())
            obj = cast(DictionaryObject, self._info_obj.get_object())
            obj.clear()
            obj.update(cast(DictionaryObject, value.get_object()))

    @property
    def xmp_metadata(self) -> XmpInformation | None:
        """XMP (Extensible Metadata Platform) data."""
        return cast(XmpInformation, self.root_object.xmp_metadata)

    @xmp_metadata.setter
    def xmp_metadata(self, value: XmpInformation | bytes | None) -> None:
        """XMP (Extensible Metadata Platform) data."""
        if value is None:
            if "/Metadata" in self.root_object:
                del self.root_object["/Metadata"]
            return

        metadata = self.root_object.get("/Metadata", None)
        if not isinstance(metadata, IndirectObject):
            if metadata is not None:
                del self.root_object["/Metadata"]
            metadata_stream = StreamObject()
            stream_reference = self._add_object(metadata_stream)
            self.root_object[NameObject("/Metadata")] = stream_reference
        else:
            metadata_stream = cast(StreamObject, metadata.get_object())

        if isinstance(value, XmpInformation):
            bytes_data = value.stream.get_data()
        else:
            bytes_data = value
        metadata_stream.set_data(bytes_data)

    def __enter__(self) -> Self:
        """Store that the writer is used by 'with', so that __exit__ writes to fileobj."""
        self._with_as_usage = True
        self.fileobj = self.temp_fileobj  # type: ignore[assignment]
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Write data to the fileobj."""
        if self.fileobj and not self._is_cloned_from_fileobj:
            self.write(self.fileobj)

    @property
    def pdf_header(self) -> str:
        """
        Read/Write property of the PDF header that is written.

        This should be something like ``'%PDF-1.5'``. It is recommended to set
        the lowest version that supports all features which are used within the
        PDF file.

        Note: `pdf_header` returns a string but accepts bytes or str for writing
        """
        return self._header.decode()

    @pdf_header.setter
    def pdf_header(self, new_header: str | bytes) -> None:
        if isinstance(new_header, str):
            new_header = new_header.encode()
        self._header = new_header

    def _add_object(self, obj: PdfObject) -> IndirectObject:
        if (
            getattr(obj, "indirect_reference", None) is not None
            and obj.indirect_reference.pdf == self  # type: ignore[union-attr]
        ):
            return obj.indirect_reference  # type: ignore[return-value]
        # check for /Contents in Pages (/Contents in annotations are strings)
        if isinstance(obj, DictionaryObject) and isinstance(
            obj.get(PageAttributes.CONTENTS, None), (ArrayObject, DictionaryObject)
        ):
            obj[NameObject(PageAttributes.CONTENTS)] = self._add_object(obj[PageAttributes.CONTENTS])
        self._objects.append(obj)
        obj.indirect_reference = IndirectObject(len(self._objects), 0, self)
        return obj.indirect_reference

    def get_object(
        self,
        indirect_reference: int | IndirectObject,
    ) -> PdfObject:
        if isinstance(indirect_reference, int):
            obj = self._objects[indirect_reference - 1]
        elif indirect_reference.pdf != self:
            raise ValueError("PDF must be self")
        else:
            obj = self._objects[indirect_reference.idnum - 1]
        if obj is None:
            raise PdfReadError(f"Object {indirect_reference!r} not found!")
        return obj

    def _replace_object(
        self,
        indirect_reference: int | IndirectObject,
        obj: PdfObject,
    ) -> PdfObject:
        if isinstance(indirect_reference, IndirectObject):
            if indirect_reference.pdf != self:
                raise ValueError("PDF must be self")
            indirect_reference = indirect_reference.idnum
        gen = self._objects[indirect_reference - 1].indirect_reference.generation  # type: ignore[union-attr]
        if (
            getattr(obj, "indirect_reference", None) is not None
            and obj.indirect_reference.pdf != self  # type: ignore[union-attr]
        ):
            obj = obj.clone(self)
        self._objects[indirect_reference - 1] = obj
        obj.indirect_reference = IndirectObject(indirect_reference, gen, self)

        assert isinstance(obj, PdfObject), "mypy"
        return obj

    def _add_page(
        self,
        page: PageObject,
        index: int,
        excluded_keys: Iterable[str] = (),
    ) -> PageObject:
        if not isinstance(page, PageObject) or page.get(PagesAttributes.TYPE, None) != Core.PAGE:
            raise ValueError("Invalid page object")
        assert self.flattened_pages is not None, "mypy"
        page_org = page
        excluded_keys = list(excluded_keys)
        excluded_keys += [PagesAttributes.PARENT, "/StructParents"]
        # Acrobat does not accept two indirect references pointing on the same
        # page; therefore in order to add multiple copies of the same
        # page, we need to create a new dictionary for the page, however the
        # objects below (including content) are not duplicated:
        try:  # delete an already existing page
            del self._id_translated[id(page_org.indirect_reference.pdf)][  # type: ignore[union-attr]
                (
                    page_org.indirect_reference.idnum,  # type: ignore[union-attr]
                    page_org.indirect_reference.generation,  # type: ignore[union-attr]
                )
            ]
        except MemoryError:  # pragma: no cover  # TODO: BLE001
            raise
        except Exception:
            pass

        page = cast(
            "PageObject", page_org.clone(self, False, excluded_keys).get_object()
        )
        if self.incremental and page_org.pdf == self._reader:
            # Cloning reuses the object numbers of the reader, which can replace pages of the tree.
            self._root_page_prefix.reset()
        if page_org.pdf is not None:
            other = page_org.pdf.pdf_header
            self.pdf_header = _get_max_pdf_version_header(self.pdf_header, other)

        node, idx = self._get_page_in_node(index)
        page[NameObject(PagesAttributes.PARENT)] = node.indirect_reference

        kids = cast(ArrayObject, node[PagesAttributes.KIDS])
        if idx >= 0:
            kids.insert(idx, page.indirect_reference)
            self.flattened_pages.insert(index, page)
        else:
            idx = len(kids)
            kids.append(page.indirect_reference)
            self.flattened_pages.append(page)
        self._root_page_prefix.record_insertion(kids, idx)
        current: PdfObject | None = node
        recurse = 0
        while not is_null_or_none(current):
            assert current is not None, "mypy"  # guarded by is_null_or_none
            node_dict = cast(DictionaryObject, current.get_object())
            node_dict[NameObject(PagesAttributes.COUNT)] = NumberObject(cast(int, node_dict[PagesAttributes.COUNT]) + 1)
            current = node_dict.get(PagesAttributes.PARENT, None)
            recurse += 1
            if recurse > 1000:
                raise PyPdfError("Too many recursive calls!")

        if page_org.pdf is not None:
            # the page may contain links to other pages, and those other
            # pages may or may not already be added.  we store the
            # information we need, so that we can resolve the references
            # later.
            if "/Annots" not in excluded_keys:
                self._unresolved_links.extend(extract_links(page, page_org))
            self._merged_in_pages[page_org.indirect_reference] = page.indirect_reference

        return page

    def _get_page_in_node(self, page_number: int) -> tuple[DictionaryObject, int]:
        top = cast(DictionaryObject, self.root_object["/Pages"])
        count = top.get("/Count", 1)
        kids = top.get("/Kids")
        # Below the root's /Count, the tree walk returns the root and the page number
        # if all kids up to that index are pages.
        if (
            isinstance(count, int)
            and 0 <= page_number < count
            and isinstance(kids, ArrayObject)
            and self._root_page_prefix.contains(kids, page_number)
        ):
            return top, page_number
        return super()._get_page_in_node(page_number)

    def set_need_appearances_writer(self, state: bool = True) -> None:
        """
        Sets the "NeedAppearances" flag in the PDF writer.

        The "NeedAppearances" flag indicates whether the appearance dictionary
        for form fields should be automatically generated by the PDF viewer or
        if the embedded appearance should be used.

        Args:
            state: The actual value of the NeedAppearances flag.

        Returns:
            None

        """
        # See §12.7.2 and §7.7.2 for more information:
        # https://opensource.adobe.com/dc-acrobat-sdk-docs/pdfstandards/PDF32000_2008.pdf
        try:
            # get the AcroForm tree
            if CatalogAttributes.ACRO_FORM not in self._root_object:
                self._root_object[
                    NameObject(CatalogAttributes.ACRO_FORM)
                ] = self._add_object(DictionaryObject())

            need_appearances = NameObject(InteractiveFormDictEntries.NeedAppearances)
            cast(DictionaryObject, self._root_object[CatalogAttributes.ACRO_FORM])[
                need_appearances
            ] = BooleanObject(state)
        except MemoryError:  # pragma: no cover  # TODO: BLE001
            raise
        except Exception as exc:  # pragma: no cover
            logger_warning(
                "set_need_appearances_writer(%(state)s) catch : %(exc)s",
                source=__name__,
                state=state,
                exc=exc,
            )

    def create_viewer_preferences(self) -> ViewerPreferences:
        o = ViewerPreferences()
        self._root_object[
            NameObject(CatalogAttributes.VIEWER_PREFERENCES)
        ] = self._add_object(o)
        return o

    def add_page(
        self,
        page: PageObject,
        excluded_keys: Iterable[str] = (),
    ) -> PageObject:
        """
        Add a page to this PDF file.

        Recommended for advanced usage including the adequate excluded_keys.

        The page is usually acquired from a :class:`PdfReader<pypdf.PdfReader>`
        instance.

        Args:
            page: The page to add to the document. Should be
                an instance of :class:`PageObject<pypdf._page.PageObject>`
            excluded_keys:

        Returns:
            The added PageObject.

        """
        assert self.flattened_pages is not None, "mypy"
        return self._add_page(page, len(self.flattened_pages), excluded_keys)

    def insert_page(
        self,
        page: PageObject,
        index: int = 0,
        excluded_keys: Iterable[str] = (),
    ) -> PageObject:
        """
        Insert a page in this PDF file. The page is usually acquired from a
        :class:`PdfReader<pypdf.PdfReader>` instance.

        Args:
            page: The page to add to the document.
            index: Position at which the page will be inserted.
            excluded_keys:

        Returns:
            The added PageObject.

        """
        assert self.flattened_pages is not None, "mypy"
        if index < 0:
            index += len(self.flattened_pages)
        if index < 0:
            raise ValueError("Invalid index value")
        if index >= len(self.flattened_pages):
            return self.add_page(page, excluded_keys)
        return self._add_page(page, index, excluded_keys)

    def _get_page_number_by_indirect(
        self, indirect_reference: int | NullObject | IndirectObject | None
    ) -> int | None:
        """
        Retrieve the page number from an indirect reference.

        The index of every page is remembered. As pages are added, inserted and
        removed, an index is only trusted after checking the page at that
        position; otherwise the index is rebuilt.

        Args:
            indirect_reference: The indirect reference to locate.

        Returns:
            The page number or None

        """
        # To provide same function as in PdfReader
        if is_null_or_none(indirect_reference):
            return None
        assert indirect_reference is not None, "mypy"
        if isinstance(indirect_reference, IndirectObject):
            if indirect_reference.pdf is not self:
                # A page of another document is not a page of this one.
                return None
            idnum = indirect_reference.idnum
        else:
            idnum = cast(int, indirect_reference)
        # A writer starts with an empty page list; only _flatten() sets it to
        # None, while it rebuilds the list. Every page of a writer is an
        # indirect object.
        assert self.flattened_pages is not None, "mypy"
        pages = self.flattened_pages

        # The remembered number is still right if the page at that position
        # has this object number.
        number = self._page_id2num.get(idnum)
        if (
            number is not None
            and number < len(pages)
            and cast(IndirectObject, pages[number].indirect_reference).idnum == idnum
        ):
            return number

        # Pages were added, inserted or removed since the numbers were
        # remembered, or the object is no page of this writer. A page that
        # appears twice keeps its first position.
        self._page_id2num = {}
        for index, page in enumerate(pages):
            self._page_id2num.setdefault(cast(IndirectObject, page.indirect_reference).idnum, index)
        return self._page_id2num.get(idnum)

    def add_blank_page(
        self, width: float | None = None, height: float | None = None
    ) -> PageObject:
        """
        Append a blank page to this PDF file and return it.

        If no page size is specified, use the size of the last page.

        Args:
            width: The width of the new page expressed in default user
                space units.
            height: The height of the new page expressed in default
                user space units.

        Returns:
            The newly appended page.

        Raises:
            PageSizeNotDefinedError: if width and height are not defined
                and previous page does not exist.

        """
        page = PageObject.create_blank_page(self, width, height)
        return self.add_page(page)

    def insert_blank_page(
        self,
        width: float | decimal.Decimal | None = None,
        height: float | decimal.Decimal | None = None,
        index: int = 0,
    ) -> PageObject:
        """
        Insert a blank page to this PDF file and return it.

        If no page size is specified for a dimension, use the size of the last page.

        Args:
            width: The width of the new page in default user space units.
            height: The height of the new page in default user space units.
            index: Position to add the page.

        Returns:
            The newly inserted page.

        Raises:
            PageSizeNotDefinedError: if width and height are not defined
                and previous page does not exist.
            IndexError: Index is outside of [-self.get_num_pages(), self.get_num_pages()]
        """
        num_pages = self.get_num_pages()
        if abs(index) > num_pages:
            raise IndexError(f"Index should be in range [-{num_pages}, {num_pages}]")

        if num_pages:
            # Use the chosen index, but do not exceed the available pages
            fixed_index = min(index, num_pages - 1)
            mediabox = self.pages[fixed_index].mediabox
            if width is None or width <= 0:
                width = mediabox.width
            if height is None or height <= 0:
                height = mediabox.height

        page = PageObject.create_blank_page(self, width, height)
        self.insert_page(page, index)
        return page

    @property
    def open_destination(
        self,
    ) -> Destination | TextStringObject | ByteStringObject | None:
        return super().open_destination

    @open_destination.setter
    def open_destination(self, dest: str | Destination | PageObject | None) -> None:
        if dest is None:
            with contextlib.suppress(KeyError):
                del self._root_object["/OpenAction"]
        elif isinstance(dest, str):
            self._root_object[NameObject("/OpenAction")] = TextStringObject(dest)
        elif isinstance(dest, Destination):
            self._root_object[NameObject("/OpenAction")] = dest.dest_array
        elif isinstance(dest, PageObject):
            self._root_object[NameObject("/OpenAction")] = Destination(
                "Opening",
                dest.indirect_reference
                if dest.indirect_reference is not None
                else NullObject(),
                PAGE_FIT,
            ).dest_array

    def add_js(self, javascript: str) -> NoReturn:
        """
        Add JavaScript which will launch upon opening this PDF.

        Args:
            javascript: Your JavaScript.
        """
        deprecation_with_replacement("add_js", "add_open_action", "7.0.0")

    def add_open_action(self, action: Action) -> None:
        """
        Add an action to the document-level JavaScript name tree.

        Args:
            action: The action to add.

        Example:
            This will launch the print window when the PDF is opened.

            >>> from pypdf import PdfWriter
            >>> from pypdf.actions import JavaScript
            >>> output = PdfWriter()
            >>> output.add_open_action(JavaScript("this.print({bUI:true,bSilent:false,bShrinkToFit:true});"))
        """
        return Action._create_open_action(self, action)

    def add_attachment(self, filename: str, data: str | bytes) -> "EmbeddedFile":
        """
        Embed a file inside the PDF.

        Reference:
        https://opensource.adobe.com/dc-acrobat-sdk-docs/pdfstandards/PDF32000_2008.pdf
        Section 7.11.3

        Args:
            filename: The filename to display.
            data: The data in the file.

        Returns:
            EmbeddedFile instance for the newly created embedded file.

        """
        return EmbeddedFile._create_new(self, filename, data)

    def append_pages_from_reader(
        self,
        reader: PdfReader,
        after_page_append: Callable[[PageObject], None] | None = None,
    ) -> None:
        """
        Copy pages from reader to writer. Includes an optional callback
        parameter which is invoked after pages are appended to the writer.

        ``append`` should be preferred.

        Args:
            reader: a PdfReader object from which to copy page
                annotations to this writer object. The writer's annots
                will then be updated.
            after_page_append:
                Callback function that is invoked after each page is appended to
                the writer. Signature includes a reference to the appended page
                (delegates to append_pages_from_reader). The single parameter of
                the callback is a reference to the page just appended to the
                document.

        """
        reader_num_pages = len(reader.pages)
        # Copy pages from reader to writer
        for reader_page_number in range(reader_num_pages):
            reader_page = reader.pages[reader_page_number]
            writer_page = self.add_page(reader_page)
            # Trigger callback, pass writer page as parameter
            if callable(after_page_append):
                after_page_append(writer_page)

    def _merge_content_stream_to_page(
        self,
        page: PageObject,
        new_content_data: bytes,
    ) -> None:
        """
        Combines existing content stream(s) with new content (as bytes).

        Args:
            page: The page to which the new content data will be added.
            new_content_data: A binary-encoded new content stream, for
                instance the commands to draw an XObject.
        """
        # First resolve the existing page content. This always is an IndirectObject:
        # PDF Explained by John Whitington
        # https://www.oreilly.com/library/view/pdf-explained/9781449321581/ch04.html
        if NameObject("/Contents") in page:
            existing_content_ref = page[NameObject("/Contents")]
            existing_content = existing_content_ref.get_object()

            if isinstance(existing_content, ArrayObject):
                # Create a new StreamObject for the new_content_data
                new_stream_obj = StreamObject()
                new_stream_obj.set_data(new_content_data)
                existing_content.append(self._add_object(new_stream_obj))
                page[NameObject("/Contents")] = self._add_object(existing_content)
            if isinstance(existing_content, StreamObject):
                # Merge new content to existing StreamObject
                merged_data = existing_content.get_data() + b"\n" + new_content_data
                new_stream = StreamObject()
                new_stream.set_data(merged_data)
                page[NameObject("/Contents")] = self._add_object(new_stream)
        else:
            # If no existing content, then we have an empty page.
            # Create a new StreamObject in a new /Contents entry.
            new_stream = StreamObject()
            new_stream.set_data(new_content_data)
            page[NameObject("/Contents")] = self._add_object(new_stream)

    def _add_apstream_object(
            self,
            page: PageObject,
            appearance_stream_obj: StreamObject,
            object_name: str,
            x_offset: float,
            y_offset: float,
        ) -> None:
        """
        Adds an appearance stream to the page content in the form of
        an XObject.

        Args:
            page: The page to which to add the appearance stream.
            appearance_stream_obj: The appearance stream.
            object_name: The name of the appearance stream.
            x_offset: The horizontal offset for the appearance stream.
            y_offset: The vertical offset for the appearance stream.
        """
        pg_res = cast(DictionaryObject, page[PageAttributes.RESOURCES])
        # Always add the resolved stream object to the writer to get a new IndirectObject.
        # This ensures we have a valid IndirectObject managed by *this* writer.
        xobject_ref = self._add_object(appearance_stream_obj)
        xobject_name = NameObject(f"/Fm_{object_name}")._sanitize()
        if "/XObject" not in pg_res:
            pg_res[NameObject("/XObject")] = DictionaryObject()
        pg_xo_res  = cast(DictionaryObject, pg_res["/XObject"])
        if xobject_name not in pg_xo_res:
            pg_xo_res[xobject_name] = xobject_ref
        else:
            logger_warning(
                "XObject %(xobject_name)r already added to page resources. This might be an issue.",
                source=__name__,
                xobject_name=xobject_name,
            )
        xobject_cm = Transformation().translate(x_offset, y_offset)
        xobject_drawing_commands = f"q\n{xobject_cm._to_cm()}\n{xobject_name} Do\nQ".encode()
        self._merge_content_stream_to_page(page, xobject_drawing_commands)

    FFBITS_NUL = FieldDictionaryAttributes.FfBits(0)

    def update_page_form_field_values(
        self,
        page: PageObject | list[PageObject] | None,
        fields: Mapping[str, str | list[str] | tuple[str, str, float]],
        flags: FieldDictionaryAttributes.FfBits = FFBITS_NUL,
        auto_regenerate: bool | None = True,
        flatten: bool = False,
    ) -> None:
        """
        Update the form field values for a given page from a fields dictionary.

        Copy field texts and values from fields to page.
        If the field links to a parent object, add the information to the parent.

        Args:
            page: `PageObject` - references **PDF writer's page** where the
                annotations and field data will be updated.
                `List[Pageobject]` - provides list of pages to be processed.
                `None` - all pages.
            fields: a Python dictionary of:

                * field names (/T) as keys and text values (/V) as value
                * field names (/T) as keys and list of text values (/V) for multiple choice list
                * field names (/T) as keys and tuple of:
                    * text values (/V)
                    * font id (e.g. /F1, the font id must exist)
                    * font size (0 for autosize)

            flags: A set of flags from :class:`~pypdf.constants.FieldDictionaryAttributes.FfBits`.

            auto_regenerate: Set/unset the need_appearances flag;
                the flag is unchanged if auto_regenerate is None.

            flatten: Whether or not to flatten the annotation. If True, this adds the annotation's
                appearance stream to the page contents. Note that this option does not remove the
                annotation itself.

        """
        acro_form = self._root_object.get(CatalogAttributes.ACRO_FORM, NullObject()).get_object()
        if is_null_or_none(acro_form):
            raise PyPdfError("No /AcroForm dictionary in PDF of PdfWriter Object")
        acro_form = cast(DictionaryObject, acro_form)
        if InteractiveFormDictEntries.Fields not in acro_form:
            raise PyPdfError("No /Fields dictionary in PDF of PdfWriter Object")
        if isinstance(auto_regenerate, bool):
            self.set_need_appearances_writer(auto_regenerate)
        # Iterate through pages, update field values
        if page is None:
            page = list(self.pages)
        if isinstance(page, list):
            for p in page:
                if not is_null_or_none(p.get(PageAttributes.ANNOTS, NullObject()).get_object()):
                    # just to prevent warnings
                    self.update_page_form_field_values(p, fields, flags, None, flatten=flatten)
            return
        annotations = page.get(PageAttributes.ANNOTS, NullObject()).get_object()
        if is_null_or_none(annotations):
            logger_warning("No fields to update on this page", source=__name__)
            return
        appearance_stream_obj: StreamObject | None = None

        for annotation in annotations:
            annotation = cast(DictionaryObject, annotation.get_object())
            if annotation.get("/Subtype", "") != "/Widget":
                continue
            if "/FT" in annotation and "/T" in annotation:
                parent_annotation = annotation
            else:
                parent_annotation = annotation.get(
                    PageAttributes.PARENT, DictionaryObject()
                ).get_object()

            for field, value in fields.items():
                rectangle = cast(RectangleObject, annotation[AnnotationDictionaryAttributes.Rect])
                if not (
                    self._get_qualified_field_name(parent=parent_annotation) == field
                    or parent_annotation.get("/T", None) == field
                ):
                    continue
                if (
                    parent_annotation.get("/FT", None) == "/Ch"
                    and "/I" in parent_annotation
                ):
                    del parent_annotation["/I"]
                if flags:
                    annotation[NameObject(FieldDictionaryAttributes.Ff)] = NumberObject(flags)
                # Set the field value
                flatten_only = value is None and flatten
                if not flatten_only:  # Only change values if given by user and not flattening.
                    if isinstance(value, list):
                        lst = ArrayObject(TextStringObject(v) for v in value)
                        parent_annotation[NameObject(FieldDictionaryAttributes.V)] = lst
                    elif isinstance(value, tuple):
                        parent_annotation[NameObject(FieldDictionaryAttributes.V)] = TextStringObject(
                            value[0],
                        )
                    else:
                        parent_annotation[NameObject(FieldDictionaryAttributes.V)] = TextStringObject(value)
                # Get or create the field's appearance stream object
                if parent_annotation.get(FieldDictionaryAttributes.FT) == "/Btn":
                    # Checkbox button (no /FT found in Radio widgets);
                    # We can find the associated appearance stream object
                    # within the annotation.
                    # Flatten-only mode: keep the current value and stamp
                    # the appearance stream matching the current state.
                    current_state = (
                        annotation.get(
                            AnnotationDictionaryAttributes.AS,
                            parent_annotation.get(FieldDictionaryAttributes.V, "/Off"),
                        )
                        if flatten_only
                        else value
                    )
                    v = NameObject(current_state)
                    if AnnotationDictionaryAttributes.AP in annotation:
                        ap = cast(
                            DictionaryObject,
                            annotation[NameObject(AnnotationDictionaryAttributes.AP)],
                        )
                        normal_ap = cast(DictionaryObject, ap["/N"])
                        v = v if v in normal_ap else NameObject("/Off")
                        appearance_stream_obj = normal_ap.get(v)
                        if not flatten_only:
                            # Other cases will be updated through the for loop
                            annotation[NameObject(AnnotationDictionaryAttributes.AS)] = v
                            annotation[NameObject(FieldDictionaryAttributes.V)] = v
                    else:
                        # No /AP dictionary: there is no appearance to select,
                        # so only the value is set (the viewer generates the
                        # appearance, e.g. with /NeedAppearances).
                        logger_warning(
                            "No /AP dictionary in annotation; the appearance will not be updated",
                            source=__name__,
                        )
                        appearance_stream_obj = None
                        if not flatten_only:
                            annotation[NameObject(FieldDictionaryAttributes.V)] = v
                            # A stale /AS cannot select anything without /AP.
                            annotation.pop(
                                NameObject(AnnotationDictionaryAttributes.AS), None
                            )
                elif (
                    parent_annotation.get(FieldDictionaryAttributes.FT) == "/Tx"
                    or parent_annotation.get(FieldDictionaryAttributes.FT) == "/Ch"
                ):
                    # Textbox; we need to generate the appearance stream object
                    if isinstance(value, tuple):
                        appearance_stream_obj = TextStreamAppearance.from_text_annotation(
                            self, page, flatten, acro_form, parent_annotation, annotation, value[1], value[2]
                        )
                    else:
                        appearance_stream_obj = TextStreamAppearance.from_text_annotation(
                            self, page, flatten, acro_form, parent_annotation, annotation
                        )
                    # Add the appearance stream object
                    if AnnotationDictionaryAttributes.AP not in annotation:
                        annotation[NameObject(AnnotationDictionaryAttributes.AP)] = DictionaryObject(
                            {NameObject("/N"): self._add_object(appearance_stream_obj)}
                        )
                    elif "/N" not in (ap:= cast(DictionaryObject, annotation[AnnotationDictionaryAttributes.AP])):
                        cast(DictionaryObject, annotation[NameObject(AnnotationDictionaryAttributes.AP)])[
                            NameObject("/N")
                        ] = self._add_object(appearance_stream_obj)
                    else:  # [/AP][/N] exists
                        n = annotation[AnnotationDictionaryAttributes.AP]["/N"].indirect_reference.idnum  # type: ignore[index]
                        self._replace_object(n, appearance_stream_obj)
                elif (
                    annotation.get(FieldDictionaryAttributes.FT) == "/Sig"
                ):  # deprecated  # not implemented yet
                    logger_warning("Signature forms not implemented yet", source=__name__)

                if appearance_stream_obj and flatten:
                    self._add_apstream_object(page, appearance_stream_obj, field, rectangle[0], rectangle[1])

    def reattach_fields(
        self, page: PageObject | None = None
    ) -> list[DictionaryObject]:
        """
        Parse annotations within the page looking for orphan fields and
        reattach then into the Fields Structure.

        Args:
            page: page to analyze.
                  If none is provided, all pages will be analyzed.

        Returns:
            list of reattached fields.

        """
        lst = []
        if page is None:
            for p in self.pages:
                lst += self.reattach_fields(p)
            return lst

        acro_form = self._root_object.get(CatalogAttributes.ACRO_FORM, NullObject()).get_object()
        if is_null_or_none(acro_form):
            # Missing, null, or a reference to an object that does not exist
            acro_form = DictionaryObject()
            self._root_object[NameObject(CatalogAttributes.ACRO_FORM)] = acro_form
        af = cast(DictionaryObject, acro_form)
        field_array = af.get(InteractiveFormDictEntries.Fields, NullObject()).get_object()
        if is_null_or_none(field_array):
            field_array = ArrayObject()
            af[NameObject(InteractiveFormDictEntries.Fields)] = field_array
        fields = cast(ArrayObject, field_array)

        annotation_array = page.get("/Annots", NullObject()).get_object()
        if is_null_or_none(annotation_array):
            return lst
        annotations = cast(ArrayObject, annotation_array)
        for idx, annotation in enumerate(annotations):
            is_indirect = isinstance(annotation, IndirectObject)
            annotation = cast(DictionaryObject, annotation.get_object())
            if annotation.get("/Subtype", "") == "/Widget" and "/FT" in annotation:
                if (
                    "indirect_reference" in annotation.__dict__
                    and annotation.indirect_reference in fields
                ):
                    continue
                if not is_indirect:
                    annotations[idx] = self._add_object(annotation)
                fields.append(annotation.indirect_reference)
                lst.append(annotation)
        return lst

    def _collect_incremental_clone_object_ids(self, reader: PdfReader) -> list[int]:
        object_ids: set[int] = set()
        for xref_entry in reader.xref.values():
            object_ids.update(filter(None, xref_entry))
        object_ids.update(filter(None, reader.xref_objStm))

        object_count = len(object_ids)
        if object_count > self._incremental_clone_object_count_limit:
            raise LimitReachedError(
                f"Incremental clone object count {object_count} exceeds "
                f"maximum allowed count {self._incremental_clone_object_count_limit}."
            )

        max_object_id = max(object_ids, default=0)
        if max_object_id > self._incremental_clone_object_id_limit:
            raise LimitReachedError(
                f"Incremental clone object ID {max_object_id} exceeds "
                f"maximum allowed ID {self._incremental_clone_object_id_limit}."
            )

        return sorted(object_ids)

    def clone_reader_document_root(self, reader: PdfReader) -> None:
        """
        Copy the reader document root to the writer and all sub-elements,
        including pages, threads, outlines,... For partial insertion, ``append``
        should be considered.

        Args:
            reader: PdfReader from which the document root should be copied.

        """
        self._info_obj = None
        if self.incremental:
            object_ids = self._collect_incremental_clone_object_ids(reader)
            self._objects = [None] * (object_ids[-1] if object_ids else 0)
            for object_id in object_ids:
                # Generation numbers only increase when an object number is reused,
                # thus the highest one is the version the references point to.
                generation = max(
                    (generation for generation, entries in reader.xref.items() if object_id in entries),
                    default=0,
                )
                reader_object = reader.get_object(IndirectObject(object_id, generation, reader))
                if reader_object is not None:
                    self._objects[object_id - 1] = reader_object.replicate(self)
        else:
            self._objects.clear()
        self._root_object = reader.root_object.clone(self)
        self._pages = self._root_object.raw_get("/Pages")

        trailer_size = cast(int, reader.trailer["/Size"])
        if len(self._objects) > trailer_size:
            if self.strict:
                raise PdfReadError(
                    f"Object count {len(self._objects)} exceeds defined trailer size {trailer_size}"
                )
            logger_warning(
                "Object count %(object_count)d exceeds defined trailer size %(trailer_size)d",
                source=__name__,
                object_count=len(self._objects),
                trailer_size=trailer_size,
            )

        # must be done here before rewriting
        if self.incremental:
            self._original_hash = [
                (obj.hash_bin() if obj is not None else 0) for obj in self._objects
            ]

        try:
            self._flatten()
        except IndexError as exception:  # pragma: no cover
            raise PdfReadError("Got index error while flattening.") from exception  # pragma: no cover

        assert self.flattened_pages is not None
        page_registered = False
        for p in self.flattened_pages:
            if p.indirect_reference is None:
                # A page written as a direct object in /Kids has no object number of
                # its own; register it so that the rebuilt /Kids can reference it.
                # This is what makes modifications to such a page reach the output,
                # also in incremental mode.
                self._add_object(p)
                page_registered = True
            self._replace_object(cast(IndirectObject, p.indirect_reference).idnum, p)
        if not self.incremental or page_registered:
            # The rebuilt /Kids has to reference the pages indirectly, and every page
            # it lists has to belong to the root node. In incremental mode the array
            # is only rebuilt when a page needed an object number; otherwise the
            # original /Kids is kept untouched.
            for p in self.flattened_pages:
                p[NameObject("/Parent")] = self._pages
            cast(DictionaryObject, self._pages.get_object())[
                NameObject("/Kids")
            ] = ArrayObject([p.indirect_reference for p in self.flattened_pages])

    def clone_document_from_reader(
        self,
        reader: PdfReader,
        after_page_append: Callable[[PageObject], None] | None = None,
    ) -> None:
        """
        Create a copy (clone) of a document from a PDF file reader cloning
        section '/Root' and '/Info' and '/ID' of the pdf.

        Args:
            reader: PDF file reader instance from which the clone
                should be created.
            after_page_append:
                Callback function that is invoked after each page is appended to
                the writer. Signature includes a reference to the appended page
                (delegates to append_pages_from_reader). The single parameter of
                the callback is a reference to the page just appended to the
                document.

        """
        self.clone_reader_document_root(reader)
        inf = reader._info
        if self.incremental:
            if inf is not None:
                self._info_obj = cast(
                    IndirectObject, inf.clone(self).indirect_reference
                )
                assert isinstance(self._info, DictionaryObject), "mypy"
                self._original_hash[
                    self._info_obj.indirect_reference.idnum - 1
                ] = self._info.hash_bin()
        elif inf is not None:
            self._info_obj = self._add_object(inf.clone(self))
        # else: _info_obj = None done in clone_reader_document_root()

        with contextlib.suppress(AttributeError):
            self._file_identifiers = cast(ArrayObject, reader._file_identifiers).clone(self)

        if callable(after_page_append):
            for page in cast(
                ArrayObject, cast(DictionaryObject, self._pages.get_object())["/Kids"]
            ):
                after_page_append(page.get_object())

    def generate_file_identifiers(self) -> None:
        """
        Generate an identifier for the PDF that will be written.

        The only point of this is ensuring uniqueness. Reproducibility is not
        required.
        When a file is first written, both identifiers shall be set to the same value.
        If both identifiers match when a file reference is resolved, it is very
        likely that the correct and unchanged file has been found. If only the first
        identifier matches, a different version of the correct file has been found.
        see §14.4 "File Identifiers".
        """
        if self._file_identifiers:
            id1 = self._file_identifiers[0]
            id2 = ByteStringObject(secrets.token_bytes(16))
        else:
            id1 = ByteStringObject(secrets.token_bytes(16))
            id2 = id1
        self._file_identifiers = ArrayObject((id1, id2))

    def encrypt(
        self,
        user_password: str,
        owner_password: str | None = None,
        use_128bit: bool = True,
        permissions_flag: UserAccessPermissions = ALL_DOCUMENT_PERMISSIONS,
        *,
        algorithm: str | None = None,
    ) -> None:
        """
        Encrypt this PDF file with the PDF Standard encryption handler.

        Args:
            user_password: The password which allows for opening
                and reading the PDF file with the restrictions provided.
            owner_password: The password which allows for
                opening the PDF files without any restrictions. By default,
                the owner password is the same as the user password.
            use_128bit: flag as to whether to use 128bit
                encryption. When false, 40bit encryption will be used.
                By default, this flag is on.
            permissions_flag: permissions as described in
                Table 3.20 of the PDF 1.7 specification. A bit value of 1 means
                the permission is granted.
                Hence an integer value of -1 will set all flags.
                Bit position 3 is for printing, 4 is for modifying content,
                5 and 6 control annotations, 9 for form fields,
                10 for extraction of text and graphics.
            algorithm: encrypt algorithm. Values may be one of "RC4-40", "RC4-128",
                "AES-128", "AES-256-R5", "AES-256". If it is valid,
                `use_128bit` will be ignored.

        """
        if self.incremental:
            raise NotImplementedError("Encrypting incremental PDF files is currently not supported.")

        if owner_password is None:
            owner_password = user_password

        if algorithm is not None:
            try:
                alg = getattr(EncryptAlgorithm, algorithm.replace("-", "_"))
            except AttributeError as exception:  # pragma: no cover
                raise ValueError(f"Algorithm '{algorithm}' NOT supported") from exception  # pragma: no cover
        else:
            alg = EncryptAlgorithm.RC4_128
            if not use_128bit:
                alg = EncryptAlgorithm.RC4_40
        self.generate_file_identifiers()
        assert self._file_identifiers
        self._encryption = Encryption.make(alg, permissions_flag, self._file_identifiers[0])
        # in case call `encrypt` again
        entry = self._encryption.write_entry(user_password, owner_password, strict=self.strict)
        if self._encrypt_entry:
            # replace old encrypt_entry
            assert self._encrypt_entry.indirect_reference is not None
            entry.indirect_reference = self._encrypt_entry.indirect_reference
            self._objects[entry.indirect_reference.idnum - 1] = entry
        else:
            self._add_object(entry)
        self._encrypt_entry = entry

    def _resolve_links(self) -> None:
        """Patch up links that were added to the document earlier, to
        make sure they still point to the same pages.
        """
        known_names: set[str] | None = None
        for (new_link, old_link) in self._unresolved_links:
            old_page = old_link.find_referenced_page()
            if not old_page:
                continue
            new_page = self._merged_in_pages.get(old_page)
            if new_page is None:
                continue
            if isinstance(new_link, NamedReferenceLink):
                if known_names is None:
                    known_names = set(self.named_destinations)
                new_link.patch_reference(self, new_page, known_names=known_names)
            else:
                new_link.patch_reference(self, new_page)

    def write_stream(self, stream: StreamType) -> None:
        if hasattr(stream, "mode") and "b" not in stream.mode:
            logger_warning(
                "File <%(stream_name)s> to write to is not in binary mode. "
                "It may not be written to correctly.",
                source=__name__,
                stream_name=stream.name,
            )
        self._resolve_links()

        if self.incremental:
            assert self._reader is not None, "mypy"
            has_increment = len(self.list_objects_in_increment()) > 0
            if has_increment and self._reader.is_encrypted:
                raise NotImplementedError(
                    "Writing incremental updates of encrypted PDF files is currently not supported."
                )
            self._reader.stream.seek(0)
            stream.write(self._reader.stream.read(-1))
            if has_increment:
                self._write_increment(stream)  # writes objs, xref stream and startxref
        else:
            object_positions, free_objects = self._write_pdf_structure(stream)
            xref_location = self._write_xref_table(
                stream, object_positions, free_objects
            )
            self._write_trailer(stream, xref_location)

    def write(self, stream: Path | StrByteType) -> tuple[bool, IO[Any]]:
        """
        Write the collection of pages added to this object out as a PDF file.

        Args:
            stream: An object to write the file to. The object can support
                the write method and the tell method, similar to a file object, or
                be a file path, just like the fileobj, just named it stream to keep
                existing workflow.

        Returns:
            A tuple (bool, IO).

        """
        my_file = False

        if stream == "":
            raise ValueError(f"Output({stream=}) is empty.")

        if isinstance(stream, (str, Path)):
            stream = FileIO(stream, "wb")
            my_file = True

        self.write_stream(stream)

        if my_file:
            stream.close()
        else:
            stream.flush()

        return my_file, stream

    def list_objects_in_increment(self) -> list[IndirectObject]:
        """
        For analysis or debugging.
        Provides the list of new or modified objects that will be written
        in the increment.
        Deleted objects will not be freed but will become orphans.

        Returns:
            List of new or modified IndirectObjects

        """
        original_hash_count = len(self._original_hash)
        return [
            cast(IndirectObject, obj).indirect_reference
            for i, obj in enumerate(self._objects)
            if (
                obj is not None
                and (
                    i >= original_hash_count
                    or obj.hash_bin() != self._original_hash[i]
                )
            )
        ]

    def _write_increment(self, stream: StreamType) -> None:
        # Only reached from `write()` inside `if self.incremental`.
        assert self._reader is not None, "mypy"
        if self._reader.is_encrypted:
            raise NotImplementedError("Writing incremental updates of encrypted PDF files is currently not supported.")
        object_positions = {}
        object_blocks = []
        current_start = -1
        current_stop = -2
        original_hash_count = len(self._original_hash)
        for i, obj in enumerate(self._objects):
            if obj is not None and (
                i >= original_hash_count
                or obj.hash_bin() != self._original_hash[i]
            ):
                idnum = i + 1
                assert isinstance(obj, PdfObject), "mypy"
                reference = getattr(obj, "indirect_reference", None)
                generation = reference.generation if isinstance(reference, IndirectObject) else 0
                # first write new/modified object
                object_positions[idnum] = (stream.tell(), generation)
                stream.write(f"{idnum} {generation} obj\n".encode())
                obj.write_to_stream(stream)
                stream.write(b"\nendobj\n")

                # prepare xref
                if idnum != current_stop:
                    if current_start > 0:
                        object_blocks.append(
                            [current_start, current_stop - current_start]
                        )
                    current_start = idnum
                current_stop = idnum + 1
        assert current_start > 0, "for pytest only"
        object_blocks.append([current_start, current_stop - current_start])
        # write incremented xref
        xref_location = stream.tell()
        xr_id = len(self._objects) + 1
        stream.write(f"{xr_id} 0 obj".encode())
        init_data = {
            NameObject("/Type"): NameObject("/XRef"),
            NameObject("/Size"): NumberObject(xr_id + 1),
            NameObject("/Root"): self.root_object.indirect_reference,
            NameObject("/Filter"): NameObject("/FlateDecode"),
            NameObject("/Index"): ArrayObject(
                [NumberObject(_it) for _su in object_blocks for _it in _su]
            ),
            NameObject("/W"): ArrayObject(
                [NumberObject(1), NumberObject(4), NumberObject(2)]
            ),
            "__streamdata__": b"",
        }
        if self._info is not None and (
            self._info.indirect_reference.idnum - 1  # type: ignore[union-attr]
            >= len(self._original_hash)
            or cast(IndirectObject, self._info).hash_bin()  # kept for future
            != self._original_hash[
                self._info.indirect_reference.idnum - 1  # type: ignore[union-attr]
            ]
        ):
            init_data[NameObject(TrailerKeys.INFO)] = self._info.indirect_reference
        init_data[NameObject(TrailerKeys.PREV)] = NumberObject(self._reader._startxref)
        if self._file_identifiers:
            init_data[NameObject(TrailerKeys.ID)] = self._file_identifiers
        xr = StreamObject.initialize_from_dictionary(init_data)
        xr.set_data(
            b"".join(
                [struct.pack(b">BIH", 1, _pos, _gen) for _pos, _gen in object_positions.values()]
            )
        )
        xr.write_to_stream(stream)
        stream.write(f"\nendobj\nstartxref\n{xref_location}\n%%EOF\n".encode())  # eof

    def _write_pdf_structure(self, stream: StreamType) -> tuple[list[int], list[int]]:
        object_positions = []
        free_objects = []
        stream.write(self.pdf_header.encode() + b"\n")
        stream.write(b"%\xE2\xE3\xCF\xD3\n")

        for idnum, obj in enumerate(self._objects, start=1):
            if obj is not None:
                object_positions.append(stream.tell())
                stream.write(f"{idnum} 0 obj\n".encode())
                if self._encryption and obj != self._encrypt_entry:
                    obj = self._encryption.encrypt_object(obj, idnum, 0)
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
        stream.write(f"0 {len(self._objects) + 1}\n".encode())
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
        stream.write(b"trailer\n")
        trailer = DictionaryObject(
            {
                NameObject(TrailerKeys.SIZE): NumberObject(len(self._objects) + 1),
                NameObject(TrailerKeys.ROOT): self.root_object.indirect_reference,
            }
        )
        if self._info is not None:
            trailer[NameObject(TrailerKeys.INFO)] = self._info.indirect_reference
        if self._file_identifiers is not None:
            trailer[NameObject(TrailerKeys.ID)] = self._file_identifiers
        if self._encrypt_entry:
            trailer[NameObject(TrailerKeys.ENCRYPT)] = self._encrypt_entry.indirect_reference
        trailer.write_to_stream(stream)
        stream.write(f"\nstartxref\n{xref_location}\n%%EOF\n".encode())  # eof

    @property
    def metadata(self) -> DocumentInformation | None:
        """
        Retrieve/set the PDF file's document information dictionary, if it exists.

        Args:
            value: dict with the entries to be set. if None : remove the /Info entry from the pdf.

        Note that some PDF files use (XMP) metadata streams instead of document
        information dictionaries, and these metadata streams will not be
        accessed by this function, but by :meth:`~xmp_metadata`.

        """
        return super().metadata

    @metadata.setter
    def metadata(
        self,
        value: DocumentInformation | DictionaryObject | dict[Any, Any] | None,
    ) -> None:
        if value is None:
            self._info = None
        else:
            if self._info is not None:
                self._info.clear()

            self.add_metadata(value)

    def add_metadata(self, infos: dict[str, Any]) -> None:
        """
        Add custom metadata to the output.

        Args:
            infos: a Python dictionary where each key is a field
                and each value is your new metadata.

        """
        args = {}
        if isinstance(infos, PdfObject):
            infos = cast(DictionaryObject, infos.get_object())
        for key, value in list(infos.items()):
            if isinstance(value, PdfObject):
                value = value.get_object()
            args[NameObject(key)] = create_string_object(str(value))
        if self._info is None:
            self._info = DictionaryObject()
        self._info.update(args)

    _UNSET = object()

    def compress_identical_objects(
        self,
        remove_identicals: Any = _UNSET,
        remove_orphans: Any = _UNSET,
        *,
        remove_duplicates: bool = True,
        remove_unreferenced: bool = True,
    ) -> None:
        """
        Parse the PDF file and merge objects that have the same hash.
        This will make objects common to multiple pages.
        Recommended to be used just before writing output.

        Args:
            remove_identicals: Deprecated.
            remove_orphans: Deprecated.
            remove_duplicates: Remove duplicate objects.
            remove_unreferenced: Remove unreferenced objects.

        """
        if remove_identicals != self._UNSET:
            deprecation_with_replacement("remove_identicals", "remove_duplicates", "7.0.0")
        if remove_orphans != self._UNSET:
            deprecation_with_replacement("remove_orphans", "remove_unreferenced", "7.0.0")

        def replace_in_obj(
            obj: PdfObject, crossref: dict[IndirectObject, IndirectObject]
        ) -> None:
            if isinstance(obj, DictionaryObject):
                key_val = obj.items()
            elif isinstance(obj, ArrayObject):
                key_val = enumerate(obj)  # type: ignore[assignment]
            else:
                return
            assert isinstance(obj, (DictionaryObject, ArrayObject))
            for k, v in key_val:
                if isinstance(v, IndirectObject):
                    if v in crossref:
                        obj[k] = crossref[v]
                else:
                    """The filtering on DictionaryObject and ArrayObject only
                    will be performed within replace_in_obj"""
                    replace_in_obj(v, crossref)

        # _idnum_hash: dict[hash] = (1st_ind_obj, [2nd_ind_obj,...])
        self._idnum_hash = {}
        # look for similar objects
        for idx, obj in enumerate(self._objects):
            if is_null_or_none(obj):
                continue
            assert obj is not None, "mypy"  # mypy: TypeGuard of `is_null_or_none` does not help here.
            assert isinstance(obj.indirect_reference, IndirectObject)
            h = obj.hash_value()
            if remove_duplicates and h in self._idnum_hash:
                self._idnum_hash[h][1].append(obj.indirect_reference)
                self._objects[idx] = None
            else:
                self._idnum_hash[h] = (obj.indirect_reference, [])

        # generate the dict converting others to 1st
        cnv = {v[0]: v[1] for v in self._idnum_hash.values() if len(v[1]) > 0}
        cnv_rev: dict[IndirectObject, IndirectObject] = {}
        for k, v in cnv.items():
            cnv_rev.update(zip(v, (k,) * len(v), strict=True))

        # replace reference to merged objects
        for obj in self._objects:
            if isinstance(obj, (DictionaryObject, ArrayObject)):
                replace_in_obj(obj, cnv_rev)

        if remove_unreferenced:
            reachable = self._find_reachable_objects()
            for idnum in range(1, len(self._objects) + 1):
                if idnum not in reachable:
                    self._objects[idnum - 1] = None

    def _find_reachable_objects(self) -> set[int]:
        """Get the numbers of all objects which the trailer leads to."""
        reachable: set[int] = set()
        object_count = len(self._objects)
        objects_to_visit: list[Any] = []
        for obj in (self.root_object, self._info, self._file_identifiers, self._encrypt_entry):
            reference = getattr(obj, "indirect_reference", None)
            objects_to_visit.append(obj if reference is None else reference)
        while objects_to_visit:
            obj = objects_to_visit.pop()
            if isinstance(obj, IndirectObject):
                if obj.pdf is self and obj.idnum not in reachable and 0 < obj.idnum <= object_count:
                    reachable.add(obj.idnum)
                    objects_to_visit.append(self._objects[obj.idnum - 1])
            elif isinstance(obj, DictionaryObject):
                objects_to_visit.extend(obj.values())
            elif isinstance(obj, ArrayObject):
                objects_to_visit.extend(obj)
        return reachable

    def get_reference(self, obj: PdfObject) -> IndirectObject:
        idnum = self._objects.index(obj) + 1
        ref = IndirectObject(idnum, 0, self)
        assert ref.get_object() == obj
        return ref

    def get_outline_root(self) -> TreeObject:
        outline: TreeObject | None = None
        if Core.OUTLINES in self._root_object:
            # Entries in the catalog dictionary
            entry = self._root_object[Core.OUTLINES]
            if isinstance(entry, TreeObject):
                outline = entry
            elif isinstance(entry, DictionaryObject):
                outline = TreeObject(entry)
                reference = getattr(entry, "indirect_reference", None)
                if reference is None:
                    # A direct dictionary cannot be replaced in place
                    self._root_object[NameObject(Core.OUTLINES)] = self._add_object(outline)
                else:
                    self._replace_object(reference.idnum, outline)
            elif not is_null_or_none(entry):
                logger_warning(
                    "Outlines are not a dictionary: %(entry)s",
                    source=__name__,
                    entry=entry,
                )
        if outline is None:
            outline = TreeObject()
            outline.update({})
            outline_ref = self._add_object(outline)
            self._root_object[NameObject(Core.OUTLINES)] = outline_ref

        return outline

    def get_threads_root(self) -> ArrayObject:
        """
        The list of threads.

        See §12.4.3 of the PDF 1.7 or PDF 2.0 specification.

        Returns:
            An array (possibly empty) of Dictionaries with an ``/F`` key,
            and optionally information about the thread in ``/I`` or ``/Metadata`` keys.

        """
        if Core.THREADS in self._root_object:
            # Entries in the catalog dictionary
            threads = cast(ArrayObject, self._root_object[Core.THREADS])
        else:
            threads = ArrayObject()
            self._root_object[NameObject(Core.THREADS)] = threads
        return threads

    @property
    def threads(self) -> ArrayObject:
        """
        Read-only property for the list of threads.

        See §12.4.3 of the PDF 1.7 or PDF 2.0 specification.

        Each element is a dictionary with an ``/F`` key, and optionally
        information about the thread in ``/I`` or ``/Metadata`` keys.
        """
        return self.get_threads_root()

    def add_outline_item_destination(
        self,
        page_destination: IndirectObject | PageObject | TreeObject,
        parent: TreeObject | IndirectObject | None = None,
        before: TreeObject | IndirectObject | None = None,
        is_open: bool = True,
    ) -> IndirectObject:
        page_destination = cast(PageObject, page_destination.get_object())
        if isinstance(page_destination, PageObject):
            return self.add_outline_item_destination(
                Destination(
                    f"page #{page_destination.page_number}",
                    cast(IndirectObject, page_destination.indirect_reference),
                    Fit.fit(),
                )
            )

        if parent is None:
            parent = self.get_outline_root()

        page_destination[NameObject("/%is_open%")] = BooleanObject(is_open)
        parent = cast(TreeObject, parent.get_object())
        page_destination_ref = self._add_object(page_destination)
        if before is not None:
            before = before.indirect_reference
        parent.insert_child(
            page_destination_ref,
            before,
            self,
            page_destination.inc_parent_counter_outline,
        )
        if "/Count" not in page_destination:
            page_destination[NameObject("/Count")] = NumberObject(0)

        return page_destination_ref

    def add_outline_item_dict(
        self,
        outline_item: OutlineItemType,
        parent: TreeObject | IndirectObject | None = None,
        before: TreeObject | IndirectObject | None = None,
        is_open: bool = True,
    ) -> IndirectObject:
        outline_item_object = TreeObject()
        outline_item_object.update(outline_item)

        """code currently unreachable
        if "/A" in outline_item:
            action = DictionaryObject()
            a_dict = cast(DictionaryObject, outline_item["/A"])
            for k, v in list(a_dict.items()):
                action[NameObject(str(k))] = v
            action_ref = self._add_object(action)
            outline_item_object[NameObject("/A")] = action_ref
        """
        return self.add_outline_item_destination(
            outline_item_object, parent, before, is_open
        )

    @deprecate_positional_arguments("8.0.0")
    def add_outline_item(
        self,
        *,
        title: str,
        page_number: PageObject | IndirectObject | int | None,
        parent: TreeObject | IndirectObject | None = None,
        before: TreeObject | IndirectObject | None = None,
        color: tuple[float, float, float] | str | None = None,
        bold: bool = False,
        italic: bool = False,
        fit: Fit = PAGE_FIT,
        is_open: bool = True,
    ) -> IndirectObject:
        """
        Add an outline item (commonly referred to as a "Bookmark") to the PDF file.

        Args:
            title: Title to use for this outline item.
            page_number: Page number this outline item will point to.
            parent: A reference to a parent outline item to create nested
                outline items.
            before: The outline item in front of which the new outline item
                is inserted. If None, the new outline item is appended.
            color: Color of the outline item's font as a red, green, blue tuple
                from 0.0 to 1.0 or as a Hex String (#RRGGBB)
            bold: Outline item font is bold
            italic: Outline item font is italic
            fit: The fit of the destination page.
            is_open: Whether the children of the outline item are shown.

        Returns:
            The added outline item as an indirect object.

        .. deprecated:: 7.1.0
            Passing positional arguments is deprecated and will be removed
            in pypdf 8.0.0. Use keyword arguments instead.

        """
        page_ref: NullObject | IndirectObject | NumberObject | None
        if page_number is None:
            action_ref = None
        else:
            if isinstance(page_number, IndirectObject):
                page_ref = page_number
            elif isinstance(page_number, PageObject):
                page_ref = page_number.indirect_reference
            elif isinstance(page_number, int):
                try:
                    page_ref = self.pages[page_number].indirect_reference
                except IndexError:
                    page_ref = NumberObject(page_number)
            else:
                raise TypeError(f"page_number: invalid type {type(page_number)}")
            if page_ref is None:
                logger_warning(
                    "can not find reference of page %(page_number)s",
                    source=__name__,
                    page_number=page_number,
                )
                page_ref = NullObject()
            dest = Destination(
                NameObject("/" + title + " outline item"),
                page_ref,
                fit,
            )

            action_ref = self._add_object(
                DictionaryObject(
                    {
                        NameObject(GoToActionArguments.D): dest.dest_array,
                        NameObject(GoToActionArguments.S): NameObject("/GoTo"),
                    }
                )
            )
        outline_item = self._add_object(
            _create_outline_item(action_ref, title, color, italic, bold)
        )

        if parent is None:
            parent = self.get_outline_root()
        return self.add_outline_item_destination(outline_item, parent, before, is_open)

    def add_outline(self) -> None:
        raise NotImplementedError(
            "This method is not yet implemented. Use :meth:`add_outline_item` instead."
        )

    def add_named_destination_array(
        self, title: TextStringObject, destination: IndirectObject | ArrayObject
    ) -> None:
        named_dest = self.get_named_dest_root()
        i = 0
        while i < len(named_dest):
            if title < named_dest[i]:
                named_dest.insert(i, destination)
                named_dest.insert(i, TextStringObject(title))
                return
            i += 2
        named_dest.extend([TextStringObject(title), destination])
        return

    def add_named_destination_object(
        self,
        page_destination: PdfObject,
    ) -> IndirectObject:
        page_destination_ref = self._add_object(page_destination.dest_array)  # type: ignore[attr-defined]
        self.add_named_destination_array(
            cast("TextStringObject", page_destination["/Title"]), page_destination_ref  # type: ignore[index]
        )

        return page_destination_ref

    def _get_page_reference(self, page_number: int) -> IndirectObject:
        """Look up a page by number, reporting a bad index rather than an IndexError from the kids array."""
        pages = self.pages
        count = len(pages)
        if not (-count <= page_number < count):
            raise IndexError(f"Page number {page_number} is out of range")
        return cast(IndirectObject, pages[page_number].indirect_reference)

    def add_named_destination(
        self,
        title: str,
        page_number: int,
        fit: Fit | None = None,
    ) -> IndirectObject:
        """
        Add a named destination to a page in this PDF.

        Args:
            title: Name of the destination.
            page_number: Index of the destination page, starting at zero.
            fit: How the destination is displayed.
                Defaults to fitting the page horizontally with its
                top edge at the top of the window.

        Returns:
            A reference to the destination's GoTo action.

        """
        page_ref = self._get_page_reference(page_number)
        if fit is None:
            top = cast(DictionaryObject, page_ref.get_object()).get(PageAttributes.MEDIABOX)
            top = RectangleObject(top).top if top is not None else 0
            fit = Fit.fit_horizontally(top=top)
        if not isinstance(title, TextStringObject):
            title = TextStringObject(str(title))
        dest = DictionaryObject()
        dest.update(
            {
                NameObject(GoToActionArguments.D): Destination(title, page_ref, fit).dest_array,
                NameObject(GoToActionArguments.S): NameObject("/GoTo"),
            }
        )

        dest_ref = self._add_object(dest)
        self.add_named_destination_array(title, dest_ref)
        return dest_ref

    def remove_links(self) -> None:
        """Remove links and annotations from this output."""
        for page in self.pages:
            self.remove_objects_from_page(page, ObjectDeletionFlag.ALL_ANNOTATIONS)

    def remove_annotations(
        self, subtypes: AnnotationSubtype | Iterable[AnnotationSubtype] | None
    ) -> None:
        """
        Remove annotations by annotation subtype.

        Args:
            subtypes: subtype or list of subtypes to be removed.
                Examples are: "/Link", "/FileAttachment", "/Sound",
                "/Movie", "/Screen", ...
                If you want to remove all annotations, use subtypes=None.

        """
        for page in self.pages:
            self._remove_annots_from_page(page, subtypes)

    def _remove_annots_from_page(
        self,
        page: IndirectObject | PageObject | DictionaryObject,
        subtypes: Iterable[str] | None,
    ) -> None:
        page = cast(DictionaryObject, page.get_object())
        if PageAttributes.ANNOTS in page:
            annotations = page[PageAttributes.ANNOTS]
            if not isinstance(annotations, ArrayObject):
                logger_warning(
                    "Annotations are not an array: %(annotations)s",
                    source=__name__,
                    annotations=annotations,
                )
                return
            i = 0
            while i < len(annotations):
                an = annotations[i]
                obj = an.get_object()
                # An entry that is not a dictionary has no subtype: it is only removed with all the annotations
                subtype = obj.get("/Subtype") if isinstance(obj, DictionaryObject) else None
                if subtypes is None or (subtype is not None and subtype in subtypes):
                    if isinstance(an, IndirectObject):
                        self._objects[an.idnum - 1] = NullObject()  # to reduce PDF size
                    del annotations[i]
                else:
                    i += 1

    def remove_objects_from_page(
        self,
        page: PageObject | DictionaryObject,
        to_delete: ObjectDeletionFlag | Iterable[ObjectDeletionFlag],
        text_filters: dict[str, Any] | None = None
    ) -> None:
        """
        Remove objects specified by ``to_delete`` from the given page.

        Args:
            page: Page object to clean up.
            to_delete: Objects to be deleted; can be a ``ObjectDeletionFlag``
                or a list of ObjectDeletionFlag
            text_filters: Properties of text to be deleted, if applicable. Optional.
                This is a Python dictionary with the following properties:

                * font_ids: List of font resource IDs (such as /F1 or /T1_0) to be deleted.

        """
        if isinstance(to_delete, (list, tuple)):
            for to_d in to_delete:
                self.remove_objects_from_page(page, to_d, text_filters)
            return
        assert isinstance(to_delete, ObjectDeletionFlag)
        if to_delete & ObjectDeletionFlag.LINKS:
            self._remove_annots_from_page(page, ("/Link",))
        if to_delete & ObjectDeletionFlag.ATTACHMENTS:
            self._remove_annots_from_page(
                page, ("/FileAttachment", "/Sound", "/Movie", "/Screen")
            )
        if to_delete & ObjectDeletionFlag.OBJECTS_3D:
            self._remove_annots_from_page(page, ("/3D",))
        if to_delete & ObjectDeletionFlag.ALL_ANNOTATIONS:
            self._remove_annots_from_page(page, None)
        if not to_delete & (ObjectDeletionFlag.TEXT | ObjectDeletionFlag.IMAGES):
            return

        jump_operators = []
        if to_delete & ObjectDeletionFlag.DRAWING_IMAGES:
            jump_operators += [
                b"w", b"J", b"j", b"M", b"d", b"i",
                b"W", b"W*",
                b"b", b"b*", b"B", b"B*", b"S", b"s", b"f", b"f*", b"F", b"n",
                b"m", b"l", b"c", b"v", b"y", b"h", b"re",
                b"sh"
            ]
        if to_delete & ObjectDeletionFlag.TEXT:
            jump_operators += list(_TEXT_SHOWING_OPERATORS)

        if not isinstance(page, PageObject):
            page = PageObject(self, page.indirect_reference)  # pragma: no cover
        if "/Contents" in page:
            content = cast(ContentStream, page.get_contents())

            images, forms = self._remove_objects_from_page__clean_forms(
                elt=page, stack=[], jump_operators=jump_operators, to_delete=to_delete, text_filters=text_filters,
            )

            self._remove_objects_from_page__clean(
                content=content, images=images, forms=forms,
                jump_operators=jump_operators, to_delete=to_delete,
                text_filters=text_filters
            )
            page.replace_contents(content)
        return

    def _remove_objects_from_page__clean(
            self,
            content: ContentStream,
            images: list[str],
            forms: list[str],
            jump_operators: list[bytes],
            to_delete: ObjectDeletionFlag,
            text_filters: dict[str, Any] | None = None,
    ) -> None:
        font_id: NameObject | None = None
        font_id_stack: list[NameObject | None] = []
        font_ids_to_delete = []
        if text_filters and to_delete & ObjectDeletionFlag.TEXT:
            font_ids_to_delete = text_filters.get("font_ids", [])

        i = 0
        while i < len(content.operations):
            operands, operator = content.operations[i]
            if operator == b"q":
                font_id_stack.append(font_id)
            elif operator == b"Q":
                if font_id_stack:
                    font_id = font_id_stack.pop()
            elif operator == b"Tf":
                font_id = operands[0]
            if (
                (
                    operator == b"INLINE IMAGE"
                    and (to_delete & ObjectDeletionFlag.INLINE_IMAGES)
                )
                or (operator in jump_operators)
                or (
                    operator == b"Do"
                    and (to_delete & ObjectDeletionFlag.XOBJECT_IMAGES)
                    and (operands[0] in images)
                )
            ):
                if (
                    operator in _TEXT_SHOWING_OPERATORS
                    and text_filters
                    and font_id not in font_ids_to_delete
                ):
                    i += 1
                else:
                    del content.operations[i]
            else:
                i += 1
        content.get_data()  # this ensures ._data is rebuilt from the .operations

    def _remove_objects_from_page__clean_forms(
            self,
            elt: DictionaryObject,
            stack: list[DictionaryObject],
            jump_operators: list[bytes],
            to_delete: ObjectDeletionFlag,
            text_filters: dict[str, Any] | None = None,
    ) -> tuple[list[str], list[str]]:
        # elt in recursive call is a new ContentStream object, so we have to check the indirect_reference
        if (elt in stack) or (
                hasattr(elt, "indirect_reference") and any(
                    elt.indirect_reference == getattr(x, "indirect_reference", -1)
                    for x in stack
                )
        ):
            # to prevent infinite looping
            return [], []  # pragma: no cover
        resources = elt.get("/Resources", NullObject()).get_object()
        if not isinstance(resources, DictionaryObject):
            if not is_null_or_none(resources):
                logger_warning(
                    "Resources are not a dictionary: %(resources)s",
                    source=__name__,
                    resources=resources,
                )
            resources = DictionaryObject()
        d: dict[Any, Any] = resources.get("/XObject", DictionaryObject()).get_object()
        if not isinstance(d, DictionaryObject):
            if not is_null_or_none(d):
                logger_warning(
                    "XObject resources are not a dictionary: %(x_object)s",
                    source=__name__,
                    x_object=d,
                )
            d = {}
        images = []
        forms = []
        for k, v in d.items():
            o = v.get_object()
            try:
                content: Any = None
                if (
                        to_delete & ObjectDeletionFlag.XOBJECT_IMAGES
                        and o["/Subtype"] == "/Image"
                ):
                    content = NullObject()  # to delete the image keeping the entry
                    images.append(k)
                if o["/Subtype"] == "/Form":
                    forms.append(k)
                    if isinstance(o, ContentStream):
                        content = o
                    else:
                        content = ContentStream(o, self)
                        content.update(
                            {
                                k1: v1
                                for k1, v1 in o.items()
                                if k1 not in ["/Length", "/Filter", "/DecodeParms"]
                            }
                        )
                        with contextlib.suppress(AttributeError):
                            content.indirect_reference = o.indirect_reference
                    stack.append(elt)

                    # clean subforms
                    self._remove_objects_from_page__clean_forms(
                        elt=content, stack=stack, jump_operators=jump_operators, to_delete=to_delete,
                        text_filters=text_filters,
                    )
                if content is not None:
                    if isinstance(v, IndirectObject):
                        self._objects[v.idnum - 1] = content
                    else:
                        # should only occur in a PDF not respecting PDF spec
                        # where streams must be indirected.
                        d[k] = self._add_object(content)  # pragma: no cover
            except (TypeError, KeyError):
                pass
        for im in images:
            del d[im]  # for clean-up
        if isinstance(elt, StreamObject):  # for /Form
            if not isinstance(elt, ContentStream):  # pragma: no cover
                e = ContentStream(elt, self)
                e.update(elt.items())
                elt = e
            # clean the content
            self._remove_objects_from_page__clean(
                content=elt, images=images, forms=forms, jump_operators=jump_operators,
                to_delete=to_delete, text_filters=text_filters
            )
        return images, forms

    def remove_images(
        self,
        to_delete: ImageType = ImageType.ALL,
    ) -> None:
        """
        Remove images from this output.

        Args:
            to_delete: The type of images to be deleted
                (default = all images types)

        .. deprecated:: 7.1.0
            Passing a boolean as ``to_delete`` is deprecated and will be
            removed in pypdf 8.0.0. Use ``ImageType.ALL`` instead.

        """
        if isinstance(to_delete, bool):
            deprecate_with_replacement("Passing a boolean to remove_images", "ImageType.ALL", "8.0.0")
            to_delete = ImageType.ALL

        i = ObjectDeletionFlag.NONE

        for image in ("XOBJECT_IMAGES", "INLINE_IMAGES", "DRAWING_IMAGES"):
            if to_delete & ImageType[image]:
                i |= ObjectDeletionFlag[image]

        for page in self.pages:
            self.remove_objects_from_page(page, i)

    def remove_text(self, font_names: list[str] | None = None) -> None:
        """
        Remove text from the PDF.

        Args:
            font_names: List of font names to remove, such as "Helvetica-Bold".
                Optional. If not specified, all text will be removed.
        """
        if not font_names:
            font_names = []

        for page in self.pages:
            resource_ids_to_remove = []

            # Content streams reference fonts and other resources with names like "/F1" or "/T1_0"
            # Font names need to be converted to resource names/IDs for easier removal
            if font_names:
                # Recursively loop through page objects to gather font info
                def get_font_info(
                    obj: Any,
                    font_info: dict[str, Any] | None = None,
                    key: str | None = None
                ) -> dict[str, Any]:
                    if font_info is None:
                        font_info = {}
                    if isinstance(obj, IndirectObject):
                        obj = obj.get_object()
                    if isinstance(obj, dict):
                        if obj.get("/Type") == "/Font":
                            font_name = obj.get("/BaseFont", "")
                            # Normalize font names like "/RRXFFV+Palatino-Bold" to "Palatino-Bold"
                            normalized_font_name = font_name.lstrip("/").split("+")[-1]
                            if normalized_font_name not in font_info:
                                font_info[normalized_font_name] = {
                                    "normalized_font_name": normalized_font_name,
                                    "resource_ids": [],
                                }
                            if key not in font_info[normalized_font_name]["resource_ids"]:
                                font_info[normalized_font_name]["resource_ids"].append(key)
                        for k in obj:
                            font_info = get_font_info(obj[k], font_info, k)
                    elif isinstance(obj, (list, ArrayObject)):
                        for child_obj in obj:
                            font_info = get_font_info(child_obj, font_info)
                    return font_info

                # Add relevant resource names for removal
                font_info = get_font_info(page.get("/Resources"))
                for font_name in font_names:
                    if font_name in font_info:
                        resource_ids_to_remove.extend(font_info[font_name]["resource_ids"])

            text_filters = {}
            if font_names:
                text_filters["font_ids"] = resource_ids_to_remove
            self.remove_objects_from_page(page, ObjectDeletionFlag.TEXT, text_filters=text_filters)

    def add_uri(
        self,
        page_number: int,
        uri: str,
        rect: RectangleObject,
        border: Sequence[Any] | None = None,
    ) -> None:
        """
        Add an URI from a rectangular area to the specified page.

        Args:
            page_number: index of the page on which to place the URI action.
            uri: URI of resource to link to.
            rect: :class:`RectangleObject<pypdf.generic.RectangleObject>` or
                array of four integers specifying the clickable rectangular area
                ``[xLL, yLL, xUR, yUR]``, or string in the form
                ``"[ xLL yLL xUR yUR ]"``.
            border: if provided, an array describing border-drawing
                properties. See the PDF spec for details. No border will be
                drawn if this argument is omitted.

        """
        page_link = self._get_page_reference(page_number)
        page_ref = cast(dict[str, Any], self.get_object(page_link))

        border_arr: BorderArrayType
        if border is not None:
            border_arr = [NumberObject(n) for n in border[:3]]
            if len(border) == 4:
                dash_pattern = ArrayObject([NumberObject(n) for n in border[3]])
                border_arr.append(dash_pattern)
        else:
            border_arr = [NumberObject(2), NumberObject(2), NumberObject(2)]

        if isinstance(rect, str):
            coords = [float(n) for n in rect.strip().strip("[]").split()]
            rect = RectangleObject(coords)
        elif isinstance(rect, RectangleObject):
            pass
        else:
            rect = RectangleObject(rect)

        lnk2 = DictionaryObject()
        lnk2.update(
            {
                NameObject("/S"): NameObject("/URI"),
                NameObject("/URI"): TextStringObject(uri),
            }
        )
        lnk = DictionaryObject()
        lnk.update(
            {
                NameObject(AnnotationDictionaryAttributes.Type): NameObject("/Annot"),
                NameObject(AnnotationDictionaryAttributes.Subtype): NameObject("/Link"),
                NameObject(AnnotationDictionaryAttributes.P): page_link,
                NameObject(AnnotationDictionaryAttributes.Rect): rect,
                NameObject("/H"): NameObject("/I"),
                NameObject(AnnotationDictionaryAttributes.Border): ArrayObject(border_arr),
                NameObject("/A"): lnk2,
            }
        )
        lnk_ref = self._add_object(lnk)

        if PageAttributes.ANNOTS in page_ref:
            page_ref[PageAttributes.ANNOTS].append(lnk_ref)
        else:
            page_ref[NameObject(PageAttributes.ANNOTS)] = ArrayObject([lnk_ref])

    _valid_layouts = (
        "/NoLayout",
        "/SinglePage",
        "/OneColumn",
        "/TwoColumnLeft",
        "/TwoColumnRight",
        "/TwoPageLeft",
        "/TwoPageRight",
    )

    def _get_page_layout(self) -> LayoutType | None:
        try:
            return cast(LayoutType, self._root_object[CatalogAttributes.PAGE_LAYOUT])
        except KeyError:
            return None

    def _set_page_layout(self, layout: NameObject | LayoutType) -> None:
        """
        Set the page layout.

        Args:
            layout: The page layout to be used.

        .. list-table:: Valid ``layout`` arguments
           :widths: 50 200

           * - /NoLayout
             - Layout explicitly not specified
           * - /SinglePage
             - Show one page at a time
           * - /OneColumn
             - Show one column at a time
           * - /TwoColumnLeft
             - Show pages in two columns, odd-numbered pages on the left
           * - /TwoColumnRight
             - Show pages in two columns, odd-numbered pages on the right
           * - /TwoPageLeft
             - Show two pages at a time, odd-numbered pages on the left
           * - /TwoPageRight
             - Show two pages at a time, odd-numbered pages on the right

        """
        if not isinstance(layout, NameObject):
            if layout not in self._valid_layouts:
                logger_warning(
                    "Layout should be one of: %(layouts)s",
                    source=__name__,
                    layouts=", ".join(self._valid_layouts),
                )
            layout = NameObject(layout)
        self._root_object.update({NameObject(CatalogAttributes.PAGE_LAYOUT): layout})

    def set_page_layout(self, layout: LayoutType) -> None:
        """
        Set the page layout.

        Args:
            layout: The page layout to be used

        .. list-table:: Valid ``layout`` arguments
           :widths: 50 200

           * - /NoLayout
             - Layout explicitly not specified
           * - /SinglePage
             - Show one page at a time
           * - /OneColumn
             - Show one column at a time
           * - /TwoColumnLeft
             - Show pages in two columns, odd-numbered pages on the left
           * - /TwoColumnRight
             - Show pages in two columns, odd-numbered pages on the right
           * - /TwoPageLeft
             - Show two pages at a time, odd-numbered pages on the left
           * - /TwoPageRight
             - Show two pages at a time, odd-numbered pages on the right

        """
        self._set_page_layout(layout)

    @property
    def page_layout(self) -> LayoutType | None:
        """
        Page layout property.

        .. list-table:: Valid ``layout`` values
           :widths: 50 200

           * - /NoLayout
             - Layout explicitly not specified
           * - /SinglePage
             - Show one page at a time
           * - /OneColumn
             - Show one column at a time
           * - /TwoColumnLeft
             - Show pages in two columns, odd-numbered pages on the left
           * - /TwoColumnRight
             - Show pages in two columns, odd-numbered pages on the right
           * - /TwoPageLeft
             - Show two pages at a time, odd-numbered pages on the left
           * - /TwoPageRight
             - Show two pages at a time, odd-numbered pages on the right
        """
        return self._get_page_layout()

    @page_layout.setter
    def page_layout(self, layout: LayoutType) -> None:
        self._set_page_layout(layout)

    _valid_modes = (
        "/UseNone",
        "/UseOutlines",
        "/UseThumbs",
        "/FullScreen",
        "/UseOC",
        "/UseAttachments",
    )

    def _get_page_mode(self) -> PagemodeType | None:
        try:
            return cast(PagemodeType, self._root_object[CatalogAttributes.PAGE_MODE])
        except KeyError:
            return None

    @property
    def page_mode(self) -> PagemodeType | None:
        """
        Page mode property.

        .. list-table:: Valid ``mode`` values
           :widths: 50 200

           * - /UseNone
             - Do not show outline or thumbnails panels
           * - /UseOutlines
             - Show outline (aka bookmarks) panel
           * - /UseThumbs
             - Show page thumbnails panel
           * - /FullScreen
             - Fullscreen view
           * - /UseOC
             - Show Optional Content Group (OCG) panel
           * - /UseAttachments
             - Show attachments panel
        """
        return self._get_page_mode()

    @page_mode.setter
    def page_mode(self, mode: PagemodeType) -> None:
        if isinstance(mode, NameObject):
            mode_name: NameObject = mode
        else:
            if mode not in self._valid_modes:
                logger_warning(
                    "Mode should be one of: %(modes)s",
                    source=__name__,
                    modes=", ".join(self._valid_modes),
                )
            mode_name = NameObject(mode)
        self._root_object.update({NameObject(CatalogAttributes.PAGE_MODE): mode_name})

    def add_annotation(
        self,
        page_number: int | PageObject,
        annotation: dict[str, Any],
    ) -> DictionaryObject:
        """
        Add a single annotation to the page.
        The added annotation must be a new annotation.
        It cannot be recycled.

        Args:
            page_number: PageObject or page index.
            annotation: Annotation to be added (created with annotation).

        Returns:
            The inserted object.
            This can be used for popup creation, for example.

        """
        page = page_number
        if isinstance(page, int):
            page = self.pages[page]
        elif not isinstance(page, PageObject):
            raise TypeError("page: invalid type")

        to_add = cast(DictionaryObject, _pdf_objectify(annotation))
        to_add[NameObject("/P")] = page.indirect_reference

        if page.annotations is None:
            page[NameObject("/Annots")] = ArrayObject()
        assert page.annotations is not None

        # Resolve pypdf's intermediate internal-link destination.
        destination = to_add.get("/Dest")
        if (
            to_add.get("/Subtype") == "/Link"
            and isinstance(destination, DictionaryObject)
            and "target_page_index" in destination
        ):
            target_page_reference: IndirectObject | NumberObject
            target_page_index = cast(int, destination["target_page_index"])
            fit_type = cast(str, destination["fit"])
            # Work around the intermediate destination containing native Python
            # objects instead of PdfObject instances.
            fit_args = cast(Sequence[Any], dict(destination)["fit_args"])

            if 0 <= target_page_index < len(self.pages):
                target_page_reference = cast(
                    IndirectObject,
                    self.pages[target_page_index].indirect_reference,
                )
            else:
                # Preserve support for referencing a page that may be added
                # later. See #2450.
                target_page_reference = NumberObject(target_page_index)

            to_add[NameObject("/Dest")] = Destination(
                NameObject("/LinkName"),
                target_page_reference,
                Fit(fit_type=fit_type, fit_args=fit_args),
            ).dest_array

        page.annotations.append(self._add_object(to_add))

        if to_add.get("/Subtype") == "/Popup" and NameObject("/Parent") in to_add:
            cast(DictionaryObject, to_add["/Parent"].get_object())[
                NameObject("/Popup")
            ] = to_add.indirect_reference

        return to_add

    def clean_page(self, page: PageObject | IndirectObject) -> PageObject:
        """
        Perform some clean up in the page.
        Currently: convert NameObject named destination to TextStringObject
        (required for names/dests list)

        Args:
            page:

        Returns:
            The cleaned PageObject

        """
        page = cast("PageObject", page.get_object())
        for a in page.get("/Annots", []):
            a_obj = a.get_object()
            d = a_obj.get("/Dest", None)
            act = a_obj.get("/A", None)
            if isinstance(d, NameObject):
                a_obj[NameObject("/Dest")] = TextStringObject(d)
            elif act is not None:
                act = act.get_object()
                d = act.get("/D", None)
                if isinstance(d, NameObject):
                    act[NameObject("/D")] = TextStringObject(d)
        return page

    def _create_stream(self, fileobj: Path | StrByteType) -> IOBase:
        # If the fileobj parameter is a string, assume it is a path
        # and create a file object at that location. If it is a file,
        # copy the file's contents into a BytesIO stream object.
        stream: IOBase
        if isinstance(fileobj, (str, Path)):
            with FileIO(fileobj, "rb") as f:
                stream = BytesIO(f.read())
        elif hasattr(fileobj, "seek") and hasattr(fileobj, "read"):
            fileobj.seek(0)
            filecontent = fileobj.read()
            stream = BytesIO(filecontent)
        else:
            raise NotImplementedError(
                "Merging requires an object that PdfReader can parse. "
                "Typically, that is a Path or a string representing a Path, "
                "a file object, or an object implementing .seek and .read. "
                "Passing a PdfReader directly works as well."
            )
        return stream

    def append(
        self,
        fileobj: StrByteType | PdfReader | Path,
        outline_item: str | PageRange | tuple[int, int] | tuple[int, int, int] | list[int] | None = None,
        pages: PageRange | tuple[int, int] | tuple[int, int, int] | list[int] | list[PageObject] | None = None,
        import_outline: bool = True,
        excluded_fields: list[str] | tuple[str, ...] | None = None,
    ) -> None:
        """
        Identical to the :meth:`merge()<merge>` method, but assumes you want to
        concatenate all pages onto the end of the file instead of specifying a
        position.

        Args:
            fileobj: A File Object or an object that supports the standard
                read and seek methods similar to a File Object. Could also be a
                string representing a path to a PDF file.
            outline_item: Optionally, you may specify a string to build an
                outline (aka 'bookmark') to identify the beginning of the
                included file.
            pages: Can be a :class:`PageRange<pypdf.pagerange.PageRange>`
                or a ``(start, stop[, step])`` tuple
                or a list of pages to be processed
                to merge only the specified range of pages from the source
                document into the output document.
            import_outline: You may prevent the source document's
                outline (collection of outline items, previously referred to as
                'bookmarks') from being imported by specifying this as ``False``.
            excluded_fields: Provide the list of fields/keys to be ignored
                if ``/Annots`` is part of the list, the annotation will be ignored
                if ``/B`` is part of the list, the articles will be ignored

        """
        if excluded_fields is None:
            excluded_fields = ()
        if isinstance(outline_item, (tuple, list, PageRange)):
            if isinstance(pages, bool):
                if not isinstance(import_outline, bool):
                    excluded_fields = import_outline
                import_outline = pages
            pages = outline_item
            self.merge(
                None,
                fileobj,
                None,
                pages,
                import_outline,
                excluded_fields,
            )
        else:  # if isinstance(outline_item, str):
            self.merge(
                None,
                fileobj,
                outline_item,
                pages,
                import_outline,
                excluded_fields,
            )

    def merge(
        self,
        position: int | None,
        fileobj: Path | StrByteType | PdfReader,
        outline_item: str | None = None,
        pages: PageRangeSpec | list[PageObject] | None = None,
        import_outline: bool = True,
        excluded_fields: list[str] | tuple[str, ...] | None = (),
    ) -> None:
        """
        Merge the pages from the given file into the output file at the
        specified page number.

        Args:
            position: The *page number* to insert this file. File will
                be inserted after the given number.
            fileobj: A File Object or an object that supports the standard
                read and seek methods similar to a File Object. Could also be a
                string representing a path to a PDF file.
            outline_item: Optionally, you may specify a string to build an outline
                (aka 'bookmark') to identify the
                beginning of the included file.
            pages: can be a :class:`PageRange<pypdf.pagerange.PageRange>`
                or a ``(start, stop[, step])`` tuple
                or a list of pages to be processed
                to merge only the specified range of pages from the source
                document into the output document.
            import_outline: You may prevent the source document's
                outline (collection of outline items, previously referred to as
                'bookmarks') from being imported by specifying this as ``False``.
            excluded_fields: provide the list of fields/keys to be ignored
                if ``/Annots`` is part of the list, the annotation will be ignored
                if ``/B`` is part of the list, the articles will be ignored

        Raises:
            TypeError: The pages attribute is not configured properly

        """
        if isinstance(fileobj, PdfDocCommon):
            reader = fileobj
        else:
            stream = self._create_stream(fileobj)
            # Create a new PdfReader instance using the stream
            # (either file or BytesIO or StringIO) created above
            reader = PdfReader(stream, strict=False)  # type: ignore[arg-type]

        if excluded_fields is None:
            excluded_fields = ()
        # Find the range of pages to merge.
        if pages is None:
            pages = list(range(len(reader.pages)))
        elif isinstance(pages, PageRange):
            pages = list(range(*pages.indices(len(reader.pages))))
        elif isinstance(pages, list):
            pass  # keep unchanged
        elif isinstance(pages, tuple) and len(pages) <= 3:
            pages = list(range(*pages))
        elif not isinstance(pages, tuple):
            raise TypeError(
                '"pages" must be a tuple of (start, stop[, step]) or a list'
            )

        srcpages: dict[tuple[int, int], PageObject] = {}
        for page in pages:
            if isinstance(page, PageObject):
                pg = page
            else:
                pg = reader.pages[page]
            # A page written as a direct object in /Kids has no object number, so it
            # cannot be the target of a destination. A negative idnum cannot collide
            # with the object numbers of the source document.
            source_key = _get_source_page_key(pg, srcpages)
            if position is None:
                # numbers in the exclude list identifies that the exclusion is
                # only applicable to 1st level of cloning
                srcpages[source_key] = self.add_page(
                    pg, [*list(excluded_fields), 1, "/B", 1, "/Annots"]  # type: ignore[list-item]
                )
            else:
                srcpages[source_key] = self.insert_page(
                    pg, position, [*list(excluded_fields), 1, "/B", 1, "/Annots"]  # type: ignore[list-item]
                )
                position += 1
            srcpages[source_key].original_page = pg

        reader._named_destinations = (
            reader.named_destinations
        )  # need for the outline processing below

        arr: Any

        named_destinations = _NamedDestinationIndex(
            is_enabled=len(reader._named_destinations) >= _NAMED_DESTINATION_INDEX_MINIMUM
        )
        # Keep the destinations added before an error, as adding them one by one did.
        try:
            for dest in reader._named_destinations.values():
                self._merge__process_named_dests(
                    dest=dest, reader=reader, srcpages=srcpages, named_destinations=named_destinations
                )
        finally:
            named_destinations.flush()

        outline_item_typ: TreeObject
        if outline_item is not None:
            outline_item_typ = cast(
                "TreeObject",
                self.add_outline_item(
                    title=TextStringObject(outline_item),
                    page_number=next(iter(srcpages.values())).indirect_reference,
                    fit=PAGE_FIT,
                ).get_object(),
            )
        else:
            outline_item_typ = self.get_outline_root()

        _ro = reader.root_object
        if import_outline and Core.OUTLINES in _ro:
            outline = self._get_filtered_outline(
                node=_ro.get(Core.OUTLINES, None), pages=srcpages, reader=reader
            )
            self._insert_filtered_outline(
                outline, outline_item_typ, None
            )  # TODO: use before parameter

        if "/Annots" not in excluded_fields:
            parent_fields: dict[tuple[int, int], DictionaryObject] = {}
            for pag in srcpages.values():
                lst = self._insert_filtered_annotations(
                    annots=pag.original_page.get("/Annots", []),
                    page=pag,
                    pages=srcpages,
                    reader=reader,
                    parent_fields=parent_fields,
                )
                if len(lst) > 0:
                    pag[NameObject("/Annots")] = lst
                self.clean_page(pag)
            self._set_cloned_kids(parent_fields, reader)

        acro_form = _ro.get("/AcroForm")
        if acro_form is not None:
            acro_form = acro_form.get_object()
            if not is_null_or_none(acro_form) and not isinstance(acro_form, DictionaryObject):
                logger_warning(
                    "AcroForm is not a dictionary: %(acro_form)s",
                    source=__name__,
                    acro_form=acro_form,
                )
        if isinstance(acro_form, DictionaryObject):
            writer_acro_form = self._root_object.get("/AcroForm")
            if writer_acro_form is None or not isinstance(writer_acro_form.get_object(), DictionaryObject):
                self._root_object[NameObject("/AcroForm")] = self._add_object(
                    acro_form.clone(self, False, ("/Fields",))
                )
                arr = ArrayObject()
            else:
                arr = cast(DictionaryObject, writer_acro_form.get_object()).get("/Fields", ArrayObject()).get_object()
                if not isinstance(arr, ArrayObject):
                    arr = ArrayObject()
            fields = acro_form.get("/Fields", ArrayObject()).get_object()
            if not isinstance(fields, ArrayObject):
                logger_warning(
                    "AcroForm /Fields is not an array: %(fields)s",
                    source=__name__,
                    fields=fields,
                )
                fields = ArrayObject()
            trslat = self._id_translated[id(reader)]
            known = {
                x.idnum for x in arr if isinstance(x, IndirectObject) and x.generation == 0 and x.pdf is self
            }
            for f in fields:
                # trslat only knows the fields which have been copied through the pages
                if not isinstance(f, IndirectObject):
                    continue
                field_key = (f.idnum, f.generation)
                if field_key in trslat and trslat[field_key] not in known:
                    known.add(trslat[field_key])
                    arr.append(IndirectObject(trslat[field_key], 0, self))
            cast(DictionaryObject, self._root_object["/AcroForm"])[
                NameObject("/Fields")
            ] = arr

        if "/B" not in excluded_fields:
            self.add_filtered_articles("", srcpages, reader)

    def _merge__process_named_dests(
        self,
        dest: Any,
        reader: PdfDocCommon,
        srcpages: dict[tuple[int, int], PageObject],
        named_destinations: _NamedDestinationIndex,
    ) -> None:
        arr: Any = dest.dest_array
        if "/Names" in self._root_object and named_destinations.contains(self.get_named_dest_root(), dest["/Title"]):
            # already exists: should not duplicate it
            pass
        elif dest["/Page"] is None or isinstance(dest["/Page"], NullObject):
            pass
        elif isinstance(dest["/Page"], int):
            # the page reference is a page number normally not a PDF Reference
            # page numbers as int are normally accepted only in external goto
            try:
                p = reader.pages[dest["/Page"]]
            except IndexError:
                return
            if p.indirect_reference is not None:
                source_key: tuple[int, int] | None = (
                    p.indirect_reference.idnum,
                    p.indirect_reference.generation,
                )
            else:
                # A page written as a direct object in /Kids has no object number;
                # merge() keys such pages by identity.
                source_key = next(
                    (key for key, page in srcpages.items() if page.original_page is p),
                    None,
                )
            if source_key is None:
                return
            try:
                arr[NumberObject(0)] = NumberObject(srcpages[source_key].page_number)
                self._add_named_destination_array_indexed(dest["/Title"], arr, named_destinations)
            except KeyError:
                pass
        else:
            page_reference = dest["/Page"].indirect_reference
            source_key = (page_reference.idnum, page_reference.generation)
            if source_key in srcpages:
                arr[NumberObject(0)] = srcpages[source_key].indirect_reference
                self._add_named_destination_array_indexed(dest["/Title"], arr, named_destinations)

    def _add_named_destination_array_indexed(
        self, title: Any, destination: Any, named_destinations: _NamedDestinationIndex
    ) -> None:
        names = self.get_named_dest_root()
        if not named_destinations.insert(names, title, destination):
            self.add_named_destination_array(title, destination)
            named_destinations.record_insertion(names, title)

    def _add_articles_thread(
        self,
        thread: DictionaryObject,
        pages: dict[tuple[int, int], PageObject],
        reader: PdfReader,
    ) -> IndirectObject:
        """
        Clone the thread with only the applicable articles.

        Args:
            thread: Thread entry from the reader's array of threads
            pages: Mapping of object numbers to page objects.
            reader: The corresponding reader.

        Returns:
            The added thread as an indirect reference

        """
        new_thread = thread.clone(
            self, force_duplicate=True, ignore_fields=("/F",)
        )  # use of clone to keep link between reader and writer
        self.threads.append(new_thread.indirect_reference)
        first_article = cast("DictionaryObject", thread["/F"])
        current_article: DictionaryObject | None = first_article
        new_article: DictionaryObject | None = None

        visited: set[int] = set()
        while current_article is not None:
            article_id = id(current_article)
            if article_id in visited:
                raise LimitReachedError("Detected cyclic article structure.")
            visited.add(article_id)

            page = self._get_cloned_page(
                cast("PageObject", current_article.get("/P", NullObject()).get_object()),
                pages,
                reader,
            )
            if page is not None:
                if new_article is None:
                    new_article = cast(
                        "DictionaryObject",
                        self._add_object(DictionaryObject()).get_object(),
                    )
                    new_first = new_article
                    new_thread[NameObject("/F")] = new_article.indirect_reference
                else:
                    new_article2 = cast(
                        "DictionaryObject",
                        self._add_object(
                            DictionaryObject(
                                {NameObject("/V"): new_article.indirect_reference}
                            )
                        ).get_object(),
                    )
                    new_article[NameObject("/N")] = new_article2.indirect_reference
                    new_article = new_article2
                new_article[NameObject("/P")] = page
                new_article[NameObject("/T")] = new_thread.indirect_reference
                new_article[NameObject("/R")] = current_article["/R"]
                page_object = cast("PageObject", page.get_object())
                if "/B" not in page_object:
                    page_object[NameObject("/B")] = ArrayObject()
                cast("ArrayObject", page_object["/B"]).append(
                    new_article.indirect_reference
                )

            current_article = cast("DictionaryObject", current_article["/N"])
            if current_article == first_article:
                new_article[NameObject("/N")] = new_first.indirect_reference  # type: ignore[index]
                new_first[NameObject("/V")] = new_article.indirect_reference  # type: ignore[union-attr]
                current_article = None

        assert new_thread.indirect_reference is not None
        return new_thread.indirect_reference

    def add_filtered_articles(
        self,
        fltr: (
            Pattern[Any] | str
        ),  # thread entry from the reader's array of threads
        pages: dict[tuple[int, int], PageObject],
        reader: PdfReader,
    ) -> None:
        """
        Add articles matching the defined criteria.

        Args:
            fltr:
            pages:
            reader:

        """
        if isinstance(fltr, str):
            fltr = re.compile(fltr)
        elif not isinstance(fltr, Pattern):
            fltr = re.compile("")
        for p in pages.values():
            pp = p.original_page
            for a in pp.get("/B", ()):
                a_obj = a.get_object()
                if is_null_or_none(a_obj):
                    continue
                thr = a_obj.get("/T")
                if thr is None:
                    continue
                thr = thr.get_object()
                thread_reference = thr.indirect_reference
                thread_key = (
                    thread_reference.idnum,
                    thread_reference.generation,
                )
                if thread_key not in self._id_translated[id(reader)] and fltr.search(
                    (thr.get("/I", {})).get("/Title", "")
                ):
                    self._add_articles_thread(thr, pages, reader)

    def _get_cloned_page(
        self,
        page: IndirectObject | PageObject | NullObject | int | None,
        pages: dict[tuple[int, int], PageObject],
        reader: PdfReader,
    ) -> IndirectObject | None:
        if isinstance(page, NullObject):
            return None
        if isinstance(page, int):
            # An explicit destination may reference the target page by its
            # (zero-based) index in the source document rather than by an
            # indirect reference; this is what `Link(target_page_index=...)`
            # produces. Resolve the index through the reader's page list so it
            # can be remapped like a regular page reference. A destination that
            # points past the end of the source document is dropped.
            try:
                page = reader.pages[page]
            except IndexError:
                return None
        _i: IndirectObject | None = None
        if isinstance(page, IndirectObject):
            _i = page
        elif isinstance(page, DictionaryObject) and page.get("/Type", "") == "/Page":
            _i = getattr(page, "indirect_reference", None)
        if _i is not None:
            try:
                return pages[(_i.idnum, _i.generation)].indirect_reference
            except MemoryError:  # pragma: no cover  # TODO: BLE001
                raise
            except Exception:
                return None
        # A page written as a direct object in /Kids has no object number; merge()
        # keys such pages by identity instead.
        source_page = getattr(page, "original_page", page)
        for cloned_page in pages.values():
            if getattr(cloned_page, "original_page", None) is source_page:
                return cloned_page.indirect_reference
        return None

    def _insert_filtered_annotations(
        self,
        *,
        annots: IndirectObject | list[PdfObject] | None,
        page: PageObject,
        pages: dict[tuple[int, int], PageObject],
        reader: PdfReader,
        parent_fields: dict[tuple[int, int], DictionaryObject] | None = None,
    ) -> list[Destination]:
        outlist = ArrayObject()
        if isinstance(annots, IndirectObject):
            annots = cast("list[Any]", annots.get_object())
        if annots is None:
            return outlist
        if not isinstance(annots, list):
            logger_warning(
                "Expected list of annotations, got %(annots)s of type %(annots_type)s.",
                source=__name__,
                annots=annots,
                annots_type=annots.__class__.__name__,
            )
            return outlist
        configuration = get_configuration()
        if len(annots) > configuration.annotations_maximum_per_page:
            raise LimitReachedError(
                f"Maximum annotations per page exceeded: "
                f"{len(annots)} > {configuration.annotations_maximum_per_page}."
            )
        for an in annots:
            ano = cast("DictionaryObject", an.get_object())
            if (
                ano.get("/Subtype") != "/Link"
                or "/A" not in ano
                or cast("DictionaryObject", ano["/A"])["/S"] != "/GoTo"  # type: ignore[comparison-overlap]
                or "/Dest" in ano
            ):
                if (
                    parent_fields is not None
                    and ano.get("/Subtype") == "/Widget"
                    and isinstance(ano.get("/Parent"), IndirectObject)
                ):
                    outlist.append(self._clone_widget_annotation(ano, parent_fields))
                elif "/Dest" not in ano:
                    outlist.append(self._add_object(ano.clone(self)))
                else:
                    d = ano["/Dest"]
                    if isinstance(d, str):
                        # it is a named dest
                        if str(d) in self.get_named_dest_root():
                            outlist.append(ano.clone(self).indirect_reference)
                    else:
                        if not isinstance(d, ArrayObject) or not d:
                            continue
                        p = self._get_cloned_page(d[0], pages, reader)
                        if p is not None:
                            anc = ano.clone(self, ignore_fields=("/Dest",))
                            anc[NameObject("/Dest")] = ArrayObject([p, *d[1:]])
                            outlist.append(self._add_object(anc))
            else:
                d = cast("DictionaryObject", ano["/A"]).get("/D", NullObject())
                if is_null_or_none(d):
                    continue
                if isinstance(d, str):
                    # it is a named dest
                    if str(d) in self.get_named_dest_root():
                        outlist.append(ano.clone(self).indirect_reference)
                else:
                    if not isinstance(d, ArrayObject) or not d:
                        continue
                    p = self._get_cloned_page(d[0], pages, reader)
                    if p is not None:
                        anc = ano.clone(self, ignore_fields=("/D",))
                        cast("DictionaryObject", anc["/A"])[
                            NameObject("/D")
                        ] = ArrayObject([p, *d[1:]])
                        outlist.append(self._add_object(anc))
        return outlist

    def _clone_widget_annotation(
        self,
        annotation: DictionaryObject,
        parent_fields: dict[tuple[int, int], DictionaryObject],
    ) -> IndirectObject:
        """
        Clone a widget annotation and link it to its parent fields.

        Cloning ``/Parent`` directly would also clone the ``/Kids`` of the
        parent fields, and with them the widgets and pages of sibling fields
        which are not part of the merge. Instead, the parent fields are cloned
        without ``/Kids`` and collected in ``parent_fields``, so that their kids
        can be set by :meth:`_set_cloned_kids` once all annotations are cloned.
        """
        clone = annotation.clone(self, ignore_fields=(1, "/Parent"))
        source, target = annotation, clone
        while isinstance(source.get("/Parent"), IndirectObject):
            parent_reference = cast(IndirectObject, source.get("/Parent"))
            source_parent = parent_reference.get_object()
            if not isinstance(source_parent, DictionaryObject):
                break
            parent = source_parent.clone(self, ignore_fields=(1, "/Kids", 1, "/Parent"))
            target[NameObject("/Parent")] = parent.indirect_reference
            parent_key = (parent_reference.idnum, parent_reference.generation)
            if parent_key in parent_fields:
                # The ancestors have already been linked.
                break
            parent_fields[parent_key] = source_parent
            source, target = source_parent, parent
        assert clone.indirect_reference is not None
        return clone.indirect_reference

    def _set_cloned_kids(
        self,
        parent_fields: dict[tuple[int, int], DictionaryObject],
        reader: PdfReader,
    ) -> None:
        """Set the ``/Kids`` of the cloned parent fields to the cloned kids, in their original order."""
        translated = self._id_translated.get(id(reader), {})
        for parent_key, source_parent in parent_fields.items():
            kids = source_parent.get("/Kids", ArrayObject())
            parent = cast(DictionaryObject, self.get_object(translated[parent_key]))
            parent[NameObject("/Kids")] = ArrayObject(
                IndirectObject(translated[(kid.idnum, kid.generation)], 0, self)
                for kid in cast(ArrayObject, kids)
                if isinstance(kid, IndirectObject)
                and (kid.idnum, kid.generation) in translated
            )

    def _get_filtered_outline(
        self,
        *,
        node: Any,
        pages: dict[tuple[int, int], PageObject],
        reader: PdfReader,
        visited: set[int] | None = None,
    ) -> list[Destination]:
        """
        Extract outline item entries that are part of the specified page set.

        Returns:
            A list of destination objects.

        """
        if visited is None:
            visited = set()
        new_outline: list[Destination] = []
        if node is None:
            return new_outline
        node = node.get_object()
        if is_null_or_none(node):
            node = DictionaryObject()
        if not isinstance(node, DictionaryObject):
            logger_warning("Outline node is not a dictionary: %(node)s", source=__name__, node=node)
            return new_outline

        if node.get("/Type", "") == "/Outlines" or "/Title" not in node:
            node_id = id(node)
            if node_id in visited:
                logger_warning("Detected cycle in outlines.", source=__name__)
                return []
            visited.add(node_id)

            node = node.get("/First", None)
            if node is not None:
                node = node.get_object()
                new_outline += self._get_filtered_outline(node=node, pages=pages, reader=reader, visited=visited)
        else:
            cloned_page: IndirectObject | NullObject | None
            while True:
                node = node.get_object()
                if not isinstance(node, DictionaryObject):
                    logger_warning("Outline node is not a dictionary: %(node)s", source=__name__, node=node)
                    break
                node_id = id(node)
                if node_id in visited:
                    logger_warning("Detected cycle in outlines.", source=__name__)
                    break
                visited.add(node_id)

                destination = cast("Destination", reader._build_outline_item(node))
                cloned_page = self._get_cloned_page(cast("PageObject", destination["/Page"]), pages, reader)
                if cloned_page is None:
                    cloned_page = NullObject()
                destination[NameObject("/Page")] = cloned_page
                if "/First" in node:
                    destination._filtered_children = self._get_filtered_outline(
                        node=node["/First"], pages=pages, reader=reader, visited=visited
                    )
                else:
                    destination._filtered_children = []
                if (
                    not isinstance(cloned_page, NullObject)
                    or len(destination._filtered_children) > 0
                ):
                    new_outline.append(destination)

                if "/Next" not in node:
                    break
                node = node["/Next"]
        return new_outline

    def _clone_outline(self, dest: Destination) -> TreeObject:
        n_ol = TreeObject()
        self._add_object(n_ol)
        n_ol[NameObject("/Title")] = TextStringObject(dest["/Title"])
        if not isinstance(dest["/Page"], NullObject):
            if dest.node is not None and "/A" in dest.node:
                n_ol[NameObject("/A")] = dest.node["/A"].clone(self)
            else:
                n_ol[NameObject("/Dest")] = dest.dest_array
        # TODO: /SE
        if dest.node is not None:
            n_ol[NameObject("/F")] = NumberObject(dest.node.get("/F", 0))
            color = dest.node.get("/C", NullObject()).get_object()
            if not isinstance(color, list):
                color = [FloatObject(0.0), FloatObject(0.0), FloatObject(0.0)]
            n_ol[NameObject("/C")] = ArrayObject(color)
        return n_ol

    def _insert_filtered_outline(
        self,
        outlines: list[Destination],
        parent: TreeObject | IndirectObject,
        before: IndirectObject | None = None,
    ) -> None:
        for dest in outlines:
            # TODO: can be improved to keep A and SE entries (ignored for the moment)
            # with np=self.add_outline_item_destination(dest,parent,before)
            if dest.get("/Type", "") == "/Outlines" or "/Title" not in dest:
                np = parent
            else:
                np = self._clone_outline(dest)
                cast(TreeObject, parent.get_object()).insert_child(np, before, self)
            self._insert_filtered_outline(dest._filtered_children, np, None)

    def close(self) -> None:
        """Implemented for API harmonization."""
        return

    def find_outline_item(
        self,
        outline_item: IndirectObject | str,
        root: OutlineType | None = None,
        *,
        visited: set[int] | None = None,
    ) -> list[int] | None:
        if root is None:
            outline = self.get_outline_root()
        else:
            outline = cast("TreeObject", root)
        if visited is None:
            visited = set()

        index = 0
        while outline is not None:
            if (
                outline.indirect_reference == outline_item
                or outline.get("/Title", None) == outline_item
            ):
                return [index]

            outline_id = id(outline)
            if outline_id in visited:
                raise LimitReachedError("Detected cyclic outline hierarchy.")
            visited.add(outline_id)

            if "/First" in outline:
                result = self.find_outline_item(
                    outline_item=outline_item,
                    root=cast(OutlineType, outline["/First"]),
                    visited=visited,
                )
                if result:
                    return ([index] if "/Title" in outline else []) + result
            if "/Next" in outline:
                index += 1
                outline = cast(TreeObject, outline["/Next"])
            else:
                return None
        raise PyPdfError("This line is theoretically unreachable.")  # pragma: no cover

    def reset_translation(
        self, reader: PdfReader | IndirectObject | None = None
    ) -> None:
        """
        Reset the translation table between reader and the writer object.

        Late cloning will create new independent objects.

        Args:
            reader: PdfReader or IndirectObject referencing a PdfReader object.
                if set to None or omitted, all tables will be reset.

        """
        if reader is None:
            self._id_translated = {}
        elif isinstance(reader, PdfReader):
            try:
                del self._id_translated[id(reader)]
            except MemoryError:  # pragma: no cover  # TODO: BLE001
                raise
            except Exception:
                pass
        elif isinstance(reader, IndirectObject):
            try:
                del self._id_translated[id(reader.pdf)]
            except MemoryError:  # pragma: no cover  # TODO: BLE001
                raise
            except Exception:
                pass
        else:
            raise TypeError(f"Invalid parameter {reader}")

    def set_page_label(
        self,
        page_index_from: int,
        page_index_to: int,
        style: PageLabelStyle | None = None,
        prefix: str | None = None,
        start: int | None = 0,
    ) -> None:
        """
        Set a page label to a range of pages.

        Page indexes must be given starting from 0.
        Labels must have a style, a prefix or both.
        If a range is not assigned any page label, a decimal label starting from 1 is applied.

        Args:
            page_index_from: page index of the beginning of the range starting from 0
            page_index_to: page index of the beginning of the range starting from 0
            style: The numbering style to be used for the numeric portion of each page label:

                       * ``/D`` Decimal Arabic numerals
                       * ``/R`` Uppercase Roman numerals
                       * ``/r`` Lowercase Roman numerals
                       * ``/A`` Uppercase letters (A to Z for the first 26 pages,
                         AA to ZZ for the next 26, and so on)
                       * ``/a`` Lowercase letters (a to z for the first 26 pages,
                         aa to zz for the next 26, and so on)

            prefix: The label prefix for page labels in this range.
            start:  The value of the numeric portion for the first page label
                    in the range.
                    Subsequent pages are numbered sequentially from this value,
                    which must be greater than or equal to 1.
                    Default value: 1.

        """
        if style is None and prefix is None:
            raise ValueError("At least one of style and prefix must be given")
        if style is not None and style not in tuple(PageLabelStyle):
            raise ValueError(
                f"style must be one of: {', '.join(PageLabelStyle)}, got {style!r}"
            )
        if page_index_from < 0:
            raise ValueError("page_index_from must be greater or equal than 0")
        if page_index_to < page_index_from:
            raise ValueError(
                "page_index_to must be greater or equal than page_index_from"
            )
        if page_index_to >= len(self.pages):
            raise ValueError("page_index_to exceeds number of pages")
        if start is not None and start != 0 and start < 1:
            raise ValueError("If given, start must be greater or equal than one")

        self._set_page_label(page_index_from, page_index_to, style, prefix, start)

    def _set_page_label(
        self,
        page_index_from: int,
        page_index_to: int,
        style: PageLabelStyle | None = None,
        prefix: str | None = None,
        start: int | None = 0,
    ) -> None:
        """
        Set a page label to a range of pages.

        Page indexes must be given starting from 0.
        Labels must have a style, a prefix or both.
        If a range is not assigned any page label a decimal label starting from 1 is applied.

        Args:
            page_index_from: page index of the beginning of the range starting from 0
            page_index_to: page index of the beginning of the range starting from 0
            style:  The numbering style to be used for the numeric portion of each page label:
                        /D Decimal Arabic numerals
                        /R Uppercase Roman numerals
                        /r Lowercase Roman numerals
                        /A Uppercase letters (A to Z for the first 26 pages,
                           AA to ZZ for the next 26, and so on)
                        /a Lowercase letters (a to z for the first 26 pages,
                           aa to zz for the next 26, and so on)
            prefix: The label prefix for page labels in this range.
            start:  The value of the numeric portion for the first page label
                    in the range.
                    Subsequent pages are numbered sequentially from this value,
                    which must be greater than or equal to 1. Default value: 1.

        """
        default_page_label = DictionaryObject()
        default_page_label[NameObject("/S")] = NameObject("/D")

        new_page_label = DictionaryObject()
        if style is not None:
            new_page_label[NameObject("/S")] = NameObject(style)
        if prefix is not None:
            new_page_label[NameObject("/P")] = TextStringObject(prefix)
        if start is not None and start != 0:
            new_page_label[NameObject("/St")] = NumberObject(start)

        page_labels_key = NameObject(CatalogAttributes.PAGE_LABELS)
        page_labels = cast(DictionaryObject, self._root_object.get(page_labels_key, TreeObject()).get_object())
        if "/Nums" in page_labels:
            nums = cast(ArrayObject, page_labels["/Nums"])
        else:
            nums = ArrayObject()
            if "/Kids" in page_labels:
                _collect_page_label_nums(page_labels, nums)
            if not nums:
                nums_insert(NumberObject(0), default_page_label, nums)

        nums_insert(NumberObject(page_index_from), new_page_label, nums)
        nums_clear_range(NumberObject(page_index_from), page_index_to, nums)
        next_label_pos, *_ = nums_next(NumberObject(page_index_from), nums)
        if next_label_pos != page_index_to + 1 and page_index_to + 1 < len(self.pages):
            nums_insert(NumberObject(page_index_to + 1), default_page_label, nums)

        page_labels.pop(NameObject("/Kids"), None)
        page_labels[NameObject("/Nums")] = nums
        self._root_object[page_labels_key] = page_labels

    def _get_pdf_bytes(self) -> bytes:
        """Write the document into memory and return its bytes."""
        pdf_data = BytesIO()
        self.write(pdf_data)
        return pdf_data.getvalue()


def _get_source_page_key(
    page: PageObject, srcpages: dict[tuple[int, int], PageObject]
) -> tuple[int, int]:
    """Return the key ``merge()`` stores ``page`` under in ``srcpages``."""
    reference = page.indirect_reference
    if reference is not None:
        return (reference.idnum, reference.generation)
    # A page written as a direct object in /Kids has no object number, so it
    # cannot be the target of a destination. A negative idnum cannot collide
    # with the object numbers of the source document.
    return (-len(srcpages) - 1, 0)


def _pdf_objectify(obj: dict[str, Any] | str | float | list[Any]) -> PdfObject:
    if isinstance(obj, PdfObject):
        return obj
    if isinstance(obj, dict):
        to_add = DictionaryObject()
        for key, value in obj.items():
            to_add[NameObject(key)] = _pdf_objectify(value)
        return to_add
    if isinstance(obj, str):
        if obj.startswith("/"):
            return NameObject(obj)
        return TextStringObject(obj)
    if isinstance(obj, (float, int)):
        return FloatObject(obj)
    if isinstance(obj, list):
        return ArrayObject(_pdf_objectify(i) for i in obj)
    raise NotImplementedError(
        f"{type(obj)=} could not be cast to a PdfObject"
    )


def _create_outline_item(
    action_ref: IndirectObject | None,
    title: str,
    color: tuple[float, float, float] | str | None,
    italic: bool,
    bold: bool,
) -> TreeObject:
    outline_item = TreeObject()
    if action_ref is not None:
        outline_item[NameObject("/A")] = action_ref
    outline_item.update(
        {
            NameObject("/Title"): create_string_object(title),
        }
    )
    if color:
        if isinstance(color, str):
            color = hex_to_rgb(color)
        outline_item.update(
            {NameObject("/C"): ArrayObject([FloatObject(c) for c in color])}
        )
    if italic or bold:
        format_flag = 0
        if italic:
            format_flag += OutlineFontFlag.italic
        if bold:
            format_flag += OutlineFontFlag.bold
        outline_item.update({NameObject("/F"): NumberObject(format_flag)})
    return outline_item
