"""The pictures inside a PDF, saved as files Claude can look at.

Course decks and slide PDFs often keep their content in images: charts, flow diagrams, tables,
example emails. `main.py extract <pdf> --images` saves them under the search index folder, page
by page, so Claude views only the pages whose text layer says too little.

Nothing beyond pypdf is needed: JPEG images (most slide exports) are saved byte for byte, and
plain pixel images are written as PNG with the standard library. A picture whose colour layer is
one flat colour (its shape kept in a transparency mask) is saved as that mask, dark on white.
Backgrounds (the same image on most pages) and small icons are left out. Anything else is listed
with the reason it was skipped.
"""

import hashlib
import struct
import zlib
from dataclasses import dataclass, field
from pathlib import Path

from pypdf import PdfReader
from pypdf.generic import ArrayObject, DictionaryObject, IndirectObject

from src.core.config import Settings

MIN_SIDE = 120  # images narrower or shorter than this are icons, bullets or logos
LITTLE_TEXT = 40  # words: a page with fewer than this keeps its content somewhere else
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
PLAIN_FILTERS = ("/FlateDecode", "/LZWDecode", "/RunLengthDecode", "/ASCIIHexDecode", "/ASCII85Decode")
FLAT_JPEG_BYTES_PER_BLOCK = 1.5  # a one-colour JPEG is about 1 byte per 8x8 block, any detail far more
INVERT = bytes(range(255, -1, -1))  # byte translation table: flips every bit


@dataclass(frozen=True)
class SavedImage:
    page: int
    path: Path
    width: int
    height: int


@dataclass
class PdfImages:
    """What `save_images` did: the files it saved and what it left out, page by page."""

    saved: list[SavedImage] = field(default_factory=list)
    skipped: list[tuple[int, str]] = field(default_factory=list)  # (page, reason)
    backgrounds: int = 0  # images left out because they repeat on most pages
    icons: int = 0  # images left out as too small to carry content
    invisible: int = 0  # images left out because their mask hides them completely


def images_folder(settings: Settings, pdf: Path) -> Path:
    """Where the pictures of `pdf` go (under the search index folder, safe to delete)."""
    relative = settings.relative(pdf)
    if Path(relative).is_absolute():  # outside the project: keep it apart, by name
        relative = f"_outside/{pdf.name}"
    return settings.paths.search_index / "images" / relative


def image_pages(pdf: Path) -> dict[int, int]:
    """Page number → how many images big enough to carry content sit on it (no decoding)."""
    reader = PdfReader(pdf)
    counts: dict[int, int] = {}
    for number, page in enumerate(reader.pages, start=1):
        big = [image for image in _page_images(page) if not _is_icon(image)]
        if big:
            counts[number] = len(big)
    return counts


def pages_to_look_at(page_words: dict[int, int], with_images: dict[int, int]) -> list[int]:
    """Pages with little text but images on them: their content is likely in the pictures."""
    return sorted(page for page, count in with_images.items() if count and page_words.get(page, 0) < LITTLE_TEXT)


def save_images(pdf: Path, folder: Path) -> PdfImages:
    """Save the pictures of every page as p<page>-<n>.jpg or .png in `folder`."""
    reader = PdfReader(pdf)
    pages = [_page_images(page) for page in reader.pages]
    digests = [[_digest(image) for image in images] for images in pages]
    pages_with: dict[str, set[int]] = {}
    for number, page_digests in enumerate(digests, start=1):
        for digest in page_digests:
            pages_with.setdefault(digest, set()).add(number)
    background_limit = len(pages) / 2

    result = PdfImages()
    written: set[str] = set()
    folder.mkdir(parents=True, exist_ok=True)
    for number, (images, page_digests) in enumerate(zip(pages, digests), start=1):
        count = 0
        for image, digest in zip(images, page_digests):
            if len(pages) > 1 and len(pages_with[digest]) > background_limit:
                result.backgrounds += 1
                continue
            if _is_icon(image):
                result.icons += 1
                continue
            if _invisible(image):
                result.invisible += 1
                continue
            if digest in written:  # the same picture again on a later page: saved once
                continue
            try:
                extension, data = _encode(image)
            except _Unsupported as reason:
                result.skipped.append((number, str(reason)))
                continue
            count += 1
            target = folder / f"p{number}-{count}.{extension}"
            target.write_bytes(data)
            written.add(digest)
            result.saved.append(SavedImage(number, target, int(image["/Width"]), int(image["/Height"])))
    return result


class _Unsupported(Exception):
    """An image this module can't turn into a viewable file."""


