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
import math
from collections.abc import Callable, Iterable, Iterator, Sequence
from copy import deepcopy
from dataclasses import asdict, dataclass
from dataclasses import field as dataclass_field
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from typing import (
    Any,
    Literal,
    NoReturn,
    cast,
    overload,
)

from ._configuration import get_configuration
from ._protocols import PdfCommonDocProtocol
from ._text_extraction import (
    _layout_mode,
)
from ._text_extraction._text_extractor import TextExtraction
from ._utils import (
    CompressedTransformationMatrix,
    TransformationMatrixType,
    _human_readable_bytes,
    _TraversalState,
    deprecation,
    deprecation_no_replacement,
    deprecation_with_replacement,
    logger_warning,
    matrix_multiply,
)
from .actions import Action, PageTrigger
from .constants import (
    _INLINE_IMAGE_KEY_MAPPING,
    _INLINE_IMAGE_VALUE_MAPPING,
    AnnotationDictionaryAttributes,
    ImageAttributes,
    PageAttributes,
    Resources,
)
from .errors import LimitReachedError, PageSizeNotDefinedError, PdfReadError
from .generic import (
    ArrayObject,
    ContentStream,
    DictionaryObject,
    EncodedStreamObject,
    FloatObject,
    IndirectObject,
    NameObject,
    NullObject,
    NumberObject,
    PdfObject,
    RectangleObject,
    StreamObject,
    is_null_or_none,
)
from .generic._font import Font

try:
    from PIL.Image import Image

    pil_not_imported = False
except ImportError:
    Image = object  # type: ignore[assignment,misc,unused-ignore]  # TODO: Remove unused-ignore on Python 3.10
    pil_not_imported = True  # error will be raised only when using images

MERGE_CROP_BOX = "cropbox"  # DEPRECATED: Use pypdf.Configuration.


def _get_page_resources(obj: Any, inherit: bool = True) -> DictionaryObject:
    """
    Return the /Resources, or an empty dictionary if missing or malformed.

    With ``inherit=False``, only the /Resources set on the page itself are used,
    not those inherited from its parents.
    """
    if inherit:
        resources = obj.get_inherited(key=PageAttributes.RESOURCES, default=DictionaryObject())
    else:
        resources = obj.get(PageAttributes.RESOURCES)
    if is_null_or_none(resources):
        return DictionaryObject()
    resources = resources.get_object()
    if not isinstance(resources, DictionaryObject):
        logger_warning(
            "Page resources are not a dictionary: %(resources)s",
            source=__name__,
            resources=resources,
        )
        return DictionaryObject()
    return resources


def _get_font_resources(resources: Any) -> DictionaryObject:
    """Return the /Font resources, or an empty dictionary if missing or malformed."""
    fonts = resources.get(Resources.FONT)
    if is_null_or_none(fonts):
        return DictionaryObject()
    fonts = fonts.get_object()
    if not isinstance(fonts, DictionaryObject):
        logger_warning(
            "Font resources are not a dictionary: %(fonts)s",
            source=__name__,
            fonts=fonts,
        )
        return DictionaryObject()
    return fonts


def _get_procedure_sets(resources: DictionaryObject) -> ArrayObject:
    """Return the /ProcSet of the resources, or an empty array if missing or null."""
    procedure_sets = resources.get(Resources.PROC_SET, NullObject()).get_object()
    if is_null_or_none(procedure_sets):
        return ArrayObject()
    return cast(ArrayObject, procedure_sets)


def _get_rectangle(self: Any, name: str, defaults: Iterable[str]) -> RectangleObject:
    retval: PdfObject = self.get(name, NullObject()).get_object()
    if isinstance(retval, RectangleObject):
        return retval
    if is_null_or_none(retval):
        for d in defaults:
            retval = self.get(d, NullObject()).get_object()
            if not is_null_or_none(retval):
                break
    if not isinstance(retval, ArrayObject):
        raise TypeError(f"Expected an array of four values for {name}, got {retval}")
    if (length := len(retval)) != 4:
        if length > 4:
            # Keep backwards-compatibility with files previously written in a
            # broken way by pypdf, which carried more than four values.
            logger_warning(
                "Expected four values, got %(length)d: %(retval)s",
                source=__name__,
                length=length,
                retval=retval,
            )
            retval = RectangleObject(tuple(retval[:4]))
        else:
            raise ValueError(
                f"Expected four values for {name}, got {length}: {retval}"
            )
    else:
        retval = RectangleObject(retval)
    _set_rectangle(self, name, retval)
    return retval


def _set_rectangle(self: Any, name: str, value: RectangleObject | float) -> None:
    if isinstance(value, (list, tuple)) and len(value) < 4:
        # The getter tolerates more than four values for backwards compatibility
        # but cannot do anything with fewer, so writing them would produce a page
        # whose box cannot be read back.
        raise ValueError(
            f"Expected four values for {name}, got {len(value)}: {value}"
        )
    self[NameObject(name)] = value


def _delete_rectangle(self: Any, name: str) -> None:
    del self[name]


def _create_rectangle_accessor(name: str, fallback: Iterable[str]) -> property:
    return property(
        lambda self: _get_rectangle(self, name, fallback),
        lambda self, value: _set_rectangle(self, name, value),
        lambda self: _delete_rectangle(self, name),
    )


class Transformation:
    """
    Represent a 2D transformation.

    The transformation between two coordinate systems is represented by a 3-by-3
    transformation matrix with the following form::

        a b 0
        c d 0
        e f 1

    Because a transformation matrix has only six elements that can be changed,
    it is usually specified in PDF as the six-element array [ a b c d e f ].

    Coordinate transformations are expressed as matrix multiplications::

                                 a b 0
     [ x′ y′ 1 ] = [ x y 1 ] ×   c d 0
                                 e f 1


    Example:
        >>> from pypdf import PdfWriter, Transformation
        >>> page = PdfWriter().add_blank_page(800, 600)
        >>> op = Transformation().scale(sx=2, sy=3).translate(tx=10, ty=20)
        >>> page.add_transformation(op)

    """

    def __init__(self, ctm: CompressedTransformationMatrix = (1, 0, 0, 1, 0, 0)) -> None:
        self.ctm = ctm

    @property
    def matrix(self) -> TransformationMatrixType:
        """
        Return the transformation matrix as a tuple of tuples in the form:

        ((a, b, 0), (c, d, 0), (e, f, 1))
        """
        return (
            (self.ctm[0], self.ctm[1], 0),
            (self.ctm[2], self.ctm[3], 0),
            (self.ctm[4], self.ctm[5], 1),
        )

    @staticmethod
    def compress(matrix: TransformationMatrixType) -> CompressedTransformationMatrix:
        """
        Compresses the transformation matrix into a tuple of (a, b, c, d, e, f).

        Args:
            matrix: The transformation matrix as a tuple of tuples.

        Returns:
            A tuple representing the transformation matrix as (a, b, c, d, e, f)

        """
        return (
            matrix[0][0],
            matrix[0][1],
            matrix[1][0],
            matrix[1][1],
            matrix[2][0],
            matrix[2][1],
        )

    def _to_cm(self) -> str:
        # Returns the cm operation string for the given transformation matrix
        return (
            f"{self.ctm[0]:.4f} {self.ctm[1]:.4f} {self.ctm[2]:.4f} "
            f"{self.ctm[3]:.4f} {self.ctm[4]:.4f} {self.ctm[5]:.4f} cm"
        )

    def transform(self, m: "Transformation") -> "Transformation":
        """
        Apply one transformation to another.

        Args:
            m: a Transformation to apply.

        Returns:
            A new ``Transformation`` instance

        Example:
            >>> from pypdf import PdfWriter, Transformation
            >>> height, width = 40, 50
            >>> page = PdfWriter().add_blank_page(800, 600)
            >>> op = Transformation((1, 0, 0, -1, 0, height)) # vertical mirror
            >>> op = Transformation().transform(Transformation((-1, 0, 0, 1, width, 0)))  # horizontal mirror
            >>> page.add_transformation(op)

        """
        ctm = Transformation.compress(matrix_multiply(self.matrix, m.matrix))
        return Transformation(ctm)

    def translate(self, tx: float = 0, ty: float = 0) -> "Transformation":
        """
        Translate the contents of a page.

        Args:
            tx: The translation along the x-axis.
            ty: The translation along the y-axis.

        Returns:
            A new ``Transformation`` instance

        """
        m = self.ctm
        return Transformation(ctm=(m[0], m[1], m[2], m[3], m[4] + tx, m[5] + ty))

    def scale(
        self, sx: float | None = None, sy: float | None = None
    ) -> "Transformation":
        """
        Scale the contents of a page towards the origin of the coordinate system.

        Typically, that is the lower-left corner of the page. That can be
        changed by translating the contents / the page boxes.

        Args:
            sx: The scale factor along the x-axis.
            sy: The scale factor along the y-axis.

        Returns:
            A new Transformation instance with the scaled matrix.

        """
        if sx is None and sy is None:
            raise ValueError("Either sx or sy must be specified")
        if sx is None:
            sx = sy
        if sy is None:
            sy = sx
        assert sx is not None
        assert sy is not None
        op: TransformationMatrixType = ((sx, 0, 0), (0, sy, 0), (0, 0, 1))
        ctm = Transformation.compress(matrix_multiply(self.matrix, op))
        return Transformation(ctm)

    def rotate(self, rotation: float) -> "Transformation":
        """
        Rotate the contents of a page.

        Args:
            rotation: The angle of rotation in degrees.

        Returns:
            A new ``Transformation`` instance with the rotated matrix.

        """
        rotation = math.radians(rotation)
        op: TransformationMatrixType = (
            (math.cos(rotation), math.sin(rotation), 0),
            (-math.sin(rotation), math.cos(rotation), 0),
            (0, 0, 1),
        )
        ctm = Transformation.compress(matrix_multiply(self.matrix, op))
        return Transformation(ctm)

    def __repr__(self) -> str:
        return f"Transformation(ctm={self.ctm})"

    @overload
    def apply_on(self, pt: list[float], as_object: bool = False) -> list[float]:
        ...

    @overload
    def apply_on(
        self, pt: tuple[float, float], as_object: bool = False
    ) -> tuple[float, float]:
        ...

    def apply_on(
        self,
        pt: tuple[float, float] | list[float],
        as_object: bool = False,
    ) -> tuple[float, float] | list[float]:
        """
        Apply the transformation matrix on the given point.

        Args:
            pt: A tuple or list representing the point in the form (x, y).
            as_object: If True, return items as FloatObject, otherwise as plain floats.

        Returns:
            A tuple or list representing the transformed point in the form (x', y')

        """
        typ = FloatObject if as_object else float
        pt1 = (
            typ(float(pt[0]) * self.ctm[0] + float(pt[1]) * self.ctm[2] + self.ctm[4]),
            typ(float(pt[0]) * self.ctm[1] + float(pt[1]) * self.ctm[3] + self.ctm[5]),
        )
        return list(pt1) if isinstance(pt, list) else pt1


@dataclass
class _ImageData:
    """Cached image data extracted from a PDF image object."""

    extension: str
    data: bytes | None
    image: Image | None


