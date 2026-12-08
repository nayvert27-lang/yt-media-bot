from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.bot.keyboards import fit_keyboard, format_keyboard
from app.common.formats import FORMATS, cache_key
from app.config import Settings
from app.services.jobs import JobService
from app.worker import media, tasks
from app.worker.media import OversizeError

MB = 1024 * 1024
LIMIT = 49 * MB


def f(fid, h, size, v="avc1", a="none"):
    return {"format_id": fid, "height": h, "filesize": size, "vcodec": v, "acodec": a}


# Форматы YouTube в стиле DASH: отдельные видеопотоки (здесь до 1080p) + один аудиопоток
INFO = {
    "title": "T",
    "duration": 300,
    "formats": [
        f("a", None, 5 * MB, v="none", a="mp4a"),
        f("360", 360, 10 * MB), f("480", 480, 20 * MB), f("720", 720, 40 * MB), f("1080", 1080, 90 * MB),
    ],
}


def test_parse_probe_lists_only_available_heights_with_sizes():
    p = media.parse_probe(INFO)
    assert p.heights == [1080, 720, 480, 360]  # 1440 не предлагается
    assert p.est == {1080: 95 * MB, 720: 45 * MB, 480: 25 * MB, 360: 15 * MB}  # видео + лучшее аудио


def test_parse_probe_audio_only_source_has_no_video_options():
    assert media.parse_probe({"formats": [f("a", None, 1, v="none", a="opus")]}).heights == []


def test_parse_probe_1440_available():
    info = {**INFO, "formats": INFO["formats"] + [f("1440", 1440, 200 * MB, v="vp9")]}
    assert media.parse_probe(info).heights[0] == 1440


@pytest.mark.parametrize("code,h", [("1440p", 1440), ("1080p", 1080), ("720p", 720), ("480p", 480), ("360p", 360)])
def test_ytdlp_selector_merges_best_video_and_audio_into_mp4(code, h, tmp_path):
    opts = media._ydl_options(FORMATS[code], tmp_path, 3600, None)
    assert opts["format"] == f"bv*[height<={h}]+ba/b[height<={h}]"
    assert opts["merge_output_format"] == "mp4"


def test_keyboard_shows_only_available_resolutions_plus_mp3():
    kb = format_keyboard("tok", heights=[1080, 720, 480, 360], est={"1080": 95 * MB, "720": 10 * MB}, limit=LIMIT)
    texts = [b.text for row in kb.inline_keyboard for b in row]
    data = [b.callback_data for row in kb.inline_keyboard for b in row]
    assert "fmt:tok:1440p" not in data and "fmt:tok:1080p" in data and "fmt:tok:360p" in data
    assert any("MP3" in t for t in texts) and any("Trim" in t for t in texts)
    assert any(t.startswith("🎬 1080p (Full HD)") and "⚠️" in t for t in texts)  # выше лимита
    assert any(t.startswith("🎬 720p (HD)") and "⚠️" not in t and "10 MB" in t for t in texts)
    assert len(max(data, key=len).encode()) <= 64  # ограничение callback_data Telegram


def test_keyboard_defaults_to_all_resolutions_when_probe_failed():
    data = [b.callback_data for row in format_keyboard("t").inline_keyboard for b in row]
    assert {f"fmt:t:{h}p" for h in (1440, 1080, 720, 480, 360)} <= set(data)


def test_suggest_fit_picks_highest_resolution_under_limit():
    est = {1080: 95 * MB, 720: 45 * MB, 480: 25 * MB, 360: 15 * MB}
    assert media.suggest_fit(est, 1080, LIMIT) == 720
    assert media.suggest_fit({**est, 720: 60 * MB}, 1080, LIMIT) == 480
    assert media.suggest_fit(est, 360, LIMIT) is None
    assert media.suggest_fit({1080: None, 720: None}, 1080, LIMIT) is None


def test_cache_key_differs_per_resolution_and_audio():
    u = "https://youtu.be/abc"
    keys = {cache_key(u, c, None, None) for c in ("mp3", "wav", "1440p", "1080p", "720p", "480p", "360p")}
    assert len(keys) == 7


def test_local_server_lifts_limit_via_telegram_api_url():
    assert Settings(telegram_api_url="http://localhost:8081").upload_limit_bytes > 1900 * MB
    assert Settings(telegram_api_url=None, _env_file=None).upload_limit_bytes < 50 * MB


# ---------------------------------------------------------------- защита по размеру


async def test_convert_blocks_oversize_video_and_offers_fitting_resolution(tmp_path):
    big = tmp_path / "v.mp4"
    big.write_bytes(b"x" * (LIMIT + 1))
    est = {1080: 95 * MB, 720: 45 * MB, 480: 25 * MB}
    dl = media.Downloaded(big, "t", 300.0)
    with pytest.raises(OversizeError) as exc:
        await tasks._convert(dl, "1080p", None, None, tmp_path / "o", LIMIT, est)
    assert exc.value.suggestion == 720 and "720p" in str(exc.value) and "limit" in str(exc.value)


async def test_convert_passes_video_under_limit_untouched(tmp_path):
    ok = tmp_path / "v.mp4"
    ok.write_bytes(b"x" * 1000)
    conv = await tasks._convert(media.Downloaded(ok, "t", 5.0), "720p", None, None, tmp_path / "o", LIMIT, {})
    assert conv.path == ok and conv.media_type == "video"


async def test_pipeline_precheck_skips_download_and_shows_fit_button(sessions, redis, tmp_path):
    svc = JobService(sessions, redis, AsyncMock(), 2)
    res = await svc.submit(user_id=1, chat_id=10, message_id=20, url="https://youtu.be/big", fmt="1080p")
    bot = MagicMock()
    bot.edit_message_text = AsyncMock()
    download = AsyncMock()
    probe = media.Probe("T", 300, {1080: 95 * MB, 720: 45 * MB, 480: 25 * MB})

    with patch.object(media, "probe", AsyncMock(return_value=probe)), patch.object(media, "download", download):
        await tasks.run_job(res.job_id, sessions=sessions, redis=redis, bot=bot,
                            settings=Settings(work_dir=str(tmp_path)))

    download.assert_not_awaited()  # без лишней загрузки на сотни мегабайт
    kwargs = bot.edit_message_text.await_args.kwargs
    assert "over Telegram's" in bot.edit_message_text.await_args.args[0]
    buttons = [b.callback_data.split(":")[2] for row in kwargs["reply_markup"].inline_keyboard for b in row]
    assert buttons == ["720p", "mp3"]
    assert await svc.limiter.active(1) == 0


async def test_local_server_limit_allows_big_video(tmp_path):
    big = tmp_path / "v.mp4"
    big.write_bytes(b"x" * (LIMIT + 1))
    limit = Settings(telegram_api_url="http://local:8081").upload_limit_bytes
    conv = await tasks._convert(media.Downloaded(big, "t", 300.0), "1080p", None, None, tmp_path / "o", limit, {})
    assert conv.path == big


def test_fit_keyboard_without_suggestion_offers_only_mp3():
    kb = fit_keyboard("t", None)
    assert [b.callback_data for b in kb.inline_keyboard[0]] == ["fmt:t:mp3"]
