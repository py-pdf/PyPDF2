"""
Page labels are shown by PDF viewers as "the page number".

A page has a numeric index, starting at 0. Additionally, the page
has a label. In the most simple case:

    label = index + 1

However, the title page and the table of contents might have Roman numerals as
page labels. This makes things more complicated.

Example 1
---------

>>> reader.root_object["/PageLabels"]["/Nums"]
[0, IndirectObject(18, 0, 139929798197504),
 8, IndirectObject(19, 0, 139929798197504)]
>>> reader.get_object(reader.root_object["/PageLabels"]["/Nums"][1])
{'/S': '/r'}
>>> reader.get_object(reader.root_object["/PageLabels"]["/Nums"][3])
{'/S': '/D'}

Example 2
---------
The following is a document with pages labeled
i, ii, iii, iv, 1, 2, 3, A-8, A-9, ...

1 0 obj
    << /Type /Catalog
       /PageLabels << /Nums [
                        0 << /S /r >>
                        4 << /S /D >>
                        7 << /S /D
                             /P ( A- )
                             /St 8
                        >>
                        % A number tree containing
                        % three page label dictionaries
                        ]
                   >>
    ...
    >>
endobj


§12.4.2 PDF Specification 1.7 and 2.0
=====================================

Entries in a page label dictionary
----------------------------------
The /S key:
D       Decimal Arabic numerals
R       Uppercase Roman numerals
r       Lowercase Roman numerals
A       Uppercase letters (A to Z for the first 26 pages,
                           AA to ZZ for the next 26, and so on)
a       Lowercase letters (a to z for the first 26 pages,
                           aa to zz for the next 26, and so on)
"""
import math
import string
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Iterable
from typing import Any, NamedTuple, cast

from ._protocols import PdfCommonDocProtocol
from ._utils import logger_warning
from .generic import (
    ArrayObject,
    DictionaryObject,
    NullObject,
    NumberObject,
    TextStringObject,
    is_null_or_none,
)

# The largest number one can represent using the usual symbols
# and subtractive notation without additional conventions.
# Aligns with https://github.com/AA-Turner/roman-numerals/blob/master/python/roman_numerals/__init__.py
MAXIMUM_ROMAN_NUMERAL = 3_999

# Allow values of up to 512 * 26 = 13_312 for the `/A` and `/a`.
# Please note that this limit is somehow arbitrary and some trade-off
# between rather restrictive <= 256 output bytes per label and the possibly
# unrealistic 1000 output bytes per label.
MAXIMUM_PAGE_LABEL_LENGTH = 512


def number2decimal_arabic_numeral(number: int) -> str:
    # A page label is a page *number*, so reject the non-positive values the
    # other styles already reject. Without this, a malformed /St or a /Nums
    # range which does not start at the first page gives labels like "0".
    if number <= 0:
        raise ValueError("Expecting a positive number.")
    return str(number)


def number2uppercase_roman_numeral(num: int) -> str:
    if num <= 0:
        raise ValueError("Expecting a positive number.")
    if num > MAXIMUM_ROMAN_NUMERAL:
        raise ValueError("Number is out of range.")
    roman = [
        (1000, "M"),
        (900, "CM"),
        (500, "D"),
        (400, "CD"),
        (100, "C"),
        (90, "XC"),
        (50, "L"),
        (40, "XL"),
        (10, "X"),
        (9, "IX"),
        (5, "V"),
        (4, "IV"),
        (1, "I"),
    ]

    result = []
    for value, symbol in roman:
        count, num = divmod(num, value)
        result.append(symbol * count)

    return "".join(result)


def number2lowercase_roman_numeral(number: int) -> str:
    return number2uppercase_roman_numeral(number).lower()


