# Copyright (c) 2006, Mathieu Fenniak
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

__author__ = "Mathieu Fenniak"
__author_email__ = "biziqe@mathieu.fenniak.net"

import contextlib
import inspect
import logging
import os
import re
import sys
from collections.abc import Callable, Iterable, Iterator, Sequence
from functools import cache
from io import BytesIO
from typing import (
    Any,
    NamedTuple,
    Optional,
    Union,
    cast,
)

from .. import get_configuration
from .._protocols import PdfReaderProtocol, PdfWriterProtocol, XmpInformationProtocol
from .._utils import (
    WHITESPACES,
    BinaryStreamType,
    StreamType,
    deprecate_no_replacement,
    logger_warning,
    read_non_whitespace,
    read_until_regex,
    read_until_whitespace,
    skip_over_comment,
    skip_over_comments,
)
from ..constants import (
    CheckboxRadioButtonAttributes,
    FieldDictionaryAttributes,
    FilterTypes,
    OutlineFontFlag,
    StreamAttributes,
    TypArguments,
    TypFitArguments,
)
from ..errors import STREAM_TRUNCATED_PREMATURELY, LimitReachedError, PdfReadError, PdfStreamError
from ._base import (
    BooleanObject,
    ByteStringObject,
    FloatObject,
    IndirectObject,
    NameObject,
    NullObject,
    NumberObject,
    PdfObject,
    TextStringObject,
    is_null_or_none,
)
from ._fit import Fit
from ._utils import StreamParsingBudget, read_hex_string_from_stream, read_string_from_stream

if sys.version_info >= (3, 11):
    from typing import Self
else:
    from typing_extensions import Self

logger = logging.getLogger(__name__)

IndirectPattern = re.compile(rb"[+-]?(\d+)\s+(\d+)\s+R[^a-zA-Z]")


# The tokens making up most of a content stream, preceded by whitespace. Each
# alternative only matches what the generic parsing in
# ContentStream._parse_content_stream would read the same way; everything else,
# like strings, arrays, inline images or overlong tokens, is left to it.
#
# The PDF specification defines no maximum length of a token (ISO 32000-2:2020,
# Annex C), but the generic parsing raises LimitReachedError for numbers longer
# than NumberObject._LENGTH_LIMIT (64), operators longer than
# ContentStream._OPERATOR_LENGTH_LIMIT (128) and names longer than
# NameObject._LENGTH_LIMIT (4,096). It reads these tokens with
# read_until_regex(), which checks the limit after reading each chunk, but
# before searching the chunk for the end of the token. Whether a token slightly
# shorter than the limit raises thus depends on the bytes after it: a name of
# 4,092 bytes before " gs" is read, but raises before " 1 1 1 gs".
#
# The maximum lengths below are those up to which the generic parsing never
# raises, whatever follows the token: one byte less than the end of the last
# chunk below the limit. The chunks have 16, 32, 64, ... bytes (see
# _READ_UNTIL_REGEX_FIRST_CHUNK_SIZE and _READ_UNTIL_REGEX_MAXIMUM_CHUNK_SIZE in
# pypdf/_utils.py), so they end at 16, 48, 112, 240, ..., 4,080 bytes. This
# gives 47 bytes for numbers, 111 for operators and 4,079 for names, counted
# after the slash like in NameObject.read_from_stream(). Longer tokens are left
# to the generic parsing, which raises or not as before.
_CONTENT_STREAM_SIMPLE_TOKEN = re.compile(
    # Skip the whitespace before the token, like read_non_whitespace() does.
    rb"[\x00\t\n\f\r ]*"
    rb"(?:"
    # A number, which the generic parsing reads up to the first character
    # NumberObject.NumberPattern matches. The lookahead limits this run of
    # characters to 47 bytes.
    rb"(?=[+,\-.0-9]{1,47}(?![+,\-.0-9]))"
    rb"(?:"
    # A decimal number with an optional sign, like 1.5, -1. or .5. The
    # lookahead rejects runs going on with more characters, like 1.2.3, 1,5 or
    # 1-2, which the generic parsing reads differently.
    rb"(?P<float>[+-]?(?:\d+\.\d*|\.\d+))(?![+,\-.0-9])"
    # An integer with an optional sign. The second lookahead rejects the object
    # number of what looks like an indirect reference, like "1 0 R", which
    # read_object() reads instead.
    rb"|(?P<int>[+-]?\d+)(?![+,\-.0-9])(?!\s+\d+\s+R(?![a-zA-Z]))"
    rb")"
    # A name of at most 4,079 bytes after the slash, ending at whitespace, a
    # delimiter or the end of the data. Only printable ASCII characters without
    # # are matched, so that names with # escapes or other bytes are decoded by
    # NameObject.read_from_stream().
    rb"|(?P<name>/[^\x00-\x20\x7f-\xff()<>\[\]{}/%#]{0,4079})(?=[\s()<>\[\]{}/%]|\Z)"
    # An operator of at most 111 bytes, starting with a letter, ' or " like in
    # the generic parsing, and ending at whitespace, a delimiter or the end of
    # the data. BI is rejected, as an inline image follows it.
    rb"|(?P<operator>(?!BI(?:[\s()<>\[\]{}/%]|\Z))[A-Za-z'\"][^\s()<>\[\]{}/%]{0,110})(?=[\s()<>\[\]{}/%]|\Z)"
    rb")"
)


# Direct objects of these types are neither streams nor indirect objects.
# Large arrays consist mostly of them, for example in the /ParentTree of the
# structure tree, so the clone loops check the exact type first and skip the
# slower isinstance() checks.
_SCALAR_TYPES = frozenset(
    (BooleanObject, ByteStringObject, FloatObject, NameObject, NullObject, NumberObject, TextStringObject)
)


class ArrayObject(list[Any], PdfObject):
    def replicate(
        self,
        pdf_dest: PdfWriterProtocol,
    ) -> "ArrayObject":
        arr = cast(
            "ArrayObject",
            self._reference_clone(ArrayObject(), pdf_dest, False),
        )
        for data in self:
            if hasattr(data, "replicate"):
                arr.append(data.replicate(pdf_dest))
            else:
                arr.append(data)
        return arr

    def clone(
        self,
        pdf_dest: PdfWriterProtocol,
        force_duplicate: bool = False,
        ignore_fields: Sequence[str | int] | None = (),
    ) -> "ArrayObject":
        """Clone object into pdf_dest."""
        try:
            if self.indirect_reference.pdf == pdf_dest and not force_duplicate:  # type: ignore[union-attr]
                return self
        except MemoryError:  # pragma: no cover  # TODO: BLE001
            raise
        except Exception:
            pass
        arr = cast(
            "ArrayObject",
            self._reference_clone(ArrayObject(), pdf_dest, force_duplicate=True),
        )
        for data in self:
            if type(data) in _SCALAR_TYPES:
                # Same as the generic case below, but without the isinstance() checks.
                arr.append(data.clone(pdf_dest, force_duplicate, ignore_fields))
            elif isinstance(data, StreamObject):
                dup = data._reference_clone(
                    data.clone(pdf_dest, force_duplicate, ignore_fields),
                    pdf_dest,
                    force_duplicate,
                )
                arr.append(dup.indirect_reference)
            elif isinstance(data, IndirectObject) and isinstance(resolved := data.get_object(), StreamObject):
                dup = data._reference_clone(
                    resolved.clone(pdf_dest, force_duplicate=True, ignore_fields=ignore_fields),
                    pdf_dest,
                    force_duplicate,
                )
                arr.append(dup.indirect_reference)
            elif hasattr(data, "clone"):
                arr.append(data.clone(pdf_dest, force_duplicate, ignore_fields))
            else:
                arr.append(data)
        return arr

    def hash_bin(self) -> int:
        """
        Used to detect modified object.

        Returns:
            Hash considering type and value.

        """
        return hash((self.__class__, tuple(x.hash_bin() for x in self)))

    def items(self) -> Iterable[Any]:
        """Emulate DictionaryObject.items for a list (index, object)."""
        return enumerate(self)

    def _to_lst(self, lst: Any) -> list[Any]:
        # Convert to list, internal
        result: list[Any]
        if isinstance(lst, (list, tuple, set)):
            result = list(lst)
        elif isinstance(lst, PdfObject):
            result = [lst]
        elif isinstance(lst, str):
            if lst[0] == "/":
                result = [NameObject(lst)]
            else:
                result = [TextStringObject(lst)]
        elif isinstance(lst, bytes):
            result = [ByteStringObject(lst)]
        else:  # for numbers,...
            result = [lst]
        return result

    def __add__(self, lst: Any) -> "ArrayObject":
        """
        Allow extension by adding list or add one element only

        Args:
            lst: any list, tuples are extended the list.
            other types(numbers,...) will be appended.
            if str is passed it will be converted into TextStringObject
            or NameObject (if starting with "/")
            if bytes is passed it will be converted into ByteStringObject

        Returns:
            ArrayObject with all elements

        """
        temp = ArrayObject(self)
        temp.extend(self._to_lst(lst))
        return temp

    def __iadd__(self, lst: Any) -> Self:
        """
         Allow extension by adding list or add one element only

        Args:
            lst: any list, tuples are extended the list.
            other types(numbers,...) will be appended.
            if str is passed it will be converted into TextStringObject
            or NameObject (if starting with "/")
            if bytes is passed it will be converted into ByteStringObject

        """
        self.extend(self._to_lst(lst))
        return self

    def __isub__(self, lst: Any) -> Self:
        """Allow to remove items"""
        for x in self._to_lst(lst):
            try:
                index = self.index(x)
                del self[index]
            except ValueError:
                pass
        return self

    def write_to_stream(self, stream: StreamType) -> None:
        stream.write(b"[")
        for data in self:
            stream.write(b" ")
            data.write_to_stream(stream)
        stream.write(b" ]")

    @staticmethod
    def _check_limits(*, remaining_elements: int, parsing_budget: StreamParsingBudget | None) -> int:
        remaining_elements -= 1
        if remaining_elements < 0:
            raise LimitReachedError("Reached maximum array element count.")
        if parsing_budget is not None:
            parsing_budget.remaining_budget -= 1
            if parsing_budget.remaining_budget < 0:
                raise LimitReachedError("Reached maximum number of tokens.")
        return remaining_elements

    @staticmethod
    def read_from_stream(
        stream: StreamType,
        pdf: PdfReaderProtocol | None,
        forced_encoding: str | list[str] | dict[int, str] | None = None,
        *,
        parsing_budget: StreamParsingBudget | None = None,
    ) -> "ArrayObject":
        arr = ArrayObject()
        tmp = stream.read(1)
        if tmp != b"[":
            raise PdfReadError("Could not read array")
        remaining_elements = get_configuration().array_maximum_element_count
        while True:
            # skip leading whitespace
            tok = stream.read(1)
            while tok.isspace() or tok in WHITESPACES:
                tok = stream.read(1)
            if tok == b"":
                break
            if tok == b"%":
                stream.seek(-1, 1)
                skip_over_comment(stream)
                continue
            # check for array ending
            if tok == b"]":
                break

            remaining_elements = ArrayObject._check_limits(
                remaining_elements=remaining_elements, parsing_budget=parsing_budget
            )
            if tok == b"n":
                # Shortcut for null, as some arrays consist mostly of nulls
                rest = stream.read(3)
                if rest == b"ull":
                    arr.append(NullObject())
                    continue
                stream.seek(-len(rest), 1)
            stream.seek(-1, 1)
            # read and append object
            try:
                obj = read_object(stream, pdf, forced_encoding, parsing_budget=parsing_budget)
            except LimitReachedError:
                # Always propagate security issues.
                raise
            except (MemoryError, RecursionError) as exc:
                raise PdfReadError("Error reading PDF file.") from exc
            arr.append(obj)
        return arr


