"""Задачи Taskiq: скачивание -> конвертация -> загрузка, с живым обновлением статуса и гарантированной очисткой."""

from __future__ import annotations

import asyncio
import logging
import shutil
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import FSInputFile
from redis.asyncio import Redis
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.bot.keyboards import fit_keyboard
from app.common.requests import save_request
from app.common.formats import FORMATS, cache_key
from app.common.ratelimit import ActiveJobLimiter
from app.common.telegram import make_bot, send_media
from app.common.timestamps import format_seconds
from app.config import Settings, get_settings
from app.db.models import Job, JobStatus
from app.db.session import get_sessionmaker
from app.services.jobs import get_cached, store_cache
from app.worker import media
from app.worker.broker import broker
from app.worker.media import MediaError, OversizeError
from app.worker.tagging import TrackMeta

log = logging.getLogger(__name__)

STAGES = [
    (JobStatus.QUEUED, "⏳ Queued"),
    (JobStatus.DOWNLOADING, "⬇️ Downloading"),
    (JobStatus.CONVERTING, "🔄 Converting"),
    (JobStatus.UPLOADING, "📤 Uploading"),
]


class StatusUpdater:
    """Редактирует одно сообщение Telegram, показывая ход конвейера (✅ готово, ▶ текущий шаг)."""

    def __init__(self, bot: Bot, chat_id: int, message_id: int) -> None:
        self.bot, self.chat_id, self.message_id = bot, chat_id, message_id
        self._last_text = ""

    def render(self, stage: JobStatus, detail: str = "") -> str:
        lines = []
        for st, label in STAGES:
            if st == stage:
                lines.append(f"▶ {label}…{(' ' + detail) if detail else ''}")
                break
            lines.append(f"✅ {label.split(' ', 1)[1]}")
        return "\n".join(lines)

    async def show(self, text: str, markup=None) -> None:
        if text == self._last_text and markup is None:
            return
        self._last_text = text
        try:
            await self.bot.edit_message_text(
                text, chat_id=self.chat_id, message_id=self.message_id, reply_markup=markup
            )
        except TelegramBadRequest as exc:  # "message is not modified" / сообщение удалено
            log.debug("status edit skipped: %s", exc)
        except Exception:  # косметические обновления никогда не должны убивать задачу
            log.warning("status edit failed", exc_info=True)

    async def stage(self, stage: JobStatus, detail: str = "") -> None:
        await self.show(self.render(stage, detail))


async def _set_status(sessions: async_sessionmaker[AsyncSession], job_id: int, status: JobStatus, **values) -> None:
    if status in (JobStatus.DONE, JobStatus.FAILED):
        values.setdefault("finished_at", datetime.now(timezone.utc))
    async with sessions() as s:
        await s.execute(update(Job).where(Job.id == job_id).values(status=status.value, **values))
        await s.commit()


@dataclass
class Converted:
    path: Path
    media_type: str  # audio | video | document
    note: str | None = None
    meta: TrackMeta | None = None  # только MP3: теги записываются в файл
    thumb: Path | None = None  # только MP3: квадратный JPEG <=320 px для плеера Telegram
    duration: int | None = None