@dataclass
class ImageFile:
    """
    Image within a PDF file.

    This object is not designed to be instantiated directly.

    The object should not be modified except using :meth:`replace`
    to replace the image with a new one.
    """

    _name_stem: str = dataclass_field(default="", init=False, repr=False)
    _inline_image_data: EncodedStreamObject | None = dataclass_field(
        default=None, init=False, repr=False
    )
    _image_data: _ImageData | None = dataclass_field(
        default=None, init=False, repr=False
    )

    _indirect_reference: IndirectObject | None = None
    _is_inline: bool = False
    _is_displayed: bool = False

    @property
    def indirect_reference(self) -> IndirectObject | None:
        """Reference to the object storing the stream."""
        return self._indirect_reference

    @property
    def is_inline(self) -> bool:
        """Whether this is an inline image."""
        return self._is_inline

    @property
    def is_displayed(self) -> bool:
        """Whether this image is displayed in the page content stream."""
        return self._is_displayed

    @property
    def _stream(self) -> StreamObject:
        if self.is_inline:
            if self._inline_image_data is None:
                raise ValueError("Inline image data is missing.")
            return self._inline_image_data

        if self.indirect_reference is None:
            raise ValueError("Image indirect reference is missing.")

        return cast(StreamObject, self.indirect_reference.get_object())

    def _load(self) -> _ImageData:
        if self._image_data is None:
            from .generic._image_xobject import _xobj_to_image  # noqa: PLC0415

            extension, data, image = _xobj_to_image(self._stream)
            self._image_data = _ImageData(
                extension=extension or "",
                data=data,
                image=image,
            )

        return self._image_data

    @property
    def name(self) -> str:
        """
        Filename as identified within the PDF file.

        .. warning::

            This value can contain arbitrary characters. Please make sure to
            sanitize it before using it to write the file content to disk.
        """
        return f"{self._name_stem}{self._load().extension}"

    @property
    def data(self) -> bytes | None:
        """Image data as bytes."""
        return self._load().data

    @property
    def image(self) -> Image | None:
        """Image data as PIL image."""
        return self._load().image

    @property
    def width(self) -> int | None:
        """The image width as declared on the stream."""
        return self._stream.get(ImageAttributes.WIDTH)

    @property
    def height(self) -> int | None:
        """The image height as declared on the stream."""
        return self._stream.get(ImageAttributes.HEIGHT)

    def replace(self, new_image: Image, **kwargs: Any) -> None:
        """
        Replace the image with a new PIL image.

        Args:
            new_image: The new PIL image.
            **kwargs: Additional keyword arguments passed to Image.save().

        Raises:
            ImportError: If Pillow is not installed.
            TypeError: If the image cannot be replaced in its current state.
            TypeError: If new_image is not a PIL Image.

        Note:
            Replacement is not supported for inline images or images
            belonging to a PdfReader.
        """
        if pil_not_imported:
            raise ImportError(
                "pillow is required to do image extraction. "
                "It can be installed via 'pip install pypdf[image]'"
            )

        from ._reader import PdfReader  # noqa: PLC0415
        from .generic import DictionaryObject, PdfObject  # noqa: PLC0415
        from .generic._image_xobject import _xobj_to_image  # noqa: PLC0415

        if self.indirect_reference is None:
            raise TypeError("Cannot replace an inline image.")

        if not hasattr(self.indirect_reference.pdf, "_id_translated"):
            raise TypeError(
                "Cannot replace an image not belonging to a PdfWriter."
            )

        if not isinstance(new_image, Image):
            raise TypeError("new_image shall be a PIL Image")

        b = BytesIO()
        new_image.save(b, "PDF", **kwargs)

        reader = PdfReader(b)
        page_image = reader.pages[0].images[0]

        assert page_image.indirect_reference is not None

        self.indirect_reference.pdf._objects[
            self.indirect_reference.idnum - 1
        ] = page_image.indirect_reference.get_object()

        cast(
            PdfObject, self.indirect_reference.get_object()
        ).indirect_reference = self.indirect_reference

        extension, byte_stream, img = _xobj_to_image(
            cast(DictionaryObject, self.indirect_reference.get_object()),
            pillow_parameters=kwargs,
        )

        assert extension is not None
        self._image_data = _ImageData(
            extension=extension,
            data=byte_stream,
            image=img,
        )

    def __str__(self) -> str:
        image_data = self._load()

        if image_data.data is None:
            return f"{self.__class__.__name__}(name={self.name}, data: unavailable)"

        return (
            f"{self.__class__.__name__}("
            f"name={self.name}, "
            f"data: {_human_readable_bytes(len(image_data.data))})"
        )

    def __repr__(self) -> str:
        if self._image_data is None:
            return (
                f"{self.__class__.__name__}("
                f"is_inline={self.is_inline}, "
                f"is_displayed={self.is_displayed}, "
                "loaded=False)"
            )

        return self.__str__()[:-1] + (
            f", hash: {hash(self._image_data.data)})"
        )


class VirtualListImages(Sequence[ImageFile]):
    """
    Provides access to images referenced within a page.
    Only one copy will be returned if the usage is used on the same page multiple times.
    See :func:`PageObject.images` for more details.
    """

    def __init__(
        self,
        ids_function: Callable[[], list[str | list[str]]],
        get_function: Callable[[str | list[str] | tuple[str]], ImageFile],
    ) -> None:
        self.ids_function = ids_function
        self.get_function = get_function
        self.current = -1

    def __len__(self) -> int:
        return len(self.ids_function())

    def keys(self) -> list[str | list[str]]:
        return self.ids_function()

    def items(self) -> list[tuple[str | list[str], ImageFile]]:
        return [(x, self.get_function(x)) for x in self.ids_function()]

    @overload
    def __getitem__(self, index: int | str | list[str]) -> ImageFile:
        ...

    @overload
    def __getitem__(self, index: slice) -> Sequence[ImageFile]:
        ...

    def __getitem__(
        self, index: int | slice | str | list[str] | tuple[str]
    ) -> ImageFile | Sequence[ImageFile]:
        lst = self.ids_function()
        if isinstance(index, slice):
            indices = range(*index.indices(len(self)))
            lst = [lst[x] for x in indices]
            cls = type(self)
            return cls((lambda: lst), self.get_function)
        if isinstance(index, (str, list, tuple)):
            return self.get_function(index)
        if not isinstance(index, int):
            raise TypeError("Invalid sequence indices type")
        len_self = len(lst)
        if index < 0:
            # support negative indexes
            index += len_self
        if not (0 <= index < len_self):
            raise IndexError("Sequence index out of range")
        return self.get_function(lst[index])

    def __iter__(self) -> Iterator[ImageFile]:
        for image_id in self.ids_function():
            yield self.get_function(image_id)

    def __str__(self) -> str:
        p = [f"Image_{i}={n}" for i, n in enumerate(self.ids_function())]
        return f"[{', '.join(p)}]"


