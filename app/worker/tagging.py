"""Очистка исполнителя и названия для тегов ID3 и помощники ffmpeg для квадратной обложки."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class TrackMeta:
    artist: str
    title: str
    album: str


_NOISE_WORDS = re.compile(
    r"\b(official|lyrics?|audio|video|visuali[sz]er|hd|hq|4k|mv|m/v|music video|full song|with lyrics)\b",
    re.IGNORECASE,
)
_BRACKETS = re.compile(r"\s*[\(\[【][^\)\]】]*[\)\]】]")
_TRAILING_NOISE = re.compile(
    r"\s*[|\-–—]\s*(?:official\b.*|lyrics?\b.*|audio\b.*|visuali[sz]er\b.*|music video\b.*)$", re.IGNORECASE
)
_SPLIT = re.compile(r"\s+[-–—]\s+")
_CHANNEL_SUFFIX = re.compile(r"\s*(?:-\s*topic|vevo|official)\s*$", re.IGNORECASE)


def _strip_noise_brackets(text: str) -> str:
    """Убирает группы (...) / [...], например "(Official Video)" или "[Lyrics]"; сохраняет "(feat. X)", "(Remix)"."""
    return _BRACKETS.sub(lambda m: "" if _NOISE_WORDS.search(m.group(0)) else m.group(0), text)


def clean_title(raw: str) -> str:
    text = _strip_noise_brackets(raw)
    text = _TRAILING_NOISE.sub("", text)
    return re.sub(r"\s{2,}", " ", text).strip(" -–—|\"'“”")


def clean_channel(name: str | None) -> str | None:
    cleaned = _CHANNEL_SUFFIX.sub("", name or "").strip()
    return cleaned or None


def build_meta(info: dict) -> TrackMeta:
    """Определяет чистые исполнителя, название и альбом по ``info`` yt-dlp.

    Приоритет: явные поля ``artist``+``track`` (YouTube Music / SoundCloud) → "Artist - Title" в
    названии видео → название канала как исполнитель.
    """
    raw_title = info.get("track") or info.get("title") or "Unknown Title"
    title = clean_title(raw_title) or "Unknown Title"
    artist = clean_channel(info.get("artist") or info.get("creator"))

    if not (info.get("artist") and info.get("track")):
        parts = _SPLIT.split(title, maxsplit=1)
        if len(parts) == 2 and all(p.strip() for p in parts):
            artist, title = parts[0].strip(), parts[1].strip()
        elif not artist:
            artist = clean_channel(info.get("uploader") or info.get("channel"))
    album = clean_title(info.get("album") or "") or title
    return TrackMeta(artist=artist or "Unknown Artist", title=title, album=album)


def square_cover_cmd(src: Path, dst: Path, size: int, quality: int = 3) -> list[str]:
    """Обрезает по центру любое изображение (например, миниатюру YouTube 16:9) до 1:1 и ограничивает размер ``size`` px (JPEG)."""
    vf = f"crop='min(iw,ih)':'min(iw,ih)',scale='min({size},iw)':'min({size},iw)':flags=lanczos"
    return [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(src),
        "-vf", vf, "-frames:v", "1", "-q:v", str(quality), str(dst),
    ]
