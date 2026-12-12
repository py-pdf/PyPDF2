import re
from binascii import Error as BinasciiError
from binascii import unhexlify
from functools import partial
from hashlib import sha256
from io import BytesIO
from typing import TYPE_CHECKING, Any, Union, cast

from ._codecs import adobe_glyphs, charset_encoding
from ._utils import logger_error, logger_warning
from .constants import FontFlags
from .errors import LimitReachedError, PdfReadError
from .generic import (
    ArrayObject,
    DecodedStreamObject,
    DictionaryObject,
    PdfObject,
    StreamObject,
    is_null_or_none,
)
from .generic._data_structures import _FontFileEncoding

if TYPE_CHECKING:
    from fontTools.ttLib import TTFont
    from fontTools.ttLib.tables.DefaultTable import DefaultTable

    from .generic._font import FontDescriptor


MAC_OS_STANDARD_GLYPH_ORDER_LENGTH = 258


_predefined_cmap: dict[str, str] = {
    "/Identity-H": "utf-16-be",
    "/Identity-V": "utf-16-be",
    "/GB-EUC-H": "gbk",
    "/GB-EUC-V": "gbk",
    "/GBpc-EUC-H": "gb2312",
    "/GBpc-EUC-V": "gb2312",
    "/GBK-EUC-H": "gbk",
    "/GBK-EUC-V": "gbk",
    "/GBK2K-H": "gb18030",
    "/GBK2K-V": "gb18030",
    "/ETen-B5-H": "cp950",
    "/ETen-B5-V": "cp950",
    "/ETenms-B5-H": "cp950",
    "/ETenms-B5-V": "cp950",
    # Unicode-based CMaps: character codes are UTF-16BE, see
    # ISO 32000-2:2020, 9.7.5.2, Note 1 and Table 116.
    # (UniGB covers the GB18030-2000 character set but is not GB18030-encoded.)
    "/UniCNS-UTF16-H": "utf-16-be",
    "/UniCNS-UTF16-V": "utf-16-be",
    "/UniGB-UTF16-H": "utf-16-be",
    "/UniGB-UTF16-V": "utf-16-be",
    # Japanese CMaps (PDF Reference 1.7, Appendix H)
    "/90ms-RKSJ-H": "cp932",  # Shift-JIS (JIS X 0208-1990), horizontal
    "/90ms-RKSJ-V": "cp932",  # Shift-JIS (JIS X 0208-1990), vertical
    "/UniJIS-UTF16-H": "utf-16-be",  # Unicode UTF-16BE -> JIS, horizontal
    "/UniJIS-UTF16-V": "utf-16-be",  # Unicode UTF-16BE -> JIS, vertical
    # UCS2 in code
}


def get_encoding(
    ft: DictionaryObject, sub_type: str, font_descriptor: "FontDescriptor"
) -> tuple[str | dict[int, str], dict[Any, Any]]:
    encoding = _parse_encoding(ft, sub_type, font_descriptor)
    map_dict, int_entry = _parse_to_unicode(ft)

    # Apply rule from PDF ref 1.7 §5.9.1, 1st bullet:
    #   if cmap not empty encoding should be discarded
    #   (here transformed into identity for those characters)
    # If encoding is a string, it is expected to be an identity translation.
    if isinstance(encoding, dict):
        for x in int_entry:
            if x <= 255:
                encoding[x] = chr(x)

    return encoding, map_dict


