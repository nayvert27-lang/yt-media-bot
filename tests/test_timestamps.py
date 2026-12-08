import pytest

from app.common.timestamps import TimestampError, format_seconds, parse_range, parse_timestamp


@pytest.mark.parametrize(
    "text,expected",
    [("45", 45), ("1:15", 75), ("00:30", 30), ("1:02:03", 3723), ("0:01.5", 1.5)],
)
def test_parse_timestamp(text, expected):
    assert parse_timestamp(text) == expected


@pytest.mark.parametrize(
    "text,expected",
    [
        ("00:30-01:15", (30, 75)),
        ("0:30 - 1:15", (30, 75)),
        ("00:30–01:15", (30, 75)),  # короткое тире (en dash)
        ("30 to 75", (30, 75)),
        ("1:30-", (90, None)),
        ("-0:20", (0, 20)),
        ("1:00:00-1:00:10", (3600, 3610)),
    ],
)
def test_parse_range(text, expected):
    assert parse_range(text) == expected


@pytest.mark.parametrize("text", ["", "abc", "1:15", "01:15-00:30", "5-5", "1:75-2:00", "1:2:3:4-5", "-", "x-y"])
def test_invalid_ranges(text):
    with pytest.raises(TimestampError):
        parse_range(text)


def test_format_seconds():
    assert format_seconds(75) == "01:15"
    assert format_seconds(3723) == "1:02:03"
