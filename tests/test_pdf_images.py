"""Pictures inside PDFs: saved for viewing, with backgrounds and icons left out."""

import struct
import zlib
from pathlib import Path

from pypdf import PdfWriter
from pypdf.generic import (
    ArrayObject,
    ByteStringObject,
    DecodedStreamObject,
    DictionaryObject,
    IndirectObject,
    NameObject,
    NumberObject,
)
from typer.testing import CliRunner

from src.cli import app
from src.ingestion.pdf_images import PNG_SIGNATURE, image_pages, pages_to_look_at, save_images

FAKE_JPEG = b"\xff\xd8 not a real jpeg, saved byte for byte \xff\xd9"


def _image(width: int, height: int, data: bytes, *, kind: str = "/DCTDecode", colour: object = "/DeviceRGB", bits: int = 8) -> DecodedStreamObject:
    stream = DecodedStreamObject()
    stream.set_data(data)
    stream.update(
        {
            NameObject("/Type"): NameObject("/XObject"),
            NameObject("/Subtype"): NameObject("/Image"),
            NameObject("/Width"): NumberObject(width),
            NameObject("/Height"): NumberObject(height),
            NameObject("/ColorSpace"): colour if not isinstance(colour, str) else NameObject(colour),
            NameObject("/BitsPerComponent"): NumberObject(bits),
        }
    )
    if kind:
        stream[NameObject("/Filter")] = NameObject(kind)
    return stream


def _deck(path: Path, pages: list[list[object]]) -> Path:
    """A PDF whose pages hold the given images (streams, or shared references to one)."""
    writer = PdfWriter()
    for images in pages:
        page = writer.add_blank_page(720, 405)
        xobjects = DictionaryObject()
        for number, image in enumerate(images):
            ref = image if isinstance(image, IndirectObject) else writer._add_object(image)
            xobjects[NameObject(f"/Im{number}")] = ref
        page[NameObject("/Resources")] = DictionaryObject({NameObject("/XObject"): xobjects})
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as handle:
        writer.write(handle)
    return path


def _png_chunks(data: bytes) -> dict[bytes, bytes]:
    assert data.startswith(PNG_SIGNATURE)
    chunks: dict[bytes, bytes] = {}
    at = len(PNG_SIGNATURE)
    while at < len(data):
        (length,) = struct.unpack(">I", data[at : at + 4])
        tag, body = data[at + 4 : at + 8], data[at + 8 : at + 8 + length]
        (crc,) = struct.unpack(">I", data[at + 8 + length : at + 12 + length])
        assert crc == zlib.crc32(tag + body) & 0xFFFFFFFF
        chunks[tag] = body
        at += 12 + length
    return chunks


def test_saves_jpegs_as_they_are_and_pixels_as_png(tmp_path: Path) -> None:
    pixels = bytes(i % 256 for i in range(130 * 130 * 3))
    pdf = _deck(tmp_path / "deck.pdf", [[_image(200, 150, FAKE_JPEG)], [_image(130, 130, pixels, kind="")]])

    result = save_images(pdf, tmp_path / "out")

    assert [(image.page, image.path.name) for image in result.saved] == [(1, "p1-1.jpg"), (2, "p2-1.png")]
    assert (tmp_path / "out" / "p1-1.jpg").read_bytes() == FAKE_JPEG
    chunks = _png_chunks((tmp_path / "out" / "p2-1.png").read_bytes())
    assert struct.unpack(">IIBB", chunks[b"IHDR"][:10]) == (130, 130, 8, 2)  # 8-bit RGB
    rows = zlib.decompress(chunks[b"IDAT"])
    assert len(rows) == 130 * (1 + 130 * 3)
    assert rows[1 : 1 + 390] == pixels[:390]


def test_leaves_out_backgrounds_and_icons(tmp_path: Path) -> None:
    background = _image(2048, 1363, b"\xff\xd8 background \xff\xd9")
    writer = PdfWriter()
    shared = writer._add_object(background)
    pages = [[shared], [shared, _image(40, 40, b"\xff\xd8 icon \xff\xd9")], [shared, _image(600, 400, FAKE_JPEG)]]
    # build with the same writer so the background is one shared object on every page
    for images in pages:
        page = writer.add_blank_page(720, 405)
        xobjects = DictionaryObject()
        for number, image in enumerate(images):
            xobjects[NameObject(f"/Im{number}")] = image if isinstance(image, IndirectObject) else writer._add_object(image)
        page[NameObject("/Resources")] = DictionaryObject({NameObject("/XObject"): xobjects})
    pdf = tmp_path / "deck.pdf"
    with pdf.open("wb") as handle:
        writer.write(handle)

    result = save_images(pdf, tmp_path / "out")

    assert [(image.page, image.width, image.height) for image in result.saved] == [(3, 600, 400)]
    assert (result.backgrounds, result.icons) == (3, 1)
    assert image_pages(pdf) == {1: 1, 2: 1, 3: 2}  # icons don't count, backgrounds do