def _parse_encoding(
    ft: DictionaryObject, sub_type: str, font_descriptor: "FontDescriptor"
) -> str | dict[int, str]:
    encoding: str | list[str] | dict[int, str] = []
    embedded_font_encoding: dict[int, str] = {}

    enc: PdfObject | None = None
    if "/Encoding" in ft:
        enc = ft["/Encoding"]  # Returns one of NameObject, DictionaryObject, or NullObject

    has_no_encoding = is_null_or_none(enc)
    has_no_base_encoding = isinstance(enc, DictionaryObject) and "/BaseEncoding" not in enc
    is_symbolic_truetype_font = (
        (font_descriptor.flags & FontFlags.SYMBOLIC) == FontFlags.SYMBOLIC
        and sub_type == "TrueType"
    )

    # For embedded simple fonts, parse the font programme as a basis, but only when encoding is not defined
    # or when base encoding is absent from an encoding dictionary.
    if ((has_no_encoding or has_no_base_encoding) and sub_type == "Type1") or is_symbolic_truetype_font:
        embedded_font_encoding = _parse_encoding_from_embedded_font(ft, sub_type, font_descriptor)

    # When ft["/Encoding"] is absent or cannot be used, use StandardEncoding as a basis, and add
    # what the embedded font file encoding says, if present. See Table 114, PDF Reference 1.7 / 2.0
    if has_no_encoding or (has_no_base_encoding and "/Differences" not in cast(DictionaryObject, enc)):
        if "/BaseFont" in ft and cast(str, ft["/BaseFont"]) in charset_encoding:
            # This will match Symbol and ZapfDingBats
            encoding = dict(
                zip(range(256), charset_encoding[cast(str, ft["/BaseFont"])], strict=True)
            )
        elif not is_symbolic_truetype_font:
            # Set StandardEncoding as fallback option.
            encoding = dict(
                zip(range(256), charset_encoding["/StandardEncoding"], strict=True)
            )
        else:
            encoding = {}
        # Overwrite the standard encoding with the encoding information from the embedded font file.
        _correct_encoding(embedded_font_encoding, encoding)
        return encoding

    if isinstance(enc, str):
        try:
            # already done : enc = NameObject.unnumber(enc.encode()).decode()
            # for #xx decoding
            if enc in charset_encoding:
                encoding = charset_encoding[enc].copy()
            elif enc in _predefined_cmap:
                encoding = _predefined_cmap[enc]
            elif "-UCS2-" in enc:
                encoding = "utf-16-be"
            else:
                raise KeyError("not found")
        except KeyError:
            encoding = (
                "utf-16-be" if ft.get("/Subtype", "") == "/Type0" else charset_encoding["/StandardEncoding"].copy()
            )
            logger_error(
                "Advanced encoding %(encoding)s not implemented yet, using %(new_encoding)s instead.",
                source=__name__,
                encoding=enc,
                new_encoding=encoding
            )
    elif isinstance(enc, DictionaryObject) and "/BaseEncoding" in enc:
        try:
            encoding = charset_encoding[cast(str, enc["/BaseEncoding"])].copy()
        except KeyError:
            logger_error(
                "Advanced encoding %(encoding)s not implemented yet",
                source=__name__, encoding=encoding
            )
            encoding = charset_encoding["/StandardEncoding"].copy()
    else:
        encoding = charset_encoding["/StandardEncoding"].copy()

    if isinstance(enc, DictionaryObject) and "/Differences" in enc:
        # Overwrite the standard encoding with the encoding information from the embedded font file, if applicable.
        _correct_encoding(embedded_font_encoding, encoding)

        code: int = 0
        differences = enc["/Differences"]
        if not isinstance(differences, ArrayObject):
            logger_warning(
                "Font encoding differences are not an array: %(differences)s",
                source=__name__,
                differences=differences,
            )
            differences = ArrayObject()
        for entry in differences:
            entry = entry.get_object()
            if isinstance(entry, int):
                code = entry
            elif isinstance(entry, str):
                try:
                    if code < len(encoding):
                        encoding[code] = _glyph_name_to_unicode(entry) or entry
                except MemoryError:  # pragma: no cover  # TODO: BLE001
                    raise
                except Exception:
                    encoding[code] = entry
                code += 1
            else:
                # Table 114 of the PDF 2.0 specification only allows character
                # codes and glyph names here. Anything else would end up in the
                # text and break the decoding later on.
                logger_warning(
                    "Ignoring invalid font encoding difference: %(entry)s",
                    source=__name__,
                    entry=entry,
                )
    if isinstance(encoding, list):
        encoding = dict(zip(range(256), encoding, strict=True))

    return encoding


