from datetime import date, datetime

import pytest

from src.utils.parsing import parse_count, parse_date

NOV_2 = date(2026, 11, 2)


@pytest.mark.parametrize(
    "raw",
    [
        "2026-11-02",
        "2026-11-02T14:33:00Z",
        "2026-11-02 14:33",
        "2026-11-02 14:33 +0000",
        "11/02/2026",
        "2026/11/02",
        "Nov 02, 2026",
        "Mon, Nov 02, 2026",
        "November 2, 2026",
        "2 Nov 2026",
        NOV_2,
        datetime(2026, 11, 2, 9, 30),
    ],
)
def test_parse_date_reads_common_formats(raw: object) -> None:
    assert parse_date(raw) == NOV_2


@pytest.mark.parametrize("raw", [None, "", "  ", "n/a", float("nan")])
def test_parse_date_empty_values(raw: object) -> None:
    assert parse_date(raw) is None


def test_parse_date_rejects_garbage() -> None:
    with pytest.raises(ValueError, match="YYYY-MM-DD"):
        parse_date("last tuesday")


@pytest.mark.parametrize(
    "raw, expected",
    [
        (1234, 1234),
        ("1234", 1234),
        ("1,234", 1234),
        ("12.3K", 12_300),
        ("12.3k", 12_300),
        ("1.1M", 1_100_000),
        (12.6, 13),
        (" 7 ", 7),
    ],
)
def test_parse_count(raw: object, expected: int) -> None:
    assert parse_count(raw) == expected


@pytest.mark.parametrize("raw", [None, "", "-", "N/A", float("nan")])
def test_parse_count_empty_values(raw: object) -> None:
    assert parse_count(raw) is None


@pytest.mark.parametrize("raw", ["lots", "-5", "1.2B", True])
def test_parse_count_rejects_garbage(raw: object) -> None:
    with pytest.raises(ValueError):
        parse_count(raw)
