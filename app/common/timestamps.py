"""Разбор диапазонов клипа, заданных пользователем, например ``00:30-01:15``."""

from __future__ import annotations

import re


class TimestampError(ValueError):
    """Выбрасывается, если отметку времени или диапазон не удалось разобрать."""


_SEPARATOR = re.compile(r"\s*(?:-|–|—|\bto\b)\s*", re.IGNORECASE)


def parse_timestamp(value: str) -> float:
    """Разбирает ``SS``, ``MM:SS`` или ``HH:MM:SS`` (секунды могут быть дробными) в секунды."""
    value = value.strip()
    if not value:
        raise TimestampError("empty timestamp")
    parts = value.split(":")
    if len(parts) > 3:
        raise TimestampError(f"too many ':' in {value!r}")
    try:
        nums = [float(p) for p in parts]
    except ValueError as exc:
        raise TimestampError(f"invalid timestamp {value!r}") from exc
    if any(n < 0 or n != n for n in nums):
        raise TimestampError(f"invalid timestamp {value!r}")
    if len(nums) > 1 and nums[-1] >= 60:
        raise TimestampError(f"seconds must be < 60 in {value!r}")
    if len(nums) == 3 and nums[1] >= 60:
        raise TimestampError(f"minutes must be < 60 in {value!r}")
    seconds = 0.0
    for n in nums:
        seconds = seconds * 60 + n
    return seconds


def parse_range(text: str) -> tuple[float, float | None]:
    """Разбирает ``START-END`` в ``(start, end)`` в секундах.

    Пустое начало означает 0; пустой конец (``1:30-``) означает «до конца» (``None``).
    """
    chunks = _SEPARATOR.split(text.strip(), maxsplit=1)
    if len(chunks) != 2:
        raise TimestampError("expected a range like 00:30-01:15")
    raw_start, raw_end = chunks[0].strip(), chunks[1].strip()
    start = parse_timestamp(raw_start) if raw_start else 0.0
    end = parse_timestamp(raw_end) if raw_end else None
    if end is not None and end <= start:
        raise TimestampError("end must be after start")
    if end is None and not raw_start:
        raise TimestampError("expected a range like 00:30-01:15")
    return start, end


def format_seconds(seconds: float) -> str:
    total = int(round(seconds))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h:d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"