def _parse_to_unicode(
    ft: DictionaryObject
) -> tuple[dict[Any, Any], list[int]]:
    # We store all character mappings in map_dict. In map_dict[-1] we store the byte length
    # of the character codes (or CIDs) encoded inside the ToUnicode stream.
    map_dict: dict[Any, Any] = {}
    int_entry: list[int] = []

    if "/ToUnicode" not in ft:
        return map_dict, int_entry

    process_rg: bool = False
    process_char: bool = False
    multiline_rg: (
        tuple[int, int] | None
    ) = None  # tuple = (current_char, remaining size) ; cf #1285 for example of file
    cm = prepare_cm(ft)
    for line in cm.split(b"\n"):
        process_rg, process_char, multiline_rg = process_cm_line(
            line.strip(b" \t"),
            process_rg,
            process_char,
            multiline_rg,
            map_dict,
            int_entry,
        )

    map_dict.pop(-1, None)  # Don't pass the -1 key, we only used it to temporarily store encoding length

    return map_dict, int_entry


def prepare_cm(ft: DictionaryObject) -> bytes:
    tu = ft["/ToUnicode"]
    cm: bytes
    if isinstance(tu, StreamObject):
        cm = cast(DecodedStreamObject, ft["/ToUnicode"]).get_data()
    else:  # if (tu is None) or cast(str, tu).startswith("/Identity"):
        # the full range 0000-FFFF will be processed
        cm = b"beginbfrange\n<0000> <0001> <0000>\nendbfrange"
    if isinstance(cm, str):
        cm = cm.encode()

    # Estimate the required amount of structural items to decide whether
    # the actual splitting makes sense.
    structural_items = (
        # Regular split later on.
        cm.count(b"<")
        # Replacements at the end.
        + cm.count(b"\n")
        + cm.count(b"\r")
        + cm.count(b"]")
        # Replacements at the beginning.
        + 2 * (
            cm.count(b"beginbfchar")
            + cm.count(b"endbfchar")
            + cm.count(b"beginbfrange")
            + cm.count(b"endbfrange")
            + cm.count(b"<<")
            + cm.count(b">>")
        )
    )
    _check_cmap_preparation_size(structural_items)

    # we need to prepare cm before due to missing return line in pdf printed
    # to pdf from word
    cm = (
        cm.strip()
        .replace(b"beginbfchar", b"\nbeginbfchar\n")
        .replace(b"endbfchar", b"\nendbfchar\n")
        .replace(b"beginbfrange", b"\nbeginbfrange\n")
        .replace(b"endbfrange", b"\nendbfrange\n")
        .replace(b"<<", b"\n{\n")  # text between << and >> not used but
        .replace(b">>", b"\n}\n")  # some solution to find it back
    )
    ll = cm.split(b"<")
    for i in range(len(ll)):
        j = ll[i].find(b">")
        if j >= 0:
            if j == 0:
                # string is empty: stash a placeholder here (see below)
                # see https://github.com/py-pdf/pypdf/issues/1111
                content = b"."
            else:
                content = ll[i][:j].replace(b" ", b"")
            ll[i] = content + b" " + ll[i][j + 1 :]
    cm = (
        (b" ".join(ll))
        .replace(b"[", b" [ ")
        .replace(b"]", b" ]\n ")
        .replace(b"\r", b"\n")
    )
    return cm


def process_cm_line(
    line: bytes,
    process_rg: bool,
    process_char: bool,
    multiline_rg: tuple[int, int] | None,
    map_dict: dict[Any, Any],
    int_entry: list[int],
) -> tuple[bool, bool, tuple[int, int] | None]:
    if line == b"" or line[0] == 37:  # 37 = %
        return process_rg, process_char, multiline_rg
    line = line.replace(b"\t", b" ")
    if b"beginbfrange" in line:
        process_rg = True
    elif b"endbfrange" in line:
        process_rg = False
    elif b"beginbfchar" in line:
        process_char = True
    elif b"endbfchar" in line:
        process_char = False
    elif process_rg:
        try:
            multiline_rg = parse_bfrange(line, map_dict, int_entry, multiline_rg)
        except (ValueError, IndexError) as error:
            logger_warning("Skipping broken line %(line)r: %(error)s", source=__name__, line=line, error=error)
    elif process_char:
        try:
            parse_bfchar(line, map_dict, int_entry)
        except ValueError as error:
            logger_warning("Skipping broken line %(line)r: %(error)s", source=__name__, line=line, error=error)
    return process_rg, process_char, multiline_rg


