"""Помощники для скачивания через yt-dlp и конвертации ffmpeg (блокирующая работа выполняется вне цикла событий)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import yt_dlp

from app.common.formats import STANDARD_HEIGHTS, FormatSpec
from app.worker.tagging import TrackMeta, build_meta, square_cover_cmd

log = logging.getLogger(__name__)

MIN_AUDIO_KBPS = 48
MIN_VIDEO_KBPS = 150
VIDEO_AUDIO_KBPS = 128
WAV_BYTES_PER_SEC = 44100 * 2 * 2  # 16 бит, стерео, 44.1 кГц
_IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp"}
COVER_PX = 600  # встроенная обложка ID3 (квадратная)
TG_THUMB_PX = 320  # Ограничение миниатюры Telegram: JPEG, <=320 px, <=200 КБ


class MediaError(Exception):
    """Ошибка, текст которой безопасно показать конечному пользователю."""


class OversizeError(MediaError):
    """Результат превышает лимит загрузки; ``suggestion`` — наивысшее разрешение (p), которое, как ожидается, поместится."""

    def __init__(self, message: str, suggestion: int | None = None) -> None:
        super().__init__(message)
        self.suggestion = suggestion


@dataclass
class Probe:
    """Что yt-dlp сообщает без скачивания: доступные стандартные высоты -> оценочный размер MP4 в байтах."""

    title: str | None
    duration: float | None
    est: dict[int, int | None]

    @property
    def heights(self) -> list[int]:
        return sorted(self.est, reverse=True)


def _fsize(f: dict, duration: float | None) -> int | None:
    size = f.get("filesize") or f.get("filesize_approx")
    if not size and f.get("tbr") and duration:
        size = int(f["tbr"] * 1000 / 8 * duration)
    return int(size) if size else None


def parse_probe(info: dict) -> Probe:
    """Сопоставляет ``info`` yt-dlp со стандартными разрешениями, которые можно отдать (1440…360), с оценкой размеров."""
    dur = info.get("duration")
    fmts = info.get("formats") or []
    vids = [f for f in fmts if f.get("vcodec") not in (None, "none") and f.get("height")]
    auds = [f for f in fmts if f.get("acodec") not in (None, "none") and f.get("vcodec") in (None, "none")]
    audio = max((_fsize(f, dur) or 0 for f in auds), default=0)
    est: dict[int, int | None] = {}
    for h in STANDARD_HEIGHTS:
        if not any(f["height"] >= h * 0.95 for f in vids):  # допускаем высоты вроде 1078 px
            continue
        best = max((f for f in vids if f["height"] <= h * 1.0 + 0.5), key=lambda f: (f["height"], f.get("tbr") or 0))
        vs = _fsize(best, dur)
        has_audio = best.get("acodec") not in (None, "none")
        est[h] = (vs + (0 if has_audio else audio)) if vs else None
    return Probe(info.get("title"), dur, est)


def suggest_fit(est: dict[int, int | None], current: int, limit: int) -> int | None:
    """Наивысшее разрешение ниже ``current``, оценочный размер которого укладывается в ``limit``."""
    fits = [h for h, size in est.items() if h < current and size is not None and size <= limit]
    return max(fits) if fits else None


def _probe_blocking(url: str) -> Probe:
    opts = {"quiet": True, "no_warnings": True, "noplaylist": True, "skip_download": True, "socket_timeout": 15}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
    if info and "entries" in info:
        info = next(iter(info["entries"]), None)
    if not info:
        raise MediaError("No information available for this link.")
    return parse_probe(info)


async def probe(url: str, timeout: float = 45) -> Probe | None:
    """Проверяет доступные потоки; ``None``, если ссылку нельзя проверить (вызывающий код корректно переходит на запасной путь)."""
    try:
        return await asyncio.wait_for(asyncio.to_thread(_probe_blocking, url), timeout)
    except Exception as exc:
        log.info("probe failed for %s: %s", url, exc)
        return None


@dataclass
class Downloaded:
    path: Path
    title: str | None
    duration: float | None
    meta: TrackMeta | None = None  # очищенные исполнитель, название и альбом (только аудио)
    thumbnail: Path | None = None  # JPEG-миниатюра, преобразованная yt-dlp (только аудио)


# --------------------------------------------------------------------------- скачивание


def _ydl_options(fmt: FormatSpec, dest: Path, max_duration: int, hook: Callable[[dict], None] | None) -> dict:
    opts: dict = {
        "outtmpl": str(dest / "%(id)s.%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "restrictfilenames": True,
        "socket_timeout": 30,
        "retries": 3,
        "progress_hooks": [hook] if hook else [],
        "match_filter": _duration_filter(max_duration),
    }
    if fmt.kind == "audio":
        opts["format"] = "bestaudio/best"
        # Эквивалент `--write-thumbnail --convert-thumbnails jpg`; единственное кодирование ffmpeg в
        # `audio_cmd` затем за один проход делает конвертацию в mp3 + `--add-metadata` + `--embed-thumbnail`
        # (это исключает двойное перекодирование с потерями при обрезке и сжатии под лимит загрузки).
        opts["writethumbnail"] = True
        opts["postprocessors"] = [{"key": "FFmpegThumbnailsConvertor", "format": "jpg", "when": "before_dl"}]
    else:
        h = fmt.height
        opts["format"] = f"bv*[height<={h}]+ba/b[height<={h}]"  # аудио всегда добавляется
        opts["format_sort"] = ["vcodec:h264", "res", "acodec:m4a"]  # предпочитаем кодеки, совместимые с MP4
        opts["merge_output_format"] = "mp4"  # слияние ffmpeg; у 1080p/1440p DASH аудио отдельно
    return opts


def _duration_filter(max_duration: int):
    def _filter(info: dict, *, incomplete: bool = False) -> str | None:
        d = info.get("duration")
        if d and d > max_duration:
            return f"Video is too long ({int(d // 60)} min, max {max_duration // 60} min)"
        return None

    return _filter


def _download_blocking(url: str, fmt: FormatSpec, dest: Path, max_duration: int, hook) -> Downloaded:
    dest.mkdir(parents=True, exist_ok=True)
    try:
        with yt_dlp.YoutubeDL(_ydl_options(fmt, dest, max_duration, hook)) as ydl:
            info = ydl.extract_info(url, download=True)
            if info is None:
                raise MediaError(f"Download rejected (video longer than {max_duration // 60} min?)")
            if "entries" in info:  # запасной путь для плейлиста: берём первый элемент
                info = next(iter(info["entries"]), None) or {}
            reported = (info.get("requested_downloads") or [{}])[0].get("filepath")
            path = Path(reported or ydl.prepare_filename(info))
            if fmt.kind == "video" and not reported:
                path = path.with_suffix(".mp4")
    except yt_dlp.utils.DownloadError as exc:
        raise MediaError(f"Could not download this link: {str(exc).splitlines()[-1][:200]}") from exc
    if not path.exists():  # расширение может измениться после постобработки
        candidates = [
            p for p in sorted(dest.glob(f"{info.get('id', '*')}.*")) if p.suffix not in _IMAGE_SUFFIXES
        ]
        if not candidates:
            raise MediaError("Download finished but no file was produced.")
        path = candidates[0]
    meta = thumb = None
    if fmt.kind == "audio":
        meta = build_meta(info)
        found = sorted(dest.glob(f"{info.get('id', '*')}.jpg"))
        thumb = found[0] if found else None
    return Downloaded(path=path, title=info.get("title"), duration=info.get("duration"), meta=meta, thumbnail=thumb)


async def download(
    url: str, fmt: FormatSpec, dest: Path, max_duration: int, on_progress: Callable[[float], None] | None = None
) -> Downloaded:
    def hook(d: dict) -> None:
        if on_progress and d.get("status") == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate")
            if total:
                on_progress(min(100.0, d["downloaded_bytes"] * 100 / total))

    return await asyncio.to_thread(_download_blocking, url, fmt, dest, max_duration, hook)


# --------------------------------------------------------------------------- планирование размера


def clip_duration(total: float | None, start: float | None, end: float | None) -> float | None:
    """Длина выбранного фрагмента в секундах (``None``, если неизвестна)."""
    s = start or 0.0
    if end is not None:
        return max(0.0, (min(end, total) if total else end) - s)
    return max(0.0, total - s) if total else None


def plan_audio_bitrate(duration: float, limit_bytes: int, preferred: int = 320) -> int | None:
    """Наибольший битрейт MP3 (кбит/с, <= preferred), помещающийся в ``limit_bytes``; None, если не помещается даже минимальный."""
    if duration <= 0:
        return preferred
    fit = int(limit_bytes * 8 / duration / 1000 * 0.97)  # запас 3% на служебные данные контейнера
    kbps = min(preferred, fit)
    return kbps if kbps >= MIN_AUDIO_KBPS else None


def plan_video_bitrate(duration: float, limit_bytes: int) -> int | None:
    """Видеобитрейт (кбит/с), помещающийся в ``limit_bytes`` вместе с аудио 128k; None, если он слишком низок для просмотра."""
    if duration <= 0:
        return None
    total_kbps = limit_bytes * 8 / duration / 1000 * 0.95
    v = int(total_kbps - VIDEO_AUDIO_KBPS)
    return v if v >= MIN_VIDEO_KBPS else None


def wav_fits(duration: float | None, limit_bytes: int) -> bool:
    return duration is not None and duration * WAV_BYTES_PER_SEC <= limit_bytes


# --------------------------------------------------------------------------- ffmpeg


def _trim_args(start: float | None, end: float | None) -> list[str]:
    args: list[str] = []
    if start:
        args += ["-ss", f"{start:.3f}"]
    if end is not None:
        args += ["-to", f"{end:.3f}"]
    return args


def audio_cmd(
    src: Path,
    dst: Path,
    codec: str,
    start: float | None,
    end: float | None,
    kbps: int | None,
    meta: TrackMeta | None = None,
    cover: Path | None = None,
) -> list[str]:
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *_trim_args(start, end), "-i", str(src)]
    if codec == "wav":
        return [*cmd, "-vn", "-acodec", "pcm_s16le", "-ar", "44100", "-ac", "2", str(dst)]

    # Настоящий MP3 (libmp3lame, CBR) с тегами ID3v2.3; необязательная квадратная обложка как вложенное изображение (APIC).
    if cover:
        cmd += ["-i", str(cover), "-map", "0:a:0", "-map", "1:v:0", "-c:v", "copy"]
        cmd += ["-metadata:s:v", "title=Album cover", "-metadata:s:v", "comment=Cover (front)"]
    else:
        cmd += ["-map", "0:a:0", "-vn"]
    cmd += ["-map_metadata", "-1", "-c:a", "libmp3lame", "-b:a", f"{kbps or 320}k", "-ar", "44100"]
    cmd += ["-id3v2_version", "3", "-write_id3v1", "1"]
    if meta:
        cmd += ["-metadata", f"title={meta.title}", "-metadata", f"artist={meta.artist}"]
        cmd += ["-metadata", f"album={meta.album}"]
    return [*cmd, "-f", "mp3", str(dst)]


async def make_cover_art(thumbnail: Path, out_dir: Path) -> tuple[Path | None, Path | None]:
    """Квадратная (1:1) обрезанная по центру ``cover.jpg`` для ID3 и маленькая ``thumb.jpg`` для Telegram.

    Обложка — украшение: любой сбой даёт ``(None, None)`` и не проваливает задачу.
    """
    cover, thumb = out_dir / "cover.jpg", out_dir / "thumb.jpg"
    try:
        await run_ffmpeg(square_cover_cmd(thumbnail, cover, COVER_PX))
        await run_ffmpeg(square_cover_cmd(thumbnail, thumb, TG_THUMB_PX, quality=5))
    except MediaError:
        log.warning("cover art generation failed; continuing without it")
        return None, None
    return cover, thumb


def video_cmd(
    src: Path, dst: Path, start: float | None, end: float | None, video_kbps: int | None = None
) -> list[str]:
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *_trim_args(start, end), "-i", str(src)]
    cmd += ["-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p"]
    if video_kbps:
        cmd += ["-b:v", f"{video_kbps}k", "-maxrate", f"{int(video_kbps * 1.2)}k", "-bufsize", f"{video_kbps * 2}k"]
    else:
        cmd += ["-crf", "23"]
    cmd += ["-c:a", "aac", "-b:a", f"{VIDEO_AUDIO_KBPS}k", "-movflags", "+faststart", str(dst)]
    return cmd


async def run_ffmpeg(cmd: list[str]) -> None:
    proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
    _, err = await proc.communicate()
    if proc.returncode != 0:
        log.error("ffmpeg failed: %s", err.decode(errors="replace")[-500:])
        raise MediaError("Media conversion failed.")