def number2uppercase_letter(number: int) -> str:
    if number <= 0:
        raise ValueError("Expecting a positive number.")
    # A to Z, then the same letter repeated: AA to ZZ, AAA to ZZZ, and so on.
    repetitions, position = divmod(number - 1, 26)
    length = repetitions + 1
    if length > MAXIMUM_PAGE_LABEL_LENGTH:
        raise ValueError("Number is too large.")
    return string.ascii_uppercase[position] * (repetitions + 1)


def number2lowercase_letter(number: int) -> str:
    return number2uppercase_letter(number).lower()


_NUMBERING_STYLES: dict[str | None, Callable[[int], str]] = {
    None: lambda _: "",
    "/D": number2decimal_arabic_numeral,
    "/R": number2uppercase_roman_numeral,
    "/r": number2lowercase_roman_numeral,
    "/A": number2uppercase_letter,
    "/a": number2lowercase_letter,
}


def _get_label(value: Any, start_index: Any, index: int) -> str:
    # if /Nums array is not following the specification or if /Nums is empty
    if not isinstance(value, dict):
        return str(index + 1)  # Fallback
    # Any of these entries may be an indirect reference, which dict.get hands
    # back as-is rather than resolving the way __getitem__ does. /Limits is
    # already read that way below. The fallbacks are PdfObjects themselves so
    # that every value can be resolved the same way.
    start = value.get("/St", NumberObject(1)).get_object()
    prefix = cast(str, value.get("/P", TextStringObject("")).get_object())
    style = value.get("/S", NullObject()).get_object()
    # A null /S is equivalent to omitting it (ISO 32000-1, 7.3.9).
    mapping_function = _NUMBERING_STYLES.get(
        None if isinstance(style, NullObject) else style
    )
    if mapping_function is None:
        # Unknown /S numbering style; fall back to the page position.
        logger_warning(
            "Ignoring unknown page label numbering style %(style)r in /Nums.",
            source=__name__,
            style=style,
        )
        return str(index + 1)  # Fallback

    try:
        label = prefix + mapping_function(index - start_index + start)
        if len(label) > MAXIMUM_PAGE_LABEL_LENGTH:
            raise ValueError("Page label is too long.")
    except (TypeError, ValueError) as exception:
        # Malformed /St or /P value or too large value; fall back to the page position.
        logger_warning(
            "Ignoring malformed page label entry in /Nums (/St=%(start)r, /P=%(prefix)r): %(exception)s",
            source=__name__,
            start=start,
            prefix=prefix,
            exception=exception,
        )
    else:
        return label

    return str(index + 1)  # Fallback


def get_label_from_nums(dictionary_object: DictionaryObject, index: int) -> str:
    # [Nums] shall be an array of the form
    #   [ key_1 value_1 key_2 value_2 ... key_n value_n ]
    # where each key_i is an integer and the corresponding
    # value_i shall be the object associated with that key.
    # The keys shall be sorted in numerical order,
    # analogously to the arrangement of keys in a name tree
    # as described in 7.9.6, "Name Trees."
    nums = dictionary_object.get("/Nums")
    if nums is not None:
        nums = nums.get_object()
    if not isinstance(nums, ArrayObject):
        logger_warning(
            "Page label numbers are not an array: %(nums)s",
            source=__name__,
            nums=nums,
        )
        return str(index + 1)  # Fallback
    nums_length = len(nums)
    i = 0
    value = None
    start_index = 0
    while i < nums_length:
        if i + 1 >= nums_length:
            logger_warning(
                "Ignoring last /Nums key without a value.", source=__name__
            )
            break
        start_index = nums[i]
        value = nums[i + 1].get_object()
        if i + 2 == nums_length:
            break
        next_key = nums[i + 2]
        if not isinstance(next_key, (int, float)):
            logger_warning(
                "Ignoring malformed page label key %(key)r in /Nums.",
                source=__name__,
                key=next_key,
            )
            return str(index + 1)  # Fallback
        if next_key > index:
            break
        i += 2
    return _get_label(value, start_index, index)