# Usual values should be up to 65_536.
MAPPING_DICTIONARY_SIZE_LIMIT = 100_000

# Typical /ToUnicode CMaps use 1-4 byte source codes.
# This is intentionally generous.
# The actual limit is doubled, as each byte is represented by two hex characters.
MAX_CMAP_CODE_BYTES = 8
MAX_CMAP_STRING_BYTES = 512
MAX_CMAP_CODE_BYTES_LIMIT = MAX_CMAP_CODE_BYTES * 2
MAX_CMAP_STRING_BYTES_LIMIT = MAX_CMAP_STRING_BYTES * 2

# ~2 structural tokens per mapping, plus CMap header/footer allowance.
MAX_CMAP_PREPARATION_STRUCTURAL_ITEMS = MAPPING_DICTIONARY_SIZE_LIMIT * 2 + 64


def _check_mapping_size(size: int) -> None:
    if size > MAPPING_DICTIONARY_SIZE_LIMIT:
        raise LimitReachedError(f"Maximum /ToUnicode size limit reached: {size} > {MAPPING_DICTIONARY_SIZE_LIMIT}.")


def _check_cmap_preparation_size(size: int) -> None:
    if size > MAX_CMAP_PREPARATION_STRUCTURAL_ITEMS:
        raise LimitReachedError(
            f"Maximum /ToUnicode preparation limit reached: {size} > {MAX_CMAP_PREPARATION_STRUCTURAL_ITEMS}."
        )


def _check_token_length(token: bytes, limit: int) -> None:
    token_length = len(token)
    if token_length > limit:
        description = {
            MAX_CMAP_CODE_BYTES_LIMIT: "code",
            MAX_CMAP_STRING_BYTES_LIMIT: "string",
        }.get(limit, "token")

        raise LimitReachedError(
            f"Maximum /ToUnicode {description} length exceeded: {token_length} > {limit}."
        )


def __parse_bfrange__decode(map_dict: dict[Any, Any], code: int) -> str:
    # `map_dict[-1]` is the number of bytes each source code occupies. Building
    # the bytes directly with `int.to_bytes` avoids the hex round-trip of
    # `unhexlify(b"%%0%dX" % (map_dict[-1] * 2) % code)` (format to hex, parse
    # the hex back to bytes), which is measurably cheaper for large maps.
    return code.to_bytes(map_dict[-1], "big").decode(
        "charmap" if map_dict[-1] == 1 else "utf-16-be",
        "surrogatepass",
    )


