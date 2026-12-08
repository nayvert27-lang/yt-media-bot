from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from app.common.formats import FORMATS, cache_key, extract_url, normalize_url
from app.worker import media
from app.worker.media import MediaError

MB = 1024 * 1024


def test_normalize_url_variants_share_key():
    a = "https://youtu.be/dQw4w9WgXcQ"
    b = "https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=10s"
    c = "https://m.youtube.com/watch?v=dQw4w9WgXcQ"
    assert normalize_url(a) == normalize_url(b) == normalize_url(c)
    assert cache_key(a, "mp3", None, None) == cache_key(c, "mp3", None, None)
    assert cache_key(a, "mp3", None, None) != cache_key(a, "wav", None, None)
    assert cache_key(a, "mp3", 1, 5) != cache_key(a, "mp3", None, None)


def test_extract_url():
    assert extract_url("listen https://soundcloud.com/a/b, thanks") == "https://soundcloud.com/a/b"
    assert extract_url("no link") is None


def test_audio_bitrate_planning():
    limit = 49 * MB
    assert media.plan_audio_bitrate(600, limit) == 320  # 10 минут помещаются при 320k
    reduced = media.plan_audio_bitrate(5400, limit)
    assert reduced is not None and reduced < 320
    assert media.plan_audio_bitrate(20 * 3600, limit) is None  # невозможно -> предупреждение


def test_video_bitrate_planning():
    assert media.plan_video_bitrate(300, 49 * MB) > 1000
    assert media.plan_video_bitrate(4 * 3600, 49 * MB) is None


def test_clip_duration():
    assert media.clip_duration(300, 30, 75) == 45
    assert media.clip_duration(300, 30, None) == 270
    assert media.clip_duration(None, 0, None) is None
    assert media.clip_duration(60, 10, 500) == 50  # конец ограничен длиной медиа


def test_ffmpeg_trim_commands():
    cmd = media.audio_cmd(Path("in.webm"), Path("out.mp3"), "mp3", 30, 75, 192)
    assert cmd[cmd.index("-ss") + 1] == "30.000" and cmd[cmd.index("-to") + 1] == "75.000"
    assert "192k" in cmd and "libmp3lame" in cmd
    assert "-ss" not in media.audio_cmd(Path("a"), Path("b.wav"), "wav", None, None, None)
    assert "pcm_s16le" in media.audio_cmd(Path("a"), Path("b.wav"), "wav", None, None, None)
    v = media.video_cmd(Path("a"), Path("b.mp4"), None, None, 900)
    assert "900k" in v and "-crf" not in v


def _fake_ydl(info, create_file: Path | None):
    inst = MagicMock()
    inst.__enter__.return_value = inst
    inst.extract_info.return_value = info
    inst.prepare_filename.return_value = str(create_file)
    if create_file:
        create_file.parent.mkdir(parents=True, exist_ok=True)
        create_file.write_bytes(b"x")
    return inst


async def test_download_uses_mocked_ytdlp(tmp_path):
    info = {"id": "abc", "title": "Song", "duration": 123}
    inst = _fake_ydl(info, tmp_path / "abc.webm")
    with patch("app.worker.media.yt_dlp.YoutubeDL", return_value=inst) as ydl_cls:
        res = await media.download("https://youtu.be/abc", FORMATS["mp3"], tmp_path, 3600)
    assert res.title == "Song" and res.duration == 123 and res.path.name == "abc.webm"
    opts = ydl_cls.call_args.args[0]
    assert opts["format"] == "bestaudio/best" and opts["noplaylist"] is True
    inst.extract_info.assert_called_once_with("https://youtu.be/abc", download=True)


async def test_download_video_format_selector(tmp_path):
    inst = _fake_ydl({"id": "v", "title": "T", "duration": 5}, tmp_path / "v.mp4")
    with patch("app.worker.media.yt_dlp.YoutubeDL", return_value=inst) as ydl_cls:
        await media.download("https://x", FORMATS["720p"], tmp_path, 3600)
    assert "height<=720" in ydl_cls.call_args.args[0]["format"]


async def test_download_error_becomes_media_error(tmp_path):
    import yt_dlp

    inst = MagicMock()
    inst.__enter__.return_value = inst
    inst.extract_info.side_effect = yt_dlp.utils.DownloadError("ERROR: Unsupported URL")
    with patch("app.worker.media.yt_dlp.YoutubeDL", return_value=inst):
        with pytest.raises(MediaError):
            await media.download("https://bad", FORMATS["mp3"], tmp_path, 3600)


def test_duration_filter_rejects_long_videos():
    f = media._duration_filter(600)
    assert f({"duration": 601}) is not None
    assert f({"duration": 60}) is None