@cache
def _requires_constructor_arguments(cls: type["DictionaryObject"]) -> bool:
    """Report whether ``cls`` can only be instantiated with arguments."""
    parameters = inspect.signature(cls.__init__).parameters
    return any(
        parameter.default is inspect.Parameter.empty
        and parameter.kind
        in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        )
        for parameter in list(parameters.values())[1:]
    )


class DictionaryObject(dict[Any, Any], PdfObject):
    def _new_for_clone(self) -> "DictionaryObject":
        """Create a blank instance of this class to receive cloned entries.

        Most dictionary classes can be instantiated without arguments, but some
        subclasses - the annotation dictionaries for instance - can only be
        instantiated with arguments. Those arguments are not needed to receive a
        clone, because every entry is copied from the source object afterwards,
        so such classes are instantiated without calling ``__init__``.
        """
        if _requires_constructor_arguments(self.__class__):
            return self.__class__.__new__(self.__class__)
        return self.__class__()

    def replicate(
        self,
        pdf_dest: PdfWriterProtocol,
    ) -> "DictionaryObject":
        d__ = cast(
            "DictionaryObject",
            self._reference_clone(self._new_for_clone(), pdf_dest, False),
        )
        for k, v in self.items():
            d__[k.replicate(pdf_dest)] = (
                v.replicate(pdf_dest) if hasattr(v, "replicate") else v
            )
        return d__

    def clone(
        self,
        pdf_dest: PdfWriterProtocol,
        force_duplicate: bool = False,
        ignore_fields: Sequence[str | int] | None = (),
    ) -> "DictionaryObject":
        """Clone object into pdf_dest."""
        try:
            if self.indirect_reference.pdf == pdf_dest and not force_duplicate:  # type: ignore[union-attr]
                return self
        except MemoryError:  # pragma: no cover  # TODO: BLE001
            raise
        except Exception:
            pass

        visited: set[tuple[int, int]] = set()  # (idnum, generation)
        d__ = cast(
            "DictionaryObject",
            self._reference_clone(self._new_for_clone(), pdf_dest, force_duplicate),
        )
        if ignore_fields is None:
            ignore_fields = []
        if len(d__.keys()) == 0:
            d__._clone(self, pdf_dest, force_duplicate, ignore_fields, visited)
        return d__

    def _clone(
        self,
        src: "DictionaryObject",
        pdf_dest: PdfWriterProtocol,
        force_duplicate: bool,
        ignore_fields: Sequence[str | int] | None,
        visited: set[tuple[int, int]],  # (idnum, generation)
    ) -> None:
        """
        Update the object from src.

        Args:
            src: "DictionaryObject":
            pdf_dest:
            force_duplicate:
            ignore_fields:

        """
        # First we remove the ignore_fields
        # that are for a limited number of levels
        assert ignore_fields is not None
        ignore_fields = list(ignore_fields)
        x = 0
        while x < len(ignore_fields):
            if isinstance(ignore_fields[x], int):
                if cast(int, ignore_fields[x]) <= 0:
                    del ignore_fields[x]
                    del ignore_fields[x]
                    continue
                ignore_fields[x] -= 1  # type: ignore[operator]
            x += 1
        #  Check if this is a chain list, we need to loop to prevent recur.
        #  Only indirect objects are chain nodes: a direct dictionary has no
        #  object number for the cycle detection below, so its links are
        #  cloned by the generic loop at the end.
        if getattr(src, "indirect_reference", None) is not None and any(
            field not in ignore_fields
            and field in src
            and isinstance(src.raw_get(field), IndirectObject)
            and isinstance(src[field], DictionaryObject)
            and (
                src.get("/Type", None) is None
                or cast(DictionaryObject, src[field]).get("/Type", None) is None
                or src.get("/Type", None)
                == cast(DictionaryObject, src[field]).get("/Type", None)
            )
            for field in ["/Next", "/Prev", "/N", "/V"]
        ):
            ignore_fields = list(ignore_fields)
            for lst in (("/Next", "/Prev"), ("/N", "/V")):
                for k in lst:
                    objs = []
                    if (
                        k in src
                        and k not in self
                        and isinstance(src.raw_get(k), IndirectObject)
                        and isinstance(src[k], DictionaryObject)
                        # If need to go further the idea is to check
                        # that the types are the same
                        and (
                            src.get("/Type", None) is None
                            or cast(DictionaryObject, src[k]).get("/Type", None) is None
                            or src.get("/Type", None)
                            == cast(DictionaryObject, src[k]).get("/Type", None)
                        )
                    ):
                        cur_obj: DictionaryObject | None = cast(
                            "DictionaryObject", src[k]
                        )
                        prev_obj: DictionaryObject | None = self
                        while cur_obj is not None:
                            source_reference = getattr(cur_obj, "indirect_reference", None)
                            clon = cast(
                                "DictionaryObject",
                                cur_obj._reference_clone(
                                    cur_obj._new_for_clone(), pdf_dest, force_duplicate
                                ),
                            )
                            # Check to see if we've previously processed our item
                            if source_reference is not None:
                                source_idnum = source_reference.idnum
                                source_generation = source_reference.generation
                                if (source_idnum, source_generation) in visited:
                                    cur_obj = None
                                    break
                                visited.add((source_idnum, source_generation))
                            objs.append((cur_obj, clon))
                            assert prev_obj is not None
                            clone_reference = getattr(clon, "indirect_reference", None)
                            prev_obj[NameObject(k)] = clone_reference if clone_reference is not None else clon
                            prev_obj = clon
                            try:
                                if cur_obj == src:
                                    cur_obj = None
                                else:
                                    next_obj = cur_obj[k]
                                    if isinstance(next_obj, DictionaryObject):
                                        cur_obj = next_obj
                                    else:
                                        cur_obj = None
                            except MemoryError:  # pragma: no cover  # TODO: BLE001
                                raise
                            except Exception:
                                cur_obj = None
                        for s, c in objs:
                            c._clone(
                                s, pdf_dest, force_duplicate, ignore_fields, visited
                            )

        for k, v in src.items():
            if k not in ignore_fields:
                # The type check does not change the result. It only skips the
                # slower isinstance() check for the most common values.
                if type(v) not in _SCALAR_TYPES and isinstance(v, StreamObject):
                    if not hasattr(v, "indirect_reference"):
                        v.indirect_reference = None
                    vv = v.clone(pdf_dest, force_duplicate, ignore_fields)
                    assert vv.indirect_reference is not None
                    self[k.clone(pdf_dest)] = vv.indirect_reference
                elif k not in self:
                    self[NameObject(k)] = (
                        v.clone(pdf_dest, force_duplicate, ignore_fields)
                        if hasattr(v, "clone")
                        else v
                    )

    def hash_bin(self) -> int:
        """
        Used to detect modified object.

        Returns:
            Hash considering type and value.

        """
        return hash(
            (self.__class__, tuple(((k, v.hash_bin()) for k, v in self.items())))
        )

    def raw_get(self, key: Any) -> Any:
        return dict.__getitem__(self, key)

    def get_inherited(self, key: str, default: Any = None) -> Any:
        """
        Returns the value of a key or from the parent if not found.
        If not found returns default.

        Args:
            key: string identifying the field to return

            default: default value to return

        Returns:
            Current key or inherited one, otherwise default value.

        """
        current = self
        visited: set[int] = set()

        while True:
            # Detect cyclic parent references
            obj_id = id(current)
            if obj_id in visited:
                raise LimitReachedError(f"Detected cycle in /Parent hierarchy when retrieving value for key {key!r}.")
            visited.add(obj_id)

            if key in current:
                return current[key]

            if "/Parent" not in current:
                return default

            # Walk upward
            parent = current["/Parent"].get_object()
            if not isinstance(parent, DictionaryObject):
                # A malformed /Parent that does not resolve to a dictionary
                # terminates the inheritance walk (the key was not found).
                return default
            current = parent

    def __setitem__(self, key: Any, value: Any) -> Any:
        if not isinstance(key, PdfObject):
            raise TypeError("Key must be a PdfObject")
        if not isinstance(value, PdfObject):
            raise TypeError("Value must be a PdfObject")
        return dict.__setitem__(self, key, value)

    def setdefault(self, key: Any, value: Any | None = None) -> Any:
        if not isinstance(key, PdfObject):
            raise TypeError("Key must be a PdfObject")
        if not isinstance(value, PdfObject):
            raise TypeError("Value must be a PdfObject")
        return dict.setdefault(self, key, value)

    def __getitem__(self, key: Any) -> PdfObject:
        return cast(PdfObject, dict.__getitem__(self, key).get_object())

    @property
    def xmp_metadata(self) -> XmpInformationProtocol | None:
        """
        Retrieve XMP (Extensible Metadata Platform) data relevant to this
        object, if available.

        See Table 347 — Additional entries in a metadata stream dictionary.

        Returns:
          Returns a :class:`~pypdf.xmp.XmpInformation` instance
          that can be used to access XMP metadata from the document. Can also
          return None if no metadata was found on the document root.

        """
        from ..xmp import XmpInformation  # noqa: PLC0415

        metadata = self.get("/Metadata", None)
        if is_null_or_none(metadata):
            return None
        assert metadata is not None, "mypy"
        metadata = metadata.get_object()
        return XmpInformation(metadata)

    def write_to_stream(self, stream: StreamType) -> None:
        stream.write(b"<<\n")
        for key, value in self.items():
            if len(key) > 2 and key[1] == "%" and key[-1] == "%":
                continue
            key.write_to_stream(stream)
            stream.write(b" ")
            value.write_to_stream(stream)
            stream.write(b"\n")
        stream.write(b">>")

    @classmethod
    def _get_next_object_position(
            cls, position_before: int, position_end: int, generations: list[int], pdf: PdfReaderProtocol
    ) -> int:
        out = position_end
        for generation in generations:
            for x in pdf.xref[generation].values():
                if position_before < x <= position_end:
                    out = min(out, x)
        return out

    @classmethod
    def _read_unsized_from_stream(
            cls, *, stream: BinaryStreamType, pdf: PdfReaderProtocol, length: int,
    ) -> bytes:
        current_position = stream.tell()

        # Determine stream size.
        try:
            stream.seek(0, os.SEEK_END)
            stream_length = stream.tell()
        finally:
            stream.seek(current_position)

        object_position = cls._get_next_object_position(
            position_before=current_position, position_end=stream_length, generations=list(pdf.xref), pdf=pdf
        )

        bytes_to_read = object_position - current_position
        if bytes_to_read >= length:
            raise LimitReachedError(f"Requested length of {bytes_to_read} exceeds maximum allowed length.")

        # Read until the next object position.
        read_value = stream.read(bytes_to_read)
        endstream_position = read_value.find(b"endstream")
        if endstream_position < 0:
            raise PdfReadError(
                f"Unable to find 'endstream' marker for obj starting at {current_position}."
            )
        # 9 = len(b"endstream")
        stream.seek(current_position + endstream_position + 9)
        data = read_value[:endstream_position]
        # The EOL in front of the marker delimits the data and does not belong to it.
        if data.endswith(b"\r\n"):
            return data[:-2]
        if data.endswith((b"\n", b"\r")):
            return data[:-1]
        return data

    @staticmethod
    def read_from_stream(
        stream: StreamType,
        pdf: PdfReaderProtocol | None,
        forced_encoding: str | list[str] | dict[int, str] | None = None,
        *,
        parsing_budget: StreamParsingBudget | None = None,
    ) -> "DictionaryObject":
        tmp = stream.read(2)
        if tmp != b"<<":
            raise PdfReadError(
                f"Dictionary read error at byte {hex(stream.tell())}: "
                "stream must begin with '<<'"
            )
        data: dict[Any, Any] = {}
        remaining_count = get_configuration().dictionary_maximum_element_count
        while True:
            tok = read_non_whitespace(stream)
            if tok == b"%":
                stream.seek(-1, 1)
                skip_over_comment(stream)
                continue
            if not tok:
                raise PdfStreamError(STREAM_TRUNCATED_PREMATURELY)

            if tok == b">":
                stream.read(1)
                break
            stream.seek(-1, 1)

            remaining_count -= 1
            if remaining_count < 0:
                raise LimitReachedError("Reached maximum number of dictionary entries.")
            if parsing_budget is not None:
                parsing_budget.remaining_budget -= 2
                if parsing_budget.remaining_budget < 0:
                    raise LimitReachedError("Reached maximum number of tokens.")

            try:
                try:
                    key = read_object(stream, pdf, parsing_budget=parsing_budget)
                    if isinstance(key, NullObject):
                        break
                    if not isinstance(key, NameObject):
                        raise PdfReadError(
                            f"Expecting a NameObject for key but found {key!r}"
                        )
                except PdfReadError as exc:
                    if pdf is not None and pdf.strict:
                        raise
                    logger_warning("%(exception)r", source=__name__, exception=exc)
                    continue
                tok = read_non_whitespace(stream)
                stream.seek(-1, 1)
                value = read_object(stream, pdf, forced_encoding, parsing_budget=parsing_budget)
            except LimitReachedError:
                # Always propagate security issues.
                raise
            except (MemoryError, RecursionError) as exc:
                raise PdfReadError("Error reading PDF file.") from exc
            except Exception as exc:
                if pdf is not None and pdf.strict:
                    raise PdfReadError("Error reading PDF file.") from exc
                logger_warning("%(exception)s", source=__name__, exception=repr(exc)[:500])
                retval = DictionaryObject()
                retval.update(data)
                return retval  # return partial data

            if key not in data:
                data[key] = value
            else:
                # multiple definitions of key not permitted
                msg = (
                    "Multiple definitions in dictionary at byte "
                    "%(position)s for key %(key)s"
                )
                values = {"position": hex(stream.tell()), "key": key}
                if pdf is not None and pdf.strict:
                    raise PdfReadError(msg % values)
                logger_warning(msg, source=__name__, **values)

        DictionaryObject._read_stream_data(stream=stream, pdf=pdf, data=data)
        if "__streamdata__" in data:
            stream_object = StreamObject.initialize_from_dictionary(data)
            stream_object._accept_filter_abbreviations = pdf is not None and not pdf.strict
            return stream_object
        retval = DictionaryObject()
        retval.update(data)
        return retval

    @staticmethod
    def _read_stream_data(
        *,
        stream: StreamType,
        pdf: PdfReaderProtocol | None,
        data: dict[Any, Any]
    ) -> None:
        pos = stream.tell()
        s = read_non_whitespace(stream)
        if s == b"s" and stream.read(5) == b"tream":
            eol = stream.read(1)
            # Occasional PDF file output has spaces after 'stream' keyword but before EOL.
            # patch provided by Danial Sandler
            while eol == b" ":
                eol = stream.read(1)
            if eol not in (b"\n", b"\r"):
                raise PdfStreamError("Stream data must be followed by a newline")
            if eol == b"\r" and stream.read(1) != b"\n":
                stream.seek(-1, 1)
            # this is a stream object, not a dictionary
            if StreamAttributes.LENGTH not in data:
                if pdf is not None and pdf.strict:
                    raise PdfStreamError("Stream length not defined")
                logger_warning(
                    "Stream length not defined @pos=%(position)d",
                    source=__name__,
                    position=stream.tell(),
                )
                data[NameObject(StreamAttributes.LENGTH)] = NumberObject(-1)
            length = data[StreamAttributes.LENGTH]
            if isinstance(length, IndirectObject):
                t = stream.tell()
                assert pdf is not None, "mypy"
                length = pdf.get_object(length)
                stream.seek(t, 0)
            if length is None:  # if the PDF is damaged
                length = -1
            pstart = stream.tell()

            from .._configuration import get_configuration  # noqa: PLC0415
            configuration = get_configuration()
            if length >= 0:
                if length > configuration.maximum_declared_stream_length:
                    raise LimitReachedError(f"Declared stream length of {length} exceeds maximum allowed length.")

                data["__streamdata__"] = stream.read(length)
            else:
                data["__streamdata__"] = read_until_regex(
                    stream=stream, regex=re.compile(b"endstream"), length=configuration.maximum_declared_stream_length,
                )
            e = read_non_whitespace(stream)
            ndstream = stream.read(8)
            if (e + ndstream) != b"endstream":
                # the odd PDF file has a length that is too long, so
                # we need to read backwards to find the "endstream" ending.
                # ReportLab (unknown version) generates files with this bug,
                # and Python users into PDF files tend to be our audience.
                # we need to do this to correct the streamdata and chop off
                # an extra character.
                pos = stream.tell()
                stream.seek(-10, 1)
                end = stream.read(9)
                if end == b"endstream":
                    # we found it by looking back one character further.
                    data["__streamdata__"] = data["__streamdata__"][:-1]
                elif pdf is not None and not pdf.strict:
                    stream.seek(pstart, 0)
                    data["__streamdata__"] = DictionaryObject._read_unsized_from_stream(
                        stream=stream, pdf=pdf, length=configuration.maximum_declared_stream_length
                    )
                    pos = stream.tell()
                else:
                    stream.seek(pos, 0)
                    raise PdfReadError(
                        "Unable to find 'endstream' marker after stream at byte "
                        f"{hex(stream.tell())} (nd='{ndstream!r}', end='{end!r}')."
                    )
        else:
            stream.seek(pos, 0)