def parse_bfrange(
    line: bytes,
    map_dict: dict[Any, Any],
    int_entry: list[int],
    multiline_rg: tuple[int, int] | None,
) -> tuple[int, int] | None:
    entry_count = len(int_entry)
    _check_mapping_size(entry_count)

    # Bound tokenization to the range header, the remaining allowed
    # destinations, and one extra token to detect a mapping-limit violation.
    allowed_length = MAPPING_DICTIONARY_SIZE_LIMIT - entry_count
    max_splits = 3 + max(allowed_length, 0) + 1
    lst = line.split(maxsplit=max_splits)

    closure_found = False
    decode_utf16 = partial(bytes.decode, encoding="utf-16-be", errors="surrogatepass")
    if multiline_rg is not None:
        a = multiline_rg[0]  # a, b not in the current line
        b = multiline_rg[1]
        for sq in lst:
            if sq == b"]":
                closure_found = True
                break
            _check_token_length(sq, limit=MAX_CMAP_STRING_BYTES_LIMIT)
            entry_count += 1
            _check_mapping_size(entry_count)
            map_dict[
                __parse_bfrange__decode(map_dict=map_dict, code=a)
            ] = decode_utf16(unhexlify(sq))
            int_entry.append(a)
            a += 1
    else:
        _check_token_length(lst[0], limit=MAX_CMAP_CODE_BYTES_LIMIT)
        _check_token_length(lst[1], limit=MAX_CMAP_CODE_BYTES_LIMIT)
        a = int(lst[0], 16)
        b = int(lst[1], 16)
        if a < 0 or b < 0:
            # int(token, 16) accepts a leading "-"; negative range bounds
            # would leak an OverflowError from the to_bytes encoding below.
            raise ValueError(f"Negative bfrange source range: {lst[0]!r} {lst[1]!r}")
        nbi = max(len(lst[0]), len(lst[1]))
        map_dict[-1] = (nbi + 1) // 2
        if lst[2] == b"[":
            for sq in lst[3:]:
                if sq == b"]":
                    closure_found = True
                    break
                _check_token_length(sq, limit=MAX_CMAP_STRING_BYTES_LIMIT)
                entry_count += 1
                _check_mapping_size(entry_count)
                map_dict[
                    __parse_bfrange__decode(map_dict=map_dict, code=a)
                ] = decode_utf16(unhexlify(sq))
                int_entry.append(a)
                a += 1
        else:  # case without list
            _check_token_length(lst[2], limit=MAX_CMAP_STRING_BYTES_LIMIT)
            c = int(lst[2], 16)
            fmt2 = b"%%0%dX" % max(4, len(lst[2]))
            closure_found = True
            range_size = max(0, b - a + 1)
            _check_mapping_size(entry_count + range_size)  # This can be checked beforehand.
            while a <= b:
                destination = unhexlify(fmt2 % c)
                _check_token_length(destination, limit=MAX_CMAP_CODE_BYTES_LIMIT)
                map_dict[
                    __parse_bfrange__decode(map_dict=map_dict, code=a)
                ] = decode_utf16(destination)
                int_entry.append(a)
                a += 1
                c += 1
    return None if closure_found else (a, b)


# Match non-empty tokens using the same separator as the `parse_bfchar` split call.
_NON_SPACE_RUN = re.compile(rb"[^ ]+")


