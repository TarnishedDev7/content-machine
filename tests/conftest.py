import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml

from src.core.config import PROJECT_ROOT, Settings, load_settings

ConfigChange = Callable[[dict[str, Any]], None]


@pytest.fixture
def project_dir(tmp_path: Path) -> Path:
    """A scratch project folder holding a copy of the real config.yaml."""
    shutil.copyfile(PROJECT_ROOT / "config.yaml", tmp_path / "config.yaml")
    return tmp_path


@pytest.fixture
def settings(project_dir: Path) -> Settings:
    return load_settings(project_dir / "config.yaml")


def write_pdf(path: Path, pages: list[str]) -> Path:
    """A minimal, valid PDF with one line of text per page, for testing the readers."""
    objects: dict[int, bytes] = {
        1: b"<< /Type /Catalog /Pages 2 0 R >>",
        3: b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    }
    page_ids: list[int] = []
    for number, text in enumerate(pages):
        page_id, content_id = 4 + 2 * number, 5 + 2 * number
        page_ids.append(page_id)
        stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode("latin-1")
        objects[content_id] = b"<< /Length %d >>\nstream\n%s\nendstream" % (len(stream), stream)
        objects[page_id] = (
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 3 0 R >> >> /Contents {content_id} 0 R >>"
        ).encode()
    kids = " ".join(f"{page_id} 0 R" for page_id in page_ids)
    objects[2] = f"<< /Type /Pages /Kids [{kids}] /Count {len(page_ids)} >>".encode()

    out = bytearray(b"%PDF-1.4\n")
    offsets: dict[int, int] = {}
    for number in sorted(objects):
        offsets[number] = len(out)
        out += b"%d 0 obj\n%s\nendobj\n" % (number, objects[number])
    xref = len(out)
    size = max(objects) + 1
    out += b"xref\n0 %d\n0000000000 65535 f \n" % size
    for number in range(1, size):
        out += b"%010d 00000 n \n" % offsets[number]
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (size, xref)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(bytes(out))
    return path


@pytest.fixture
def make_pdf() -> Callable[[Path, list[str]], Path]:
    return write_pdf


@pytest.fixture
def edit_config(project_dir: Path) -> Callable[[ConfigChange], Path]:
    """Apply a change to the scratch config.yaml and return its path."""

    def _edit(change: ConfigChange) -> Path:
        path = project_dir / "config.yaml"
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        change(data)
        path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")
        return path

    return _edit