def index2label(reader: PdfCommonDocProtocol, index: int) -> str:
    """
    See 7.9.7 "Number Trees".

    Args:
        reader: The PdfReader
        index: The index of the page

    Returns:
        The label of the page, e.g. "iv" or "4".

    """
    root = cast(DictionaryObject, reader.root_object)
    if "/PageLabels" not in root:
        return str(index + 1)  # Fallback
    number_tree = root["/PageLabels"].get_object()
    if not isinstance(number_tree, DictionaryObject):
        logger_warning(
            "Page labels are not a dictionary: %(number_tree)s",
            source=__name__,
            number_tree=number_tree,
        )
        return str(index + 1)  # Fallback
    if "/Nums" in number_tree:
        return get_label_from_nums(number_tree, index)
    if "/Kids" in number_tree and not isinstance(number_tree["/Kids"], NullObject):
        # number_tree = {'/Kids': [IndirectObject(7333, 0, 140132998195856), ...]}
        # Limit maximum depth.
        level = 0
        while level < 100:
            kids = number_tree["/Kids"].get_object()
            if not isinstance(kids, ArrayObject):
                logger_warning(
                    "Page label kids are not an array: %(kids)s",
                    source=__name__,
                    kids=kids,
                )
                break
            # The keys are page indices where a labelling range starts, so a page
            # between the /Limits of two kids belongs to the range started by the
            # largest key before it, the last key of the preceding kid.
            preceding_kid = None
            for kid in kids:
                # kid = {'/Limits': [0, 63], '/Nums': [0, {'/P': 'C1'}, ...]}
                kid = kid.get_object()
                if not isinstance(kid, DictionaryObject):
                    logger_warning(
                        "Ignoring kid which is not a dictionary in /PageLabels.",
                        source=__name__,
                    )
                    continue
                limits = kid.get("/Limits", NullObject()).get_object()
                if not isinstance(limits, list) or len(limits) < 2:
                    # Skip kids whose /Limits range is missing or malformed.
                    logger_warning(
                        "Ignoring kid with missing or malformed /Limits in /PageLabels.",
                        source=__name__,
                    )
                    continue
                if limits[0] <= index <= limits[1]:
                    break
                if limits[0] <= index:
                    preceding_kid = kid
            else:
                if preceding_kid is None:
                    # When no kid starts at or before the index, make sure to exit the
                    # `while` loop directly and continue with the fallback.
                    break
                kid = preceding_kid
            if not is_null_or_none(kid.get("/Kids", None)):
                # Recursive definition.
                level += 1
                if level == 100:  # pragma: no cover
                    raise NotImplementedError("Too deep nesting is not supported.")
                number_tree = kid
                # Continue at the next level with the next iteration of the `while` loop.
                continue
            return get_label_from_nums(kid, index)

    logger_warning("Could not reliably determine page label for %(index)d.", source=__name__, index=index)
    return str(index + 1)  # Fallback if neither /Nums nor /Kids is in the number_tree


def _get_labels_for_page_indexes(nums: ArrayObject, indexes: Iterable[int]) -> list[str]:
    """
    Labels for increasing page indexes, as ``get_label_from_nums`` would return them.

    ``get_label_from_nums`` stops at the first pair whose next key is above the page index.
    As that pair can only move forward when the page index grows, the array is read once
    for all pages instead of from the start for every page, and each value is resolved
    when its pair is first reached.
    """
    nums_length = len(nums)
    labels = []
    i = 0
    resolved = -1
    start_index: Any = 0
    value: Any = None
    for index in indexes:
        is_key_malformed = False
        while i < nums_length:
            if i + 1 >= nums_length:
                logger_warning("Ignoring last /Nums key without a value.", source=__name__)
                break
            if resolved != i:
                start_index = nums[i]
                value = nums[i + 1].get_object()
                resolved = i
            if i + 2 == nums_length:
                break
            next_key = nums[i + 2]
            if not isinstance(next_key, (int, float)):
                logger_warning(
                    "Ignoring malformed page label key %(key)r in /Nums.",
                    source=__name__,
                    key=next_key,
                )
                is_key_malformed = True
                break
            if next_key > index:
                break
            i += 2
        labels.append(str(index + 1) if is_key_malformed else _get_label(value, start_index, index))
    return labels