class PageObject(DictionaryObject):
    """
    PageObject represents a single page within a PDF file.

    Typically, these objects will be created by accessing the
    :attr:`pages<pypdf.PdfReader.pages>` property of the
    :class:`PdfReader<pypdf.PdfReader>` class, but it is
    also possible to create an empty page with the
    :meth:`create_blank_page()<pypdf._page.PageObject.create_blank_page>` static method.

    Args:
        pdf: PDF file the page belongs to.
        indirect_reference: Stores the original indirect reference to
            this object in its source PDF

    """

    original_page: "PageObject"  # very local use in writer when appending

    def __init__(
        self,
        pdf: PdfCommonDocProtocol | None = None,
        indirect_reference: IndirectObject | None = None,
    ) -> None:
        DictionaryObject.__init__(self)
        self.pdf = pdf
        self._content_stream_images: dict[str, ImageFile | None] | None = None
        self.indirect_reference = indirect_reference
        if not is_null_or_none(indirect_reference):
            assert indirect_reference is not None, "mypy"
            self.update(cast(DictionaryObject, indirect_reference.get_object()))

    def hash_bin(self) -> int:
        """
        Used to detect modified object.

        Note: this function is overloaded to return the same results
        as a DictionaryObject.

        Returns:
            Hash considering type and value.

        """
        return hash(
            (DictionaryObject, tuple(((k, v.hash_bin()) for k, v in self.items())))
        )

    def hash_value_data(self) -> bytes:
        data = super().hash_value_data()
        data += f"{id(self)}".encode()
        return data

    @property
    def user_unit(self) -> float:
        """
        A read-only positive number giving the size of user space units.

        It is in multiples of 1/72 inch. Hence a value of 1 means a user
        space unit is 1/72 inch, and a value of 3 means that a user
        space unit is 3/72 inch.
        """
        return cast(float, self.get(PageAttributes.USER_UNIT, 1))

    @staticmethod
    def create_blank_page(
        pdf: PdfCommonDocProtocol | None = None,
        width: float | Decimal | None = None,
        height: float | Decimal | None = None,
    ) -> "PageObject":
        """
        Return a new blank page.

        If ``width`` or ``height`` is ``None``, try to get the page size
        from the last page of *pdf*.

        Args:
            pdf: PDF file the page is within.
            width: The width of the new page expressed in default user
                space units.
            height: The height of the new page expressed in default user
                space units.

        Returns:
            The new blank page

        Raises:
            PageSizeNotDefinedError: if ``pdf`` is ``None`` or contains
                no page

        """
        page = PageObject(pdf)

        # Creates a new page (cf PDF Reference §7.7.3.3)
        page.__setitem__(NameObject(PageAttributes.TYPE), NameObject("/Page"))
        page.__setitem__(NameObject(PageAttributes.PARENT), NullObject())
        page.__setitem__(NameObject(PageAttributes.RESOURCES), DictionaryObject())
        if width is None or height is None:
            if pdf is not None and len(pdf.pages) > 0:
                lastpage = pdf.pages[len(pdf.pages) - 1]
                width = lastpage.mediabox.width
                height = lastpage.mediabox.height
            else:
                raise PageSizeNotDefinedError
        page.__setitem__(
            NameObject(PageAttributes.MEDIABOX), RectangleObject((0, 0, width, height))
        )

        return page

    def _get_ids_image(
        self,
        obj: DictionaryObject | None = None,
        ancest: list[str] | None = None,
        call_stack: list[Any] | None = None,
    ) -> list[str | list[str]]:
        if call_stack is None:
            call_stack = []
        _i = getattr(obj, "indirect_reference", None)
        if _i in call_stack:
            return []
        call_stack.append(_i)
        if self._content_stream_images is None:
            self._content_stream_images = self._parse_images_from_content_stream()
        if obj is None:
            obj = self
        if ancest is None:
            ancest = []
        lst: list[str | list[str]] = []
        resources = obj.get(PageAttributes.RESOURCES, NullObject()).get_object()
        if not isinstance(resources, DictionaryObject):
            if not is_null_or_none(resources):
                logger_warning(
                    "Resources are not a dictionary: %(resources)s",
                    source=__name__,
                    resources=resources,
                )
            resources = DictionaryObject()
        if Resources.XOBJECT not in resources:
            # Forms without XObject resources have no images inside them
            if len(ancest) > 0:
                return []
            # for inline images, cache dict entries are not None
            return [image_name for image_name, image_value in self._content_stream_images.items() if image_value]

        x_object = resources[Resources.XOBJECT].get_object()
        if not isinstance(x_object, DictionaryObject):
            logger_warning(
                "XObject resources are not a dictionary: %(x_object)s",
                source=__name__,
                x_object=x_object,
            )
            return []

        # Iterate through all XObject resources
        for o in x_object:
            entry = x_object[o]
            # Skip non-stream objects (only process StreamObject)
            if not isinstance(entry, StreamObject):
                continue
            if entry.get(ImageAttributes.SUBTYPE, "") == "/Image":
                # If it's an image, add it to lst for further processing
                lst.append(o if len(ancest) == 0 else [*ancest, o])
            else:
                # If it's a form, recursively search for images inside it
                # Forms may contain images that are Do-referenced in their content stream
                lst.extend(self._get_ids_image(entry, [*ancest, o], call_stack))

        # Removes duplicates and preserves order
        deduplicated = lst.copy()
        # A set for the membership check below; a list makes it O(n) per image.
        # lst can already hold inline image names: a form XObject with its own
        # /XObject resources returns them from the recursive call.
        # The lists in lst are images inside forms. They are unhashable and
        # never equal an inline image name, so they are left out.
        seen = {name for name in lst if isinstance(name, str)}

        # Add inline images from _content_stream_images
        for object_name, object_value in self._content_stream_images.items():
            # inline images have cache populated
            if object_name not in seen and object_value:
                deduplicated.append(object_name)
                seen.add(object_name)

        return deduplicated

    def _get_image(
        self,
        image_id: str | list[str] | tuple[str],
        obj: DictionaryObject | None = None,
    ) -> ImageFile:
        if obj is None:
            obj = cast(DictionaryObject, self)
        if isinstance(image_id, tuple):
            image_id = list(image_id)
        if isinstance(image_id, list) and len(image_id) == 1:
            image_id = image_id[0]
        xobjs: DictionaryObject | None = None
        resources = obj.get(PageAttributes.RESOURCES, NullObject()).get_object()
        if isinstance(resources, DictionaryObject) and Resources.XOBJECT in resources:
            xobjs = cast(DictionaryObject, resources[Resources.XOBJECT])
        elif not (image_id[0] == "~" and image_id[-1] == "~"):
            raise KeyError(
                f"Cannot access image object {image_id} without XObject resources"
            )
        if isinstance(image_id, str):
            if image_id[0] == "~" and image_id[-1] == "~":
                if self._content_stream_images is None:
                    self._content_stream_images = self._parse_images_from_content_stream()
                if image_id not in self._content_stream_images:
                    raise KeyError(f"Image {image_id} not found")
                image_file = self._content_stream_images[image_id]
                assert image_file is not None
                return image_file

            # Do-referenced image name (non-inline string keys like /Im0)
            assert xobjs is not None
            if image_id not in xobjs:
                raise KeyError(f"Image {image_id} not found")
            xobj = cast(DictionaryObject, xobjs[image_id])
            if xobj.get(ImageAttributes.SUBTYPE, "") != "/Image":
                raise KeyError(f"XObject {image_id} is not an image")

            # Check if displayed (in content stream)
            is_displayed = self._content_stream_images is not None and image_id in self._content_stream_images

            image_file = ImageFile(
                _indirect_reference=xobj.indirect_reference,
                _is_inline=False,
                _is_displayed=is_displayed
            )
            image_file._name_stem = image_id[1:]
            return image_file

        # in a subobject
        assert xobjs is not None
        ids = image_id[1:]
        return self._get_image(ids, cast(DictionaryObject, xobjs[image_id[0]]))

    @property
    def images(self) -> VirtualListImages:
        """
        Read-only property emulating a list of images on a page.

        Get a list of all images on the page. The key can be:
        - A string (for the top object)
        - A tuple (for images within XObject forms)
        - An integer

        Examples:
            * `reader.pages[0].images[0]`        # return first image
            * `reader.pages[0].images['/I0']`    # return image '/I0'
            * `reader.pages[0].images['/TP1','/Image1']` # return image '/Image1' within '/TP1' XObject form
            * `for img in reader.pages[0].images:` # loops through all objects

        Example usage:

            >>> from pypdf import PdfWriter
            >>> writer = PdfWriter()
            >>> page = writer.add_blank_page(800, 600)
            >>> images = page.images

        """
        return VirtualListImages(self._get_ids_image, self._get_image)

    @property
    def inline_images(self) -> NoReturn:
        """
        Return only inline images from the page.

        .. deprecated::
            Use :attr:`images` and filter by :attr:`ImageFile.is_inline` instead.
            This property has been removed in pypdf 7.0.

        Examples:
            >>> from pypdf import PdfWriter
            >>> writer = PdfWriter()
            >>> page = writer.add_blank_page(800,600)
            >>> for image_name, image_file in page.images.items():
            ...     if image_file.is_inline:
            ...         print(f"{image_name} is inline")
        """
        deprecation_with_replacement(
            "PageObject.inline_images",
            "PageObject.images",
            "7.0.0",
        )

    @inline_images.setter
    def inline_images(self, value: dict[str, ImageFile] | None) -> NoReturn:
        deprecation_no_replacement(
            "PageObject.inline_images",
            "7.0.0",
        )

    def _translate_value_inline_image(self, k: str, v: PdfObject) -> PdfObject:
        """Translate values used in inline image"""
        try:
            v = NameObject(_INLINE_IMAGE_VALUE_MAPPING[cast(str, v)])
        except (TypeError, KeyError) as exception:
            if isinstance(v, NameObject):
                # It is a custom name, thus we have to look in resources.
                # The only applicable case is for ColorSpace.
                resources = self.get("/Resources", NullObject()).get_object()
                if not isinstance(resources, DictionaryObject):
                    if not is_null_or_none(resources):
                        logger_warning(
                            "Resources are not a dictionary: %(resources)s",
                            source=__name__,
                            resources=resources,
                        )
                    resources = DictionaryObject()
                if "/ColorSpace" in resources and v in (
                    color_space := cast(DictionaryObject, resources["/ColorSpace"])
                ):
                    return color_space[v]
                raise PdfReadError(f"Cannot find resource entry {v} for {k}") from exception
        return v

    def _parse_images_from_content_stream(self) -> dict[str, ImageFile | None]:
        """Load images from content stream. Includes both inline images and Do-referenced images.

        This method scans the page content stream and extracts:

        1. **Inline images** (~0~, ~1~...): Embedded directly in content stream via BI/EI operators
           - is_inline=True, is_displayed=True, indirect_reference=None

        2. **Do-referenced objects** (/Im0, /Im1..., /Form1...): Referenced via "Do" operator
           - is_inline=False, is_displayed=True, indirect_reference=<image object>

        3. **Pure XObject images** (/I0, /Image1...): Defined in Resources only (not in content stream)
           - is_inline=False, is_displayed=False, indirect_reference=<image object>

        Returns:
            Dictionary mapping names to ImageFile instances (inline) or None (Do-referenced).
        """
        content = self.get_contents()
        if is_null_or_none(content):
            return {}
        imgs_data = []
        do_image_names: list[bytes] = []
        assert content is not None, "mypy"
        for param, ope in content.operations:
            if ope == b"INLINE IMAGE":
                imgs_data.append(
                    {"settings": param["settings"], "__streamdata__": param["data"]}
                )
            elif ope == b"Do" and param:
                do_image_names.append(param[0])  # First operand is the XObject name
            elif ope in (b"BI", b"EI", b"ID"):  # pragma: no cover
                raise PdfReadError(
                    f"{ope!r} operator met whereas not expected, "
                    "please share use case with pypdf dev team"
                )

        files: dict[str, ImageFile | None] = {}
        # Process Do-referenced objects first (images + forms, no subtype check)
        files = dict.fromkeys(list(map(str, do_image_names)), None)

        # Then process inline images
        for num, ii in enumerate(imgs_data):
            init = {
                "__streamdata__": ii["__streamdata__"],
                "/Length": len(ii["__streamdata__"]),
            }
            for k, v in ii["settings"].items():
                if k in {"/Length", "/L"}:  # no length is expected
                    continue
                if isinstance(v, list):
                    v = ArrayObject(
                        [self._translate_value_inline_image(k, x) for x in v]
                    )
                else:
                    v = self._translate_value_inline_image(k, v)
                if k in _INLINE_IMAGE_KEY_MAPPING:
                    k = NameObject(_INLINE_IMAGE_KEY_MAPPING[k])
                else:
                    logger_warning(
                        "Unknown inline image key %(key)s, keeping it as-is.",
                        source=__name__,
                        key=k,
                    )
                    k = NameObject(k)
                if k not in init:
                    init[k] = v
            ii["object"] = EncodedStreamObject.initialize_from_dictionary(init)

            image_file = ImageFile(
                _indirect_reference=None,
                _is_inline=True,
                _is_displayed=True
            )
            image_file._inline_image_data = ii["object"]
            image_file._name_stem = f"~{num}~"
            files[f"~{num}~"] = image_file

        return files

    @property
    def rotation(self) -> int:
        """
        The visual rotation of the page.

        This number has to be a multiple of 90 degrees: 0, 90, 180, or 270 are
        valid values. This property does not affect ``/Contents``.
        """
        rotate_obj = self.get(PageAttributes.ROTATE, 0)
        if is_null_or_none(rotate_obj):
            return 0
        return rotate_obj if isinstance(rotate_obj, int) else rotate_obj.get_object()

    @rotation.setter
    def rotation(self, r: float) -> None:
        self[NameObject(PageAttributes.ROTATE)] = NumberObject((((int(r) + 45) // 90) * 90) % 360)

    def transfer_rotation_to_content(self) -> None:
        """
        Apply the rotation of the page to the content and the media/crop/...
        boxes.

        It is recommended to apply this function before page merging.
        """
        r = -self.rotation  # rotation to apply is in the otherway
        self.rotation = 0
        mb = RectangleObject(self.mediabox)
        trsf = (
            Transformation()
            .translate(
                -float(mb.left + mb.width / 2), -float(mb.bottom + mb.height / 2)
            )
            .rotate(r)
        )
        pt1 = trsf.apply_on(mb.lower_left)
        pt2 = trsf.apply_on(mb.upper_right)
        trsf = trsf.translate(-min(pt1[0], pt2[0]), -min(pt1[1], pt2[1]))
        self.add_transformation(trsf, False)
        for b in ["/MediaBox", "/CropBox", "/BleedBox", "/TrimBox", "/ArtBox"]:
            if b in self:
                rr = RectangleObject(self[b])  # type: ignore[arg-type]
                pt1 = trsf.apply_on(rr.lower_left)
                pt2 = trsf.apply_on(rr.upper_right)
                self[NameObject(b)] = RectangleObject(
                    (
                        min(pt1[0], pt2[0]),
                        min(pt1[1], pt2[1]),
                        max(pt1[0], pt2[0]),
                        max(pt1[1], pt2[1]),
                    )
                )

    def rotate(self, angle: int) -> "PageObject":
        """
        Rotate a page clockwise by increments of 90 degrees.

        Args:
            angle: Angle to rotate the page. Must be an increment of 90 deg.

        Returns:
            The rotated PageObject

        """
        if angle % 90 != 0:
            raise ValueError("Rotation angle must be a multiple of 90")
        self[NameObject(PageAttributes.ROTATE)] = NumberObject(self.rotation + angle)
        return self

    def _merge_resources(
        self,
        original_resources: DictionaryObject,
        page2_resources: DictionaryObject,
        resource_type: Any,
        copy_original: bool = True,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        try:
            assert isinstance(self.indirect_reference, IndirectObject)
            pdf = self.indirect_reference.pdf
            is_pdf_writer = hasattr(
                pdf, "_add_object"
            )  # expect isinstance(pdf, PdfWriter)
        except (AssertionError, AttributeError):
            pdf = None
            is_pdf_writer = False

        def compute_unique_key(base_key: str) -> tuple[str, bool]:
            """
            Find a key that either doesn't already exist or has the same value
            (indicated by the bool)

            Args:
                base_key: An index is added to this to get the computed key

            Returns:
                A tuple (computed key, bool) where the boolean indicates
                if there is a resource of the given computed_key with the same
                value.

            """
            value = page2_type_resources.raw_get(base_key)
            # TODO: a possible improvement for writer, the indirect_reference
            # cannot be found because translated

            # try the current key first (e.g. "foo"), but otherwise iterate
            # through "foo-0", "foo-1", etc. new_res can contain only finitely
            # many keys, thus this'll eventually end, even if it's been crafted
            # to be maximally annoying.
            computed_key = base_key
            idx = 0
            while computed_key in merged_type_resources:
                if merged_type_resources.raw_get(computed_key) == value:
                    # there's already a resource of this name, with the exact
                    # same value
                    return computed_key, True
                computed_key = f"{base_key}-{idx}"
                idx += 1
            return computed_key, False

        if copy_original:
            merged_type_resources = DictionaryObject()
            original_type_resources = original_resources.get(resource_type, NullObject()).get_object()
            if not is_null_or_none(original_type_resources):
                merged_type_resources.update(original_type_resources)
        else:
            merged_type_resources = cast(DictionaryObject, original_resources[resource_type])
        page2_type_resources = cast(
            DictionaryObject, page2_resources.get(resource_type, NullObject()).get_object()
        )
        if is_null_or_none(page2_type_resources):
            page2_type_resources = DictionaryObject()
        rename_mapping = {}
        for key in page2_type_resources:
            unique_key, same_value = compute_unique_key(key)
            new_name = NameObject(unique_key)
            if key != unique_key:
                # we have to use a different name for this
                rename_mapping[key] = new_name

            if not same_value:
                if is_pdf_writer:
                    merged_type_resources[new_name] = page2_type_resources.raw_get(key).clone(pdf)
                    with contextlib.suppress(AttributeError):
                        merged_type_resources[new_name] = merged_type_resources[new_name].indirect_reference
                else:
                    merged_type_resources[new_name] = page2_type_resources.raw_get(key)
            lst = sorted(merged_type_resources.items())
            merged_type_resources.clear()
            for el in lst:
                merged_type_resources[el[0]] = el[1]
        return merged_type_resources, rename_mapping

    @staticmethod
    def _content_stream_rename(
        stream: ContentStream,
        rename: dict[Any, Any],
        pdf: PdfCommonDocProtocol | None,
    ) -> ContentStream:
        if not rename:
            return stream
        stream = ContentStream(stream, pdf)
        for operands, _operator in stream.operations:
            if isinstance(operands, list):
                for i, op in enumerate(operands):
                    if isinstance(op, NameObject):
                        operands[i] = rename.get(op, op)
            elif isinstance(operands, dict):
                for i, op in operands.items():
                    if isinstance(op, NameObject):
                        operands[i] = rename.get(op, op)
            else:
                # It's not expected to ever hit this branch.
                # The new content stream parses the data of the old one instead
                # of copying its operations, so the operands are a list or the
                # dictionary of an inline image.
                raise AssertionError(f"Type of operands is {type(operands)}")  # noqa: TRY004
        return stream

    @staticmethod
    def _add_transformation_matrix(
        contents: Any,
        pdf: PdfCommonDocProtocol | None,
        ctm: CompressedTransformationMatrix,
    ) -> ContentStream:
        """Add transformation matrix at the beginning of the given contents stream."""
        # A content stream is changed in place, without being serialized and parsed again.
        content_stream = contents if isinstance(contents, ContentStream) else ContentStream(contents, pdf)
        operands = [FloatObject(x) for x in ctm]
        if content_stream._operations or not content_stream._data:
            content_stream._operations.insert(0, (operands, b"cm"))
            content_stream._data = b""
        else:
            # The content is not parsed: the bytes of the operation are put in front, like in isolate_graphics_state().
            operation = BytesIO()
            for operand in operands:
                operand.write_to_stream(operation)
                operation.write(b" ")
            content_stream._data = operation.getvalue() + b"cm\n" + content_stream._data
        return content_stream

    def _get_contents_as_bytes(self) -> bytes | None:
        """
        Return the page contents as bytes.

        Returns:
            The ``/Contents`` object as bytes, or ``None`` if it doesn't exist.

        """
        if PageAttributes.CONTENTS in self:
            obj = self[PageAttributes.CONTENTS].get_object()
            if isinstance(obj, list):
                return b"".join(x.get_object().get_data() for x in obj)
            return cast(EncodedStreamObject, obj).get_data()
        return None

    def get_contents(self) -> ContentStream | None:
        """
        Access the page contents.

        Returns:
            The ``/Contents`` object, or ``None`` if it does not exist.
            ``/Contents`` is optional, as described in §7.7.3.3 of the PDF Reference.

        """
        if PageAttributes.CONTENTS in self:
            try:
                pdf = cast(IndirectObject, self.indirect_reference).pdf
            except AttributeError:
                pdf = None
            obj = self[PageAttributes.CONTENTS]
            if is_null_or_none(obj):
                return None
            resolved_object = obj.get_object()
            if not isinstance(resolved_object, (ArrayObject, StreamObject)):
                logger_warning(
                    "Page contents are not a stream or an array: %(contents)s",
                    source=__name__,
                    contents=resolved_object,
                )
                return None
            return ContentStream(resolved_object, pdf)
        return None

    def replace_contents(
        self, content: ContentStream | EncodedStreamObject | ArrayObject | None
    ) -> None:
        """
        Replace the page contents with the new content and nullify old objects
        Args:
            content: new content; if None delete the content field.
        """
        if not hasattr(self, "indirect_reference") or self.indirect_reference is None:
            # the page is not attached : the content is directly attached.
            self[NameObject(PageAttributes.CONTENTS)] = content
            return

        from pypdf._writer import PdfWriter  # noqa: PLC0415
        if not isinstance(self.indirect_reference.pdf, PdfWriter):
            deprecation(
                "Calling `PageObject.replace_contents()` for pages not assigned to a writer is deprecated "
                "and has been removed in pypdf 7.0.0. Attach the page to the writer first or use "
                "`PdfWriter(clone_from=...)` directly. The existing approach has proved being unreliable."
            )

        writer = self.indirect_reference.pdf
        # Resolve /Contents because it may be an indirect reference to an
        # ArrayObject. Without resolving it, an indirect contents array is not
        # recognized and its stream objects are left in the writer's object list.
        old_contents = self.get(PageAttributes.CONTENTS, None)
        if old_contents is not None:
            old_contents = old_contents.get_object()
        if isinstance(old_contents, ArrayObject):
            for reference in old_contents:
                if not isinstance(reference, IndirectObject):
                    # Direct objects are not part of the writer's object list.
                    continue
                writer._replace_object(indirect_reference=reference, obj=NullObject())

        if isinstance(content, ArrayObject):
            content = ArrayObject(writer._add_object(obj) for obj in content)

        if is_null_or_none(content):
            if PageAttributes.CONTENTS not in self:
                return
            contents_reference = self[PageAttributes.CONTENTS].indirect_reference
            assert contents_reference is not None, "mypy"
            writer._replace_object(indirect_reference=contents_reference, obj=NullObject())
            del self[PageAttributes.CONTENTS]
        elif not hasattr(self.get(PageAttributes.CONTENTS, None), "indirect_reference"):
            assert content is not None, "mypy"
            self[NameObject(PageAttributes.CONTENTS)] = writer._add_object(content)
        else:
            assert content is not None, "mypy"
            content.indirect_reference = self[
                PageAttributes.CONTENTS
            ].indirect_reference  # TODO: in the future may require generation management
            assert content.indirect_reference is not None, "mypy"
            writer._replace_object(indirect_reference=content.indirect_reference, obj=content)
        # forces recalculation of images
        self._content_stream_images = None

    def merge_page(
        self, page2: "PageObject", expand: bool = False, over: bool = True
    ) -> None:
        """
        Merge the content streams of two pages into one.

        Resource references (e.g. fonts) are maintained from both pages.
        The mediabox, cropbox, etc of this page are not altered.
        The parameter page's content stream will
        be added to the end of this page's content stream,
        meaning that it will be drawn after, or "on top" of this page.

        Args:
            page2: The page to be merged into this one. Should be
                an instance of :class:`PageObject<PageObject>`.
            over: set the page2 content over page1 if True (default) else under
            expand: If True, the current page dimensions will be
                expanded to accommodate the dimensions of the page to be merged.

        """
        self._merge_page(page2, over=over, expand=expand)

    def _merge_page(
        self,
        page2: "PageObject",
        page2_transformation: Callable[[Any], ContentStream] | None = None,
        ctm: CompressedTransformationMatrix | None = None,
        over: bool = True,
        expand: bool = False,
    ) -> None:
        # First we work on merging the resource dictionaries. This allows us
        # to find out what symbols in the content streams we might need to
        # rename.
        try:
            assert isinstance(self.indirect_reference, IndirectObject)
            if hasattr(self.indirect_reference.pdf, "_add_object"):  # to detect PdfWriter
                return self._merge_page_writer(
                    page2, page2_transformation, ctm, over, expand
                )
        except (AssertionError, AttributeError):
            pass

        new_resources = DictionaryObject()
        rename: dict[str, Any] = {}
        original_resources = cast(DictionaryObject, self.get(PageAttributes.RESOURCES, DictionaryObject()).get_object())
        page2_resources = cast(DictionaryObject, page2.get(PageAttributes.RESOURCES, DictionaryObject()).get_object())
        new_annotations = ArrayObject()

        for page in (self, page2):
            if PageAttributes.ANNOTS in page:
                annotations = page[PageAttributes.ANNOTS]
                if isinstance(annotations, ArrayObject):
                    new_annotations.extend(annotations)
        self[NameObject(PageAttributes.ANNOTS)] = new_annotations

        for resource_type in (
            Resources.EXT_G_STATE,
            Resources.COLOR_SPACE,
            Resources.PATTERN,
            Resources.SHADING,
            Resources.XOBJECT,
            Resources.FONT,
            Resources.PROPERTIES,
        ):
            merged_type_resources, rename_mapping = self._merge_resources(
                original_resources, page2_resources, resource_type
            )
            if merged_type_resources:
                new_resources[NameObject(resource_type)] = merged_type_resources
                rename.update(rename_mapping)

        # Combine /ProcSet sets, making sure there is a consistent order
        new_resources[NameObject(Resources.PROC_SET)] = ArrayObject(
            sorted(
                set(
                    _get_procedure_sets(original_resources)
                ).union(
                    set(_get_procedure_sets(page2_resources))
                )
            )
        )

        new_content_array = ArrayObject()
        original_content = self.get_contents()
        if original_content is not None:
            original_content.isolate_graphics_state()
            new_content_array.append(original_content)

        page2_content = page2.get_contents()
        if page2_content is not None:
            configuration = get_configuration()
            rect = getattr(page2, configuration.page_merge_box)
            page2_content.operations.insert(
                0,
                (
                    map(
                        FloatObject,
                        [
                            rect.left,
                            rect.bottom,
                            rect.width,
                            rect.height,
                        ],
                    ),
                    b"re",
                ),
            )
            page2_content.operations.insert(1, ([], b"W"))
            page2_content.operations.insert(2, ([], b"n"))
            if page2_transformation is not None:
                page2_content = page2_transformation(page2_content)
            page2_content = PageObject._content_stream_rename(
                page2_content, rename, self.pdf
            )
            page2_content.isolate_graphics_state()
            if over:
                new_content_array.append(page2_content)
            else:
                new_content_array.insert(0, page2_content)

        # if expanding the page to fit a new page, calculate the new media box size
        if expand:
            self._expand_mediabox(page2, ctm)

        self.replace_contents(ContentStream(new_content_array, self.pdf))
        self[NameObject(PageAttributes.RESOURCES)] = new_resources

        return None

    def _merge_page_writer(
        self,
        page2: "PageObject",
        page2_transformation: Callable[[Any], ContentStream] | None = None,
        ctm: CompressedTransformationMatrix | None = None,
        over: bool = True,
        expand: bool = False,
    ) -> None:
        # First we work on merging the resource dictionaries. This allows us
        # to find which symbols in the content streams we might need to
        # rename.
        assert isinstance(self.indirect_reference, IndirectObject)
        pdf = self.indirect_reference.pdf

        original_resources = _get_page_resources(self, inherit=False)
        if self.get(PageAttributes.RESOURCES, NullObject()).get_object() is not original_resources:
            # missing, null or malformed: the merged resources are stored in a new dictionary
            self[NameObject(PageAttributes.RESOURCES)] = original_resources
        page2_resources = _get_page_resources(page2, inherit=False)

        rename = {}
        for resource_type in (
            Resources.EXT_G_STATE,
            Resources.COLOR_SPACE,
            Resources.PATTERN,
            Resources.SHADING,
            Resources.XOBJECT,
            Resources.FONT,
            Resources.PROPERTIES,
        ):
            if not is_null_or_none(page2_resources.get(resource_type)):
                if is_null_or_none(original_resources.get(resource_type)):
                    original_resources[NameObject(resource_type)] = DictionaryObject()
                _, new_rename = self._merge_resources(
                    original_resources, page2_resources, resource_type, False
                )
                rename.update(new_rename)
        # Combine /ProcSet sets
        if not is_null_or_none(page2_resources.get(Resources.PROC_SET)):
            if is_null_or_none(original_resources.get(Resources.PROC_SET)):
                original_resources[NameObject(Resources.PROC_SET)] = ArrayObject()
            procedure_sets = cast(ArrayObject, original_resources[Resources.PROC_SET])
            for procedure_set in _get_procedure_sets(page2_resources):
                if procedure_set not in procedure_sets:
                    procedure_sets.append(procedure_set)
            procedure_sets.sort()

        if not is_null_or_none(page2.get(PageAttributes.ANNOTS, None)):
            annotations = self.get(PageAttributes.ANNOTS, NullObject()).get_object()
            if not isinstance(annotations, ArrayObject):
                if not is_null_or_none(annotations):
                    logger_warning(
                        "Annotations are not an array: %(annotations)s",
                        source=__name__,
                        annotations=annotations,
                    )
                annotations = ArrayObject()
                self[NameObject(PageAttributes.ANNOTS)] = annotations
            if ctm is None:
                transformation = Transformation()
            else:
                transformation = Transformation(ctm)
            page2_annotations = cast(ArrayObject, page2[PageAttributes.ANNOTS])
            configuration = get_configuration()
            if len(page2_annotations) > configuration.annotations_maximum_per_page:
                raise LimitReachedError(
                    f"Maximum annotations per page exceeded: "
                    f"{len(page2_annotations)} > {configuration.annotations_maximum_per_page}."
                )
            # Ensure we are working on a copy of the list. Otherwise, if both pages
            # are the same object, we might run into an infinite loop.
            for annotation in deepcopy(page2_annotations):
                annotation = annotation.get_object()
                annotation_copy = annotation.clone(
                    pdf,
                    ignore_fields=("/P", "/StructParent", "/Parent"),
                    force_duplicate=True,
                )
                rectangle = cast(ArrayObject, annotation["/Rect"])
                # Rotation and shear can move the other corners beyond this diagonal.
                points = [
                    transformation.apply_on((rectangle[0], rectangle[1]), True),  # Original lower-left corner.
                    transformation.apply_on((rectangle[2], rectangle[1]), True),  # Original lower-right corner.
                    transformation.apply_on((rectangle[0], rectangle[3]), True),  # Original upper-left corner.
                    transformation.apply_on((rectangle[2], rectangle[3]), True),  # Original upper-right corner.
                ]
                x_coordinates = [point[0] for point in points]
                y_coordinates = [point[1] for point in points]
                annotation_copy[NameObject("/Rect")] = ArrayObject(
                    (
                        min(x_coordinates),
                        min(y_coordinates),
                        max(x_coordinates),
                        max(y_coordinates),
                    )
                )
                if "/QuadPoints" in annotation:
                    quad_points = cast(ArrayObject, annotation["/QuadPoints"])
                    annotation_copy[NameObject("/QuadPoints")] = ArrayObject(
                        value
                        for i in range(0, len(quad_points), 2)
                        for value in transformation.apply_on((quad_points[i], quad_points[i + 1]), True)
                    )
                # The /Rect update above only repositions and resizes the
                # annotation's bounding box; it does not touch the
                # appearance stream's own coordinate system. See
                # transform_annotation_appearance for why that matters.
                from pypdf.generic._appearance_stream import (  # noqa: PLC0415
                    transform_annotation_appearance,
                )
                transform_annotation_appearance(annotation_copy, transformation)
                with contextlib.suppress(KeyError):
                    annotation_copy["/Popup"][NameObject("/Parent")] = annotation_copy.indirect_reference
                annotation_copy[NameObject("/P")] = self.indirect_reference
                annotations.append(annotation_copy.indirect_reference)

        new_content_array = ArrayObject()
        original_content = self.get_contents()
        if original_content is not None:
            original_content.isolate_graphics_state()
            new_content_array.append(original_content)

        page2_content = page2.get_contents()
        if page2_content is not None:
            configuration = get_configuration()
            rect = getattr(page2, configuration.page_merge_box)
            page2_content.operations.insert(
                0,
                (
                    map(
                        FloatObject,
                        [
                            rect.left,
                            rect.bottom,
                            rect.width,
                            rect.height,
                        ],
                    ),
                    b"re",
                ),
            )
            page2_content.operations.insert(1, ([], b"W"))
            page2_content.operations.insert(2, ([], b"n"))
            if page2_transformation is not None:
                page2_content = page2_transformation(page2_content)
            page2_content = PageObject._content_stream_rename(
                page2_content, rename, self.pdf
            )
            page2_content.isolate_graphics_state()
            if over:
                new_content_array.append(page2_content)
            else:
                new_content_array.insert(0, page2_content)

        # if expanding the page to fit a new page, calculate the new media box size
        if expand:
            self._expand_mediabox(page2, ctm)

        self.replace_contents(new_content_array)

    def _expand_mediabox(
        self, page2: "PageObject", ctm: CompressedTransformationMatrix | None
    ) -> None:
        corners1 = (
            self.mediabox.left.as_numeric(),
            self.mediabox.bottom.as_numeric(),
            self.mediabox.right.as_numeric(),
            self.mediabox.top.as_numeric(),
        )
        corners2 = (
            page2.mediabox.left.as_numeric(),
            page2.mediabox.bottom.as_numeric(),
            page2.mediabox.left.as_numeric(),
            page2.mediabox.top.as_numeric(),
            page2.mediabox.right.as_numeric(),
            page2.mediabox.top.as_numeric(),
            page2.mediabox.right.as_numeric(),
            page2.mediabox.bottom.as_numeric(),
        )
        if ctm is not None:
            ctm = tuple(float(x) for x in ctm)  # type: ignore[assignment]
            new_x = tuple(
                ctm[0] * corners2[i] + ctm[2] * corners2[i + 1] + ctm[4]
                for i in range(0, 8, 2)
            )
            new_y = tuple(
                ctm[1] * corners2[i] + ctm[3] * corners2[i + 1] + ctm[5]
                for i in range(0, 8, 2)
            )
        else:
            new_x = corners2[0:8:2]
            new_y = corners2[1:8:2]
        lowerleft = (min(new_x), min(new_y))
        upperright = (max(new_x), max(new_y))
        lowerleft = (min(corners1[0], lowerleft[0]), min(corners1[1], lowerleft[1]))
        upperright = (
            max(corners1[2], upperright[0]),
            max(corners1[3], upperright[1]),
        )

        self.mediabox.lower_left = lowerleft
        self.mediabox.upper_right = upperright

    def merge_transformed_page(
        self,
        page2: "PageObject",
        ctm: CompressedTransformationMatrix | Transformation,
        over: bool = True,
        expand: bool = False,
    ) -> None:
        """
        Similar to :meth:`~pypdf._page.PageObject.merge_page`, but a transformation
        matrix is applied to the merged stream.

        Args:
          page2: The page to be merged into this one.
          ctm: a 6-element tuple containing the operands of the
                 transformation matrix
          over: set the page2 content over page1 if True (default) else under
          expand: Whether the page should be expanded to fit the dimensions
            of the page to be merged.

        """
        if isinstance(ctm, Transformation):
            ctm = ctm.ctm
        self._merge_page(
            page2,
            lambda page2_content: PageObject._add_transformation_matrix(
                page2_content, page2.pdf, ctm
            ),
            ctm,
            over,
            expand,
        )

    def merge_scaled_page(
        self, page2: "PageObject", scale: float, over: bool = True, expand: bool = False
    ) -> None:
        """
        Similar to :meth:`~pypdf._page.PageObject.merge_page`, but the stream to be merged
        is scaled by applying a transformation matrix.

        Args:
          page2: The page to be merged into this one.
          scale: The scaling factor
          over: set the page2 content over page1 if True (default) else under
          expand: Whether the page should be expanded to fit the
            dimensions of the page to be merged.

        """
        op = Transformation().scale(scale, scale)
        self.merge_transformed_page(page2, op, over, expand)

    def merge_rotated_page(
        self,
        page2: "PageObject",
        rotation: float,
        over: bool = True,
        expand: bool = False,
    ) -> None:
        """
        Similar to :meth:`~pypdf._page.PageObject.merge_page`, but the stream to be merged
        is rotated by applying a transformation matrix.

        Args:
          page2: The page to be merged into this one.
          rotation: The angle of the rotation, in degrees
          over: set the page2 content over page1 if True (default) else under
          expand: Whether the page should be expanded to fit the
            dimensions of the page to be merged.

        """
        op = Transformation().rotate(rotation)
        self.merge_transformed_page(page2, op, over, expand)

    def merge_translated_page(
        self,
        page2: "PageObject",
        tx: float,
        ty: float,
        over: bool = True,
        expand: bool = False,
    ) -> None:
        """
        Similar to :meth:`~pypdf._page.PageObject.merge_page`, but the stream to be
        merged is translated by applying a transformation matrix.

        Args:
          page2: the page to be merged into this one.
          tx: The translation on X axis
          ty: The translation on Y axis
          over: set the page2 content over page1 if True (default) else under
          expand: Whether the page should be expanded to fit the
            dimensions of the page to be merged.

        """
        op = Transformation().translate(tx, ty)
        self.merge_transformed_page(page2, op, over, expand)

    def add_transformation(
        self,
        ctm: Transformation | CompressedTransformationMatrix,
        expand: bool = False,
    ) -> None:
        """
        Apply a transformation matrix to the page.

        Args:
            ctm: A 6-element tuple containing the operands of the
                transformation matrix. Alternatively, a
                :py:class:`Transformation<pypdf.Transformation>`
                object can be passed.

        See :doc:`/user/cropping-and-transforming`.

        """
        if isinstance(ctm, Transformation):
            ctm = ctm.ctm
        content = self.get_contents()
        if content is not None:
            content = PageObject._add_transformation_matrix(content, self.pdf, ctm)
            content.isolate_graphics_state()
            self.replace_contents(content)
        # if expanding the page to fit a new page, calculate the new media box size
        if expand:
            corners = [
                self.mediabox.left.as_numeric(),
                self.mediabox.bottom.as_numeric(),
                self.mediabox.left.as_numeric(),
                self.mediabox.top.as_numeric(),
                self.mediabox.right.as_numeric(),
                self.mediabox.top.as_numeric(),
                self.mediabox.right.as_numeric(),
                self.mediabox.bottom.as_numeric(),
            ]

            ctm = tuple(float(x) for x in ctm)  # type: ignore[assignment]
            new_x = [
                ctm[0] * corners[i] + ctm[2] * corners[i + 1] + ctm[4]
                for i in range(0, 8, 2)
            ]
            new_y = [
                ctm[1] * corners[i] + ctm[3] * corners[i + 1] + ctm[5]
                for i in range(0, 8, 2)
            ]

            self.mediabox.lower_left = (min(new_x), min(new_y))
            self.mediabox.upper_right = (max(new_x), max(new_y))

    def scale(self, sx: float, sy: float) -> None:
        """
        Scale a page by the given factors by applying a transformation matrix
        to its content and updating the page size.

        This updates the various page boundaries (bleedbox, trimbox, etc.)
        and the contents of the page.

        Args:
            sx: The scaling factor on horizontal axis.
            sy: The scaling factor on vertical axis.

        """
        self.add_transformation((sx, 0, 0, sy, 0, 0))
        self.bleedbox = self.bleedbox.scale(sx, sy)
        self.trimbox = self.trimbox.scale(sx, sy)
        self.artbox = self.artbox.scale(sx, sy)
        self.cropbox = self.cropbox.scale(sx, sy)
        self.mediabox = self.mediabox.scale(sx, sy)

        if PageAttributes.ANNOTS in self:
            annotations = self[PageAttributes.ANNOTS]
            if isinstance(annotations, ArrayObject):
                for annotation in annotations:
                    annotation_obj = annotation.get_object()
                    if AnnotationDictionaryAttributes.Rect in annotation_obj:
                        rectangle = annotation_obj[AnnotationDictionaryAttributes.Rect]
                        if isinstance(rectangle, ArrayObject):
                            rectangle[0] = FloatObject(float(rectangle[0]) * sx)
                            rectangle[1] = FloatObject(float(rectangle[1]) * sy)
                            rectangle[2] = FloatObject(float(rectangle[2]) * sx)
                            rectangle[3] = FloatObject(float(rectangle[3]) * sy)

        if PageAttributes.VP in self:
            viewports = self[PageAttributes.VP]
            if not isinstance(viewports, ArrayObject):
                # /VP has to be an array, but a single dictionary is scaled as well.
                viewports = ArrayObject([viewports])
            for viewport in viewports:
                viewport_obj = viewport.get_object()
                bbox = viewport_obj.get("/BBox") if isinstance(viewport_obj, DictionaryObject) else None
                if isinstance(bbox, IndirectObject):
                    bbox = bbox.get_object()
                if not isinstance(bbox, ArrayObject) or len(bbox) != 4:
                    logger_warning(
                        "Not scaling the viewport without a valid /BBox: %(viewport)s",
                        source=__name__,
                        viewport=viewport_obj,
                    )
                    continue
                viewport_obj[NameObject("/BBox")] = RectangleObject(bbox).scale(sx, sy)

    def scale_by(self, factor: float) -> None:
        """
        Scale a page by the given factor by applying a transformation matrix to
        its content and updating the page size.

        Args:
            factor: The scaling factor (for both X and Y axis).

        """
        self.scale(factor, factor)

    def scale_to(self, width: float, height: float) -> None:
        """
        Scale a page to the specified dimensions by applying a transformation
        matrix to its content and updating the page size.

        Args:
            width: The new width.
            height: The new height.

        """
        sx = width / float(self.mediabox.width)
        sy = height / float(self.mediabox.height)
        self.scale(sx, sy)

    def compress_content_streams(self, level: int = -1) -> None:
        """
        Compress the size of this page by joining all content streams and
        applying a FlateDecode filter.

        However, it is possible that this function will perform no action if
        content stream compression becomes "automatic".
        """
        content = self.get_contents()
        if content is not None:
            content_obj = content.flate_encode(level)
            try:
                content.indirect_reference.pdf._objects[  # type: ignore[union-attr]
                    content.indirect_reference.idnum - 1  # type: ignore[union-attr]
                ] = content_obj
            except AttributeError as exception:
                if self.indirect_reference is not None and hasattr(
                    self.indirect_reference.pdf, "_add_object"
                ):
                    self.replace_contents(content_obj)
                else:
                    raise ValueError("Page must be part of a PdfWriter") from exception

    @property
    def page_number(self) -> int | None:
        """
        Read-only property which returns the page number within the PDF file.

        Returns:
            Page number; None if the page is not attached to a PDF.

        """
        if self.indirect_reference is None:
            return None
        page_number: int | None = self.indirect_reference.pdf._get_page_number_by_indirect(
            self.indirect_reference
        )
        return page_number

    def _debug_for_extract(self) -> str:  # pragma: no cover
        out = ""
        for ope, op in ContentStream(
            self["/Contents"].get_object(), self.pdf, "bytes"
        ).operations:
            if op == b"TJ":
                s = [x for x in ope[0] if isinstance(x, str)]
            else:
                s = []
            out += op.decode("utf-8") + " " + "".join(s) + ope.__repr__() + "\n"
        out += "\n=============================\n"
        try:
            for fo in self[PageAttributes.RESOURCES]["/Font"]:  # type: ignore[index]
                out += fo + "\n"
                out += self[PageAttributes.RESOURCES]["/Font"][fo].__repr__() + "\n"  # type: ignore[index]
                try:
                    enc_repr = self[PageAttributes.RESOURCES]["/Font"][fo][  # type: ignore[index]
                        "/Encoding"
                    ].__repr__()
                    out += enc_repr + "\n"
                except MemoryError:  # pragma: no cover  # TODO: BLE001
                    raise
                except Exception:
                    pass
                try:
                    out += (
                        self[PageAttributes.RESOURCES]["/Font"][fo][  # type: ignore[index]
                            "/ToUnicode"
                        ]
                        .get_data()
                        .decode()
                        + "\n"
                    )
                except MemoryError:  # pragma: no cover  # TODO: BLE001
                    raise
                except Exception:
                    pass

        except KeyError:
            out += "No Font\n"
        return out

    def _extract_text(
        self,
        obj: DictionaryObject,
        pdf: Any,
        orientations: tuple[int, ...] = (0, 90, 180, 270),
        space_width: float | None = None,
        content_key: str | None = PageAttributes.CONTENTS,
        visitor_operand_before: Callable[[Any, Any, Any, Any], None] | None = None,
        visitor_operand_after: Callable[[Any, Any, Any, Any], None] | None = None,
        visitor_text: Callable[[Any, Any, Any, Any, Any], None] | None = None,
        *,
        known_ids: set[int] | None = None,
        traversal_state: _TraversalState | None = None
    ) -> str:
        """
        See extract_text for most arguments.

        Args:
            content_key: indicate the default key where to extract data
                None = the object; this allows reusing the function on an XObject
                default = "/Content"

        """
        if known_ids is None:
            known_ids = set()
        if traversal_state is None:
            traversal_state = _TraversalState()

        resources_dict = _get_page_resources(obj)
        if not resources_dict:
            # No resources means no text is possible (no font); we consider the
            # file as not damaged, no need to check for TJ or Tj
            return ""

        font_resources: dict[str, DictionaryObject] = {}
        fonts: dict[str, Font] = {}
        if font_resources_dict := _get_font_resources(resources_dict):
            for font_resource in font_resources_dict:
                try:
                    font_resource_object = cast(DictionaryObject, font_resources_dict[font_resource].get_object())
                    font_resources[font_resource] = font_resource_object
                    fonts[font_resource] = Font.from_font_resource(font_resource_object)
                    # Override space width, if the user supplied a space_width value
                    if isinstance(space_width, (float, int)):
                        fonts[font_resource].space_width = space_width
                except (AttributeError, TypeError):
                    pass

        from ._text_extraction import _get_content_stream_for_text  # noqa: PLC0415

        content = _get_content_stream_for_text(
            obj,
            pdf,
            content_key,
            has_visitor=any(
                visitor is not None for visitor in (visitor_operand_before, visitor_operand_after, visitor_text)
            ),
        )
        if content is None:
            return ""
        # We check all strings are TextStringObjects. ByteStringObjects
        # are strings where the byte->string encoding was unknown, so adding
        # them to the text here would be gibberish.

        # Initialize the extractor with the necessary parameters
        extractor = TextExtraction()
        extractor.initialize_extraction(orientations, visitor_text, font_resources, fonts)

        for operands, operator in content.operations:
            if visitor_operand_before is not None:
                visitor_operand_before(operator, operands, extractor.cm_matrix, extractor.tm_matrix)
            # Multiple operators are handled here
            if operator == b"'":
                extractor.process_operation(b"T*", [])
                extractor.process_operation(b"Tj", operands)
            elif operator == b'"' and len(operands) >= 3:
                extractor.process_operation(b"Tw", [operands[0]])
                extractor.process_operation(b"Tc", [operands[1]])
                extractor.process_operation(b"T*", [])
                extractor.process_operation(b"Tj", operands[2:])
            elif operator == b"TJ":
                if operands and isinstance(operands[0], ArrayObject):
                    for op in operands[0]:
                        # A name is a str too, but not text to show
                        if isinstance(op, (str, bytes)) and not isinstance(op, NameObject):
                            extractor.process_operation(b"Tj", [op])
                        if isinstance(op, (int, float, NumberObject, FloatObject)):
                            extractor.process_tj_offset(float(op))
            elif operator == b"TD" and len(operands) >= 2:
                # a non-numeric ty leaves the leading unchanged, like a non-numeric TL
                if isinstance(operands[1], (int, float)):
                    extractor.process_operation(b"TL", [-operands[1]])
                extractor.process_operation(b"Td", operands)
            elif operator == b"Do" and operands:
                extractor.output += extractor.text
                if visitor_text is not None:
                    visitor_text(
                        extractor.text,
                        extractor.memo_cm,
                        extractor.memo_tm,
                        extractor.font_resource,
                        extractor.font_size,
                    )
                try:
                    if extractor.output[-1] != "\n":
                        extractor.output += "\n"
                        if visitor_text is not None:
                            visitor_text(
                                "\n",
                                extractor.memo_cm,
                                extractor.memo_tm,
                                extractor.font_resource,
                                extractor.font_size,
                            )
                except IndexError:
                    pass
                try:
                    xform_text = self._extract_text__xform(
                        resources_dict=resources_dict,
                        operands=operands,
                        orientations=orientations,
                        space_width=space_width,
                        visitor_operand_before=visitor_operand_before,
                        visitor_operand_after=visitor_operand_after,
                        visitor_text=visitor_text,
                        known_ids=known_ids,
                        traversal_state=traversal_state
                    )
                    if xform_text is not None:
                        text = xform_text
                        extractor.output += text
                        # Nothing else to do: each text piece inside the form has
                        # already been reported via visitor_text while the form was
                        # being extracted recursively (issue #4079).
                except MemoryError:  # pragma: no cover  # TODO: BLE001
                    raise
                except Exception as exception:
                    logger_warning(
                        "Impossible to decode XFormObject %(operand)s: %(exception)s",
                        source=__name__,
                        operand=operands[0],
                        exception=exception,
                    )
                finally:
                    extractor.text = ""
                    extractor.memo_cm = extractor.cm_matrix.copy()
                    extractor.memo_tm = extractor.tm_matrix.copy()
            else:
                extractor.process_operation(operator, operands)
            if visitor_operand_after is not None:
                visitor_operand_after(operator, operands, extractor.cm_matrix, extractor.tm_matrix)
        extractor.output += extractor.text  # just in case
        if extractor.text != "" and visitor_text is not None:
            visitor_text(
                extractor.text,
                extractor.memo_cm,
                extractor.memo_tm,
                extractor.font_resource,
                extractor.font_size,
            )
        return extractor.output

    def _extract_text__xform(
        self,
        *,
        resources_dict: DictionaryObject,
        operands: Any,
        orientations: tuple[int, ...] = (0, 90, 180, 270),
        space_width: float | None = None,
        visitor_operand_before: Callable[[Any, Any, Any, Any], None] | None = None,
        visitor_operand_after: Callable[[Any, Any, Any, Any], None] | None = None,
        visitor_text: Callable[[Any, Any, Any, Any, Any], None] | None = None,
        known_ids: set[int],
        traversal_state: _TraversalState
    ) -> str | None:
        xobj = cast(DictionaryObject, resources_dict["/XObject"])
        xform = cast(EncodedStreamObject, xobj[operands[0]])
        if xform["/Subtype"] == NameObject("/Image"):
            return None

        xform_id = id(xform)
        if xform_id in known_ids:
            logger_warning(
                "Detected cyclic form XObject reference, skipping %(operand)s.",
                source=__name__,
                operand=operands[0]
            )
            return ""

        configuration = get_configuration()
        if traversal_state.entry_count >= configuration.xform_maximum_invocations_per_extraction:
            if not traversal_state.has_logged:
                traversal_state.has_logged = True
                logger_warning(
                    (
                        "Exceeded %(limit)d form XObject invocations while extracting text; "
                        "further form content is skipped."
                    ),
                    source=__name__,
                    limit=configuration.xform_maximum_invocations_per_extraction
                )
            return ""

        traversal_state.entry_count += 1
        known_ids.add(xform_id)
        try:
            text = self.extract_xform_text(
                xform,
                orientations,
                space_width,
                visitor_operand_before,
                visitor_operand_after,
                visitor_text,
                known_ids=known_ids,
                traversal_state=traversal_state,
            )
        finally:
            known_ids.discard(xform_id)
        return text

    def _layout_mode_fonts(self) -> dict[str, Font]:
        """
        Get fonts formatted for "layout" mode text extraction.

        Returns:
            Dict[str, Font]: dictionary of Font instances keyed by font name

        """
        # Font retrieval logic adapted from pypdf.PageObject._extract_text()
        obj: Any = self
        fonts: dict[str, Font] = {}
        visited: set[int] = set()
        while True:
            obj_id = id(obj)
            if obj_id in visited:
                logger_warning("Detected cycle in /Parent hierarchy when retrieving fonts.", source=__name__)
                break
            visited.add(obj_id)

            resources_dict: Any = obj.get(PageAttributes.RESOURCES, DictionaryObject()).get_object()
            if not isinstance(resources_dict, DictionaryObject):
                logger_warning(
                    "Page resources are not a dictionary: %(resources)s",
                    source=__name__,
                    resources=resources_dict,
                )
                resources_dict = DictionaryObject()
            if self.pdf is not None and (font_resources := _get_font_resources(resources_dict)):
                for font_name in font_resources:
                    font_object = font_resources[font_name]
                    if isinstance(font_object, DictionaryObject):
                        fonts[font_name] = Font.from_font_resource(font_object)

            parent = obj.get("/Parent", NullObject()).get_object()
            if not isinstance(parent, DictionaryObject):
                break
            obj = parent

        return fonts

    def _layout_mode_text(
        self,
        space_vertically: bool = True,
        scale_weight: float = 1.25,
        strip_rotated: bool = True,
        debug_path: Path | None = None,
        font_height_weight: float = 1,
    ) -> str:
        """
        Get text preserving fidelity to source PDF text layout.

        Args:
            space_vertically: include blank lines inferred from y distance + font
                height. Defaults to True.
            scale_weight: multiplier for string length when calculating weighted
                average character width. Defaults to 1.25.
            strip_rotated: Removes text that is rotated w.r.t. to the page from
                layout mode output. Defaults to True.
            debug_path (Path | None): if supplied, must target a directory.
                creates the following files with debug information for layout mode
                functions if supplied:
                  - fonts.json: output of self._layout_mode_fonts
                  - tjs.json: individual text render ops with corresponding transform matrices
                  - bts.json: text render ops left justified and grouped by BT/ET operators
                  - bt_groups.json: BT/ET operations grouped by rendered y-coord (aka lines)
                Defaults to None.
            font_height_weight: multiplier for font height when calculating
                blank lines. Defaults to 1.

        Returns:
            str: multiline string containing page text in a fixed width format that
                closely adheres to the rendered layout in the source pdf.

        """
        fonts = self._layout_mode_fonts()
        if debug_path:  # pragma: no cover
            import json  # noqa: PLC0415

            debug_path.joinpath("fonts.json").write_text(
                json.dumps(fonts, indent=2, default=asdict),
                "utf-8"
            )

        contents = self.get("/Contents")
        if contents is not None:
            contents = contents.get_object()
        if not isinstance(contents, (ArrayObject, StreamObject)):
            # No content can be extracted (certainly an empty page).
            return ""

        ops = iter(ContentStream(contents, self.pdf, "bytes").operations)
        bt_groups = _layout_mode.text_show_operations(
            ops, fonts, strip_rotated, debug_path
        )

        if not bt_groups:
            return ""

        ty_groups = _layout_mode.y_coordinate_groups(bt_groups, debug_path)

        char_width = _layout_mode.fixed_char_width(bt_groups, scale_weight)

        return _layout_mode.fixed_width_page(ty_groups, char_width, space_vertically, font_height_weight)

    def extract_text(
        self,
        *args: Any,
        orientations: int | tuple[int, ...] = (0, 90, 180, 270),
        space_width: float | None = None,
        visitor_operand_before: Callable[[Any, Any, Any, Any], None] | None = None,
        visitor_operand_after: Callable[[Any, Any, Any, Any], None] | None = None,
        visitor_text: Callable[[Any, Any, Any, Any, Any], None] | None = None,
        extraction_mode: Literal["plain", "layout"] = "plain",
        **kwargs: Any,
    ) -> str:
        """
        Locate all text drawing commands, in the order they are provided in the
        content stream, and extract the text.

        This works well for some PDF files, but poorly for others, depending on
        the generator used. This will be refined in the future.

        Do not rely on the order of text coming out of this function, as it
        will change if this function is made more sophisticated.

        Arabic and Hebrew are extracted in the correct order.
        If required a custom RTL range of characters can be defined;
        see function set_custom_rtl.

        Additionally you can provide visitor methods to get informed on all
        operations and all text objects.
        For example in some PDF files this can be useful to parse tables.

        Args:
            orientations: list of orientations extract_text will look for
                default = (0, 90, 180, 270)
                note: currently only 0 (up),90 (turned left), 180 (upside down),
                270 (turned right)
                Silently ignored in "layout" mode.
            space_width: override default space width
                Silently ignored in "layout" mode.
            visitor_operand_before: function to be called before processing an operation.
                It has four arguments: operator, operand-arguments,
                current transformation matrix and text matrix.
                Ignored with a warning in "layout" mode.
            visitor_operand_after: function to be called after processing an operation.
                It has four arguments: operator, operand-arguments,
                current transformation matrix and text matrix.
                Ignored with a warning in "layout" mode.
            visitor_text: function to be called when extracting some text at some position.
                It has five arguments: text, current transformation matrix,
                text matrix, font-dictionary and font-size.
                The font-dictionary may be None in case of unknown fonts.
                If not None it may e.g. contain key "/BaseFont" with value "/Arial,Bold".
                Ignored with a warning in "layout" mode.
            extraction_mode (Literal["plain", "layout"]): "plain" for legacy functionality,
                "layout" for experimental layout mode functionality.
                NOTE: orientations, space_width, and visitor_* parameters are NOT respected
                in "layout" mode.

        kwargs:
            layout_mode_space_vertically (bool): include blank lines inferred from
                y distance + font height. Defaults to True.
            layout_mode_scale_weight (float): multiplier for string length when calculating
                weighted average character width. Defaults to 1.25.
            layout_mode_strip_rotated (bool): layout mode does not support rotated text.
                Set to False to include rotated text anyway. If rotated text is discovered,
                layout will be degraded and a warning will result. Defaults to True.
            layout_mode_debug_path (Path | None): if supplied, must target a directory.
                creates the following files with debug information for layout mode
                functions if supplied:

                  - fonts.json: output of self._layout_mode_fonts
                  - tjs.json: individual text render ops with corresponding transform matrices
                  - bts.json: text render ops left justified and grouped by BT/ET operators
                  - bt_groups.json: BT/ET operations grouped by rendered y-coord (aka lines)
            layout_mode_font_height_weight (float): multiplier for font height when calculating
                blank lines. Defaults to 1.

        Returns:
            The extracted text

        """
        if extraction_mode not in ["plain", "layout"]:
            raise ValueError(f"Invalid text extraction mode '{extraction_mode}'")
        if extraction_mode == "layout":
            for visitor in (
                "visitor_operand_before",
                "visitor_operand_after",
                "visitor_text",
            ):
                if locals()[visitor]:
                    logger_warning(
                        "Argument %(visitor)s is ignored in layout mode",
                        source=__name__,
                        visitor=visitor,
                    )
            return self._layout_mode_text(
                space_vertically=kwargs.get("layout_mode_space_vertically", True),
                scale_weight=kwargs.get("layout_mode_scale_weight", 1.25),
                strip_rotated=kwargs.get("layout_mode_strip_rotated", True),
                debug_path=kwargs.get("layout_mode_debug_path"),
                font_height_weight=kwargs.get("layout_mode_font_height_weight", 1)
            )
        if len(args) >= 1:
            if isinstance(args[0], str):
                if len(args) >= 3:
                    if isinstance(args[2], (tuple, int)):
                        orientations = args[2]
                    else:
                        raise TypeError(f"Invalid positional parameter {args[2]}")
                if len(args) >= 4:
                    if isinstance(args[3], (float, int)):
                        space_width = args[3]
                    else:
                        raise TypeError(f"Invalid positional parameter {args[3]}")
            elif isinstance(args[0], (tuple, int)):
                orientations = args[0]
                if len(args) >= 2:
                    if isinstance(args[1], (float, int)):
                        space_width = args[1]
                    else:
                        raise TypeError(f"Invalid positional parameter {args[1]}")
            else:
                raise TypeError(f"Invalid positional parameter {args[0]}")

        if isinstance(orientations, int):
            orientations = (orientations,)

        return self._extract_text(
            self,
            self.pdf,
            orientations,
            space_width,
            PageAttributes.CONTENTS,
            visitor_operand_before,
            visitor_operand_after,
            visitor_text,
        )

    def extract_xform_text(
        self,
        xform: EncodedStreamObject,
        orientations: tuple[int, ...] = (0, 90, 270, 360),
        space_width: float | None = None,
        visitor_operand_before: Callable[[Any, Any, Any, Any], None] | None = None,
        visitor_operand_after: Callable[[Any, Any, Any, Any], None] | None = None,
        visitor_text: Callable[[Any, Any, Any, Any, Any], None] | None = None,
        *,
        known_ids: set[int] | None = None,
        traversal_state: Any | None = None
    ) -> str:
        """
        Extract text from an XObject.

        Args:
            xform:
            orientations:
            space_width: override default space width
            visitor_operand_before:
            visitor_operand_after:
            visitor_text:
            known_ids:
            traversal_state:

        Returns:
            The extracted text

        """
        # The type hint would have to use an internal type otherwise, which is not desired.
        assert traversal_state is None or isinstance(traversal_state, _TraversalState)
        return self._extract_text(
            xform,
            self.pdf,
            orientations,
            space_width,
            None,
            visitor_operand_before,
            visitor_operand_after,
            visitor_text,
            known_ids=known_ids,
            traversal_state=traversal_state,
        )

    def _get_fonts(self) -> tuple[set[str], set[str]]:
        """
        Get the names of embedded fonts and unembedded fonts.

        Returns:
            A tuple (set of embedded fonts, set of unembedded fonts)

        """
        obj = self.get_object()
        assert isinstance(obj, DictionaryObject)
        fonts: set[str] = set()
        embedded: set[str] = set()
        fonts, embedded = _get_fonts_walk(obj, fonts, embedded)
        unembedded = fonts - embedded
        return embedded, unembedded

    mediabox = _create_rectangle_accessor(PageAttributes.MEDIABOX, ())
    """A :class:`RectangleObject<pypdf.generic.RectangleObject>`, expressed in
    default user space units, defining the boundaries of the physical medium on
    which the page is intended to be displayed or printed."""

    cropbox = _create_rectangle_accessor("/CropBox", (PageAttributes.MEDIABOX,))
    """
    A :class:`RectangleObject<pypdf.generic.RectangleObject>`, expressed in
    default user space units, defining the visible region of default user
    space.

    When the page is displayed or printed, its contents are to be clipped
    (cropped) to this rectangle and then imposed on the output medium in some
    implementation-defined manner. Default value: same as
    :attr:`mediabox<mediabox>`.
    """

    bleedbox = _create_rectangle_accessor("/BleedBox", ("/CropBox", PageAttributes.MEDIABOX))
    """A :class:`RectangleObject<pypdf.generic.RectangleObject>`, expressed in
    default user space units, defining the region to which the contents of the
    page should be clipped when output in a production environment."""

    trimbox = _create_rectangle_accessor("/TrimBox", ("/CropBox", PageAttributes.MEDIABOX))
    """A :class:`RectangleObject<pypdf.generic.RectangleObject>`, expressed in
    default user space units, defining the intended dimensions of the finished
    page after trimming."""

    artbox = _create_rectangle_accessor("/ArtBox", ("/CropBox", PageAttributes.MEDIABOX))
    """A :class:`RectangleObject<pypdf.generic.RectangleObject>`, expressed in
    default user space units, defining the extent of the page's meaningful
    content as intended by the page's creator."""

    @property
    def annotations(self) -> ArrayObject | None:
        if "/Annots" not in self:
            return None
        annotations = self["/Annots"].get_object()
        if not isinstance(annotations, ArrayObject):
            logger_warning(
                "Annotations are not an array: %(annotations)s",
                source=__name__,
                annotations=annotations,
            )
            return None
        return annotations

    @annotations.setter
    def annotations(self, value: ArrayObject | None) -> None:
        """
        Set the annotations array of the page.

        Typically you do not want to set this value, but append to it.
        If you append to it, remember to add the object first to the writer
        and only add the indirect object.
        """
        if value is None:
            if "/Annots" not in self:
                return
            del self[NameObject("/Annots")]
        else:
            self[NameObject("/Annots")] = value

    def add_action(self, trigger: PageTrigger, action: Action) -> None:
        """
        Add an action which will launch on the given trigger event of this page.

        Args:
            trigger: The action trigger to use.
            action: The action to be done.

        Example:
            >>> from pypdf import PdfWriter
            >>> from pypdf.actions import JavaScript, PageTrigger
            >>> writer = PdfWriter()
            >>> page = writer.add_blank_page(595, 842)
            >>> # Display the page number when the page is opened
            >>> page.add_action(PageTrigger("open"), JavaScript("app.alert('This is page ' + this.pageNum);"))
            >>> # Display the page number when the page is closed
            >>> page.add_action(PageTrigger("close"), JavaScript("app.alert('This is page ' + this.pageNum);"))
        """
        return Action._create_new(self, trigger, action)

    def delete_action(self, trigger: PageTrigger) -> None:
        """
        Delete all actions associated with an open or close trigger event of this page.

        Args:
            trigger: An open or close trigger.

        Example:
            >>> from pypdf import PdfWriter
            >>> from pypdf.actions import JavaScript, PageTrigger
            >>> writer = PdfWriter()
            >>> page = writer.add_blank_page(595, 842)
            >>> page.add_action(PageTrigger("open"), JavaScript("app.alert('This is page ' + this.pageNum);"))
            >>> page.add_action(PageTrigger("close"), JavaScript("app.alert('This is page ' + this.pageNum);"))
            >>> # Delete all actions triggered by a page open
            >>> page.delete_action(PageTrigger("open"))
            >>> # Delete all actions triggered by a page close
            >>> page.delete_action(PageTrigger("close"))
        """
        return Action._delete(self, trigger)


def _get_kid_position(
    kids: ArrayObject, ind: IndirectObject, index: int, pages: Sequence[PageObject]
) -> int:
    """
    Position in ``kids`` of the reference to the page at document ``index``.

    A page can be referenced more than once, so ``kids.index()`` may find the
    wrong reference.
    """
    if len(kids) == len(pages) and kids[index] == ind:
        return index  # flat page tree, as PdfWriter keeps it
    occurrences = kids.count(ind)
    if occurrences > 1 and sum(ind == page.indirect_reference for page in pages) == occurrences:
        earlier = sum(ind == page.indirect_reference for page in pages[:index])
        return [i for i, kid in enumerate(kids) if kid == ind][earlier]
    return kids.index(ind)


class _VirtualList(Sequence[PageObject]):
    def __init__(
        self,
        length_function: Callable[[], int],
        get_function: Callable[[int], PageObject],
    ) -> None:
        self.length_function = length_function
        self.get_function = get_function
        self.current = -1

    def __len__(self) -> int:
        return self.length_function()

    @overload
    def __getitem__(self, index: int) -> PageObject:
        ...

    @overload
    def __getitem__(self, index: slice) -> Sequence[PageObject]:
        ...

    def __getitem__(
        self, index: int | slice
    ) -> PageObject | Sequence[PageObject]:
        if isinstance(index, slice):
            indices = range(*index.indices(len(self)))
            cls = type(self)
            return cls(indices.__len__, lambda idx: self[indices[idx]])
        if not isinstance(index, int):
            raise TypeError("Sequence indices must be integers")
        len_self = len(self)
        if index < 0:
            # support negative indexes
            index += len_self
        if not (0 <= index < len_self):
            raise IndexError("Sequence index out of range")
        return self.get_function(index)

    def __delitem__(self, index: int | slice) -> None:
        if isinstance(index, slice):
            r = list(range(*index.indices(len(self))))
            # pages have to be deleted from last to first
            r.sort()
            r.reverse()
            for p in r:
                del self[p]  # recursive call
            return
        if not isinstance(index, int):
            raise TypeError("Index must be integers")
        len_self = len(self)
        if index < 0:
            # support negative indexes
            index += len_self
        if not (0 <= index < len_self):
            raise IndexError("Index out of range")
        ind = self[index].indirect_reference
        assert ind is not None
        page_ref = ind  # ind moves up the tree below; page_ref keeps the narrowed type
        parent: PdfObject | None = cast(DictionaryObject, ind.get_object()).get(
            "/Parent", None
        )
        first = True
        while parent is not None:
            parent = cast(DictionaryObject, parent.get_object())
            try:
                kids = cast(ArrayObject, parent["/Kids"])
                i = _get_kid_position(kids, page_ref, index, self) if first else kids.index(ind)
                del kids[i]
                first = False
                try:
                    assert ind is not None
                    del ind.pdf.flattened_pages[index]  # case of page in a Reader
                except MemoryError:  # pragma: no cover  # TODO: BLE001
                    raise
                except Exception:  # pragma: no cover
                    pass
                if "/Count" in parent:
                    parent[NameObject("/Count")] = NumberObject(
                        cast(int, parent["/Count"]) - 1
                    )
                if len(cast(ArrayObject, parent["/Kids"])) == 0:
                    # No more objects in this part of this subtree
                    ind = parent.indirect_reference
                parent = parent.get("/Parent", None)
            except ValueError as exception:  # from index
                if first:
                    raise PdfReadError(f"Page not found in page tree: {ind}") from exception
                break

    def __iter__(self) -> Iterator[PageObject]:
        for i in range(len(self)):
            yield self[i]

    def __str__(self) -> str:
        p = [f"PageObject({i})" for i in range(self.length_function())]
        return f"[{', '.join(p)}]"


def _get_fonts_walk(
    obj: DictionaryObject,
    fnt: set[str],
    emb: set[str],
) -> tuple[set[str], set[str]]:
    """
    Get the set of all fonts and all embedded fonts.

    Args:
        obj: Page resources dictionary
        fnt: font
        emb: embedded fonts

    Returns:
        A tuple (fnt, emb)

    If there is a key called 'BaseFont', that is a font that is used in the document.
    If there is a key called 'FontName' and another key in the same dictionary object
    that is called 'FontFilex' (where x is null, 2, or 3), then that fontname is
    embedded.

    We create and add to two sets, fnt = fonts used and emb = fonts embedded.

    """
    fontkeys = ("/FontFile", "/FontFile2", "/FontFile3")

    def process_font(f: PdfObject) -> None:
        nonlocal fnt, emb
        f = cast(DictionaryObject, f.get_object())  # to be sure
        if "/BaseFont" in f:
            fnt.add(cast(str, f["/BaseFont"]))

        if (
            ("/CharProcs" in f)
            or (
                "/FontDescriptor" in f
                and any(
                    x in cast(DictionaryObject, f["/FontDescriptor"]) for x in fontkeys
                )
            )
            or (
                "/DescendantFonts" in f
                and "/FontDescriptor"
                in cast(
                    DictionaryObject,
                    cast(ArrayObject, f["/DescendantFonts"])[0].get_object(),
                )
                and any(
                    x
                    in cast(
                        DictionaryObject,
                        cast(
                            DictionaryObject,
                            cast(ArrayObject, f["/DescendantFonts"])[0].get_object(),
                        )["/FontDescriptor"],
                    )
                    for x in fontkeys
                )
            )
        ):
            # the list comprehension ensures there is FontFile
            try:
                emb.add(cast(str, f["/BaseFont"]))
            except KeyError:
                emb.add("(" + cast(str, f["/Subtype"]) + ")")

    if "/DR" in obj and "/Font" in cast(DictionaryObject, obj["/DR"]):
        for f in cast(
            DictionaryObject, cast(DictionaryObject, obj["/DR"])["/Font"]
        ).values():
            process_font(f)
    if "/Resources" in obj:
        resources = cast(DictionaryObject, obj["/Resources"]).get_object()
        if not isinstance(resources, DictionaryObject):
            if not is_null_or_none(resources):
                logger_warning(
                    "Resources are not a dictionary: %(resources)s",
                    source=__name__,
                    resources=resources,
                )
            resources = DictionaryObject()
        if "/Font" in resources:
            for f in cast(DictionaryObject, resources["/Font"]).values():
                process_font(f)
        if "/XObject" in resources:
            for x in cast(DictionaryObject, resources["/XObject"]).values():
                _get_fonts_walk(cast(DictionaryObject, x.get_object()), fnt, emb)
    if "/Annots" in obj:
        for a in cast(ArrayObject, obj["/Annots"]):
            _get_fonts_walk(cast(DictionaryObject, a.get_object()), fnt, emb)
    if "/AP" in obj:
        # /N is optional, and may refer to a missing object
        normal = cast(DictionaryObject, obj["/AP"]).get("/N")
        if normal is not None:
            normal = normal.get_object()
        if isinstance(normal, StreamObject):
            # /Type is optional in an appearance stream
            _get_fonts_walk(normal, fnt, emb)
        elif isinstance(normal, DictionaryObject):
            # One appearance stream per state, e.g. /Off and /Yes of a check box
            for a in normal.values():
                _get_fonts_walk(cast(DictionaryObject, a.get_object()), fnt, emb)
        elif not is_null_or_none(normal):
            logger_warning(
                "The normal appearance is not a stream or a dictionary: %(normal)s",
                source=__name__,
                normal=normal,
            )
    return fnt, emb  # return the sets for each page
