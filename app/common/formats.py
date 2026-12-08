from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from urllib.parse import parse_qs, urlparse


@dataclass(frozen=True)
class FormatSpec:
    code: str
    label: str
    kind: str  # "audio" | "video"
    height: int | None = None


FORMATS: dict[str, FormatSpec] = {
    "wav": FormatSpec("wav", "🎼 WAV (Lossless)", "audio"),
    "mp3": FormatSpec("mp3", "🎵 MP3 (320kbps + Tags)", "audio"),
    "1440p": FormatSpec("1440p", "🎬 1440p (2K)", "video", 1440),
    "1080p": FormatSpec("1080p", "🎬 1080p (Full HD)", "video", 1080),
    "720p": FormatSpec("720p", "🎬 720p (HD)", "video", 720),
    "480p": FormatSpec("480p", "🎬 480p", "video", 480),
    "360p": FormatSpec("360p", "🎬 360p", "video", 360),
}
STANDARD_HEIGHTS = (1440, 1080, 720, 480, 360)

URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)


def extract_url(text: str) -> str | None:
    m = URL_RE.search(text or "")
    return m.group(0).rstrip(").,]") if m else None


def normalize_url(url: str) -> str:
    """Приводит URL к каноническому виду, чтобы эквивалентные ссылки делили одну запись кэша."""
    url = url.strip()
    p = urlparse(url)
    host = (p.hostname or "").lower().removeprefix("www.").removeprefix("m.")
    if host == "youtu.be" and p.path.strip("/"):
        return f"https://www.youtube.com/watch?v={p.path.strip('/').split('/')[0]}"
    if host in ("youtube.com", "music.youtube.com"):
        if p.path == "/watch":
            vid = parse_qs(p.query).get("v", [None])[0]
            if vid:
                return f"https://www.youtube.com/watch?v={vid}"
        for prefix in ("/shorts/", "/live/", "/embed/"):
            if p.path.startswith(prefix):
                return f"https://www.youtube.com/watch?v={p.path[len(prefix):].split('/')[0]}"
    return p._replace(fragment="", netloc=(p.netloc or "").lower()).geturl()


def cache_key(url: str, fmt: str, start: float | None, end: float | None) -> str:
    raw = f"{normalize_url(url)}|{fmt}|{start if start is not None else ''}|{end if end is not None else ''}"
    return hashlib.sha256(raw.encode()).hexdigest()