def _page_images(page: DictionaryObject) -> list[DictionaryObject]:
    """Image XObjects on a page, including those inside form XObjects."""
    found: list[DictionaryObject] = []
    seen_forms: set[int] = set()

    def walk(resources: object) -> None:
        resources = _resolve(resources)
        if not isinstance(resources, DictionaryObject):
            return
        xobjects = _resolve(resources.get("/XObject"))
        if not isinstance(xobjects, DictionaryObject):
            return
        for name in xobjects:
            obj = _resolve(xobjects.get(name))
            if not isinstance(obj, DictionaryObject):
                continue
            subtype = obj.get("/Subtype")
            if subtype == "/Image":
                found.append(obj)
            elif subtype == "/Form" and id(obj) not in seen_forms:
                seen_forms.add(id(obj))
                walk(obj.get("/Resources"))

    walk(page.get("/Resources"))
    return found


def _resolve(value: object) -> object:
    return value.get_object() if isinstance(value, IndirectObject) else value


def _is_icon(image: DictionaryObject) -> bool:
    return int(image.get("/Width", 0)) < MIN_SIDE or int(image.get("/Height", 0)) < MIN_SIDE


def _digest(image: DictionaryObject) -> str:
    """Same picture, same digest: the stored bytes (its mask's too) plus the size."""
    parts = [_raw(image)]
    mask = _resolve(image.get("/SMask"))
    if isinstance(mask, DictionaryObject):
        parts.append(_raw(mask))
    parts.append(repr((image.get("/Width"), image.get("/Height"))).encode())
    return hashlib.sha1(b"".join(parts)).hexdigest()


def _raw(stream: DictionaryObject) -> bytes:
    return bytes(getattr(stream, "_data", None) or stream.get_data())


def _filters(image: DictionaryObject) -> list[str]:
    value = _resolve(image.get("/Filter"))
    if value is None:
        return []
    if isinstance(value, ArrayObject):
        return [str(_resolve(item)) for item in value]
    return [str(value)]


def _encode(image: DictionaryObject) -> tuple[str, bytes]:
    """The file extension and bytes of a viewable copy of `image`."""
    if image.get("/ImageMask"):
        raise _Unsupported("a stencil mask, not a picture")
    shape = _shape_from_mask(image)
    if shape is not None:
        return "png", shape
    filters = _filters(image)
    last = filters[-1] if filters else None
    if last == "/DCTDecode":
        return "jpg", image.get_data()
    if last in ("/JPXDecode", "/JBIG2Decode", "/CCITTFaxDecode"):
        raise _Unsupported(f"{last[1:]} images can't be saved without an imaging library")
    if last is not None and last not in PLAIN_FILTERS:
        raise _Unsupported(f"unknown image filter {last}")
    return "png", _png_from_pixels(image)