async def _convert(
    dl: media.Downloaded,
    fmt_code: str,
    start: float | None,
    end: float | None,
    out_dir: Path,
    limit: int,
    est: dict[int, int | None] | None = None,
) -> Converted:
    """Конвертирует или обрезает в запрошенный формат и применяет лимит загрузки."""
    spec = FORMATS[fmt_code]
    out_dir.mkdir(parents=True, exist_ok=True)
    dur = media.clip_duration(dl.duration, start, end)
    mb = limit // (1024 * 1024)
    note: str | None = None

    if spec.kind == "audio":
        codec = spec.code
        if codec == "wav" and dur is not None and not media.wav_fits(dur, limit):
            codec, note = "mp3", f"WAV would exceed Telegram's {mb} MB limit — sent as MP3 instead."
        if codec == "wav":
            out = out_dir / "out.wav"
            await media.run_ffmpeg(media.audio_cmd(dl.path, out, "wav", start, end, None))
            if out.stat().st_size <= limit:
                return Converted(out, "document")  # WAV отправляется как документ, чтобы Telegram сохранил его без потерь
            codec, note = "mp3", f"WAV exceeded Telegram's {mb} MB limit — sent as MP3 instead."
        kbps = media.plan_audio_bitrate(dur, limit) if dur else 320
        if kbps is None:
            raise MediaError(f"This is too long to fit in Telegram's {mb} MB limit. Try a shorter clip with ✂️ Trim.")
        if kbps < 320:
            note = (note + " " if note else "") + f"Bitrate lowered to {kbps}kbps to fit {mb} MB."
        out = out_dir / "out.mp3"
        cover = thumb = None
        if dl.thumbnail and dl.thumbnail.exists():
            cover, thumb = await media.make_cover_art(dl.thumbnail, out_dir)
        await media.run_ffmpeg(media.audio_cmd(dl.path, out, "mp3", start, end, kbps, dl.meta, cover))
        if out.stat().st_size > limit:
            raise MediaError(f"Result is larger than Telegram's {mb} MB limit. Try a shorter clip.")
        return Converted(out, "audio", note, dl.meta, thumb, int(dur) if dur else None)

    # видео: никогда не перекодируем только ради укладывания в лимит; предлагаем меньшее разрешение
    height = spec.height
    trimmed = bool(start) or end is not None
    if not (trimmed or dl.path.suffix != ".mp4"):  # готовый MP4 H.264/AAC прямо из yt-dlp
        size = dl.path.stat().st_size
        if size <= limit:
            return Converted(dl.path, "video")
        raise oversize_error(height, size, limit, est)
    out = out_dir / "out.mp4"  # клипам (и слияниям не в MP4) всё равно нужно кодирование ffmpeg
    await media.run_ffmpeg(media.video_cmd(dl.path, out, start, end))
    if out.stat().st_size <= limit:
        return Converted(out, "video")
    kbps = media.plan_video_bitrate(dur, limit) if dur else None
    if kbps is None:
        raise oversize_error(height, out.stat().st_size, limit, est)
    await media.run_ffmpeg(media.video_cmd(dl.path, out, start, end, kbps))
    if out.stat().st_size > limit:
        raise oversize_error(height, out.stat().st_size, limit, est)
    return Converted(out, "video", f"Re-encoded at {kbps}kbps to fit Telegram's {mb} MB limit.")


def oversize_error(height: int | None, size: int, limit: int, est: dict[int, int | None] | None) -> OversizeError:
    """Сообщение пользователю «слишком большой файл» с указанием наивысшего меньшего разрешения, которое должно поместиться."""
    mb = limit // (1024 * 1024)
    fit = media.suggest_fit(est or {}, height or 0, limit)
    msg = f"⚠️ {height}p is ~{size // (1024 * 1024)} MB — over Telegram's {mb} MB bot upload limit."
    if fit:
        msg += f"\nThe highest resolution that fits is {fit}p (~{(est[fit] or 0) // (1024 * 1024)} MB)."
    else:
        msg += "\nNo lower resolution is expected to fit; try Audio MP3 or a shorter ✂️ clip."
    return OversizeError(msg, fit)