def _get_page_range(limits: list[Any], page_count: int) -> tuple[int, int] | None:
    """Get the first and last page index between the two ``/Limits`` values, if any."""
    low, high = limits[0], limits[1]
    if low >= page_count or high < 0:
        return None
    last_page = page_count - 1
    first = 0 if low <= 0 else math.ceil(low)
    last = last_page if high >= last_page else math.floor(high)
    return (first, last) if first <= last else None


class _FirstKidFinder:
    """
    Find the kid ``index2label`` picks for a page index: the first kid in order whose
    ``/Limits`` contain it.

    Like ``index2label``, kids are read in order and only as far as needed. The pages
    covered by the kids read so far are kept as sorted ranges, so that each kid is read
    once instead of once per page. A kid which cannot be read is returned as the
    exception, which ``index2label`` raises for every page that reaches this kid.
    """

    def __init__(self, kids: ArrayObject, page_count: int) -> None:
        self._kids = kids
        self._kid_count = len(kids)
        self._page_count = page_count
        self._next_kid = 0
        # Pages covered by any kid read so far, as merged ranges.
        self._covered_starts: list[int] = []
        self._covered_ends: list[int] = []
        # Ranges of pages with the same first kid.
        self._starts: list[int] = []
        self._ends: list[int] = []
        self._first_kids: list[DictionaryObject | Exception] = []
        # Kids read so far with valid /Limits and their lower limits, in order.
        self._read_kids: list[DictionaryObject] = []
        self._read_lows: list[float] = []

    def find(self, index: int) -> DictionaryObject | Exception | None:
        while True:
            position = bisect_right(self._starts, index) - 1
            if position >= 0 and index <= self._ends[position]:
                return self._first_kids[position]
            if self._next_kid >= self._kid_count:
                return None
            kid_range = self._read_kid(self._kids[self._next_kid])
            self._next_kid += 1
            if kid_range is not None:
                self._cover(*kid_range)

    def find_preceding(self, index: int) -> DictionaryObject | None:
        """
        Find the kid ``index2label`` picks for a page index no kid contains: the last
        kid in order whose ``/Limits`` start before it. Only valid once ``find`` has
        returned ``None`` for the index, which means that all kids have been read.
        """
        position = bisect_right(self._read_lows, index) - 1
        if position < 0:
            return None
        return self._read_kids[position]

    def _read_kid(self, kid: Any) -> tuple[int, int, DictionaryObject | Exception] | None:
        try:
            kid = kid.get_object()
            limits = kid.get("/Limits", NullObject()).get_object() if isinstance(kid, DictionaryObject) else None
        except MemoryError:  # pragma: no cover  # TODO: BLE001
            raise
        except Exception as exception:
            return 0, self._page_count - 1, exception
        if not isinstance(kid, DictionaryObject):
            logger_warning("Ignoring kid which is not a dictionary in /PageLabels.", source=__name__)
            return None
        if (
            not isinstance(limits, list)
            or len(limits) < 2
            or not all(isinstance(limit, (int, float)) for limit in limits[:2])
        ):
            logger_warning("Ignoring kid with missing or malformed /Limits in /PageLabels.", source=__name__)
            return None
        self._read_kids.append(kid)
        self._read_lows.append(limits[0])
        page_range = _get_page_range(limits, self._page_count)
        return None if page_range is None else (*page_range, kid)

    def _cover(self, first: int, last: int, kid: DictionaryObject | Exception) -> None:
        """Make ``kid`` the first kid of the pages from ``first`` to ``last`` which no earlier kid covers."""
        start = bisect_left(self._covered_ends, first)
        end = bisect_right(self._covered_starts, last)
        gaps = []
        position = first
        for covered_start, covered_end in zip(
            self._covered_starts[start:end], self._covered_ends[start:end], strict=True
        ):
            if covered_start > position:
                gaps.append((position, covered_start - 1))
            position = max(position, covered_end + 1)
        if position <= last:
            gaps.append((position, last))
        if start < end:
            first = min(first, self._covered_starts[start])
            last = max(last, self._covered_ends[end - 1])
        self._covered_starts[start:end] = [first]
        self._covered_ends[start:end] = [last]
        for gap_start, gap_end in gaps:
            position = bisect_left(self._starts, gap_start)
            self._starts.insert(position, gap_start)
            self._ends.insert(position, gap_end)
            self._first_kids.insert(position, kid)


