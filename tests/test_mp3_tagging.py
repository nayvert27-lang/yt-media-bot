import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config import Settings
from app.worker import media, tasks
from app.worker.tagging import TrackMeta, build_meta, clean_title

needs_ffmpeg = pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="ffmpeg missing")


# ---------------------------------------------------------------- очистка исполнителя / названия


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("Daft Punk - One More Time (Official Video)", "Daft Punk - One More Time"),
        ("Artist - Song [Lyrics]", "Artist - Song"),
        ("Artist - Song (Audio)", "Artist - Song"),
        ("Artist - Song (Official Music Video) [4K]", "Artist - Song"),
        ("Artist - Song | Official Video", "Artist - Song"),
        ("Artist - Song (feat. Someone)", "Artist - Song (feat. Someone)"),  # настоящая информация сохраняется
        ("Artist - Song (Remix)", "Artist - Song (Remix)"),
    ],
)
def test_clean_title(raw, expected):
    assert clean_title(raw) == expected


def test_build_meta_parses_artist_title_from_video_title():
    m = build_meta({"title": "Daft Punk - One More Time (Official Video)", "uploader": "DaftPunkVEVO"})
    assert (m.artist, m.title) == ("Daft Punk", "One More Time")
    assert m.album == "One More Time"


def test_build_meta_prefers_structured_fields_then_channel():
    m = build_meta({"title": "x (Official Audio)", "artist": "Real Artist", "track": "Real Track", "album": "LP"})
    assert (m.artist, m.title, m.album) == ("Real Artist", "Real Track", "LP")
    m = build_meta({"title": "Just A Title [Lyrics]", "uploader": "Some Channel - Topic"})
    assert (m.artist, m.title) == ("Some Channel", "Just A Title")
    assert build_meta({}).artist == "Unknown Artist"


def test_mp3_command_is_strict_mp3_with_tags_and_cover(tmp_path):
    meta = TrackMeta("A", "T", "Alb")
    cmd = media.audio_cmd(Path("in.webm"), Path("o.mp3"), "mp3", None, None, 320, meta, Path("cover.jpg"))
    assert "libmp3lame" in cmd and "320k" in cmd and cmd[-2:] == ["mp3", "o.mp3"]
    assert "title=T" in cmd and "artist=A" in cmd and "album=Alb" in cmd
    assert cmd[cmd.index("-id3v2_version") + 1] == "3" and "attached" not in cmd and "-c:v" in cmd


def test_ytdlp_audio_options_request_jpg_thumbnail():
    from app.common.formats import FORMATS

    opts = media._ydl_options(FORMATS["mp3"], Path("."), 100, None)
    assert opts["writethumbnail"] is True
    assert opts["postprocessors"][0]["key"] == "FFmpegThumbnailsConvertor"
    assert opts["postprocessors"][0]["format"] == "jpg"


# ---------------------------------------------------------------- интеграция с настоящим ffmpeg


def _probe(path: Path) -> dict:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", str(path)],
        capture_output=True, check=True, text=True,
    ).stdout
    return json.loads(out)


def _make_inputs(tmp: Path) -> tuple[Path, Path]:
    src, thumb = tmp / "src.m4a", tmp / "thumb.jpg"  # имитируем аудиопоток YouTube не в формате mp3
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=4",
                    "-c:a", "aac", str(src)], check=True)
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=640x360:rate=1",
                    "-frames:v", "1", str(thumb)], check=True)  # 16:9, как миниатюра YouTube
    return src, thumb


@needs_ffmpeg
async def test_real_ffmpeg_outputs_genuine_tagged_mp3_with_square_cover(tmp_path):
    src, thumb = _make_inputs(tmp_path)
    dl = media.Downloaded(src, "Daft Punk - One More Time (Official Video)", 4.0,
                          build_meta({"title": "Daft Punk - One More Time (Official Video)"}), thumb)
    conv = await tasks._convert(dl, "mp3", None, None, tmp_path / "out", 49 * 1024 * 1024)

    assert conv.path.suffix == ".mp3" and conv.media_type == "audio"
    raw = conv.path.read_bytes()
    assert raw[:3] == b"ID3" and raw[3] == 3  # заголовок ID3v2.3, а не контейнер m4a/webm
    assert b"APIC" in raw[:200_000]  # кадр обложки присутствует

    info = _probe(conv.path)
    assert info["format"]["format_name"] == "mp3"
    audio = next(s for s in info["streams"] if s["codec_type"] == "audio")
    assert audio["codec_name"] == "mp3" and int(audio["bit_rate"]) == 320_000
    tags = {k.lower(): v for k, v in info["format"]["tags"].items()}
    assert (tags["artist"], tags["title"]) == ("Daft Punk", "One More Time")
    assert tags["album"] == "One More Time"
    cover = next(s for s in info["streams"] if s["codec_type"] == "video")
    assert cover["codec_name"] == "mjpeg" and cover["width"] == cover["height"] == 360  # обрезка 16:9 -> 1:1

    # Миниатюра Telegram: JPEG, квадратная, <=320 px, <=200 КБ
    t = _probe(conv.thumb)["streams"][0]
    assert t["width"] == t["height"] == 320 and conv.thumb.stat().st_size <= 200 * 1024


@needs_ffmpeg
async def test_real_ffmpeg_trim_keeps_tags(tmp_path):
    src, thumb = _make_inputs(tmp_path)
    dl = media.Downloaded(src, "A - B", 4.0, TrackMeta("A", "B", "B"), thumb)
    conv = await tasks._convert(dl, "mp3", 1.0, 3.0, tmp_path / "out", 49 * 1024 * 1024)
    info = _probe(conv.path)
    assert 1.8 < float(info["format"]["duration"]) < 2.4
    assert info["format"]["tags"]["artist"] == "A"


# ---------------------------------------------------------------- доставка в Telegram


async def test_pipeline_sends_audio_with_filename_performer_title_and_thumb(sessions, redis, tmp_path):
    from app.services.jobs import JobService

    async def noop(_):
        pass

    res = await JobService(sessions, redis, noop, 2).submit(
        user_id=1, chat_id=10, message_id=20, url="https://youtu.be/zzz", fmt="mp3"
    )
    bot = MagicMock()
    bot.edit_message_text = AsyncMock()
    audio = SimpleNamespace(file_id="F1", mime_type="audio/mpeg")
    bot.send_audio = AsyncMock(return_value=SimpleNamespace(audio=audio))

    async def fake_download(url, spec, dest, max_dur, on_progress=None):
        dest.mkdir(parents=True)
        (dest / "s.webm").write_bytes(b"a")
        (dest / "s.jpg").write_bytes(b"j")
        return media.Downloaded(dest / "s.webm", "Daft Punk - One More Time (Official Video)", 200.0,
                                build_meta({"title": "Daft Punk - One More Time (Official Video)"}), dest / "s.jpg")

    async def fake_ffmpeg(cmd):
        Path(cmd[-1]).write_bytes(b"x" * 10)

    with patch.object(media, "download", fake_download), patch.object(media, "run_ffmpeg", fake_ffmpeg):
        await tasks.run_job(res.job_id, sessions=sessions, redis=redis, bot=bot,
                            settings=Settings(work_dir=str(tmp_path)))

    args, kwargs = bot.send_audio.await_args
    assert args[1].filename == "Daft Punk - One More Time.mp3"
    assert kwargs["performer"] == "Daft Punk" and kwargs["title"] == "One More Time"
    assert kwargs["thumbnail"] is not None and kwargs["duration"] == 200