class TreeObject(DictionaryObject):
    def __init__(self, dct: DictionaryObject | None = None) -> None:
        DictionaryObject.__init__(self)
        if dct:
            self.update(dct)

    def has_children(self) -> bool:
        return "/First" in self

    def __iter__(self) -> Any:
        return self.children()

    def children(self) -> Iterable[Any]:
        if not self.has_children():
            return

        child_ref = self[NameObject("/First")]
        last = self[NameObject("/Last")]
        child = child_ref.get_object()
        visited: set[int] = set()
        while True:
            child_id = id(child)
            if child_id in visited:
                logger_warning("Detected cycle in outline structure for %(child)s", source=__name__, child=child)
                return
            visited.add(child_id)

            yield child

            if child == last:
                return
            child_ref = child.get(NameObject("/Next"))  # type: ignore[union-attr]
            if is_null_or_none(child_ref):
                return
            child = child_ref.get_object()

    def add_child(self, child: Any, pdf: PdfWriterProtocol) -> None:
        self.insert_child(child, None, pdf)

    def inc_parent_counter_default(
        self, parent: Union[IndirectObject, "TreeObject", None], n: int
    ) -> None:
        if is_null_or_none(parent):
            return
        assert parent is not None, "mypy"
        parent = cast("TreeObject", parent.get_object())
        if "/Count" in parent:
            parent[NameObject("/Count")] = NumberObject(
                max(0, cast(int, parent[NameObject("/Count")]) + n)
            )
            self.inc_parent_counter_default(parent.get("/Parent", None), n)

    def inc_parent_counter_outline(
        self, parent: Union[IndirectObject, "TreeObject", None], n: int
    ) -> None:
        if is_null_or_none(parent):
            return
        assert parent is not None, "mypy"
        parent = cast("TreeObject", parent.get_object())
        #  BooleanObject requires comparison with == not is
        opn = parent.get("/%is_open%", True) == True  # noqa: E712
        c = cast(int, parent.get("/Count", 0))
        if c < 0:
            c = abs(c)
        parent[NameObject("/Count")] = NumberObject((c + n) * (1 if opn else -1))
        if not opn:
            return
        self.inc_parent_counter_outline(parent.get("/Parent", None), n)

    def insert_child(
        self,
        child: Any,
        before: IndirectObject | None,
        pdf: PdfWriterProtocol,
        inc_parent_counter: Callable[..., Any] | None = None,
    ) -> IndirectObject:
        if inc_parent_counter is None:
            inc_parent_counter = self.inc_parent_counter_default
        child_obj = child.get_object()
        assert child.indirect_reference is not None, "mypy"
        child_reference: IndirectObject = child.indirect_reference

        if "/First" not in self:  # no child yet
            self[NameObject("/First")] = child_reference
            self[NameObject("/Count")] = NumberObject(0)
            self[NameObject("/Last")] = child_reference
            child_obj[NameObject("/Parent")] = self.indirect_reference
            inc_parent_counter(self, child_obj.get("/Count", 1))
            if "/Next" in child_obj:
                del child_obj["/Next"]
            if "/Prev" in child_obj:
                del child_obj["/Prev"]
            return child_reference
        child_obj[NameObject("/Parent")] = self.indirect_reference

        if before is not None:
            # The children are linked from /First to /Last by /Next (ISO 32000-2:2020, 12.3.3).
            previous: DictionaryObject | None = None
            node = cast("DictionaryObject", self["/First"])
            visited: set[int] = set()
            while True:
                if id(node) in visited:
                    raise LimitReachedError("Detected cycle in tree structure.")
                visited.add(id(node))
                if node.indirect_reference == before:
                    self._link_child_before(
                        child_obj=child_obj, child_reference=child_reference, previous=previous, node=node
                    )
                    inc_parent_counter(self, child_obj.get("/Count", 1))
                    return child_reference
                if "/Next" not in node:
                    break
                previous = node
                node = cast("DictionaryObject", node["/Next"])
            # `before` is no child of this node: append at the end.

        last = cast("DictionaryObject", self["/Last"])
        visited = set()
        while "/Next" in last:
            if id(last) in visited:
                raise LimitReachedError("Detected cycle in tree structure.")
            visited.add(id(last))
            last = cast("DictionaryObject", last["/Next"])
        last[NameObject("/Next")] = child_reference
        child_obj[NameObject("/Prev")] = last.indirect_reference
        child_obj.pop("/Next", None)
        self[NameObject("/Last")] = child_reference
        inc_parent_counter(self, child_obj.get("/Count", 1))
        return child_reference

    def _link_child_before(
        self,
        *,
        child_obj: DictionaryObject,
        child_reference: IndirectObject,
        previous: DictionaryObject | None,
        node: DictionaryObject,
    ) -> None:
        """
        Link ``child_obj`` into the list of children directly in front of ``node``.

        ``previous`` is the child in front of ``node``, or None if ``node`` is the first child.
        """
        if previous is None:
            self[NameObject("/First")] = child_reference
            child_obj.pop("/Prev", None)
        else:
            previous[NameObject("/Next")] = child_reference
            child_obj[NameObject("/Prev")] = previous.indirect_reference
        child_obj[NameObject("/Next")] = node.indirect_reference
        node[NameObject("/Prev")] = child_reference

    def _remove_node_from_tree(
        self, *, previous: Any, previous_reference: Any, current: Any, last: Any
    ) -> None:
        """Adjust the pointers of the linked list and tree node count."""
        next_reference = current.get("/Next", None)
        if previous is None:
            if next_reference:
                # Removing first tree node
                next_object = next_reference.get_object()
                del next_object["/Prev"]
                self[NameObject("/First")] = next_reference
                self[NameObject("/Count")] = NumberObject(
                    self[NameObject("/Count")] - 1  # type: ignore[operator]
                )

            else:
                # Removing only tree node
                self[NameObject("/Count")] = NumberObject(0)
                del self["/First"]
                if NameObject("/Last") in self:
                    del self[NameObject("/Last")]
        else:
            if next_reference:
                # Removing middle tree node
                next_object = next_reference.get_object()
                next_object[NameObject("/Prev")] = previous_reference
                previous[NameObject("/Next")] = next_reference
            else:
                # Removing last tree node
                assert current == last
                del previous["/Next"]
                self[NameObject("/Last")] = previous_reference
            self[NameObject("/Count")] = NumberObject(self["/Count"] - 1)  # type: ignore[operator]

    def remove_child(self, child: Any) -> None:
        child_object = child.get_object()

        if "/Parent" not in child_object:
            raise ValueError("Removed child does not appear to be a tree item")
        if child_object["/Parent"] != self:
            raise ValueError("Removed child is not a member of this tree")

        found = False
        previous_reference = None
        previous = None
        current_reference: Any | None = self["/First"]
        current: dict[str, Any] | None = current_reference.get_object()  # type: ignore[union-attr]
        last_reference = self["/Last"]
        last = last_reference.get_object()
        visited: set[int] = set()
        while current is not None:
            if current == child_object:
                TreeObject._remove_node_from_tree(
                    self, previous=previous, previous_reference=previous_reference, current=current, last=last
                )
                found = True
                break
            current_id = id(current)
            if current_id in visited:
                raise LimitReachedError("Detected cyclic /Next hierarchy.")
            visited.add(current_id)

            # Go to the next node.
            previous_reference = current_reference
            previous = current
            if "/Next" not in current:
                break
            current_reference = current["/Next"]
            current = current_reference.get_object()

        if not found:
            raise ValueError("Removal couldn't find item in tree")

        _reset_node_tree_relationship(child_object)

    def remove_from_tree(self) -> None:
        """Remove the object from the tree it is in."""
        if "/Parent" not in self:
            raise ValueError("Removed child does not appear to be a tree item")
        cast("TreeObject", self["/Parent"]).remove_child(self)

    def empty_tree(self) -> None:
        for child in self:
            child_obj = child.get_object()
            _reset_node_tree_relationship(child_obj)

        if NameObject("/Count") in self:
            del self[NameObject("/Count")]
        if NameObject("/First") in self:
            del self[NameObject("/First")]
        if NameObject("/Last") in self:
            del self[NameObject("/Last")]


