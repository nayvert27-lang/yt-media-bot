from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from sqlalchemy import select

from app.common.ratelimit import cache_stats
from app.config import Settings
from app.db.models import FileCache, Job
from app.services.jobs import JobService, store_cache
from app.worker import media, tasks

URL = "https://www.youtube.com/watch?v=abc123"


def make_service(sessions, redis, enqueue=None, limit=2):
    enqueue = enqueue or AsyncMock()
    return JobService(sessions, redis, enqueue, limit), enqueue


def submit(svc, **kw):
    base = dict(user_id=1, chat_id=10, message_id=20, url=URL, fmt="mp3")
    return svc.submit(**{**base, **kw})


async def test_miss_enqueues_job(sessions, redis):
    svc, enqueue = make_service(sessions, redis)
    res = await submit(svc)
    assert res.status == "queued" and res.job_id
    enqueue.assert_awaited_once_with(res.job_id)
    assert (await cache_stats(redis))["misses"] == 1
    assert await svc.limiter.active(1) == 1


async def test_cache_hit_returns_file_id_without_enqueue(sessions, redis):
    await store_cache(
        sessions, url="https://youtu.be/abc123", fmt="mp3", start=None, end=None,
        file_id="FILE123", media_type="audio", file_size=10, title="Song",
    )
    svc, enqueue = make_service(sessions, redis)
    res = await submit(svc)  # другая запись URL, то же видео
    assert (res.status, res.file_id, res.media_type) == ("cached", "FILE123", "audio")
    enqueue.assert_not_awaited()
    assert await svc.limiter.active(1) == 0  # попадания в кэш не занимают слот
    stats = await cache_stats(redis)
    assert stats["hits"] == 1 and stats["hit_rate"] == 1.0
    async with sessions() as s:
        assert (await s.execute(select(FileCache))).scalar_one().hits == 1
        assert (await s.execute(select(Job))).scalar_one().cached is True


async def test_cache_is_format_and_range_specific(sessions, redis):
    await store_cache(sessions, url=URL, fmt="mp3", start=None, end=None, file_id="F", media_type="audio",
                      file_size=1, title=None)
    svc, enqueue = make_service(sessions, redis)
    assert (await submit(svc, fmt="wav")).status == "queued"
    assert (await submit(svc, fmt="mp3", start=30.0, end=75.0)).status == "queued"
    assert enqueue.await_count == 2


async def test_rate_limit_blocks_third_concurrent_job(sessions, redis):
    svc, enqueue = make_service(sessions, redis, limit=2)
    assert (await submit(svc, fmt="mp3")).status == "queued"
    assert (await submit(svc, fmt="wav")).status == "queued"
    assert (await submit(svc, fmt="720p")).status == "rate_limited"
    assert enqueue.await_count == 2
    assert (await submit(svc, user_id=2, fmt="720p")).status == "queued"  # остальных пользователей это не затрагивает
    await svc.limiter.release(1)
    assert (await submit(svc, fmt="720p")).status == "queued"


async def test_enqueue_failure_releases_slot_and_marks_failed(sessions, redis):
    svc, _ = make_service(sessions, redis, enqueue=AsyncMock(side_effect=RuntimeError("redis down")))
    res = await submit(svc)
    assert res.status == "error"
    assert await svc.limiter.active(1) == 0
    async with sessions() as s:
        assert (await s.get(Job, res.job_id)).status == "failed"


# ---- конвейер воркера с замоканными yt-dlp / ffmpeg / Telegram ----------------------------


def fake_bot():
    bot = MagicMock()
    bot.edit_message_text = AsyncMock()
    msg = SimpleNamespace(audio=SimpleNamespace(file_id="NEWFILE"), video=None, document=None)
    bot.send_audio = AsyncMock(return_value=msg)
    return bot


async def test_worker_runs_pipeline_uploads_caches_and_cleans_up(sessions, redis, tmp_path):
    svc, _ = make_service(sessions, redis)
    res = await submit(svc)
    settings = Settings(work_dir=str(tmp_path), max_upload_mb=50)
    bot = fake_bot()

    async def fake_download(url, spec, dest, max_dur, on_progress=None):
        dest.mkdir(parents=True)
        p = dest / "src.webm"
        p.write_bytes(b"a" * 1000)
        return media.Downloaded(p, "My Song", 200.0)

    async def fake_ffmpeg(cmd):
        Path(cmd[-1]).write_bytes(b"b" * 500)

    with patch.object(media, "download", fake_download), patch.object(media, "run_ffmpeg", fake_ffmpeg):
        await tasks.run_job(res.job_id, sessions=sessions, redis=redis, bot=bot, settings=settings)

    bot.send_audio.assert_awaited_once()
    texts = [c.args[0] for c in bot.edit_message_text.await_args_list]
    assert any("Downloading" in t for t in texts) and any("Converting" in t for t in texts)
    assert any("Uploading" in t for t in texts) and texts[-1].startswith("✅ Done")
    async with sessions() as s:
        assert (await s.get(Job, res.job_id)).status == "done"
        assert (await s.execute(select(FileCache))).scalar_one().file_id == "NEWFILE"
    assert not list(tmp_path.iterdir())  # временный каталог удалён
    assert await svc.limiter.active(1) == 0  # слот освобождён

    # тот же запрос теперь обслуживается из кэша без новой записи в очереди
    again = await submit(svc, message_id=21)
    assert again.status == "cached" and again.file_id == "NEWFILE"


async def test_worker_failure_reports_error_and_releases_slot(sessions, redis, tmp_path):
    svc, _ = make_service(sessions, redis)
    res = await submit(svc)
    bot = fake_bot()

    async def boom(*a, **k):
        raise media.MediaError("Could not download this link: Unsupported URL")

    with patch.object(media, "download", boom):
        await tasks.run_job(
            res.job_id, sessions=sessions, redis=redis, bot=bot, settings=Settings(work_dir=str(tmp_path))
        )
    assert bot.edit_message_text.await_args_list[-1].args[0].startswith("❌ Could not download")
    async with sessions() as s:
        assert (await s.get(Job, res.job_id)).status == "failed"
    assert await svc.limiter.active(1) == 0


async def test_oversize_audio_lowers_bitrate_and_wav_falls_back(tmp_path):
    limit = 49 * 1024 * 1024
    src = tmp_path / "s.webm"
    src.write_bytes(b"x")
    seen = []

    async def fake_ffmpeg(cmd):
        seen.append(cmd)
        Path(cmd[-1]).write_bytes(b"x" * 10)

    dl = media.Downloaded(src, "t", 2 * 3600.0)  # 2 ч: WAV ~1.2 ГБ, MP3@320k ~288 МБ
    with patch.object(media, "run_ffmpeg", fake_ffmpeg):
        conv = await tasks._convert(dl, "wav", None, None, tmp_path / "o", limit)
    assert conv.path.suffix == ".mp3" and conv.media_type == "audio"
    assert "MP3" in conv.note and "Bitrate lowered" in conv.note
    assert "libmp3lame" in seen[0]