async def _pipeline(job: Job, *, sessions, bot: Bot, settings: Settings, workdir: Path, status: StatusUpdater) -> None:
    key = cache_key(job.url, job.fmt, job.start_sec, job.end_sec)

    # Другая задача могла завершить тот же запрос, пока эта ждала в очереди.
    async with sessions() as s:
        hit = await get_cached(s, key)
        if hit:
            hit.hits += 1
            await s.commit()
    if hit:
        await send_media(bot, job.chat_id, hit.media_type, hit.file_id, hit.title)
        await _set_status(sessions, job.id, JobStatus.DONE, cached=True, title=hit.title)
        await status.show("⚡ Done (served from cache)")
        return

    spec = FORMATS[job.fmt]
    await _set_status(sessions, job.id, JobStatus.DOWNLOADING)
    await status.stage(JobStatus.DOWNLOADING)

    est: dict[int, int | None] = {}
    if spec.kind == "video":
        info = await media.probe(job.url)  # защита по размеру: пропускаем бессмысленную огромную загрузку
        est = info.est if info else {}
        clip = bool(job.start_sec) or job.end_sec is not None
        guess = est.get(spec.height)
        if guess and guess > settings.upload_limit_bytes and not clip:
            raise oversize_error(spec.height, guess, settings.upload_limit_bytes, est)

    loop = asyncio.get_running_loop()
    last = [0.0]

    def on_progress(pct: float) -> None:  # вызывается из потока yt-dlp
        now = time.monotonic()
        if now - last[0] >= 3:
            last[0] = now
            asyncio.run_coroutine_threadsafe(status.stage(JobStatus.DOWNLOADING, f"{pct:.0f}%"), loop)

    dl = await media.download(job.url, spec, workdir / "dl", settings.max_duration_seconds, on_progress)

    await _set_status(sessions, job.id, JobStatus.CONVERTING, title=dl.title)
    await status.stage(JobStatus.CONVERTING)
    conv = await _convert(
        dl, job.fmt, job.start_sec, job.end_sec, workdir / "out", settings.upload_limit_bytes, est
    )

    await _set_status(sessions, job.id, JobStatus.UPLOADING)
    await status.stage(JobStatus.UPLOADING)
    out, media_type, note = conv.path, conv.media_type, conv.note
    if conv.meta:  # MP3: "Artist - Title.mp3" + performer/title/thumb, чтобы музыкальный плеер Telegram показал трек
        display = f"{conv.meta.artist} - {conv.meta.title}"
        label = dl.title or display
    else:
        display = label = dl.title or "media"
    safe = "".join(c for c in display if c.isalnum() or c in " -_()[]&',.")[:100].strip() or "media"
    _, file_id = await send_media(
        bot, job.chat_id, media_type, FSInputFile(out, filename=f"{safe}{out.suffix}"), label,
        performer=conv.meta.artist if conv.meta else None,
        track_title=conv.meta.title if conv.meta else None,
        thumb=FSInputFile(conv.thumb) if conv.thumb else None,
        duration=conv.duration,
    )

    await store_cache(
        sessions, url=job.url, fmt=job.fmt, start=job.start_sec, end=job.end_sec,
        file_id=file_id, media_type=media_type, file_size=out.stat().st_size, title=dl.title,
    )
    await _set_status(sessions, job.id, JobStatus.DONE, title=dl.title)
    clip = ""
    if job.start_sec or job.end_sec is not None:
        clip = f" ({format_seconds(job.start_sec or 0)}–{format_seconds(job.end_sec) if job.end_sec else 'end'})"
    await status.show(f"✅ Done{clip}" + (f"\nℹ️ {note}" if note else ""))


async def run_job(
    job_id: int, *, sessions: async_sessionmaker[AsyncSession], redis: Redis, bot: Bot, settings: Settings
) -> None:
    async with sessions() as s:
        job = await s.get(Job, job_id)
    if job is None or job.status != JobStatus.QUEUED.value:
        return  # неизвестно или уже обработано (повторная доставка)

    limiter = ActiveJobLimiter(redis, settings.max_active_jobs_per_user)
    status = StatusUpdater(bot, job.chat_id, job.message_id)
    workdir = Path(settings.work_dir) / f"job-{job_id}"
    try:
        await _pipeline(job, sessions=sessions, bot=bot, settings=settings, workdir=workdir, status=status)
    except OversizeError as exc:
        await _set_status(sessions, job_id, JobStatus.FAILED, error=str(exc))
        token = await save_request(redis, {"url": job.url, "start": job.start_sec, "end": job.end_sec})
        await status.show(str(exc), fit_keyboard(token, exc.suggestion))  # одно нажатие, чтобы получить то, что помещается
    except MediaError as exc:
        await _set_status(sessions, job_id, JobStatus.FAILED, error=str(exc))
        await status.show(f"❌ {exc}")
    except Exception as exc:
        log.exception("job %s failed", job_id)
        await _set_status(sessions, job_id, JobStatus.FAILED, error=repr(exc)[:500])
        await status.show("❌ Something went wrong while processing this link. Please try again later.")
    finally:
        shutil.rmtree(workdir, ignore_errors=True)  # временные файлы всегда удаляются
        await limiter.release(job.user_id)


@lru_cache
def _redis() -> Redis:
    return Redis.from_url(get_settings().redis_url, decode_responses=True)


@lru_cache
def _bot() -> Bot:
    return make_bot(get_settings())


@broker.task(task_name="process_job")
async def process_job(job_id: int) -> None:
    await run_job(job_id, sessions=get_sessionmaker(), redis=_redis(), bot=_bot(), settings=get_settings())