def _reset_node_tree_relationship(child_obj: Any) -> None:
    """
    Call this after a node has been removed from a tree.

    This resets the nodes attributes in respect to that tree.

    Args:
        child_obj:

    """
    del child_obj[NameObject("/Parent")]
    if NameObject("/Next") in child_obj:
        del child_obj[NameObject("/Next")]
    if NameObject("/Prev") in child_obj:
        del child_obj[NameObject("/Prev")]


def _iter_name_tree(
    tree: DictionaryObject, on_revisit: Callable[[], None] | None = None
) -> Iterator[tuple[Any, int]]:
    """
    Yield the nodes of a name tree in key order, each object once, without changing it.

    Each node comes with its depth, the number of /Kids entries followed from
    *tree* to reach it. A node that is reached again, as in a cycle, is skipped;
    a dictionary is also reported to *on_revisit*.

    The nodes are not checked: a node can be any object, and a /Kids entry
    that is not an array is ignored here, so that callers can report both.

    The tree may share arrays between nodes. A /Kids array shared by several
    nodes is only walked once, and a leaf whose /Names array was already
    yielded with another leaf is skipped. So the work is linear in the number
    of distinct nodes and arrays.
    """
    # A depth-first walk in pre-order: a node comes before its kids, and all nodes
    # below a kid come before the next kid, so the leaves come in key order.
    # There is one iterator per level, from the root down to the current node, so
    # the nodes still to visit take memory proportional to the depth of the tree,
    # not to the number of siblings.
    levels: list[Iterator[Any]] = [iter((tree,))]
    exhausted = object()
    visited: set[int] = set()
    while levels:
        entry: Any = next(levels[-1], exhausted)
        if entry is exhausted:
            levels.pop()
            continue
        depth = len(levels) - 1
        node = entry.get_object()
        if id(node) in visited:
            if on_revisit is not None and isinstance(node, DictionaryObject):
                on_revisit()
            continue
        visited.add(id(node))
        if not isinstance(node, DictionaryObject):
            yield node, depth
            continue
        names = node.get("/Names", NullObject()).get_object()
        if not isinstance(names, ArrayObject):
            yield node, depth
        elif id(names) not in visited:
            visited.add(id(names))
            yield node, depth
        kids = node.get("/Kids", NullObject()).get_object()
        if isinstance(kids, ArrayObject) and id(kids) not in visited:
            visited.add(id(kids))
            levels.append(iter(kids))