def test_grey_and_palette_pictures_become_png(tmp_path: Path) -> None:
    grey = _image(120, 120, bytes(120 * 120), kind="", colour="/DeviceGray")
    palette = ArrayObject(
        [NameObject("/Indexed"), NameObject("/DeviceRGB"), NumberObject(1), ByteStringObject(b"\x00\x00\x00\xff\xff\xff")]
    )
    indexed = _image(121, 121, bytes(121 * 121), kind="", colour=palette)
    pdf = _deck(tmp_path / "deck.pdf", [[grey], [indexed]])

    result = save_images(pdf, tmp_path / "out")

    first, second = (_png_chunks(image.path.read_bytes()) for image in result.saved)
    assert first[b"IHDR"][9] == 0 and b"PLTE" not in first  # grey
    assert second[b"IHDR"][9] == 3 and second[b"PLTE"] == b"\x00\x00\x00\xff\xff\xff"  # palette


def test_formats_it_cant_save_are_reported(tmp_path: Path) -> None:
    pdf = _deck(tmp_path / "deck.pdf", [[_image(300, 300, b"jpx data", kind="/JPXDecode")]])

    result = save_images(pdf, tmp_path / "out")

    assert result.saved == []
    assert result.skipped == [(1, "JPXDecode images can't be saved without an imaging library")]


def test_a_flat_colour_picture_is_saved_as_its_mask(tmp_path: Path) -> None:
    # slides often draw text or a phone outline as one flat colour cut out by a soft mask:
    # the colour layer alone is a black box, so the mask is what's worth seeing
    width, height = 200, 150
    mask_pixels = bytes((255 if 50 <= x < 150 else 0) for _ in range(height) for x in range(width))
    detailed = bytes(i % 256 for i in range(width * height * 3))
    writer = PdfWriter()
    pictures = []
    for colour_layer, kind in [
        (bytes(width * height * 3), ""),  # flat black pixels
        (b"\xff\xd8" + bytes(300) + b"\xff\xd9", "/DCTDecode"),  # a JPEG far too small to hold detail
        (detailed, ""),  # real pixels: saved as they are, mask or not
    ]:
        mask = _image(width, height, mask_pixels, kind="", colour="/DeviceGray")
        picture = _image(width, height, colour_layer, kind=kind)
        picture[NameObject("/SMask")] = writer._add_object(mask)
        pictures.append(writer._add_object(picture))
    for picture in pictures:
        page = writer.add_blank_page(720, 405)
        page[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/XObject"): DictionaryObject({NameObject("/Im0"): picture})}
        )
    pdf = tmp_path / "deck.pdf"
    with pdf.open("wb") as handle:
        writer.write(handle)

    result = save_images(pdf, tmp_path / "out")

    assert [image.path.name for image in result.saved] == ["p1-1.png", "p2-1.png", "p3-1.png"]
    for shape in result.saved[:2]:
        chunks = _png_chunks(shape.path.read_bytes())
        assert chunks[b"IHDR"][9] == 0  # grey
        first_row = zlib.decompress(chunks[b"IDAT"])[1 : 1 + width]
        assert first_row[0] == 255 and first_row[100] == 0  # outside the shape white, inside dark
    assert _png_chunks(result.saved[2].path.read_bytes())[b"IHDR"][9] == 2  # the RGB picture itself


def test_a_picture_hidden_by_its_mask_is_left_out(tmp_path: Path) -> None:
    writer = PdfWriter()
    mask = _image(300, 300, bytes(300 * 300), kind="", colour="/DeviceGray")  # fully transparent
    hidden = _image(300, 300, b"\xff\xd8" + bytes(500) + b"\xff\xd9")
    hidden[NameObject("/SMask")] = writer._add_object(mask)
    page = writer.add_blank_page(720, 405)
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/XObject"): DictionaryObject({NameObject("/Im0"): writer._add_object(hidden)})}
    )
    pdf = tmp_path / "deck.pdf"
    with pdf.open("wb") as handle:
        writer.write(handle)

    result = save_images(pdf, tmp_path / "out")

    assert result.saved == [] and result.invisible == 1


def test_pages_to_look_at_have_pictures_and_little_text() -> None:
    words = {1: 120, 2: 12, 3: 0}
    assert pages_to_look_at(words, {1: 1, 2: 2}) == [2]  # page 3 has no pictures, page 1 has text


def test_extract_points_to_the_pictures_and_saves_them(project_dir: Path) -> None:
    runner = CliRunner()
    config = ["--config", str(project_dir / "config.yaml")]
    assert runner.invoke(app, [*config, "init"]).exit_code == 0
    pdf = _deck(project_dir / "inbox" / "slides.pdf", [[_image(800, 450, FAKE_JPEG)]])

    hint = runner.invoke(app, [*config, "extract", str(pdf)], env={"COLUMNS": "200"})
    assert hint.exit_code == 0, hint.output
    assert "no text found: its content is in pictures" in hint.output
    assert "little text but pictures on page(s) 1: add --images" in hint.output

    saved = runner.invoke(app, [*config, "extract", str(pdf), "--images"], env={"COLUMNS": "200"})
    assert saved.exit_code == 0, saved.output
    assert "Pictures saved: 1" in saved.output
    assert "p1: search_index/images/inbox/slides.pdf/p1-1.jpg (800x450)" in saved.output
    assert (project_dir / "search_index" / "images" / "inbox" / "slides.pdf" / "p1-1.jpg").read_bytes() == FAKE_JPEG
