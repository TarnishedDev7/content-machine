"""An outline of a long text: parts of about N words with line and page ranges.

Before Claude reads a 60-page PDF, `main.py extract` shows this outline, so it can read one
part at a time (and skip parts the knowledge base already covers) instead of the whole file.
"""

import re
from dataclasses import dataclass

from src.ingestion.readers import PAGE_LINE

_HEADING = re.compile(r"^#{1,6}\s+(.+?)\s*#*\s*$")
TOKENS_PER_WORD = 4 / 3  # rough English average, good enough to plan a read


@dataclass(frozen=True)
class Part:
    number: int
    line_start: int  # 1-based, in the readable text file
    line_end: int
    first_page: int | None
    last_page: int | None
    words: int
    heading: str | None
    opening: str  # the first words, to recognize the part

    @property
    def pages(self) -> str:
        if self.first_page is None:
            return ""
        if self.last_page in (None, self.first_page):
            return f"page {self.first_page}"
        return f"pages {self.first_page}-{self.last_page}"


def outline(text: str, part_words: int = 1500) -> list[Part]:
    """Split at blank lines once a part reaches `part_words`, or at a heading once it's a
    third of that, so parts follow the document's own sections where it has them."""
    lines = text.split("\n")
    parts: list[Part] = []
    page: int | None = None
    heading: str | None = None
    state: dict | None = None

    def close() -> None:
        nonlocal state
        if state and state["words"]:
            parts.append(
                Part(
                    number=len(parts) + 1,
                    line_start=state["start"] + 1,
                    line_end=state["end"] + 1,
                    first_page=state["first_page"],
                    last_page=state["last_page"],
                    words=state["words"],
                    heading=state["heading"],
                    opening=state["opening"],
                )
            )
        state = None

    for index, line in enumerate(lines):
        stripped = line.strip()
        page_match = PAGE_LINE.match(stripped)
        if page_match:
            page = int(page_match.group(1))
            continue
        heading_match = _HEADING.match(stripped)
        if heading_match:
            if state and state["words"] >= part_words // 3:
                close()
            heading = heading_match.group(1)
        if not stripped:
            if state and state["words"] >= part_words:
                close()
            continue
        if state is None:
            state = {
                "start": index,
                "first_page": page,
                "heading": heading,
                "opening": " ".join(stripped.lstrip("#").split())[:80],
                "words": 0,
            }
        state["end"] = index
        state["last_page"] = page
        state["words"] += len(stripped.split())
    close()
    return parts


def estimate_tokens(words: int) -> int:
    return round(words * TOKENS_PER_WORD)