def _shape_from_mask(image: DictionaryObject) -> bytes | None:
    """A grey PNG of the soft mask, dark where the picture shows, when the colour layer is one
    flat colour: then the picture (text, an icon, a phone outline) is all in the mask, and the
    colour layer alone would look like a black or empty box."""
    mask = _resolve(image.get("/SMask"))
    if not isinstance(mask, DictionaryObject) or not _flat(image):
        return None
    mask_filters = _filters(mask)
    if mask_filters and mask_filters[-1] not in PLAIN_FILTERS:
        return None
    bits = int(mask.get("/BitsPerComponent", 8))
    if bits not in (1, 2, 4, 8):
        return None
    width, height = int(mask["/Width"]), int(mask["/Height"])
    data = mask.get_data()
    decode = _resolve(mask.get("/Decode"))
    already_inverted = isinstance(decode, ArrayObject) and [float(_resolve(v)) for v in decode[:2]] == [1.0, 0.0]
    if not already_inverted:  # mask: white = shows; we want the picture dark on white
        data = bytes(data).translate(INVERT)
    return _png(width, height, bits, 0, data, (width * bits + 7) // 8)


def _invisible(image: DictionaryObject) -> bool:
    """True when the soft mask is fully transparent: the picture never shows on the page."""
    mask = _resolve(image.get("/SMask"))
    if not isinstance(mask, DictionaryObject):
        return False
    mask_filters = _filters(mask)
    if mask_filters and mask_filters[-1] not in PLAIN_FILTERS:
        return False
    decode = _resolve(mask.get("/Decode"))
    if isinstance(decode, ArrayObject) and [float(_resolve(v)) for v in decode[:2]] == [1.0, 0.0]:
        return False  # an inverted mask: zero bytes mean fully shown
    data = mask.get_data()
    return bool(data) and not data.strip(b"\x00")


def _flat(image: DictionaryObject) -> bool:
    """True when the colour layer is one colour all over."""
    width, height = int(image.get("/Width", 0)), int(image.get("/Height", 0))
    if not width or not height:
        return False
    filters = _filters(image)
    if filters and filters[-1] == "/DCTDecode":
        # can't decode JPEG here, but a one-colour JPEG costs about a byte per 8x8 block
        return len(_raw(image)) < FLAT_JPEG_BYTES_PER_BLOCK * (width * height / 64)
    if filters and filters[-1] not in PLAIN_FILTERS:
        return False
    if int(image.get("/BitsPerComponent", 8)) != 8:
        return False
    data = image.get_data()
    pixels = width * height
    if not pixels or len(data) % pixels:
        return False
    size = len(data) // pixels
    return data == data[:size] * pixels


def _png_from_pixels(image: DictionaryObject) -> bytes:
    width, height = int(image["/Width"]), int(image["/Height"])
    bits = int(image.get("/BitsPerComponent", 8))
    space, palette = _colour_space(image.get("/ColorSpace"))
    data = image.get_data()

    if space == "indexed":
        if bits not in (1, 2, 4, 8):
            raise _Unsupported(f"{bits}-bit palette images")
        return _png(width, height, bits, 3, data, (width * bits + 7) // 8, palette)
    if space == "gray":
        if bits not in (1, 2, 4, 8):
            raise _Unsupported(f"{bits}-bit grey images")
        return _png(width, height, bits, 0, data, (width * bits + 7) // 8)
    if bits != 8:
        raise _Unsupported(f"{bits}-bit colour images")
    if space == "rgb":
        return _png(width, height, 8, 2, data, width * 3)
    if space == "cmyk":
        return _png(width, height, 8, 2, _cmyk_to_rgb(data, width * height), width * 3)
    raise _Unsupported(f"colour space {space}")


def _colour_space(value: object) -> tuple[str, bytes | None]:
    """('rgb' | 'gray' | 'cmyk' | 'indexed' | other, the palette for indexed images)."""
    value = _resolve(value)
    if value is None:
        return "gray", None
    if isinstance(value, ArrayObject) and value:
        family = str(_resolve(value[0]))
        if family == "/ICCBased":
            components = int(_resolve(value[1]).get("/N", 3))
            return {1: "gray", 3: "rgb", 4: "cmyk"}.get(components, family), None
        if family == "/Indexed":
            base, _ = _colour_space(value[1])
            if base != "rgb":
                raise _Unsupported("palette images not based on RGB")
            lookup = _resolve(value[3])
            table = lookup.get_data() if hasattr(lookup, "get_data") else bytes(getattr(lookup, "original_bytes", lookup))
            entries = int(_resolve(value[2])) + 1
            return "indexed", bytes(table[: entries * 3])
        if family in ("/CalRGB", "/Lab"):
            return "rgb", None
        if family == "/CalGray":
            return "gray", None
        return family, None
    return {"/DeviceRGB": "rgb", "/DeviceGray": "gray", "/DeviceCMYK": "cmyk"}.get(str(value), str(value)), None


def _cmyk_to_rgb(data: bytes, pixels: int) -> bytes:
    out = bytearray(pixels * 3)
    for i in range(min(pixels, len(data) // 4)):
        c, m, y, k = data[4 * i : 4 * i + 4]
        white = 255 - k
        out[3 * i : 3 * i + 3] = bytes(((255 - c) * white // 255, (255 - m) * white // 255, (255 - y) * white // 255))
    return bytes(out)


def _png(width: int, height: int, bits: int, colour_type: int, data: bytes, stride: int, palette: bytes | None = None) -> bytes:
    """A PNG file from rows of pixels (no filtering, one IDAT chunk)."""
    if len(data) < stride * height:
        raise _Unsupported("the picture's data is shorter than its size says")
    rows = b"".join(b"\x00" + data[row * stride : (row + 1) * stride] for row in range(height))
    header = struct.pack(">IIBBBBB", width, height, bits, colour_type, 0, 0, 0)
    chunks = [(b"IHDR", header)]
    if palette is not None:
        chunks.append((b"PLTE", palette))
    chunks += [(b"IDAT", zlib.compress(rows, 6)), (b"IEND", b"")]
    return PNG_SIGNATURE + b"".join(
        struct.pack(">I", len(body)) + tag + body + struct.pack(">I", zlib.crc32(tag + body) & 0xFFFFFFFF)
        for tag, body in chunks
    )
