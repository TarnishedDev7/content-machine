"""Lenient parsers for values that arrive as messy text (front matter, CSV exports, pasted numbers)."""

import math
import re
from datetime import date, datetime

# Tried in order after ISO 8601. Day-first numeric dates (02/11/2026) are deliberately
# not supported because they're ambiguous with the US format X uses.
_DATE_FORMATS = (
    "%Y-%m-%d %H:%M %z",  # older X analytics exports: 2026-11-02 14:33 +0000
    "%Y/%m/%d",
    "%m/%d/%Y",  # US style: 11/02/2026
    "%b %d, %Y",  # Nov 02, 2026
    "%a, %b %d, %Y",  # Mon, Nov 02, 2026
    "%B %d, %Y",  # November 2, 2026
    "%d %b %Y",  # 2 Nov 2026
    "%d %B %Y",  # 2 November 2026
)

_COUNT_PATTERN = re.compile(r"^(?P<number>\d+(?:\.\d+)?)\s*(?P<suffix>[kKmM]?)$")
_COUNT_MULTIPLIERS = {"": 1, "k": 1_000, "m": 1_000_000}
_EMPTY_MARKERS = frozenset({"", "-", "n/a", "na", "none", "null"})


def parse_date(value: object) -> date | None:
    """Read a date from common formats (YYYY-MM-DD preferred).

    Returns None for empty values and raises ValueError for text it can't read.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, float) and math.isnan(value):
        return None
    text = str(value).strip()
    if text.lower() in _EMPTY_MARKERS:
        return None
    try:
        return datetime.fromisoformat(text).date()
    except ValueError:
        pass
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"Unrecognized date {text!r}; use YYYY-MM-DD")


def parse_count(value: object) -> int | None:
    """Read engagement counts such as 1234, "1,234", "12.3K" or "1.1M".

    Returns None for empty values and raises ValueError for anything else.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"Not a count: {value!r}")
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if math.isnan(value):
            return None
        return round(value)
    text = str(value).strip().replace(",", "").replace("_", "")
    if text.lower() in _EMPTY_MARKERS:
        return None
    match = _COUNT_PATTERN.match(text)
    if match is None:
        raise ValueError(f"Not a count: {value!r}")
    number = float(match["number"]) * _COUNT_MULTIPLIERS[match["suffix"].lower()]
    return round(number)