class _TreeNode(NamedTuple):
    """A node of a ``/Kids`` number tree with the page indexes reaching it."""

    node: DictionaryObject
    indexes: list[int]
    level: int


class _KidPages(NamedTuple):
    """A kid with the page indexes it is picked for."""

    kid: DictionaryObject
    indexes: list[int]


class _LeafPages(NamedTuple):
    """A leaf with its ``/Nums`` array, if it is one, and the page indexes it labels."""

    nums: ArrayObject | None
    leaf: DictionaryObject
    indexes: list[int]


def _get_labels_from_kids(number_tree: DictionaryObject, page_count: int) -> list[str]:
    """
    Labels of the first ``page_count`` pages of a ``/Kids`` number tree, as ``index2label`` would return them.

    Instead of walking the tree from the root for every page, each ``/Kids`` array is
    indexed once and each ``/Nums`` array is read once for all of its pages. Warnings
    about malformed kids are logged once per array instead of once per page.
    """
    # The finders keep their /Kids arrays, so the ids stay unique.
    finders: dict[int, _FirstKidFinder] = {}
    leaves: dict[int, _LeafPages] = {}
    unmatched: list[int] = []
    nodes = [_TreeNode(number_tree, list(range(page_count)), 0)]
    while nodes:
        node = nodes.pop()
        kids = node.node["/Kids"].get_object()
        if not isinstance(kids, ArrayObject):
            logger_warning("Page label kids are not an array: %(kids)s", source=__name__, kids=kids)
            unmatched.extend(node.indexes)
            continue
        if id(kids) not in finders:
            finders[id(kids)] = _FirstKidFinder(kids, page_count)
        finder = finders[id(kids)]
        kid_pages: dict[int, _KidPages] = {}
        for index in node.indexes:
            kid = finder.find(index)
            if isinstance(kid, Exception):
                raise kid
            if kid is None:
                kid = finder.find_preceding(index)
            if kid is None:
                unmatched.append(index)
            else:
                kid_pages.setdefault(id(kid), _KidPages(kid, [])).indexes.append(index)
        for kid, indexes in kid_pages.values():
            if not is_null_or_none(kid.get("/Kids", None)):
                # Same nesting limit as in index2label().
                if node.level + 1 == 100:  # pragma: no cover
                    raise NotImplementedError("Too deep nesting is not supported.")
                nodes.append(_TreeNode(kid, indexes, node.level + 1))
                continue
            # Leaves sharing a /Nums array are read together.
            nums = kid.get("/Nums")
            if nums is not None:
                nums = nums.get_object()
            if isinstance(nums, ArrayObject):
                leaves.setdefault(id(nums), _LeafPages(nums, kid, [])).indexes.extend(indexes)
            else:
                leaves.setdefault(id(kid), _LeafPages(None, kid, [])).indexes.extend(indexes)

    labels = [""] * page_count
    for leaf_nums, leaf, leaf_indexes in leaves.values():
        leaf_indexes.sort()
        if leaf_nums is not None:
            leaf_labels = _get_labels_for_page_indexes(leaf_nums, leaf_indexes)
        else:
            leaf_labels = [
                get_label_from_nums(leaf, leaf_indexes[0]),
                *(str(index + 1) for index in leaf_indexes[1:]),
            ]
        for index, label in zip(leaf_indexes, leaf_labels, strict=True):
            labels[index] = label
    for index in sorted(unmatched):
        logger_warning("Could not reliably determine page label for %(index)d.", source=__name__, index=index)
        labels[index] = str(index + 1)
    return labels


