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

import os
import re
import sys
from collections.abc import Callable, Iterable
from io import BytesIO, UnsupportedOperation
from operator import itemgetter
from pathlib import Path
from types import TracebackType
from typing import (
    TYPE_CHECKING,
    Any,
    cast,
)

if sys.version_info >= (3, 11):
    from typing import Self
else:
    from typing_extensions import Self

from ._configuration import apply_legacy_configuration, get_configuration
from ._doc_common import PdfDocCommon, convert_to_int
from ._encryption import Encryption, PasswordType
from ._utils import (
    WHITESPACES_AS_BYTES,
    StrByteType,
    StreamType,
    get_stream_data,
    get_stream_size,
    logger_warning,
    read_non_whitespace,
    read_previous_line,
    read_until_whitespace,
    skip_over_comment,
    skip_over_whitespace,
)
from .constants import TrailerKeys
from .errors import (
    EmptyFileError,
    FileNotDecryptedError,
    LimitReachedError,
    PdfReadError,
    PdfStreamError,
    WrongPasswordError,
)
from .generic import (
    ArrayObject,
    ByteStringObject,
    Destination,
    DictionaryObject,
    EncodedStreamObject,
    IndirectObject,
    NameObject,
    NullObject,
    NumberObject,
    PdfObject,
    StreamObject,
    TextStringObject,
    is_null_or_none,
    read_object,
)
from .xmp import XmpInformation

if TYPE_CHECKING:
    from ._page import PageObject