def parse_bfchar(line: bytes, map_dict: dict[Any, Any], int_entry: list[int]) -> None:
    # Estimate the number of mappings using the number of separators.
    # Only count tokens exactly when the estimate indicates that the mapping
    # size limit might be exceeded. This avoids regex scanning for normal CMaps.
    if len(int_entry) + (line.count(b" ") + 1) // 2 > MAPPING_DICTIONARY_SIZE_LIMIT:
        token_count = sum(1 for _ in _NON_SPACE_RUN.finditer(line))
        _check_mapping_size(len(int_entry) + token_count // 2)

    lst = [x for x in line.split(b" ") if x]
    lst_length = len(lst)
    if lst_length == 0:
        logger_warning("Skipping broken line %(line)r: Line is empty.", source=__name__, line=line)
        return
    if lst_length % 2:
        logger_warning("Ignoring final token of odd-length line %(line)r.", source=__name__, line=line)

    map_dict[-1] = len(lst[0]) // 2

    for index in range(0, lst_length - 1, 2):
        source = lst[index]
        destination = lst[index + 1]

        _check_token_length(source, limit=MAX_CMAP_CODE_BYTES_LIMIT)

        map_to = ""
        # placeholder (see above) means empty string
        if destination != b".":
            _check_token_length(destination, limit=MAX_CMAP_STRING_BYTES_LIMIT)
            try:
                map_to = unhexlify(destination).decode(
                    "charmap" if len(destination) < 4 else "utf-16-be", "surrogatepass"
                )  # join is here as some cases where the code was split
            except BinasciiError as exception:
                logger_warning(
                    "Got invalid hex string: %(exception)s (%(destination)r)",
                    source=__name__,
                    exception=exception,
                    destination=destination,
                )
        map_dict[
            unhexlify(source).decode(
                "charmap" if map_dict[-1] == 1 else "utf-16-be", "surrogatepass"
            )
        ] = map_to
        int_entry.append(int(source, 16))


def _correct_encoding(
    embedded_font_encoding: dict[int, str] | None,
    encoding: dict[int, str] | list[str]
) -> None:
    if not embedded_font_encoding:
        return

    for character_code, unicode_code_point in embedded_font_encoding.items():
        encoding[character_code] = unicode_code_point


def _parse_encoding_from_embedded_font(
        font_dictionary: DictionaryObject,
        sub_type: str,
        font_descriptor: "FontDescriptor"
    ) -> dict[int, str]:
    """
    Derive the encoding from an embedded font program, caching the result on its stream. See Table 126
    about embedded font file organization in the PDF specification 1.7 for details

    The encoding depends only on the decoded font data, and the same font program is reached from every
    font dictionary, resource name and page referencing its stream. Parsing a font program with fontTools is
    expensive, so each stream is parsed once and reused until its data changes, which a digest of the data
    detects (a writer may replace the font program). See #4156.
    """
    if font_descriptor.font_file is None:
        return {}

    # Detect CFF Type1 font file
    if sub_type == "Type1" and font_descriptor.font_file.get("/Subtype", None) in {"/Type1C", "/OpenType"}:
        font_sub_type = "Type1C"
    else:
        font_sub_type = sub_type

    font_file_handlers = {
        # A normal Type1 font file, can be part of a Type1 or MMType1 font dictionary.
        "Type1": _derive_encoding_from_type1_font_file,
        # A TrueType font file
        "TrueType": _derive_encoding_from_truetype_font_file,
        # A CFF Type1 font file, as part of a Type1 or MMType1 font dictionary.
        "Type1C": _derive_encoding_from_cff_type1_font_file,
    }

    font_file_processor = font_file_handlers[font_sub_type]
    from .generic._font import HAS_FONTTOOLS  # noqa: PLC0415
    if font_sub_type in {"TrueType", "Type1C"} and not HAS_FONTTOOLS:
        logger_warning(
            (
                "fontTools is required to fully parse the encoding of a CFF Type1 font or TrueType "
                "font in font dictionary %(font_dictionary)s, but is not installed. Consider "
                "installing fontTools if you encounter encoding problems."
            ),
            source=__name__,
            font_dictionary=font_dictionary,
        )
        return {}

    if not (font_file_data := font_descriptor.font_file.get_data()):
        return {}

    digest = sha256(font_file_data).digest()
    cached = font_descriptor.font_file._font_file_encoding
    if cached is None or cached.digest != digest:
        cached_encoding = font_file_processor(font_file_data)
        cached = _FontFileEncoding(digest, cached_encoding)
        font_descriptor.font_file._font_file_encoding = cached
    return cached.embedded_font_encoding


def _glyph_name_to_unicode(glyph_name: str) -> str | None:
    try:
        return adobe_glyphs[glyph_name]
    except KeyError:
        if glyph_name.startswith("/uni"):
            code_point = glyph_name[4:]
        elif glyph_name.startswith("/u"):
            code_point = glyph_name[2:]
        else:
            return None
        try:
            return chr(int(code_point, 16))
        except ValueError:  # pragma: no cover
            return None


def _derive_encoding_from_cff_type1_font_file(font_data: bytes) -> dict[int, str]:
    embedded_font_encoding: dict[int, str] = {}
    try:
        from fontTools.cffLib import CFFFontSet  # noqa: PLC0415
        cff_set = CFFFontSet()
        cff_set.decompile(BytesIO(font_data), None)
        cff_font = cff_set.topDictIndex[0]
        cff_encoding = cff_font.Encoding
        # Encoding can fall back to literal strings "StandardEncoding" or "ExpertEncoding", which we do not parse.
        if isinstance(cff_encoding, str):
            return embedded_font_encoding
        for i in range(min(len(cff_encoding), 256)):
            glyph_name = cff_encoding[i]
            if not glyph_name or glyph_name == ".notdef":
                continue
            if unipoint := _glyph_name_to_unicode(f"/{glyph_name}"):
                embedded_font_encoding[i] = unipoint
    except MemoryError:  # pragma: no cover  # TODO: BLE001
        raise
    except Exception:
        return embedded_font_encoding
    else:
        return embedded_font_encoding


def _derive_encoding_from_type1_font_file(font_data: bytes) -> dict[int, str]:
    embedded_font_encoding: dict[int, str] = {}
    txt = font_data.split(b"eexec\n")[0]  # Only the clear part
    encoding_part = txt.split(b"/Encoding")
    if len(encoding_part) < 2:
        return embedded_font_encoding
    txt = encoding_part[1]  # To get the encoding part

    lines = txt.replace(b"\r", b"\n").split(b"\n")
    for li in lines:
        # A line should be of format 'dup 63 /question put'
        if li.startswith(b"dup"):
            words = li.replace(b"/", b" /").split()
            # We require four elements to parse a line:
            # 1. "dup" (words[0]), which starts the code definition;
            # 2. the character code (words[1]);
            # 3. the glyph name (words[2]); and
            # 4. "put" (words[3]), which ends the code definition.
            if len(words) < 4 or words[3] != b"put":
                continue
            try:
                i = int(words[1])
            except ValueError:
                continue
            # Ensure the character code stays strictly within the 8-bit limit (0-255)
            if 0 <= i <= 255 and (unipoint := _glyph_name_to_unicode(words[2].decode())):
                embedded_font_encoding[i] = unipoint

    return embedded_font_encoding


def load_fonttools_table(table_name: str, is_critical: bool, tt_font_object: "TTFont") -> Union["DefaultTable", None]:
    """Once we have a TTFont object, we can try to get the necessary font tables from
    which we collect the information to instantiate a Font class. However, some of
    these tables might be missing from the embedded font file, and others might be
    corrupt in some form and then throw a struct.error on decompilation. We decompile
    all tables we need using this method to guard against fontTools exceptions.

    This method distinguishes between optional tables and critical tables without which
    we cannot instantiate a Font. For critical tables, raises PdfReadError if missing
    OR if binary data is corrupt. For optional tables, it logs warnings instead.
    """
    try:
        # tt_font.get() automatically triggers table.decompile() under the hood
        table = tt_font_object.get(table_name)
        if table is None:
            if is_critical:
                raise PdfReadError(f"Font file does not have a {table_name!r} table")
            logger_warning(
                "Optional font table %(table_name)r is missing from font file",
                source=__name__,
                table_name=table_name
            )
            return None

    except Exception as exception:
        if is_critical:
            raise PdfReadError(
                f"Font table {table_name!r} is corrupt or truncated: {exception}"
            ) from exception
        logger_warning(
            "Optional font table %(table_name)r is corrupt and will be ignored: %(exception)s",
            source=__name__,
            table_name=table_name,
            exception=exception
        )
        return None

    return table


def _resolve_ttf_char_code(char_code: int, glyph_name: str, encoding: str | None) -> str | None:
    """
    Resolve a single-byte TrueType character code and glyph name to a Unicode character.
    Uses ``encoding`` as a fallback. Passing ``None`` means that the byte value carries no
    known meaning for this font, so only the glyph name is used.
    """
    # No need to check whether glyph_name isn't empty or ".notdef, because a fontTools
    # cmap (from which we derive glyph_name) will not return a character code for a
    # .notdef glyph, and it will generate a glyph name for an unnamed glyph.
    if char_code >= 256:
        return None
    if (unipoint := adobe_glyphs.get(f"/{glyph_name}")):
        return unipoint
    if encoding is None:
        return None
    # No need to guard against UnicodeDecodeError because all 0 <= character codes < 256 will
    # decode cleanly with "mac_roman", and fontTools cmap tables store character codes as
    # unsigned ints, which means that we don't need to take into account negative values.
    return bytes([char_code]).decode(encoding)


def _has_standard_macintosh_glyph_order(
    tt_font_object: "TTFont", mac_roman_cmap: "DefaultTable"
) -> bool:
    """Check whether the glyphs of the Macintosh (1, 0) subtable follow the standard Macintosh glyph order.

    A symbolic TrueType font without /Encoding and /ToUnicode can store its characters as
    Mac OS Roman byte values or as Windows ANSI ones, and its glyph names need not identify
    them - a post table of version 3.0 carries no names at all. Reading such codes as Mac
    Roman is only safe if every code selects the glyph that the standard Macintosh glyph
    order assigns to that Mac Roman character. Subset fonts renumber their glyphs, and there
    the codes have to keep the reading they had before.
    """
    from fontTools.ttLib.standardGlyphOrder import standardGlyphOrder  # noqa: PLC0415
    glyph_order = tt_font_object.getGlyphOrder()
    gid_by_glyph_name = {glyph_name: gid for gid, glyph_name in enumerate(glyph_order)}
    has_code = False
    for char_code, glyph_name in mac_roman_cmap.cmap.items():
        if char_code < 256:
            has_code = True
            if not(
                # No need to check whether gid is an int, this is already guaranteed by tt_font_object.getGlyphOrder()
                (gid := gid_by_glyph_name.get(glyph_name)) is not None
                and gid < MAC_OS_STANDARD_GLYPH_ORDER_LENGTH
                # No need to guard against UnicodeDecodeError because all 0 <= character codes < 256 will
                # decode cleanly with "mac_roman", and fontTools cmap tables store character codes as
                # unsigned ints, which means that we don't need to take into account negative values.
                and adobe_glyphs.get(f"/{standardGlyphOrder[gid]}") == bytes([char_code]).decode("mac_roman")
            ):
                return False
    return has_code


def _derive_encoding_from_truetype_font_file(font_data: bytes) -> dict[int, str]:
    """Derive an encoding from an embedded TrueType font file (see PDF specification Section 9.6.6.4)."""
    embedded_font_encoding: dict[int, str] = {}
    try:
        from fontTools.ttLib import TTFont  # noqa: PLC0415
        with TTFont(BytesIO(font_data)) as tt_font_object:
            cmap_table = load_fonttools_table(
                table_name="cmap", is_critical=False, tt_font_object=tt_font_object
            )
            if not cmap_table:
                return embedded_font_encoding

            # A symbolic font without /Encoding and /ToUnicode can store its characters as Mac OS
            # Roman or as Windows ANSI byte values, and only the glyph order of the font tells
            # which one it is - a post table of version 3.0 carries no glyph names at all.
            mac_roman_cmap = cmap_table.getcmap(1, 0)
            uses_mac_roman = mac_roman_cmap is not None and _has_standard_macintosh_glyph_order(
                tt_font_object, mac_roman_cmap
            )

            # Microsoft Symbol (3, 0): Table keys can exist in four different ranges: 0x0000..0x00FF,
            # 0xF000..0xF0FF, 0xF100..0xF1FF and 0xF200..0xF2FF. They need to be normalized to 0x00..0xFF.
            fallback_encoding: str | None = "mac_roman" if uses_mac_roman else "cp1252"
            if win_sym := cmap_table.getcmap(3, 0):
                for raw_code, glyph_name in win_sym.cmap.items():
                    char_code = raw_code & 0x00FF if (raw_code >> 8) in (0xF0, 0xF1, 0xF2) else raw_code
                    if (unipoint := _resolve_ttf_char_code(char_code, glyph_name, fallback_encoding)):
                        embedded_font_encoding[char_code] = unipoint
                if embedded_font_encoding:
                    return embedded_font_encoding

            # Macintosh Roman (1, 0): Table keys are direct 0..255 byte codes. Unless the glyph order
            # is the standard Macintosh one, these codes are not known to be Mac OS Roman byte values
            # - the font may just as well store Windows ANSI ones here - so they keep their previous
            # reading instead of being overwritten.
            if not mac_roman_cmap:
                return embedded_font_encoding

            fallback_encoding = "mac_roman" if uses_mac_roman else None
            for char_code, glyph_name in mac_roman_cmap.cmap.items():
                if (unipoint := _resolve_ttf_char_code(char_code, glyph_name, fallback_encoding)):
                    embedded_font_encoding[char_code] = unipoint
            return embedded_font_encoding

    except MemoryError:  # pragma: no cover  # TODO: BLE001
        raise
    except Exception:
        return embedded_font_encoding