def _index2labels_page_by_page(pdf: PdfCommonDocProtocol, page_count: int) -> list[str]:
    return [index2label(pdf, index) for index in range(page_count)]


def index2labels(pdf: PdfCommonDocProtocol, page_count: int) -> list[str]:
    """
    Labels of the first ``page_count`` pages, as ``index2label`` would return them.

    Number trees are read once for all pages instead of from the start for every page.
    """
    if page_count <= 0:
        return []
    root = cast(DictionaryObject, pdf.root_object)
    if "/PageLabels" not in root:
        return _index2labels_page_by_page(pdf, page_count)
    number_tree = root["/PageLabels"].get_object()
    if not isinstance(number_tree, DictionaryObject):
        return _index2labels_page_by_page(pdf, page_count)
    if "/Nums" in number_tree:
        nums = number_tree["/Nums"]
        if not isinstance(nums, ArrayObject):
            return [get_label_from_nums(number_tree, index) for index in range(page_count)]
        return _get_labels_for_page_indexes(nums, range(page_count))
    if "/Kids" in number_tree and not isinstance(number_tree["/Kids"], NullObject):
        return _get_labels_from_kids(number_tree, page_count)
    return _index2labels_page_by_page(pdf, page_count)


def _collect_page_label_nums(node: DictionaryObject, nums: ArrayObject) -> None:
    visited: set[int] = set()
    stack = [node]
    while stack:
        current = stack.pop()
        if id(current) in visited:
            continue
        visited.add(id(current))
        if not is_null_or_none(current.get("/Kids")):
            stack.extend(
                cast(DictionaryObject, kid.get_object()) for kid in reversed(cast(ArrayObject, current["/Kids"]))
            )
        else:
            nums.extend(cast(ArrayObject, current["/Nums"]))


def nums_insert(
    key: NumberObject,
    value: DictionaryObject,
    nums: ArrayObject,
) -> None:
    """
    Insert a key, value pair in a Nums array.

    See 7.9.7 "Number Trees".

    Args:
        key: number key of the entry
        value: value of the entry
        nums: Nums array to modify

    """
    if len(nums) % 2 != 0:
        raise ValueError("A nums like array must have an even number of elements")

    i = len(nums)
    while i != 0 and key <= nums[i - 2]:
        i = i - 2

    if i < len(nums) and key == nums[i]:
        nums[i + 1] = value
    else:
        nums.insert(i, key)
        nums.insert(i + 1, value)


def nums_clear_range(
    key: NumberObject,
    page_index_to: int,
    nums: ArrayObject,
) -> None:
    """
    Remove all entries in a number tree in a range after an entry.

    See 7.9.7 "Number Trees".

    Args:
        key: number key of the entry before the range
        page_index_to: The page index of the upper limit of the range
        nums: Nums array to modify

    """
    if len(nums) % 2 != 0:
        raise ValueError("A nums like array must have an even number of elements")
    if page_index_to < key:
        raise ValueError("page_index_to must be greater or equal than key")

    i = nums.index(key) + 2
    while i < len(nums) and nums[i] <= page_index_to:
        nums.pop(i)
        nums.pop(i)


def nums_next(
    key: NumberObject,
    nums: ArrayObject,
) -> tuple[NumberObject | None, DictionaryObject | None]:
    """
    Return the (key, value) pair of the entry after the given one.

    See 7.9.7 "Number Trees".

    Args:
        key: number key of the entry
        nums: Nums array

    """
    if len(nums) % 2 != 0:
        raise ValueError("A nums like array must have an even number of elements")

    i = nums.index(key) + 2
    if i < len(nums):
        return nums[i], nums[i + 1]
    return None, None