def _flatten_name_tree(tree: DictionaryObject, *, maximum_entries: int | None = None) -> ArrayObject:
    """
    Turn a name tree into a single node holding all its names, in place.

    A node holds either /Kids or /Names (ISO 32000-2, 7.9.6), so a name added
    next to /Kids would be ignored by readers. A /Names array shared by several
    nodes is only copied once.

    Args:
        tree: The name tree root to flatten.
        maximum_entries: Optional maximum number of name/value pairs. When set,
            raise ``LimitReachedError`` before adding a pair that would exceed it.
    """
    names = ArrayObject()
    remaining_entries = maximum_entries if maximum_entries is not None else sys.maxsize
    for node, _ in _iter_name_tree(tree):
        if not isinstance(node, DictionaryObject):
            continue
        node_names = node.get("/Names", NullObject()).get_object()
        if not isinstance(node_names, ArrayObject):
            continue
        remaining_entries -= (len(node_names) // 2)
        if remaining_entries < 0:
            raise LimitReachedError("Maximum name tree entry limit reached.")
        names.extend(node_names)
    tree.pop(NameObject("/Kids"), None)
    tree.pop(NameObject("/Limits"), None)
    tree[NameObject("/Names")] = names
    return names


class _FontFileEncoding(NamedTuple):
    """The encoding pypdf._cmap derived from an embedded font program. See #4156."""
    digest: bytes  # SHA-256 digest of the decoded font data the encoding was derived from
    embedded_font_encoding: dict[int, str]


class StreamObject(DictionaryObject):
    _font_file_encoding: _FontFileEncoding | None = None
    """
    The encoding pypdf._cmap derived from this stream as an embedded font program. Parsing a font program
    with fontTools is expensive, and the same program is reached from every font resource and page
    referencing it. See #4156.
    """

    _accept_filter_abbreviations = False

    def __init__(self) -> None:
        self._data: bytes = b""
        self.decoded_self: DecodedStreamObject | None = None

    def replicate(
        self,
        pdf_dest: PdfWriterProtocol,
    ) -> "StreamObject":
        d__ = cast(
            "StreamObject",
            self._reference_clone(self.__class__(), pdf_dest, False),
        )
        d__._data = self._data
        d__._accept_filter_abbreviations = self._accept_filter_abbreviations
        try:
            decoded_self = self.decoded_self
            if decoded_self is None:
                self.decoded_self = None
            else:
                self.decoded_self = cast(
                    "DecodedStreamObject", decoded_self.replicate(pdf_dest)
                )
        except MemoryError:  # pragma: no cover  # TODO: BLE001
            raise
        except Exception:
            pass
        for k, v in self.items():
            d__[k.replicate(pdf_dest)] = (
                v.replicate(pdf_dest) if hasattr(v, "replicate") else v
            )
        return d__

    def _clone(
        self,
        src: DictionaryObject,
        pdf_dest: PdfWriterProtocol,
        force_duplicate: bool,
        ignore_fields: Sequence[str | int] | None,
        visited: set[tuple[int, int]],
    ) -> None:
        """
        Update the object from src.

        Args:
            src:
            pdf_dest:
            force_duplicate:
            ignore_fields:

        """
        self._data = cast("StreamObject", src)._data
        self._accept_filter_abbreviations = cast("StreamObject", src)._accept_filter_abbreviations
        try:
            decoded_self = cast("StreamObject", src).decoded_self
            if decoded_self is None:
                self.decoded_self = None
            else:
                self.decoded_self = cast(
                    "DecodedStreamObject",
                    decoded_self.clone(pdf_dest, force_duplicate, ignore_fields),
                )
        except MemoryError:  # pragma: no cover  # TODO: BLE001
            raise
        except Exception:
            pass
        super()._clone(src, pdf_dest, force_duplicate, ignore_fields, visited)

    def hash_bin(self) -> int:
        """
        Used to detect modified object.

        Returns:
            Hash considering type and value.

        """
        # Use _data to prevent errors on non-decoded streams.
        return hash((super().hash_bin(), self._data))

    def get_data(self) -> bytes:
        return self._data

    def set_data(self, data: bytes) -> None:
        self._data = data

    def hash_value_data(self) -> bytes:
        data = super().hash_value_data()
        data += self.get_data()
        return data

    def write_to_stream(self, stream: StreamType) -> None:
        self[NameObject(StreamAttributes.LENGTH)] = NumberObject(len(self._data))
        DictionaryObject.write_to_stream(self, stream)
        del self[StreamAttributes.LENGTH]
        stream.write(b"\nstream\n")
        stream.write(self._data)
        stream.write(b"\nendstream")

    @staticmethod
    def initialize_from_dictionary(
        data: dict[str, Any]
    ) -> Union["EncodedStreamObject", "DecodedStreamObject"]:
        retval: EncodedStreamObject | DecodedStreamObject
        if StreamAttributes.FILTER in data:
            retval = EncodedStreamObject()
        else:
            retval = DecodedStreamObject()
        retval._data = data["__streamdata__"]
        del data["__streamdata__"]
        if StreamAttributes.LENGTH in data:
            del data[StreamAttributes.LENGTH]
        retval.update(data)
        return retval

    def flate_encode(self, level: int = -1) -> "EncodedStreamObject":
        from ..filters import FlateDecode  # noqa: PLC0415

        if StreamAttributes.FILTER in self:
            f = self[StreamAttributes.FILTER]
            if isinstance(f, ArrayObject):
                f = ArrayObject([NameObject(FilterTypes.FLATE_DECODE), *f])
                try:
                    params = ArrayObject(
                        [NullObject(), *self.get(StreamAttributes.DECODE_PARMS, ArrayObject())]
                    )
                except TypeError:
                    # case of error where the * operator is not working (not an array
                    params = ArrayObject(
                        [NullObject(), self.get(StreamAttributes.DECODE_PARMS, ArrayObject())]
                    )
            else:
                f = ArrayObject([NameObject(FilterTypes.FLATE_DECODE), f])
                params = ArrayObject(
                    [NullObject(), self.get(StreamAttributes.DECODE_PARMS, NullObject())]
                )
        else:
            f = NameObject(FilterTypes.FLATE_DECODE)
            params = None
        retval = EncodedStreamObject()
        retval.update(self)
        retval[NameObject(StreamAttributes.FILTER)] = f
        if params is not None:
            retval[NameObject(StreamAttributes.DECODE_PARMS)] = params
        retval._data = FlateDecode.encode(self._data, level)
        retval._accept_filter_abbreviations = self._accept_filter_abbreviations
        return retval

    def decode_as_image(self, pillow_parameters: dict[str, Any] | None = None) -> Any:
        """
        Try to decode the stream object as an image

        Args:
            pillow_parameters: parameters provided to Pillow Image.save() method,
                cf. <https://pillow.readthedocs.io/en/stable/reference/Image.html#PIL.Image.Image.save>

        Returns:
            a PIL image if proper decoding has been found
        Raises:
            Exception: Errors during decoding will be reported.
                It is recommended to catch exceptions to prevent
                stops in your program.

        """
        from ._image_xobject import _xobj_to_image  # noqa: PLC0415

        if self.get("/Subtype", "") != "/Image":
            try:
                logger_warning(  # pragma: no cover
                    "%(indirect_reference)s does not seem to be an Image",
                    source=__name__,
                    indirect_reference=self.indirect_reference,
                )
            except AttributeError:
                logger_warning(  # pragma: no cover
                    "%(obj)r object does not seem to be an Image",
                    source=__name__,
                    obj=self,
                )
        extension, _, img = _xobj_to_image(self, pillow_parameters)
        if extension is None:
            return None  # pragma: no cover
        return img


class DecodedStreamObject(StreamObject):
    pass


class EncodedStreamObject(StreamObject):
    def __init__(self) -> None:
        self.decoded_self: DecodedStreamObject | None = None

    def hash_value_data(self) -> bytes:
        # Hash the encoded bytes instead of the decoded data: decoding is slow,
        # it keeps a decoded copy of every stream in memory, and it fails for
        # streams that cannot be decoded.
        #
        # Streams with equal dictionaries and equal encoded bytes still get the
        # same hash, so PdfWriter.compress_identical_objects() merges them.
        # Streams whose decoded data is equal but whose encoded bytes differ,
        # for example the same data compressed with two zlib levels, now get
        # different hashes and are no longer merged. The output stays correct;
        # it is only not as small as it could be. If users want maximum
        # compression at the cost of execution time, a parameter such as
        # compare_decoded_streams of compress_identical_objects() could add
        # back the comparison of the decoded data.
        return DictionaryObject.hash_value_data(self) + self._data

    # This overrides the parent method
    def get_data(self) -> bytes:
        from ..filters import _expand_filter_abbreviations, decode_stream_data  # noqa: PLC0415

        if self.decoded_self is not None:
            # Cached version of decoded object
            return self.decoded_self.get_data()

        # Create decoded object
        decoded = DecodedStreamObject()
        source = _expand_filter_abbreviations(self) if self._accept_filter_abbreviations else self
        decoded.set_data(decode_stream_data(source))
        for key, value in self.items():
            if key not in (StreamAttributes.LENGTH, StreamAttributes.FILTER, StreamAttributes.DECODE_PARMS):
                decoded[key] = value
        self.decoded_self = decoded
        return decoded.get_data()

    # This overrides the parent method:
    def set_data(self, data: bytes) -> None:
        from ..filters import FlateDecode  # noqa: PLC0415

        if self.get(StreamAttributes.FILTER, "") in (FilterTypes.FLATE_DECODE, [FilterTypes.FLATE_DECODE]):
            if not isinstance(data, bytes):
                raise TypeError("Data must be bytes")
            if self.decoded_self is None:
                self.get_data()  # to create self.decoded_self
            assert self.decoded_self is not None, "mypy"
            self.decoded_self.set_data(data)
            super().set_data(FlateDecode.encode(data))
        else:
            raise PdfReadError(
                "Streams encoded with a filter different from FlateDecode are not supported"
            )


CONTENT_STREAM_ARRAY_MAX_LENGTH = 10_000


class ContentStream(DecodedStreamObject):
    """
    In order to be fast, this data structure can contain either:

    * raw data in ._data
    * parsed stream operations in ._operations.

    At any time, ContentStream object can either have both of those fields defined,
    or one field defined and the other set to None.

    These fields are "rebuilt" lazily, when accessed:

    * when .get_data() is called, if ._data is None, it is rebuilt from ._operations.
    * when .operations is called, if ._operations is None, it is rebuilt from ._data.

    Conversely, these fields can be invalidated:

    * when .set_data() is called, ._operations is set to None.
    * when .operations is set, ._data is set to None.
    """
    _OPERATOR_LENGTH_LIMIT = 128

    def __init__(
        self,
        stream: Any,
        pdf: Any,
        forced_encoding: str | list[str] | dict[int, str] | None = None,
    ) -> None:
        self.pdf = pdf
        self._operations: list[tuple[Any, bytes]] = []

        # stream may be a StreamObject or an ArrayObject containing
        # StreamObjects to be concatenated together.
        if stream is None:
            super().set_data(b"")
        else:
            stream = stream.get_object()
            if isinstance(stream, ArrayObject):
                from pypdf._configuration import get_configuration  # noqa: PLC0415
                configuration = get_configuration()

                if (stream_length := len(stream)) > CONTENT_STREAM_ARRAY_MAX_LENGTH:
                    raise LimitReachedError(
                        f"Array-based stream has {stream_length} > {CONTENT_STREAM_ARRAY_MAX_LENGTH} elements."
                    )
                data = bytearray()
                length = 0
                for s in stream:
                    s_resolved = s.get_object()
                    if isinstance(s_resolved, NullObject):
                        continue
                    if not isinstance(s_resolved, StreamObject):
                        # No need to emit an exception here for now - the PDF structure
                        # seems to already be broken beforehand in these cases.
                        logger_warning(
                            "Expected StreamObject, got %(type_name)s instead. Data might be wrong.",
                            source=__name__,
                            type_name=type(s_resolved).__name__,
                        )
                    else:
                        new_data = s_resolved.get_data()
                        length += len(new_data)
                        if length > configuration.array_based_stream_maximum_output_length:
                            raise LimitReachedError(
                                f"Array-based stream has at least {length} > "
                                f"{configuration.array_based_stream_maximum_output_length} output bytes."
                            )
                        data += new_data
                    if len(data) == 0 or data[-1:] != b"\n":
                        # There should be no direct need to check for a change of one byte.
                        length += 1
                        data += b"\n"
                super().set_data(bytes(data))
            else:
                stream_data = stream.get_data()
                assert stream_data is not None
                super().set_data(stream_data)
        self.forced_encoding = forced_encoding

    def replicate(
        self,
        pdf_dest: PdfWriterProtocol,
    ) -> "ContentStream":
        d__ = cast(
            "ContentStream",
            self._reference_clone(self.__class__(None, None), pdf_dest, False),
        )
        d__._data = self._data
        try:
            decoded_self = self.decoded_self
            if decoded_self is None:
                self.decoded_self = None
            else:
                self.decoded_self = cast(
                    "DecodedStreamObject", decoded_self.replicate(pdf_dest)
                )
        except MemoryError:  # pragma: no cover  # TODO: BLE001
            raise
        except Exception:
            pass
        for k, v in self.items():
            d__[k.replicate(pdf_dest)] = (
                v.replicate(pdf_dest) if hasattr(v, "replicate") else v
            )
        d__.pdf = pdf_dest
        d__._operations = list(self._operations)
        d__.forced_encoding = self.forced_encoding
        return d__

    def clone(
        self,
        pdf_dest: Any,
        force_duplicate: bool = False,
        ignore_fields: Sequence[str | int] | None = (),
    ) -> "ContentStream":
        """
        Clone object into pdf_dest.

        Args:
            pdf_dest:
            force_duplicate:
            ignore_fields:

        Returns:
            The cloned ContentStream

        """
        try:
            if self.indirect_reference.pdf == pdf_dest and not force_duplicate:  # type: ignore[union-attr]
                return self
        except MemoryError:  # pragma: no cover  # TODO: BLE001
            raise
        except Exception:
            pass

        visited: set[tuple[int, int]] = set()
        d__ = cast(
            "ContentStream",
            self._reference_clone(
                self.__class__(None, None), pdf_dest, force_duplicate
            ),
        )
        if ignore_fields is None:
            ignore_fields = []
        d__._clone(self, pdf_dest, force_duplicate, ignore_fields, visited)
        return d__

    def _clone(
        self,
        src: DictionaryObject,
        pdf_dest: PdfWriterProtocol,
        force_duplicate: bool,
        ignore_fields: Sequence[str | int] | None,
        visited: set[tuple[int, int]],
    ) -> None:
        """
        Update the object from src.

        Args:
            src:
            pdf_dest:
            force_duplicate:
            ignore_fields:

        """
        src_cs = cast("ContentStream", src)
        super().set_data(src_cs._data)
        self.pdf = pdf_dest
        self._operations = list(src_cs._operations)
        self.forced_encoding = src_cs.forced_encoding
        # no need to call DictionaryObjection or anything
        # like super(DictionaryObject,self)._clone(src, pdf_dest, force_duplicate, ignore_fields, visited)

    @staticmethod
    def _check_limits(
            *,
            remaining_elements: int | None = None,
            parsing_budget: StreamParsingBudget,
            token_decrement: int
    ) -> int | None:
        if remaining_elements is not None:
            remaining_elements -= 1
            if remaining_elements < 0:
                raise LimitReachedError("Reached maximum number of tokens.")
        parsing_budget.remaining_budget -= token_decrement
        if parsing_budget.remaining_budget < 0:
            raise LimitReachedError("Reached maximum number of tokens per stream.")
        return remaining_elements

    def _parse_content_stream(self, stream: StreamType) -> None:
        # 7.8.2 Content Streams
        stream.seek(0, 0)
        data = stream.read()
        position = 0
        operands: list[int | str | PdfObject] = []
        parsing_budget = StreamParsingBudget(remaining_budget=get_configuration().stream_parsing_work_maximum_count)
        while True:
            match = _CONTENT_STREAM_SIMPLE_TOKEN.match(data, position)
            if match is not None:
                self._check_limits(parsing_budget=parsing_budget, token_decrement=1)
                position = match.end()
                float_value, int_value, name, operator = match.groups()
                if operator is not None:
                    self._operations.append((operands, operator))
                    operands = []
                # Only valid numbers are matched, thus skip the error handling
                # of the constructors, which is costly for millions of numbers.
                elif float_value is not None:
                    operands.append(float.__new__(FloatObject, float_value))
                elif int_value is not None:
                    operands.append(int.__new__(NumberObject, int_value))
                else:
                    operands.append(NameObject(name.decode()))
                continue

            stream.seek(position, 0)
            peek = read_non_whitespace(stream)
            if peek in (b"", 0):
                break
            stream.seek(-1, 1)
            if peek.isalpha() or peek in (b"'", b'"'):
                operator = read_until_regex(
                    stream=stream, regex=NameObject.delimiter_pattern, length=self._OPERATOR_LENGTH_LIMIT
                )
                if operator == b"BI":
                    # begin inline image - a completely different parsing
                    # mechanism is required, of course... thanks buddy...
                    if operands:
                        raise PdfReadError(
                            "Inline image operator BI must not be preceded by operands."
                        )
                    self._check_limits(parsing_budget=parsing_budget, token_decrement=2)

                    from ._image_inline import read_inline_image  # noqa: PLC0415
                    ii = read_inline_image(content_stream=self, stream=stream, parsing_budget=parsing_budget)
                    self._operations.append((ii, b"INLINE IMAGE"))
                else:
                    self._check_limits(parsing_budget=parsing_budget, token_decrement=1)
                    self._operations.append((operands, operator))
                    operands = []
            elif peek == b"%":
                # If we encounter a comment in the content stream, we have to
                # handle it here. Typically, read_object will handle
                # encountering a comment -- but read_object assumes that
                # following the comment must be the object we're trying to
                # read. In this case, it could be an operator instead.
                while peek not in (b"\r", b"\n", b""):
                    peek = stream.read(1)
            else:
                self._check_limits(parsing_budget=parsing_budget, token_decrement=1)
                operands.append(read_object(stream, None, self.forced_encoding, parsing_budget=parsing_budget))
            position = stream.tell()

    # This overrides the parent method
    def get_data(self) -> bytes:
        if not self._data:
            new_data = BytesIO()
            for operands, operator in self._operations:
                if operator == b"INLINE IMAGE":
                    new_data.write(b"BI")
                    dict_text = BytesIO()
                    operands["settings"].write_to_stream(dict_text)
                    new_data.write(dict_text.getvalue()[2:-2])
                    new_data.write(b"ID ")
                    new_data.write(operands["data"])
                    new_data.write(b"EI")
                else:
                    for op in operands:
                        op.write_to_stream(new_data)
                        new_data.write(b" ")
                    new_data.write(operator)
                new_data.write(b"\n")
            self._data = new_data.getvalue()
        return self._data

    # This overrides the parent method
    def set_data(self, data: bytes) -> None:
        super().set_data(data)
        self._operations = []

    @property
    def operations(self) -> list[tuple[Any, bytes]]:
        if not self._operations and self._data:
            self._parse_content_stream(BytesIO(self._data))
            self._data = b""
        return self._operations

    @operations.setter
    def operations(self, operations: list[tuple[Any, bytes]]) -> None:
        self._operations = operations
        self._data = b""

    def isolate_graphics_state(self) -> None:
        if self._operations:
            self._operations.insert(0, ([], b"q"))
            self._operations.append(([], b"Q"))
        elif self._data:
            self._data = b"q\n" + self._data + b"\nQ\n"

    # This overrides the parent method
    def write_to_stream(
        self, stream: StreamType, encryption_key: str | bytes | None = None
    ) -> None:
        """
        Write the content stream to the stream.

        Args:
            stream: The stream to write to.
            encryption_key: Ignored. The writer encrypts the objects before it
                writes them.

        .. deprecated:: 7.2.0
            The ``encryption_key`` parameter is deprecated and will be removed
            in pypdf 8.0.0. It has no effect.

        """
        if encryption_key is not None:
            deprecate_no_replacement("The encryption_key parameter of ContentStream.write_to_stream()", "8.0.0")
        if not self._data and self._operations:
            self.get_data()  # this ensures ._data is rebuilt
        super().write_to_stream(stream)


# Bound comment scanning without consuming Python recursion depth.
_MAX_LEADING_COMMENTS = 1000


def read_object(  # noqa: PLR0911
    stream: StreamType,
    pdf: PdfReaderProtocol | None,
    forced_encoding: str | list[str] | dict[int, str] | None = None,
    *,
    parsing_budget: StreamParsingBudget | None = None,
) -> PdfObject:
    """
    Read the next object from the stream.

    Args:
        stream: The stream to read from.
        pdf: The corresponding PDF file.
        forced_encoding: The encoding to enforce, if any.
        parsing_budget: The allowed parsing budget, optional. If set, only applies to dictionaries,
            arrays and content streams.

    Returns:
        The parsed object.
    """
    tok = stream.read(1)
    stream.seek(-1, 1)  # reset to start
    if tok == b"%":
        # Skip consecutive comments in a loop instead of recursing per comment.
        skip_over_comments(stream, limit=_MAX_LEADING_COMMENTS)
        tok = stream.read(1)
        stream.seek(-1, 1)  # reset to start
    if tok == b"/":
        return NameObject.read_from_stream(stream, pdf)
    if tok == b"<":
        # hexadecimal string OR dictionary
        peek = stream.read(2)
        stream.seek(-2, 1)  # reset to start
        if peek == b"<<":
            return DictionaryObject.read_from_stream(stream, pdf, forced_encoding, parsing_budget=parsing_budget)
        return read_hex_string_from_stream(stream, forced_encoding)
    if tok == b"[":
        return ArrayObject.read_from_stream(stream, pdf, forced_encoding, parsing_budget=parsing_budget)
    if tok in (b"t", b"f"):
        return BooleanObject.read_from_stream(stream)
    if tok == b"(":
        return read_string_from_stream(stream, forced_encoding)
    if tok == b"e" and stream.read(6) == b"endobj":
        return NullObject()
    if tok == b"n":
        return NullObject.read_from_stream(stream)
    if tok in b"0123456789+-.":
        # number object OR indirect reference
        peek = stream.read(20)
        match = IndirectPattern.match(peek)
        if match is not None:
            assert pdf is not None, "mypy"
            # Continue after the "R", the match includes the character following it
            stream.seek(match.end() - 1 - len(peek), 1)
            # The object number includes an optional sign
            return IndirectObject(int(peek[: match.end(1)]), int(match[2]), pdf)
        number_end = NumberObject.NumberPattern.search(peek)
        if number_end is not None:
            # The whole number is in the peek, there is no need to read it again
            num = peek[: number_end.start()]
            stream.seek(len(num) - len(peek), 1)
            if b"." in num:
                return FloatObject(num)
            return NumberObject(num)
        stream.seek(-len(peek), 1)  # reset to start
        return NumberObject.read_from_stream(stream)
    pos = stream.tell()
    stream.seek(-20, 1)
    stream_extract = stream.read(80)
    stream.seek(pos)
    read_until_whitespace(stream)
    raise PdfReadError(
        f"Invalid Elementary Object starting with {tok!r} @{pos}: {stream_extract!r}"
    )


class Field(TreeObject):
    """
    A class representing a field dictionary.

    This class is accessed through
    :meth:`get_fields()<pypdf.PdfReader.get_fields>`
    """

    def __init__(self, data: DictionaryObject) -> None:
        DictionaryObject.__init__(self)
        field_attributes = (
            FieldDictionaryAttributes.attributes()
            + CheckboxRadioButtonAttributes.attributes()
        )
        self.indirect_reference = data.indirect_reference
        for attr in field_attributes:
            with contextlib.suppress(KeyError):
                self[NameObject(attr)] = data[attr]
        if isinstance(self.get("/V"), EncodedStreamObject):
            value = cast(EncodedStreamObject, self[NameObject("/V")]).get_data()
            self[NameObject("/V")] = TextStringObject(value.decode())

    # TABLE 8.69 Entries common to all field dictionaries
    @property
    def field_type(self) -> NameObject | None:
        """Read-only property accessing the type of this field."""
        return self.get(FieldDictionaryAttributes.FT)

    @property
    def parent(self) -> DictionaryObject | None:
        """Read-only property accessing the parent of this field."""
        return self.get(FieldDictionaryAttributes.Parent)

    @property
    def kids(self) -> Optional["ArrayObject"]:
        """Read-only property accessing the kids of this field."""
        return self.get(FieldDictionaryAttributes.Kids)

    @property
    def name(self) -> str | None:
        """Read-only property accessing the name of this field."""
        return self.get(FieldDictionaryAttributes.T)

    @property
    def alternate_name(self) -> str | None:
        """Read-only property accessing the alternate name of this field."""
        return self.get(FieldDictionaryAttributes.TU)

    @property
    def mapping_name(self) -> str | None:
        """
        Read-only property accessing the mapping name of this field.

        This name is used by pypdf as a key in the dictionary returned by
        :meth:`get_fields()<pypdf.PdfReader.get_fields>`
        """
        return self.get(FieldDictionaryAttributes.TM)

    @property
    def flags(self) -> int | None:
        """
        Read-only property accessing the field flags, specifying various
        characteristics of the field (see Table 8.70 of the PDF 1.7 reference).
        """
        return self.get(FieldDictionaryAttributes.Ff)

    @property
    def value(self) -> Any | None:
        """
        Read-only property accessing the value of this field.

        Format varies based on field type.
        """
        return self.get(FieldDictionaryAttributes.V)

    @property
    def default_value(self) -> Any | None:
        """Read-only property accessing the default value of this field."""
        return self.get(FieldDictionaryAttributes.DV)

    @property
    def additional_actions(self) -> DictionaryObject | None:
        """
        Read-only property accessing the additional actions dictionary.

        This dictionary defines the field's behavior in response to trigger
        events. See Section 8.5.2 of the PDF 1.7 reference.
        """
        return self.get(FieldDictionaryAttributes.AA)


class Destination(TreeObject):
    """
    A class representing a destination within a PDF file.

    See section 12.3.2 of the PDF 2.0 reference.

    Args:
        title: Title of this destination.
        page: The page of this destination: an
            :class:`IndirectObject<pypdf.generic.IndirectObject>` referring to the
            page object, or a page number in a remote or embedded go-to action
            (ISO 32000-2:2020, 12.3.2.2). A page dictionary is valid in neither
            case, so a page object is replaced by its indirect reference, and a
            dictionary without one by null.
        fit: How the destination is displayed.

    Raises:
        PdfReadError: If destination type is invalid.

    """

    node: DictionaryObject | None = None  # node provide access to the original Object

    def remove_from_tree(self) -> None:
        """
        Remove the outline item this destination was built from.

        `reader.outline` and `writer.outline` yield detached copies rather than
        the nodes themselves, so the copy never has a `/Parent` and removing it
        would be a no-op. `node` is the dictionary in the document.
        """
        if self.node is None:
            super().remove_from_tree()
        elif "/Parent" not in self.node:
            raise ValueError("Removed child does not appear to be a tree item")
        else:
            TreeObject.remove_child(
                cast("TreeObject", self.node["/Parent"]), self.node
            )

    def __init__(
        self,
        title: str | bytes,
        page: NumberObject | IndirectObject | NullObject | DictionaryObject,
        fit: Fit,
    ) -> None:
        self._filtered_children: list[Any] = []  # used in PdfWriter

        typ = fit.fit_type
        args = fit.fit_args

        if isinstance(page, DictionaryObject):
            page = self._get_page_reference(title, page)

        DictionaryObject.__init__(self)
        self[NameObject("/Title")] = TextStringObject(title)
        self[NameObject("/Page")] = page
        self[NameObject("/Type")] = typ

        # from table 8.2 of the PDF 1.7 reference.
        if typ == "/XYZ":
            if len(args) < 1:  # left is missing : should never occur
                args.append(NumberObject(0.0))
            if len(args) < 2:  # top is missing
                args.append(NumberObject(0.0))
            if len(args) < 3:  # zoom is missing
                args.append(NumberObject(0.0))
            # surplus arguments are ignored rather than failing the unpacking
            (
                self[NameObject(TypArguments.LEFT)],
                self[NameObject(TypArguments.TOP)],
                self[NameObject("/Zoom")],
            ) = args[:3]
        elif len(args) == 0:
            pass
        elif typ == TypFitArguments.FIT_R:
            if len(args) == 4:  # a wrong number of arguments degrades to null
                (
                    self[NameObject(TypArguments.LEFT)],
                    self[NameObject(TypArguments.BOTTOM)],
                    self[NameObject(TypArguments.RIGHT)],
                    self[NameObject(TypArguments.TOP)],
                ) = args
            else:
                (
                    self[NameObject(TypArguments.LEFT)],
                    self[NameObject(TypArguments.BOTTOM)],
                    self[NameObject(TypArguments.RIGHT)],
                    self[NameObject(TypArguments.TOP)],
                ) = (NullObject(), NullObject(), NullObject(), NullObject())
        elif typ in [TypFitArguments.FIT_H, TypFitArguments.FIT_BH]:
            try:  # Prefer to be more robust not only to null parameters
                (self[NameObject(TypArguments.TOP)],) = args
            except MemoryError:  # pragma: no cover  # TODO: BLE001
                raise
            except Exception:
                (self[NameObject(TypArguments.TOP)],) = (NullObject(),)
        elif typ in [TypFitArguments.FIT_V, TypFitArguments.FIT_BV]:
            try:  # Prefer to be more robust not only to null parameters
                (self[NameObject(TypArguments.LEFT)],) = args
            except MemoryError:  # pragma: no cover  # TODO: BLE001
                raise
            except Exception:
                (self[NameObject(TypArguments.LEFT)],) = (NullObject(),)
        elif typ in [TypFitArguments.FIT, TypFitArguments.FIT_B]:
            pass
        else:
            raise PdfReadError(f"Unknown Destination Type: {typ!r}")

    @staticmethod
    def _get_page_reference(title: str | bytes, page: DictionaryObject) -> IndirectObject | NullObject:
        """Return the indirect reference of a page dictionary, or null if it has none."""
        reference: IndirectObject | None = getattr(page, "indirect_reference", None)
        if reference is not None:
            return reference
        logger_warning(
            "The page of destination %(title)r is not an indirect object; the destination points to null",
            source=__name__,
            title=title,
        )
        return NullObject()

    @property
    def dest_array(self) -> "ArrayObject":
        return ArrayObject(
            [self.raw_get("/Page"), self["/Type"]]
            + [
                self[x]
                for x in ["/Left", "/Bottom", "/Right", "/Top", "/Zoom"]
                if x in self
            ]
        )

    def write_to_stream(self, stream: StreamType) -> None:
        stream.write(b"<<\n")
        key = NameObject("/D")
        key.write_to_stream(stream)
        stream.write(b" ")
        value = self.dest_array
        value.write_to_stream(stream)

        key = NameObject("/S")
        key.write_to_stream(stream)
        stream.write(b" ")
        value_s = NameObject("/GoTo")
        value_s.write_to_stream(stream)

        stream.write(b"\n")
        stream.write(b">>")

    @property
    def title(self) -> str | None:
        """Read-only property accessing the destination title."""
        return self.get("/Title")

    @property
    def page(self) -> NumberObject | IndirectObject | NullObject | None:
        """
        Read-only property accessing the page of the destination.

        This is what the destination array holds first: usually the indirect
        reference to the page object; a page number in a remote or embedded
        go-to action, or for a page that is added to a writer later; or
        NullObject if the destination has no valid page.
        """
        return self.get("/Page")

    @property
    def typ(self) -> str | None:
        """Read-only property accessing the destination type."""
        return self.get("/Type")

    @property
    def zoom(self) -> int | None:
        """Read-only property accessing the zoom factor."""
        return self.get("/Zoom", None)

    @property
    def left(self) -> FloatObject | None:
        """Read-only property accessing the left horizontal coordinate."""
        return self.get("/Left", None)

    @property
    def right(self) -> FloatObject | None:
        """Read-only property accessing the right horizontal coordinate."""
        return self.get("/Right", None)

    @property
    def top(self) -> FloatObject | None:
        """Read-only property accessing the top vertical coordinate."""
        return self.get("/Top", None)

    @property
    def bottom(self) -> FloatObject | None:
        """Read-only property accessing the bottom vertical coordinate."""
        return self.get("/Bottom", None)

    @property
    def color(self) -> Optional["ArrayObject"]:
        """Read-only property accessing the color in (R, G, B) with values 0.0-1.0."""
        return cast(
            "ArrayObject",
            self.get("/C", ArrayObject([FloatObject(0), FloatObject(0), FloatObject(0)])),
        )

    @property
    def font_format(self) -> OutlineFontFlag | None:
        """
        Read-only property accessing the font type.

        1=italic, 2=bold, 3=both
        """
        return OutlineFontFlag(self.get("/F", 0))

    @property
    def outline_count(self) -> int | None:
        """
        Read-only property accessing the outline count.

        positive = expanded
        negative = collapsed
        absolute value = number of visible descendants at all levels
        """
        return self.get("/Count", None)