class PdfReader(PdfDocCommon):
    """
    Initialize a PdfReader object.

    This operation can take some time, as the PDF stream's cross-reference
    tables are read into memory.

    Args:
        stream: A File object or an object that supports the standard read
            and seek methods similar to a File object. Could also be a
            string representing a path to a PDF file.
        strict: Determines whether user should be warned of all
            problems and also causes some correctable problems to be fatal.
            Defaults to ``False``.
        password: Decrypt PDF file at initialization. If the
            password is None, the file will not be decrypted.
            Defaults to ``None``.
        root_object_recovery_limit: The maximum number of objects to query
            for recovering the Root object in non-strict mode. To disable
            this security measure, pass ``None``.
        xref_stream_maximum_entries: The maximum number of entries which are
            allowed inside a stream-based cross-reference stream.
        xref_rebuild_maximum_entries: The maximum number of objects discovered
            while rebuilding a broken cross-reference table, including object
            stream members.

    """

    xref: dict[int, dict[Any, Any]]
    trailer: DictionaryObject

    def __init__(
        self,
        stream: StrByteType | Path,
        strict: bool = False,
        password: str | bytes | None = None,
        *,
        root_object_recovery_limit: int | None = 10_000,
        xref_stream_maximum_entries: int = 2_000_000,
        xref_rebuild_maximum_entries: int = 2_000_000,
    ) -> None:
        self.strict = strict
        self.flattened_pages: list[PageObject] | None = None

        #: Storage of parsed PDF objects.
        self.resolved_objects: dict[tuple[Any, Any], PdfObject | None] = {}

        self._startxref: int = 0
        self.xref_index = 0
        self.xref = {}
        self.xref_free_entry: dict[int, dict[Any, Any]] = {}
        self.xref_objStm: dict[int, tuple[Any, Any]] = {}
        # (generation, idnum) -> offset of every xref stream we cached, so the
        # cache can be reconciled once the whole xref chain has been read.
        self._xref_stream_cache_candidates: dict[tuple[int, int], int] = {}
        self.trailer = DictionaryObject()

        # Security parameters.
        self._root_object_recovery_limit = (
            root_object_recovery_limit if isinstance(root_object_recovery_limit, int) else sys.maxsize
        )
        self._xref_stream_maximum_entries = xref_stream_maximum_entries
        self._xref_stream_entry_count = 0
        self._xref_rebuild_maximum_entries = xref_rebuild_maximum_entries
        apply_legacy_configuration()

        # Map page indirect_reference number to page number
        self._page_id2num: dict[Any, Any] | None = None

        self._validated_root: DictionaryObject | None = None

        # Map (idnum, generation) to object header byte offset; None until first recovery
        self._object_recovery_cache: dict[tuple[int, int], int] | None = None
        self._object_stream_resolution_stack: list[int] = []

        self._initialize_stream(stream)
        self._known_objects: set[tuple[int, int]] = set()

        self._override_encryption = False
        self._encryption: Encryption | None = None
        if self.is_encrypted:
            self._handle_encryption(password)
        elif password is not None:
            raise PdfReadError("Not an encrypted file")

        self._named_destinations_cache: dict[str, Destination] | None = None

    def _initialize_stream(self, stream: StrByteType | Path) -> None:
        if hasattr(stream, "mode") and "b" not in stream.mode:
            logger_warning(
                "PdfReader stream/file object is not in binary mode. "
                "It may not be read correctly.",
                source=__name__,
            )
        self._stream_opened = False
        if isinstance(stream, (str, Path)):
            with open(stream, "rb") as fh:
                stream = BytesIO(fh.read())
            self._stream_opened = True
        self.read(stream)
        self.stream = stream

    def _handle_encryption(self, password: str | bytes | None) -> None:
        self._override_encryption = True
        # Some documents may not have a /ID, use two empty
        # byte strings instead. Solves
        # https://github.com/py-pdf/pypdf/issues/608
        id_entry = self.trailer.get(TrailerKeys.ID, NullObject()).get_object()
        id1_entry = b""
        if isinstance(id_entry, ArrayObject) and id_entry:
            first_id_entry = id_entry[0].get_object()
            if isinstance(first_id_entry, (ByteStringObject, TextStringObject)):
                id1_entry = first_id_entry.original_bytes
            else:
                logger_warning("Ignoring non-string first /ID entry of the trailer", source=__name__)
        elif not isinstance(id_entry, NullObject):
            logger_warning("Ignoring malformed /ID entry of the trailer", source=__name__)
        encrypt_entry = self.trailer[TrailerKeys.ENCRYPT]
        if not isinstance(encrypt_entry, DictionaryObject):
            raise PdfReadError("/Encrypt entry of the trailer is not a dictionary")
        self._encryption = Encryption.read(encrypt_entry, id1_entry)

        # try empty password if no password provided
        pwd = password if password is not None else b""
        if (
            self._encryption.verify(pwd, strict=self.strict) == PasswordType.NOT_DECRYPTED
            and password is not None
        ):
            # raise if password provided
            raise WrongPasswordError("Wrong password")
        self._override_encryption = False

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        """Close the stream if opened in __init__ and clear memory."""
        if self._stream_opened:
            self.stream.close()
        self.flattened_pages = []
        self.resolved_objects = {}
        self.trailer = DictionaryObject()
        self.xref = {}
        self.xref_free_entry = {}
        self.xref_objStm = {}
        self._xref_stream_cache_candidates = {}

    @property
    def root_object(self) -> DictionaryObject:
        """Provide access to "/Root". Standardized with PdfWriter."""
        if self._validated_root:
            return self._validated_root
        root = self.trailer.get(TrailerKeys.ROOT, NullObject()).get_object()
        root_dictionary: DictionaryObject
        if isinstance(root, DictionaryObject):
            root_dictionary = root
        else:
            # The catalog has to be a dictionary. Anything else cannot be used,
            # thus treat it like an empty one and attempt the recovery below.
            root_dictionary = DictionaryObject()
        if is_null_or_none(root):
            logger_warning('Cannot find "/Root" key in trailer', source=__name__)
        elif root_dictionary.get("/Type") == "/Catalog":
            self._validated_root = root_dictionary
        else:
            logger_warning("Invalid Root object in trailer", source=__name__)
        if self._validated_root is None:
            logger_warning('Searching object with "/Catalog" key', source=__name__)
            number_of_objects = cast(int, self.trailer.get("/Size", 0))
            if not isinstance(number_of_objects, int):
                # the trailer may be corrupted and carry a non-integer /Size;
                # treat it like a missing one and fail with the regular
                # PdfReadError for an unrecoverable root
                number_of_objects = 0
            for i in range(number_of_objects):
                if i >= self._root_object_recovery_limit:
                    raise LimitReachedError("Maximum Root object recovery limit reached.")
                try:
                    obj = self.get_object(i + 1)
                except MemoryError:  # pragma: no cover  # TODO: BLE001
                    raise
                except Exception:  # to be sure to capture all errors
                    obj = None
                if isinstance(obj, DictionaryObject) and obj.get("/Type") == "/Catalog":
                    self._validated_root = obj
                    logger_warning(
                        "Root found at %(obj_reference)r",
                        source=__name__,
                        obj_reference=obj.indirect_reference,
                    )
                    break
        if self._validated_root is None:
            if "/Pages" in root_dictionary:
                logger_warning(
                    "Possible root found at %(root_ref)r, but missing /Catalog key",
                    source=__name__,
                    root_ref=root_dictionary.indirect_reference,
                )
                self._validated_root = root_dictionary
            else:
                raise PdfReadError("Cannot find Root object in pdf")
        return self._validated_root

    @property
    def _info(self) -> DictionaryObject | None:
        """
        Provide access to "/Info". Standardized with PdfWriter.

        Returns:
            /Info Dictionary; None if the entry does not exist

        """
        info = self.trailer.get(TrailerKeys.INFO, None)
        if is_null_or_none(info):
            return None
        assert info is not None, "mypy"
        info = info.get_object()
        if not isinstance(info, DictionaryObject):
            raise PdfReadError(
                "Trailer not found or does not point to a document information dictionary"
            )
        return info

    @property
    def _file_identifiers(self) -> ArrayObject | None:
        """
        Provide access to "/ID". Standardized with PdfWriter.

        Returns:
            /ID array; None if the entry does not exist

        Raises:
            PdfReadError: If the entry exists but is not an array.

        """
        file_identifiers = self.trailer.get(TrailerKeys.ID, None)
        if is_null_or_none(file_identifiers):
            return None
        assert file_identifiers is not None, "mypy"
        file_identifiers = file_identifiers.get_object()
        if not isinstance(file_identifiers, ArrayObject):
            raise PdfReadError(
                "Trailer /ID entry does not point to an array"
            )
        return file_identifiers

    @property
    def pdf_header(self) -> str:
        """
        The first 8 bytes of the file.

        This is typically something like ``'%PDF-1.6'`` and can be used to
        detect if the file is actually a PDF file and which version it is.

        Returns a str and not bytes, see issue #4275.
        """
        loc = self.stream.tell()
        self.stream.seek(0, 0)
        pdf_file_version = self.stream.read(8).decode("utf-8", "backslashreplace")
        self.stream.seek(loc, 0)  # return to where it was
        return pdf_file_version

    @property
    def xmp_metadata(self) -> XmpInformation | None:
        """XMP (Extensible Metadata Platform) data."""
        try:
            # The document-level metadata stream is exempt from encryption
            # only if /EncryptMetadata is false (ISO 32000-2, Table 21).
            self._override_encryption = (
                self._encryption is not None and not self._encryption.encrypt_metadata
            )
            return cast(XmpInformation, self.root_object.xmp_metadata)
        finally:
            self._override_encryption = False

    def _get_page_number_by_indirect(
        self, indirect_reference: int | NullObject | IndirectObject | None
    ) -> int | None:
        """
        Retrieve the page number from an indirect reference.

        Args:
            indirect_reference: The indirect reference to locate.

        Returns:
            Page number or None.

        """
        if self._page_id2num is None:
            # Skip direct objects in the page tree (malformed documents whose
            # /Kids holds pages written inline instead of as indirect objects):
            # they cannot be addressed by indirect reference anyway.
            self._page_id2num = {
                x.indirect_reference.idnum: i
                for i, x in enumerate(self.pages)
                if x.indirect_reference is not None
            }

        if is_null_or_none(indirect_reference):
            return None
        assert isinstance(indirect_reference, (int, IndirectObject)), "mypy"
        if isinstance(indirect_reference, int):
            idnum = indirect_reference
        else:
            idnum = indirect_reference.idnum
        assert self._page_id2num is not None, "hint for mypy"
        number: int | None = self._page_id2num.get(idnum, None)
        if number is not None and not (
            number < len(self.pages) and getattr(self.pages[number].indirect_reference, "idnum", None) == idnum
        ):
            # The pages changed since the map was built, for example by remove_page().
            self._page_id2num = None
            return self._get_page_number_by_indirect(indirect_reference)
        return number

    def _get_object_from_stream(
        self, indirect_reference: IndirectObject
    ) -> PdfObject:
        obj_id = indirect_reference.idnum
        if obj_id in self._object_stream_resolution_stack:
            start = self._object_stream_resolution_stack.index(obj_id)
            cycle = [*self._object_stream_resolution_stack[start:], obj_id]
            raise PdfReadError(
                "Circular object-stream reference detected: " + " -> ".join(map(str, cycle))
            )
        self._object_stream_resolution_stack.append(obj_id)

        try:
            # indirect reference to object in object stream
            # read the entire object stream into memory
            stmnum, _idx = self.xref_objStm[indirect_reference.idnum]
            obj_stm = IndirectObject(stmnum, 0, self).get_object()
            # This is an xref to a stream, so its type better be a stream.
            # A missing or wrongly typed object stream (e.g. in a truncated
            # file) is ignored in non-strict mode.
            if not isinstance(obj_stm, StreamObject) or obj_stm.get("/Type") != "/ObjStm":
                if self.strict:
                    raise PdfReadError(
                        f"Object stream {stmnum} referenced by object {obj_id} "
                        "is missing or is not an object stream."
                    )
                logger_warning(
                    (
                        "Object stream %(stmnum)d referenced by object %(obj_id)d "
                        "is missing or is not an object stream; ignoring it."
                    ),
                    source=__name__,
                    stmnum=stmnum,
                    obj_id=obj_id,
                )
                return NullObject()
            # Parse ALL objects in this stream in one pass and cache them.
            # This avoids O(N²) behavior when many objects from the same stream
            # are resolved individually (each call would re-parse the header).
            stream_data = BytesIO(obj_stm.get_data())
            n_value = obj_stm.get("/N")
            first_value = obj_stm.get("/First")
            if not isinstance(n_value, NumberObject) or not isinstance(
                first_value, NumberObject
            ):
                raise PdfReadError(
                    f"Invalid /ObjStm header for object {stmnum}: "
                    "/N or /First missing or not a number"
                )
            n = int(n_value)
            first_offset = int(first_value)

            stream_length = get_stream_size(stream_data)
            if n < 0 or not 0 <= first_offset <= stream_length:
                # A negative /N, or a /First outside the stream, cannot
                # describe a valid object stream; treating it as empty
                # avoids leaking a ValueError/OverflowError from a bad seek.
                if self.strict:
                    raise PdfReadError(
                        f"Invalid /N ({n}) or /First ({first_offset}) in object stream {stmnum}."
                    )
                logger_warning(
                    (
                        "Invalid /N (%(n)d) or /First (%(first)d) in object stream "
                        "%(stmnum)d; ignoring the stream."
                    ),
                    source=__name__,
                    n=n,
                    first=first_offset,
                    stmnum=stmnum,
                )
                return NullObject()

            # ObjStm header format: "objnum offset objnum offset ..."
            # smallest possible entry: "0 0" = 3 bytes (1 digit + 1 space + 1 digit)
            # using // 4 would reject a valid 3-byte single entry (3 // 4 = 0)
            max_n = stream_length // 3
            stream_data.seek(0)
            if n > max_n:
                if self.strict:
                    raise LimitReachedError(f"Value /N {n} for object {stmnum} exceeds maximum allowed value {max_n}.")
                logger_warning(
                    (
                        "Value /N %(n)d for object %(stmnum)d exceeds maximum allowed value %(max_n)d. "
                        "Limiting to %(max_n)d."
                    ),
                    source=__name__,
                    n=n,
                    stmnum=stmnum,
                    max_n=max_n,
                )
                n = max_n

            # Phase 1: Read the index (objnum, offset) pairs from the header.
            obj_index: list[tuple[int, int]] = []
            last_offset: int = -1
            for _i in range(n):
                read_non_whitespace(stream_data)
                stream_data.seek(-1, 1)
                objnum = NumberObject.read_from_stream(stream_data)
                read_non_whitespace(stream_data)
                stream_data.seek(-1, 1)
                offset = NumberObject.read_from_stream(stream_data)
                read_non_whitespace(stream_data)
                stream_data.seek(-1, 1)
                if objnum < 0 or offset < 0 or first_offset + offset > stream_length:
                    # An object number or target position outside the stream
                    # cannot be valid; skipping the entry avoids leaking a
                    # ValueError/OverflowError from a bad seek while keeping
                    # the other entries.
                    if self.strict:
                        raise PdfReadError(
                            f"Invalid object number ({objnum}) or offset ({offset}) "
                            f"in object stream {stmnum}."
                        )
                    logger_warning(
                        (
                            "Invalid object number (%(objnum)d) or offset (%(offset)d) "
                            "in object stream %(stmnum)d; skipping the entry."
                        ),
                        source=__name__,
                        objnum=objnum,
                        offset=offset,
                        stmnum=stmnum,
                    )
                    continue
                int_offset = int(offset)
                if int_offset <= last_offset:
                    raise PdfReadError(f"Invalid offset {offset} in object stream {stmnum}.")
                last_offset = int_offset
                obj_index.append((int(objnum), int_offset))

            # Phase 2: Parse each object and cache it.
            target_obj: PdfObject = NullObject()
            found = False
            for i, (obj_num, obj_offset) in enumerate(obj_index):
                # Skip objects already in the cache.
                cached = self.cache_get_indirect_object(0, obj_num)
                if cached is not None:
                    if obj_num == indirect_reference.idnum:
                        target_obj = cached
                        found = True
                    continue

                stream_data.seek(first_offset + obj_offset, 0)

                # To cope with case where the 'pointer' is on a white space
                read_non_whitespace(stream_data)
                stream_data.seek(-1, 1)

                try:
                    obj = read_object(stream_data, self)
                except PdfStreamError as exc:
                    # Stream object cannot be read. Normally, a critical error, but
                    # Adobe Reader doesn't complain, so continue (in strict mode?)
                    logger_warning(
                        "Invalid stream (index %(index)d) within object %(obj_num)d 0: %(exc)s",
                        source=__name__,
                        index=i,
                        obj_num=obj_num,
                        exc=exc,
                    )
                    if self.strict:  # pragma: no cover
                        raise PdfReadError(
                            f"Cannot read object stream: {exc}"
                        ) from exc  # pragma: no cover
                    obj = NullObject()  # pragma: no cover

                # Only cache if this stream is the authoritative source for the object.
                # Incremental updates may override objects originally in the stream;
                # caching those stale versions would shadow the newer xref entry.
                authoritative_stm, _idx = self.xref_objStm.get(obj_num, (None, None))
                if authoritative_stm == stmnum:
                    self.cache_indirect_object(0, obj_num, obj)

                if obj_num == indirect_reference.idnum:
                    target_obj = obj
                    found = True

            if not found and self.strict:  # pragma: no cover
                raise PdfReadError(
                    "This is a fatal error in strict mode."
                )  # pragma: no cover
            return target_obj
        finally:
            self._object_stream_resolution_stack.pop()

    def get_object(
        self, indirect_reference: int | IndirectObject
    ) -> PdfObject | None:
        if isinstance(indirect_reference, int):
            indirect_reference = IndirectObject(indirect_reference, 0, self)

        retval = self.cache_get_indirect_object(
            indirect_reference.generation, indirect_reference.idnum
        )
        key = (
            indirect_reference.generation,
            indirect_reference.idnum,
        )
        if key in self.resolved_objects:
            return retval

        if (
            indirect_reference.generation == 0
            and indirect_reference.idnum in self.xref_objStm
        ):
            retval = self._get_object_from_stream(indirect_reference)
        elif (
            indirect_reference.generation in self.xref
            and indirect_reference.idnum in self.xref[indirect_reference.generation]
        ):
            if self.xref_free_entry.get(indirect_reference.generation, {}).get(
                indirect_reference.idnum, False
            ):
                return NullObject()
            start = self.xref[indirect_reference.generation][indirect_reference.idnum]
            self.stream.seek(start, 0)
            try:
                idnum, generation = self.read_object_header(self.stream)
                if (
                    idnum != indirect_reference.idnum
                    or generation != indirect_reference.generation
                ):
                    raise PdfReadError("Not matching, we parse the file for it")
            except MemoryError:  # pragma: no cover  # TODO: BLE001
                raise
            except Exception:
                offset = self._get_object_recovery_offset(
                    indirect_reference.idnum, indirect_reference.generation
                )
                if offset is not None:
                    logger_warning(
                        "Object ID %(idnum)d,%(generation)d ref repaired",
                        source=__name__,
                        idnum=indirect_reference.idnum,
                        generation=indirect_reference.generation,
                    )
                    self.xref[indirect_reference.generation][
                        indirect_reference.idnum
                    ] = offset
                    self.stream.seek(offset)
                    idnum, generation = self.read_object_header(self.stream)
                else:
                    idnum = -1
                    generation = -1  # exception will be raised below
            if idnum != indirect_reference.idnum and self.xref_index:
                # xref table probably had bad indexes due to not being zero-indexed
                if self.strict:
                    raise PdfReadError(
                        f"Expected object ID ({indirect_reference.idnum} {indirect_reference.generation}) "
                        f"does not match actual ({idnum} {generation}); "
                        "xref table not zero-indexed."
                    )
                # xref table is corrected in non-strict mode
            elif idnum != indirect_reference.idnum and self.strict:
                # some other problem
                raise PdfReadError(
                    f"Expected object ID ({indirect_reference.idnum} {indirect_reference.generation}) "
                    f"does not match actual ({idnum} {generation})."
                )
            if self.strict:
                assert generation == indirect_reference.generation

            current_object = (indirect_reference.idnum, indirect_reference.generation)
            if current_object in self._known_objects:
                raise LimitReachedError(f"Detected loop with self reference for {indirect_reference!r}.")
            self._known_objects.add(current_object)
            retval = read_object(self.stream, self)
            self._known_objects.remove(current_object)

            # override encryption is used for the /Encrypt dictionary
            if not self._override_encryption and self._encryption is not None:
                # if we don't have the encryption key:
                if not self._encryption.is_decrypted():
                    raise FileNotDecryptedError("File has not been decrypted")
                # otherwise, decrypt here...
                retval = self._encryption.decrypt_object(
                    retval, indirect_reference.idnum, indirect_reference.generation,
                    strict=self.strict,
                )
        else:
            offset = self._get_object_recovery_offset(
                indirect_reference.idnum, indirect_reference.generation
            )
            if offset is not None:
                logger_warning(
                    "Object %(idnum)d %(generation)d found",
                    source=__name__,
                    idnum=indirect_reference.idnum,
                    generation=indirect_reference.generation,
                )
                if indirect_reference.generation not in self.xref:
                    self.xref[indirect_reference.generation] = {}
                self.xref[indirect_reference.generation][indirect_reference.idnum] = offset
                self.stream.seek(offset)
                self.read_object_header(self.stream)
                retval = read_object(self.stream, self)

                # override encryption is used for the /Encrypt dictionary
                if not self._override_encryption and self._encryption is not None:
                    # if we don't have the encryption key:
                    if not self._encryption.is_decrypted():
                        raise FileNotDecryptedError("File has not been decrypted")
                    # otherwise, decrypt here...
                    retval = self._encryption.decrypt_object(
                        retval, indirect_reference.idnum, indirect_reference.generation,
                        strict=self.strict,
                    )
            else:
                logger_warning(
                    "Object %(idnum)d %(generation)d not defined.",
                    source=__name__,
                    idnum=indirect_reference.idnum,
                    generation=indirect_reference.generation,
                )
                if self.strict:
                    raise PdfReadError("Could not find object.")
        # For ObjStm objects, _get_object_from_stream already cached
        # the result during batch parsing; skip the redundant cache write
        # to avoid "Overwriting cache" warnings. For non-ObjStm objects
        # (including encrypted ones that need decrypted values cached),
        # always write.
        if not (
            indirect_reference.generation == 0
            and indirect_reference.idnum in self.xref_objStm
        ):
            self.cache_indirect_object(
                indirect_reference.generation, indirect_reference.idnum, retval
            )
        return retval

    def read_object_header(self, stream: StreamType) -> tuple[int, int]:
        # Should never be necessary to read out whitespace, since the
        # cross-reference table should put us in the right spot to read the
        # object header. In reality some files have stupid cross-reference
        # tables that are off by whitespace bytes.
        skip_over_comment(stream)
        extra = skip_over_whitespace(stream)
        stream.seek(-1, 1)
        idnum = read_until_whitespace(stream, max_bytes=IndirectObject._MAXIMUM_PART_LENGTH, strict=self.strict)
        extra |= skip_over_whitespace(stream)
        stream.seek(-1, 1)
        generation = read_until_whitespace(stream, max_bytes=IndirectObject._MAXIMUM_PART_LENGTH, strict=self.strict)
        extra |= skip_over_whitespace(stream)
        stream.seek(-1, 1)

        # although it's not used, it might still be necessary to read
        _obj = stream.read(3)

        read_non_whitespace(stream)
        stream.seek(-1, 1)
        if extra and self.strict:
            logger_warning(
                "Superfluous whitespace found in object header %(idnum)r %(generation)r",
                source=__name__,
                idnum=idnum,
                generation=generation,
            )

        try:
            return int(idnum), int(generation)
        except (ValueError, OverflowError) as exception:
            # Only raise a ValueError here as other types would break future processing.
            raise ValueError(
                f"Invalid indirect object reference ({idnum!r} {generation!r} R): {exception}"
            ) from exception

    def cache_get_indirect_object(
        self, generation: int, idnum: int
    ) -> PdfObject | None:
        try:
            return self.resolved_objects.get((generation, idnum))
        except RecursionError as exception:  # pragma: no cover
            raise PdfReadError("Maximum recursion depth reached.") from exception  # pragma: no cover

    def cache_indirect_object(
        self, generation: int, idnum: int, obj: PdfObject | None
    ) -> PdfObject | None:
        if (generation, idnum) in self.resolved_objects:
            msg = "Overwriting cache for %(generation)d %(idnum)d"
            values = {"generation": generation, "idnum": idnum}
            if self.strict:
                raise PdfReadError(msg % values)
            logger_warning(msg, source=__name__, **values)
        self.resolved_objects[(generation, idnum)] = obj
        if obj is not None:
            obj.indirect_reference = IndirectObject(idnum, generation, self)
        return obj

    def _replace_object(self, indirect_reference: IndirectObject, obj: PdfObject) -> PdfObject:
        # function reserved for future development
        if indirect_reference.pdf != self:
            raise ValueError("Cannot update PdfReader with external object")
        if (indirect_reference.generation, indirect_reference.idnum) not in self.resolved_objects:
            raise ValueError("Cannot find referenced object")
        self.resolved_objects[(indirect_reference.generation, indirect_reference.idnum)] = obj
        obj.indirect_reference = indirect_reference
        return obj

    def read(self, stream: StreamType) -> None:
        """
        Read and process the PDF stream, extracting necessary data.

        Args:
            stream: The PDF file stream.

        """
        self._basic_validation(stream)
        self._find_eof_marker(stream)
        startxref = self._find_startxref_pos(stream)
        if startxref < 0:
            # A negative offset cannot point into the file. Treat it like the
            # zero case (#3157) so the xref table is repaired instead of
            # leaking a ValueError from a negative seek.
            logger_warning(
                "Negative startxref pointer (%(startxref)d), treating it as zero.",
                source=__name__,
                startxref=startxref,
            )
            startxref = 0
        self._startxref = startxref

        # check and eventually correct the startxref only if not strict
        xref_issue_nr = self._get_xref_issues(stream, startxref)
        if xref_issue_nr != 0:
            if self.strict and xref_issue_nr:
                raise PdfReadError("Broken xref table")
            logger_warning(
                "incorrect startxref pointer(%(xref_issue_nr)d)",
                source=__name__,
                xref_issue_nr=xref_issue_nr,
            )

        # read all cross-reference tables and their trailers
        self._read_xref_tables_and_trailers(stream, startxref, xref_issue_nr)

        # if not zero-indexed, verify that the table is correct; change it if necessary
        if self.xref_index and not self.strict:
            loc = stream.tell()
            for gen, xref_entry in self.xref.items():
                if gen == 65535:
                    continue
                xref_k = sorted(
                    xref_entry.keys()
                )  # ensure ascending to prevent damage
                for xref_id in xref_k:
                    stream.seek(xref_entry[xref_id], 0)
                    try:
                        pid, _pgen = self.read_object_header(stream)
                    except ValueError:
                        self._rebuild_xref_table(stream)
                        break
                    if pid == xref_id - self.xref_index:
                        # fixing index item per item is required for revised PDF.
                        self.xref[gen][pid] = self.xref[gen][xref_id]
                        del self.xref[gen][xref_id]
                    # if not, then either it's just plain wrong, or the
                    # non-zero-index is actually correct
            stream.seek(loc, 0)  # return to where it was

        # remove wrong objects (not pointing to correct structures) - cf #2326
        if not self.strict:
            loc = stream.tell()
            for gen, xref_entry in self.xref.items():
                if gen == 65535:
                    continue
                ids = list(xref_entry.keys())
                for xref_id in ids:
                    stream.seek(xref_entry[xref_id], 0)
                    try:
                        self.read_object_header(stream)
                    except ValueError:
                        logger_warning(
                            "Ignoring wrong pointing object %(id)d %(gen)d (offset %(offset)d)",
                            source=__name__,
                            id=xref_id,
                            gen=gen,
                            offset=xref_entry[xref_id],
                        )
                        del xref_entry[xref_id]  # we can delete the id, we are parsing ids
            stream.seek(loc, 0)  # return to where it was

    def _basic_validation(self, stream: StreamType) -> None:
        """Ensure the stream is valid and not empty."""
        stream.seek(0, os.SEEK_SET)
        try:
            header_byte = stream.read(5)
        except UnicodeDecodeError as exception:
            raise UnsupportedOperation("cannot read header") from exception
        if header_byte == b"":
            raise EmptyFileError("Cannot read an empty file")
        if header_byte != b"%PDF-":
            if self.strict:
                raise PdfReadError(
                    f"PDF starts with '{header_byte.decode('utf8')}', "
                    "but '%PDF-' expected"
                )
            logger_warning("invalid pdf header: %(header_byte)r", source=__name__, header_byte=header_byte)
        stream.seek(0, os.SEEK_END)

    def _find_eof_marker(self, stream: StreamType) -> None:
        """
        Jump to the %%EOF marker.

        According to the specs, the %%EOF marker should be at the very end of
        the file. Hence for standard-compliant PDF documents this function will
        read only the last part (DEFAULT_BUFFER_SIZE).

        Producers that omit the line break before the marker (``startxref
        256%%EOF`` or ``256%%EOF``) are accepted as well (#4127).
        """
        header_size = 8  # to parse whole file, Header is e.g. '%PDF-1.6'
        line = b""
        first = True
        # Bytes of `line` end at this position. An inline %%EOF therefore
        # begins at end_position - len(line) + marker_index.
        end_position = stream.tell()
        while True:
            marker_index = line.find(b"%%EOF")
            if marker_index == 0:
                break
            if marker_index > 0 and first:
                # Only the trailing line is allowed to carry an inline marker.
                # Earlier lines keep the historical "starts with %%EOF" rule so
                # a %%EOF buried in stream data is not treated as the trailer.
                # Leading whitespace in front of the marker is ignored.
                if line[:marker_index].lstrip(WHITESPACES_AS_BYTES):
                    logger_warning(
                        "EOF marker not at start of line",
                        source=__name__,
                    )
                    stream.seek(end_position - len(line) + marker_index)
                break
            if line != b"" and first:
                if any(
                    line.strip().endswith(tr) for tr in (b"%%EO", b"%%E", b"%%", b"%")
                ):
                    # Consider the file as truncated while
                    # having enough confidence to carry on.
                    logger_warning("EOF marker seems truncated", source=__name__)
                    break
                first = False
            if b"startxref" in line:
                logger_warning(
                    "CAUTION: startxref found while searching for %%EOF. "
                    "The file might be truncated and some data might not be read.",
                    source=__name__,
                )
            if stream.tell() < header_size:
                if self.strict:
                    raise PdfReadError("EOF marker not found")
                logger_warning("EOF marker not found", source=__name__)
            end_position = stream.tell()
            line = read_previous_line(stream)

    def _find_startxref_pos(self, stream: StreamType) -> int:
        """
        Find startxref entry - the location of the xref table.

        Args:
            stream:

        Returns:
            The bytes offset

        """
        line = read_previous_line(stream)
        # Some producers append further %%EOF markers below the one that
        # closes the last revision (#4008). _find_eof_marker() stops at the
        # very last of them, so the line above it is another marker rather
        # than the offset. Skip that trailing run to reach the real offset;
        # the revision being read is unchanged, only the marker padding is
        # ignored.
        duplicate_markers = 0
        while line.startswith(b"%%EOF") and stream.tell() > 0:
            if duplicate_markers == self._MAX_STARTXREF_RECOVERY_LINES:
                break
            line = read_previous_line(stream)
            duplicate_markers += 1
        if duplicate_markers:
            logger_warning(
                "Duplicate %%EOF marker(s) found, skipping them", source=__name__
            )
        try:
            startxref = int(line)
        except ValueError as exception:  # pragma: no cover
            # 'startxref' may be on the same line as the location
            if not line.startswith(b"startxref"):
                raise PdfReadError("startxref not found") from exception
            value = line[9:].strip()
            if not self._is_valid_startxref_value(value):
                raise PdfReadError("startxref not found") from exception
            startxref = int(value)
            logger_warning("startxref on same line as offset", source=__name__)
        else:
            line = read_previous_line(stream)
            if not line.startswith(b"startxref"):
                # The 'startxref' keyword expected just above the offset is
                # missing or corrupt (for example a truncated 'tartxref').
                # Some producers append a broken trailing cross-reference
                # pointer while an earlier, intact 'startxref' from a previous
                # revision is still present. Recovering from this violates the
                # standard, so only attempt it in non-strict mode (#3238).
                if self.strict:
                    raise PdfReadError("startxref not found")
                startxref = self._find_previous_startxref_pos(stream)
        return startxref

    # Upper bound on the number of lines _find_previous_startxref_pos scans
    # backwards while recovering a corrupt trailing startxref pointer. Kept
    # fixed and non-configurable so a crafted file cannot trigger an unbounded
    # backwards scan.
    _MAX_STARTXREF_RECOVERY_LINES = 1000

    @staticmethod
    def _is_valid_startxref_value(value: bytes) -> bool:
        if re.fullmatch(rb"[+-]?[0-9]+(?:_[0-9]+)*", value) is None:
            return False
        # Respect Python's integer conversion limit without attempting int().
        max_digits = getattr(sys, "get_int_max_str_digits", lambda: 0)()
        digits = value.lstrip(b"+-").replace(b"_", b"")
        return not max_digits or len(digits) <= max_digits

    @classmethod
    def _find_previous_startxref_pos(cls, stream: StreamType) -> int:
        """
        Recover the most recent intact ``startxref`` pointer by scanning
        backwards from the current position.

        This is used as a fallback when the ``startxref`` keyword belonging to
        the final ``%%EOF`` is corrupt (#3238). The offset always appears on
        the line directly below the keyword, so the value read immediately
        before encountering ``startxref`` (while moving backwards) is returned.
        At most ``_MAX_STARTXREF_RECOVERY_LINES`` lines are inspected.

        Args:
            stream: The PDF byte stream, positioned just above the corrupt
                trailing pointer.

        Returns:
            The bytes offset of the recovered ``startxref``.

        """
        offset: int | None = None
        for _ in range(cls._MAX_STARTXREF_RECOVERY_LINES):
            if stream.tell() <= 0:
                break
            line = read_previous_line(stream)
            if not line.startswith(b"startxref"):
                try:
                    offset = int(line)
                except ValueError:
                    offset = None
                continue
            if len(line) > 9:
                # 'startxref' on the same line as the offset
                value = line[9:].strip()
                if not cls._is_valid_startxref_value(value):
                    continue
                return int(value)
            if offset is not None:
                logger_warning(
                    "found startxref pointing to a previous revision after "
                    "a corrupt one",
                    source=__name__,
                )
                return offset
            break
        raise PdfReadError("startxref not found")

    def _load_recovery_cache(self, data: bytes) -> dict[int, tuple[int, int]]:
        cache = {}
        for object_number, generation_number, object_start in self._find_pdf_objects(data):
            if object_number in cache:
                # Always use the first match.
                continue
            cache[object_number] = (object_start, generation_number)
        return cache

    def _get_object_recovery_offset(self, idnum: int, generation: int) -> int | None:
        if self._object_recovery_cache is None:
            buf = get_stream_data(self.stream)
            cache: dict[tuple[int, int], int] = {}
            for object_number, generation_number, object_start in self._find_pdf_objects(buf):
                key = (object_number, generation_number)
                if key not in cache:
                    # Always use the first match.
                    cache[key] = object_start
            self._object_recovery_cache = cache
        return self._object_recovery_cache.get((idnum, generation))

    def _read_standard_xref_table__handle_size(self, stream: StreamType) -> int | None:
        size = cast(int, read_object(stream, self))
        if not isinstance(size, int):
            logger_warning(
                "Invalid/Truncated xref table. Rebuilding it.",
                source=__name__,
            )
            self._rebuild_xref_table(stream)
            stream.read()
            return None
        # A valid entry has a size of 20 bytes.
        size_limit = get_stream_size(stream) // 20
        if size > size_limit:
            raise LimitReachedError(f"Declared size {size} exceeds allowed limit of {size_limit}!")
        return size

    def _read_standard_xref_table(self, stream: StreamType) -> None:
        # standard cross-reference table
        ref = stream.read(3)
        if ref != b"ref":
            raise PdfReadError("xref table read error")
        read_non_whitespace(stream)
        stream.seek(-1, 1)
        first_time = True  # check if the first time looking at the xref table
        recovery_cache: dict[int, tuple[int, int]] | None = None
        previous_position: int | None = None
        while True:
            num = cast(int, read_object(stream, self))
            if not isinstance(num, int):
                if self.strict:
                    raise PdfReadError(
                        f"Invalid xref subsection header: expected an object number, got {num!r}"
                    )
                logger_warning(
                    (
                        "Invalid xref subsection header: expected an object number, "
                        "got %(num)s. Rebuilding xref table."
                    ),
                    source=__name__,
                    num=num,
                )
                self._rebuild_xref_table(stream)
                stream.read()
                return
            if first_time and num != 0:
                self.xref_index = num
                if self.strict:
                    logger_warning(
                        "Xref table not zero-indexed. ID numbers for objects will be corrected.",
                        source=__name__,
                    )
                    # if table not zero indexed, could be due to error from when PDF was created
                    # which will lead to mismatched indices later on, only warned and corrected if self.strict==True
            first_time = False
            read_non_whitespace(stream)
            stream.seek(-1, 1)
            size = self._read_standard_xref_table__handle_size(stream)
            if size is None:
                return
            read_non_whitespace(stream)
            stream.seek(-1, 1)
            cnt = 0
            while cnt < size:
                line = stream.read(20)
                if not line:
                    raise PdfReadError("Unexpected empty line in Xref table.")

                # It's very clear in section 3.4.3 of the PDF spec
                # that all cross-reference table lines are a fixed
                # 20 bytes (as of PDF 1.7). However, some files have
                # 21-byte entries (or more) due to the use of \r\n
                # (CRLF) EOL's. Detect that case, and adjust the line
                # until it does not begin with a \r (CR) or \n (LF).
                while line[0] in b"\x0D\x0A":
                    stream.seek(-20 + 1, 1)
                    line = stream.read(20)
                    if len(line) != 20:
                        raise PdfReadError("Unexpected EOF in Xref table.")

                # On the other hand, some malformed PDF files
                # use a single character EOL without a preceding
                # space. Detect that case, and seek the stream
                # back one character (0-9 means we've bled into
                # the next xref entry, t means we've bled into the
                # text "trailer"):
                if line[-1] in b"0123456789t":
                    stream.seek(-1, 1)

                try:
                    offset_b, generation_b = line[:16].split(b" ")
                    entry_type_b = line[17:18]

                    offset, generation = int(offset_b), int(generation_b)
                except MemoryError:  # pragma: no cover  # TODO: BLE001
                    raise
                except Exception:
                    if recovery_cache is None:
                        buf = get_stream_data(stream)
                        recovery_cache = self._load_recovery_cache(buf)

                    if num not in recovery_cache:
                        logger_warning(
                            "entry %(num)d in Xref table invalid; object not found",
                            source=__name__,
                            num=num,
                        )
                        generation = 65535
                        offset = -1
                        entry_type_b = b"f"
                    else:
                        logger_warning(
                            "entry %(num)d in Xref table invalid but object found",
                            source=__name__,
                            num=num,
                        )
                        generation, offset = recovery_cache[num]
                        entry_type_b = b"n"

                if generation not in self.xref:
                    self.xref[generation] = {}
                    self.xref_free_entry[generation] = {}
                if num in self.xref[generation]:
                    # It really seems like we should allow the last
                    # xref table in the file to override previous
                    # ones. Since we read the file backwards, assume
                    # any existing key is already set correctly.
                    pass
                else:
                    if entry_type_b == b"n":
                        self.xref[generation][num] = offset
                    try:
                        self.xref_free_entry[generation][num] = entry_type_b == b"f"
                    except MemoryError:  # pragma: no cover  # TODO: BLE001
                        raise
                    except Exception:
                        pass
                    try:
                        self.xref_free_entry[65535][num] = entry_type_b == b"f"
                    except MemoryError:  # pragma: no cover  # TODO: BLE001
                        raise
                    except Exception:
                        pass
                cnt += 1
                num += 1
            read_non_whitespace(stream)
            stream.seek(-1, 1)
            # Skip any PDF comments between xref entries and the trailer
            # keyword. Some PDF producers (e.g. Vectorizer.AI) insert
            # comments here which are legal per the PDF spec (§7.2.3).
            while stream.read(1) == b"%":
                stream.seek(-1, 1)
                skip_over_comment(stream)
                read_non_whitespace(stream)
                stream.seek(-1, 1)
            stream.seek(-1, 1)
            trailer_tag = stream.read(7)
            if trailer_tag == b"trailer":
                break

            # More xrefs should move the parser to another section.
            stream.seek(-7, 1)

            # Detect a repeated read at the same position.
            rewound_position = stream.tell()
            if rewound_position == previous_position:
                raise PdfReadError(
                    f"Xref parsing stuck at position {rewound_position}: {trailer_tag!r}"
                )
            previous_position = rewound_position

    def _read_xref_tables_and_trailers(
        self, stream: StreamType, startxref: int | None, xref_issue_nr: int
    ) -> None:
        """Read the cross-reference tables and trailers in the PDF stream."""
        self.xref = {}
        self.xref_free_entry = {}
        self.xref_objStm = {}
        self._xref_stream_entry_count = 0
        self._xref_stream_cache_candidates = {}
        self.trailer = DictionaryObject()
        visited_xref_offsets: set[int] = set()
        while startxref is not None:
            # Detect circular /Prev references in the xref chain
            if startxref in visited_xref_offsets:
                logger_warning(
                    "Circular xref chain detected at offset %(startxref)d, stopping",
                    source=__name__,
                    startxref=startxref,
                )
                break
            visited_xref_offsets.add(startxref)
            # load the xref table
            stream.seek(startxref, 0)
            x = stream.read(1)
            if x in b"\r\n":
                x = stream.read(1)
            if x == b"x":
                startxref = self._read_xref(stream)
            elif xref_issue_nr:
                try:
                    self._rebuild_xref_table(stream)
                    break
                except MemoryError:  # pragma: no cover  # TODO: BLE001
                    raise
                except Exception:
                    xref_issue_nr = 0
            elif x.isdigit():
                try:
                    xrefstream = self._read_pdf15_xref_stream(stream)
                except Exception as exception:  # pragma: no cover
                    if TrailerKeys.ROOT in self.trailer:
                        logger_warning(
                            "Previous trailer cannot be read: %(args)s",
                            source=__name__,
                            args=exception.args,
                        )
                        break
                    raise PdfReadError(f"Trailer cannot be read: {exception!s}") from exception  # pragma: no cover
                self._process_xref_stream(xrefstream, stream)
                if "/Prev" in xrefstream:
                    startxref = cast(int, xrefstream["/Prev"])
                else:
                    break
            else:
                startxref = self._read_xref_other_error(stream, startxref)

        # The chain was walked newest first, so a stream read early on could not
        # see the definitions stored in older revisions yet. Reconcile now that
        # every revision has been seen (see #3304).
        self._drop_shadowed_xref_stream_cache()

    def _drop_shadowed_xref_stream_cache(self) -> None:
        """Drop cached xref streams that lost to another definition.

        ``get_object()`` consults ``resolved_objects`` first, so a cached xref
        stream hides whatever ``xref_objStm``/``xref`` say about the same object
        number. A stream is only safe to keep when it is still the definition
        that wins; every entry is re-checked here, including the ones that
        looked fine when they were cached.
        """
        for (generation, idnum), offset in self._xref_stream_cache_candidates.items():
            if self._xref_stream_is_authoritative(generation, idnum, offset):
                continue
            self.resolved_objects.pop((generation, idnum), None)
        self._xref_stream_cache_candidates = {}

    def _xref_stream_is_authoritative(
        self, generation: int, idnum: int, stream_offset: int
    ) -> bool:
        """Whether an xref stream is the definition ``get_object()`` would pick.

        ``get_object()`` resolves an object number in this order: the cache,
        then ``xref_objStm`` (objects stored in an object stream), then
        ``xref`` (regular objects, with ``xref_free_entry`` marking free ones).
        Caching a stream that a later check would override makes the stream win
        permanently, so every other definition has to be ruled out first.

        A dangling ``xref_objStm`` entry - one whose object stream is not in the
        cross-reference table at all - does not count: broken files list
        objects as compressed even though the stream never existed, and there
        the cached xref stream is the only usable definition (see
        ``test_read_pdf15_xref_stream__decoded_data_not_retained``).

        Free entries are looked up under generation 65535: the PDF specification
        sets the generation number of a free entry to 65535 rather than the
        generation it was freed from, and ``_read_xref`` stores them that way.
        """
        if generation == 0 and idnum in self.xref_objStm:
            object_stream_number = self.xref_objStm[idnum][0]
            if object_stream_number in self.xref.get(0, {}):
                return False
        if self.xref_free_entry.get(65535, {}).get(idnum, False):
            return False
        generation_table = self.xref.get(generation)
        if not isinstance(generation_table, dict) or idnum not in generation_table:
            return True
        return bool(generation_table[idnum] == stream_offset)

    # The trailer keys a PDF 1.5+ cross-reference stream carries in place of a
    # `trailer` keyword (PDF 2.0 specification, table 17).
    _XREF_STREAM_TRAILER_KEYS = (
        TrailerKeys.ROOT, TrailerKeys.ENCRYPT, TrailerKeys.INFO, TrailerKeys.ID, TrailerKeys.SIZE
    )

    def _try_read_xref_stm(self, stream: StreamType, xref_stm: int) -> None:
        p = stream.tell()
        try:
            stream.seek(xref_stm + 1, 0)
            self._read_pdf15_xref_stream(stream)
        except MemoryError:  # pragma: no cover  # TODO: BLE001
            raise
        except LimitReachedError:
            # Do not continue on reaching the resource limits.
            raise
        except Exception:
            logger_warning(
                "XRef object at %(xref_stm)d can not be read, some object may be missing",
                source=__name__,
                xref_stm=xref_stm,
            )
        stream.seek(p, 0)

    def _process_xref_stream(self, xrefstream: DictionaryObject, stream: StreamType) -> None:
        """Process and handle the xref stream."""
        for key in self._XREF_STREAM_TRAILER_KEYS:
            if key in xrefstream and key not in self.trailer:
                self.trailer[NameObject(key)] = xrefstream.raw_get(key)
        if "/XRefStm" in xrefstream:
            self._try_read_xref_stm(stream, cast(int, xrefstream["/XRefStm"]))

    def _read_xref(self, stream: StreamType) -> int | None:
        self._read_standard_xref_table(stream)
        if stream.read(1) == b"":
            return None
        stream.seek(-1, 1)
        read_non_whitespace(stream)
        stream.seek(-1, 1)
        new_trailer = cast(dict[str, Any], read_object(stream, self))
        for key, value in new_trailer.items():
            if key not in self.trailer:
                self.trailer[key] = value
        if "/XRefStm" in new_trailer:
            self._try_read_xref_stm(stream, cast(int, new_trailer["/XRefStm"]))
        if "/Prev" in new_trailer:
            return cast(int, new_trailer["/Prev"])
        return None

    def _read_xref_other_error(
        self, stream: StreamType, startxref: int
    ) -> int | None:
        # some PDFs have /Prev=0 in the trailer, instead of no /Prev
        if startxref == 0:
            if self.strict:
                raise PdfReadError(
                    "/Prev=0 in the trailer (try opening with strict=False)"
                )
            logger_warning(
                "/Prev=0 in the trailer - assuming there is no previous xref table",
                source=__name__,
            )
            return None
        # bad xref character at startxref. Let's see if we can find
        # the xref table nearby, as we've observed this error with an
        # off-by-one before.
        stream.seek(-11, 1)
        tmp = stream.read(20)
        xref_loc = tmp.find(b"xref")
        if xref_loc != -1:
            startxref -= 10 - xref_loc
            return startxref
        # No explicit xref table, try finding a cross-reference stream.
        stream.seek(startxref, 0)
        for look in range(25):  # value extended to cope with more linearized files
            if stream.read(1).isdigit():
                # This is not a standard PDF, consider adding a warning
                startxref += look
                return startxref
        # no xref table found at specified location
        if "/Root" in self.trailer and not self.strict:
            # if Root has been already found, just raise warning
            logger_warning("Invalid parent xref., rebuild xref", source=__name__)
            try:
                self._rebuild_xref_table(stream)
            except Exception as exception:  # pragma: no cover
                raise PdfReadError("Cannot rebuild xref") from exception  # pragma: no cover
            return None
        raise PdfReadError("Could not find xref table at specified location")

    def _sanitize_pdf15_xref_stream_index_pairs(
            self, index_pairs: list[int], entry_sizes: list[int], xref_stream: StreamObject
    ) -> list[int]:
        # `entry_sizes` holds the byte widths for the entries. Summing determines the total number of bytes per entry.
        # We expect up to 3 values. `min_entry_bytes` will be the smallest plausible size of one xref entry.
        min_entry_bytes = sum(int(entry_sizes[i]) for i in range(min(len(entry_sizes), 3)))
        if min_entry_bytes == 0:
            message = "Cross-reference stream encodes no entry data."
            if self.strict:
                raise PdfStreamError(message)
            logger_warning(message, source=__name__)
            return []

        # maximum number of entries that could physically fit
        max_entries = len(xref_stream.get_data()) // min_entry_bytes + 1

        result = []
        total = 0

        for index, pair_value in enumerate(index_pairs):
            pair_value_int = int(pair_value)

            # `index_pairs` has the format `[start0, count0, start1, count1, ...]`
            # Only modify the counts here, but keep the start values.
            if index % 2 == 1:
                if pair_value_int < 0:
                    if self.strict:
                        raise PdfStreamError(f"Negative XRef count {pair_value_int}.")
                    logger_warning(
                        "Negative XRef count %(count)d, using 0.",
                        source=__name__,
                        count=pair_value_int,
                    )
                    pair_value_int = 0

                if total + pair_value_int > max_entries:
                    if self.strict:
                        raise LimitReachedError(
                            f"Total XRef entries {total + pair_value_int} exceed maximum allowed value {max_entries}."
                        )
                    new_v = max(0, max_entries - total)
                    logger_warning(
                        "Clamping XRef count from %(old_count)d to %(new_count)d to fit stream size.",
                        source=__name__,
                        old_count=pair_value_int,
                        new_count=new_v,
                    )
                    pair_value_int = new_v

                total += pair_value_int

            result.append(pair_value_int)

        return result

    def _read_pdf15_xref_stream(self, stream: StreamType) -> StreamObject:
        """Read the cross-reference stream for PDF 1.5+."""
        # Every call site seeks to ``offset + 1`` before getting here; step back
        # so that ``tell()`` is the offset of the object itself.
        stream.seek(-1, 1)
        xref_stream_offset = stream.tell()
        stream_idnum, stream_generation = self.read_object_header(stream)
        xref_stream = cast(StreamObject, read_object(stream, self))
        if cast(str, xref_stream["/Type"]) != "/XRef":
            raise PdfReadError(f"Unexpected type {xref_stream['/Type']!r}")

        # Index pairs specify the subsections in the dictionary.
        # If none, create one subsection that spans everything.
        if "/Size" not in xref_stream:
            # According to table 17 of the PDF 2.0 specification, this key is required.
            raise PdfReadError(f"Size missing from XRef stream {xref_stream!r}!")
        index_pairs = xref_stream.get("/Index", [0, xref_stream["/Size"]])

        entry_sizes = cast(list[int], xref_stream.get("/W"))
        if not isinstance(entry_sizes, list) or len(entry_sizes) < 3:
            raise PdfReadError(
                f"XRef stream /W must have at least 3 entries, got {entry_sizes!r}."
            )
        if self.strict and len(entry_sizes) > 3:
            raise PdfReadError(f"Too many entry sizes: {entry_sizes}")
        index_pairs = self._sanitize_pdf15_xref_stream_index_pairs(
            index_pairs=index_pairs, entry_sizes=entry_sizes, xref_stream=xref_stream
        )

        self._xref_stream_entry_count += sum(index_pairs[1::2])
        if self._xref_stream_entry_count > self._xref_stream_maximum_entries:
            raise LimitReachedError(
                f"Maximum XRef stream entry limit reached: "
                f"{self._xref_stream_entry_count} > {self._xref_stream_maximum_entries}."
            )

        stream_data = BytesIO(xref_stream.get_data())
        # Drop the decoded copy: the stream is usually cached and can be
        # re-decoded from the raw bytes, so keeping both doubles the memory for
        # no gain.
        if isinstance(xref_stream, EncodedStreamObject):
            xref_stream.decoded_self = None

        def get_entry(i: int) -> int | tuple[int, ...]:
            # Reads the correct number of bytes for each entry. See the
            # discussion of the W parameter in PDF spec table 17.
            if entry_sizes[i] > 0:
                d = stream_data.read(entry_sizes[i])
                return convert_to_int(d, entry_sizes[i])

            # PDF Spec Table 17: A value of zero for an element in the
            # W array indicates...the default value shall be used
            if i == 0:
                return 1  # First value defaults to 1
            return 0

        def used_before(num: int, generation: int | tuple[int, ...]) -> bool:
            # We move backwards through the xrefs, don't replace any.
            return num in self.xref.get(generation, []) or num in self.xref_objStm  # type: ignore[arg-type]

        # Iterate through each subsection
        self._read_xref_subsections(index_pairs, get_entry, used_before)

        # Cache the xref stream *after* the subsections have been processed.
        # A cross-reference stream can reuse an object number that is still in
        # use for a regular object in an incremental update (see #3304): the
        # xref table then points to the *other* definition, and caching this
        # stream first would make get_object() return the xref dictionary
        # forever, hiding the real object.
        #
        # This check only sees the revisions read so far; older ones are
        # reconciled by _drop_shadowed_xref_stream_cache() at the end of the
        # chain walk.
        if self._xref_stream_is_authoritative(
            stream_generation, stream_idnum, xref_stream_offset
        ):
            self.cache_indirect_object(stream_generation, stream_idnum, xref_stream)
            self._xref_stream_cache_candidates[
                (stream_generation, stream_idnum)
            ] = xref_stream_offset
        return xref_stream

    @staticmethod
    def _get_xref_issues(stream: StreamType, startxref: int) -> int:
        """
        Return an int which indicates an issue. 0 means there is no issue.

        Args:
            stream:
            startxref:

        Returns:
            0 means no issue, other values represent specific issues.

        """
        if startxref == 0:
            return 4

        stream.seek(startxref - 1, 0)  # -1 to check character before
        line = stream.read(1)
        if line == b"j":
            line = stream.read(1)
        if line not in b"\r\n \t":
            return 1
        line = stream.read(4)
        if line != b"xref":
            # not a xref so check if it is an XREF object
            line = b""
            while line in b"0123456789 \t":
                line = stream.read(1)
                if line == b"":
                    return 2
            line += stream.read(2)  # 1 char already read, +2 to check "obj"
            if line.lower() != b"obj":
                return 3
        return 0

    @classmethod
    def _find_pdf_objects(cls, data: bytes) -> Iterable[tuple[int, int, int]]:
        index = 0
        ord_0 = ord("0")
        ord_9 = ord("9")
        while True:
            index = data.find(b" obj", index)
            if index == -1:
                return

            index_before_space = index - 1

            # Skip whitespace backwards
            while index_before_space >= 0 and data[index_before_space] in WHITESPACES_AS_BYTES:
                index_before_space -= 1

            # Read generation number
            generation_end = index_before_space + 1
            while index_before_space >= 0 and ord_0 <= data[index_before_space] <= ord_9:
                index_before_space -= 1
            generation_start = index_before_space + 1

            # Skip whitespace
            while index_before_space >= 0 and data[index_before_space] in WHITESPACES_AS_BYTES:
                index_before_space -= 1

            # Read object number
            object_end = index_before_space + 1
            while index_before_space >= 0 and ord_0 <= data[index_before_space] <= ord_9:
                index_before_space -= 1
            object_start = index_before_space + 1

            # Validate
            if (
                object_start < object_end
                and object_end - object_start <= IndirectObject._MAXIMUM_PART_LENGTH
                and generation_start < generation_end
                and generation_end - generation_start <= IndirectObject._MAXIMUM_PART_LENGTH
            ):
                object_number = int(data[object_start:object_end])
                generation_number = int(data[generation_start:generation_end])

                yield object_number, generation_number, object_start

            index += 4  # len(b" obj")

    @classmethod
    def _find_pdf_trailers(cls, data: bytes) -> Iterable[int]:
        index = 0
        data_length = len(data)
        while True:
            index = data.find(b"trailer", index)
            if index == -1:
                return

            index_after_trailer = index + 7  # len(b"trailer")

            # Skip whitespace
            while index_after_trailer < data_length and data[index_after_trailer] in WHITESPACES_AS_BYTES:
                index_after_trailer += 1

            # Must be dictionary start
            if index_after_trailer + 1 < data_length and data[index_after_trailer:index_after_trailer+2] == b"<<":
                yield index_after_trailer  # offset of '<<'

            index += 7  # len(b"trailer")

    def _ensure_xref_rebuild_entry_limit(self, entry_count: int) -> None:
        if entry_count > self._xref_rebuild_maximum_entries:
            raise LimitReachedError(
                f"Maximum xref rebuild entry limit exceeded: "
                f"{entry_count} > {self._xref_rebuild_maximum_entries}."
            )

    def _rebuild_xref_table(self, stream: StreamType) -> None:
        self.xref = {}
        # Rebuild loads the whole file into memory; reuse the shared stream
        # length budget instead of introducing a separate configuration knob.
        input_length = get_stream_size(stream)
        maximum_input_length = get_configuration().maximum_declared_stream_length
        if input_length > maximum_input_length:
            raise LimitReachedError(
                f"Maximum xref rebuild input length exceeded: "
                f"{input_length} > {maximum_input_length}."
            )
        stream.seek(0, 0)
        stream_data = stream.read(-1)

        entry_count = 0
        for object_number, generation_number, object_start in self._find_pdf_objects(stream_data):
            entry_count += 1
            self._ensure_xref_rebuild_entry_limit(entry_count)
            if generation_number not in self.xref:
                self.xref[generation_number] = {}
            self.xref[generation_number][object_number] = object_start

        logger_warning("parsing for Object Streams", source=__name__)
        # PDF 1.5+ files may carry the trailer keys inside a cross-reference
        # stream instead of behind a `trailer` keyword. Collect them here,
        # keyed by their offset, to merge them below in file order.
        xref_stream_trailers: list[tuple[int, DictionaryObject]] = []
        for generation_number in self.xref:
            for object_number in self.xref[generation_number]:
                # get_object in manual
                object_start = self.xref[generation_number][object_number]
                stream.seek(object_start, 0)
                try:
                    _ = self.read_object_header(stream)
                    obj = cast(StreamObject, read_object(stream, self))
                    object_type = obj.get("/Type", "")
                    if object_type == "/XRef":
                        trailer = DictionaryObject()
                        for key in self._XREF_STREAM_TRAILER_KEYS:
                            if key in obj:
                                trailer[NameObject(key)] = obj.raw_get(key)
                        xref_stream_trailers.append((object_start, trailer))
                        continue
                    if object_type != "/ObjStm":
                        continue
                    object_stream = BytesIO(obj.get_data())
                    actual_count = 0
                    while True:
                        current = read_until_whitespace(
                            object_stream, max_bytes=IndirectObject._MAXIMUM_PART_LENGTH, strict=self.strict
                        )
                        if not current.isdigit():
                            break
                        inner_object_number = int(current)
                        skip_over_whitespace(object_stream)
                        object_stream.seek(-1, 1)
                        current = read_until_whitespace(
                            object_stream, max_bytes=IndirectObject._MAXIMUM_PART_LENGTH, strict=self.strict
                        )
                        if not current.isdigit():  # pragma: no cover
                            break  # pragma: no cover
                        inner_offset = int(current)
                        self.xref_objStm[inner_object_number] = (object_number, inner_offset)
                        actual_count += 1
                        # Compressed members also consume the rebuild entry budget.
                        entry_count += 1
                        self._ensure_xref_rebuild_entry_limit(entry_count)
                    expected_count = cast(int, obj["/N"])
                    if actual_count != expected_count:  # pragma: no cover
                        logger_warning(  # pragma: no cover
                            (
                                "found %(actual_count)d objects within "
                                "Object(%(object_number)d,%(generation_number)d) "
                                "whereas %(expected)d expected"
                            ),
                            source=__name__,
                            actual_count=actual_count,
                            object_number=object_number,
                            generation_number=generation_number,
                            expected=expected_count,
                        )
                except LimitReachedError:
                    # Do not let the broad recovery below bypass the token-length limit
                    # when strict parsing is enabled.
                    raise
                except MemoryError:  # pragma: no cover  # TODO: BLE001
                    raise
                except Exception:  # could be multiple causes
                    pass

        stream.seek(0, 0)
        trailers: list[tuple[int, dict[Any, Any]]] = list(xref_stream_trailers)
        for position in self._find_pdf_trailers(stream_data):
            stream.seek(position, 0)
            trailers.append((position, cast(dict[Any, Any], read_object(stream, self))))
        # Here, we are parsing the file from start to end, the new data have to erase the existing.
        for _, new_trailer in sorted(trailers, key=itemgetter(0)):
            for key, value in new_trailer.items():
                self.trailer[key] = value

    def _read_xref_subsections(
        self,
        idx_pairs: list[int],
        get_entry: Callable[[int], int | tuple[int, ...]],
        used_before: Callable[[int, int | tuple[int, ...]], bool],
    ) -> None:
        """Read and process the subsections of the xref."""
        for start, size in self._pairs(idx_pairs):
            # The subsections must increase
            for num in range(start, start + size):
                # The first entry is the type
                xref_type = get_entry(0)
                # The rest of the elements depend on the xref_type
                if xref_type == 0:
                    # linked list of free objects
                    next_free_object = get_entry(1)  # noqa: F841
                    next_generation = get_entry(2)  # noqa: F841
                elif xref_type == 1:
                    # objects that are in use but are not compressed
                    byte_offset = get_entry(1)
                    generation = get_entry(2)
                    if generation not in self.xref:
                        self.xref[generation] = {}  # type: ignore[index]
                    if not used_before(num, generation):
                        self.xref[generation][num] = byte_offset  # type: ignore[index]
                elif xref_type == 2:
                    # compressed objects
                    objstr_num = get_entry(1)
                    obstr_idx = get_entry(2)
                    generation = 0  # PDF spec table 18, generation is 0
                    if not used_before(num, generation):
                        self.xref_objStm[num] = (objstr_num, obstr_idx)
                elif self.strict:
                    raise PdfReadError(f"Unknown xref type: {xref_type}")

    def _pairs(self, array: list[int]) -> Iterable[tuple[int, int]]:
        """Iterate over pairs in the array."""
        i = 0
        while i + 1 < len(array):
            yield array[i], array[i + 1]
            i += 2

    def decrypt(self, password: str | bytes) -> PasswordType:
        """
        When using an encrypted / secured PDF file with the PDF Standard
        encryption handler, this function will allow the file to be decrypted.
        It checks the given password against the document's user password and
        owner password, and then stores the resulting decryption key if either
        password is correct.

        It does not matter which password was matched. Both passwords provide
        the correct decryption key that will allow the document to be used with
        this library.

        Args:
            password: The password to match.

        Returns:
            An indicator if the document was decrypted and whether it was the
            owner password or the user password.

        """
        if not self._encryption:
            raise PdfReadError("Not encrypted file")
        # TODO: raise Exception for wrong password
        return self._encryption.verify(password, strict=self.strict)

    @property
    def is_encrypted(self) -> bool:
        """
        Read-only boolean property showing whether this PDF file is encrypted.

        Note that this property, if true, will remain true even after the
        :meth:`decrypt()<pypdf.PdfReader.decrypt>` method is called.
        """
        return TrailerKeys.ENCRYPT in self.trailer

    def add_form_topname(self, name: str) -> DictionaryObject | None:
        """
        Add a top level form that groups all form fields below it.

        Args:
            name: text string of the "/T" Attribute of the created object

        Returns:
            The created object. ``None`` means no object was created.

        """
        catalog = self.root_object

        if "/AcroForm" not in catalog or not isinstance(
            catalog["/AcroForm"], DictionaryObject
        ):
            return None
        acroform = cast(DictionaryObject, catalog[NameObject("/AcroForm")])
        if "/Fields" not in acroform:
            # TODO: No error but this may be extended for XFA Forms
            return None

        interim = DictionaryObject()
        interim[NameObject("/T")] = TextStringObject(name)
        interim[NameObject("/Kids")] = acroform[NameObject("/Fields")]
        # Allocate the new object_id beyond the source-file range and all cached object IDs.
        object_id = max(
            cast(int, self.trailer.get("/Size", 0)) - 1,
            max((i for entries in self.xref.values() for i in entries), default=0),
            max(self.xref_objStm, default=0),
            max((i for _, i in self.resolved_objects), default=0),
        ) + 1
        self.cache_indirect_object(0, object_id, interim)
        arr = ArrayObject()
        arr.append(interim.indirect_reference)
        acroform[NameObject("/Fields")] = arr
        for o in cast(ArrayObject, interim["/Kids"]):
            obj = o.get_object()
            if "/Parent" in obj:
                logger_warning(
                    "Top Level Form Field %(obj_ref)s has a non-expected parent",
                    source=__name__,
                    obj_ref=obj.indirect_reference,
                )
            obj[NameObject("/Parent")] = interim.indirect_reference
        return interim

    def rename_form_topname(self, name: str) -> DictionaryObject | None:
        """
        Rename top level form field that all form fields below it.

        Args:
            name: text string of the "/T" field of the created object

        Returns:
            The modified object. ``None`` means no object was modified.

        """
        catalog = self.root_object

        if "/AcroForm" not in catalog or not isinstance(
            catalog["/AcroForm"], DictionaryObject
        ):
            return None
        acroform = cast(DictionaryObject, catalog[NameObject("/AcroForm")])
        if "/Fields" not in acroform:
            return None

        interim = cast(
            DictionaryObject,
            cast(ArrayObject, acroform[NameObject("/Fields")])[0].get_object(),
        )
        interim[NameObject("/T")] = TextStringObject(name)
        return interim

    def _get_pdf_bytes(self) -> bytes:
        """Return the bytes of the stream the document was read from."""
        self.stream.seek(0)
        return self.stream.read()

    def _get_named_destinations(self) -> dict[str, Destination]:
        """Override from PdfDocCommon. In the reader we can assume this is
        static, but not in the writer.
        """
        if self._named_destinations_cache is None:
            self._named_destinations_cache = super()._get_named_destinations()
        return self._named_destinations_cache
