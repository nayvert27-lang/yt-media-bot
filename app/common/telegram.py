from __future__ import annotations

import logging

from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.types import FSInputFile, Message

from app.config import Settings

log = logging.getLogger(__name__)


def make_bot(settings: Settings) -> Bot:
    """Создаёт Bot; указывает на локальный сервер Bot API, если задан TELEGRAM_API_SERVER."""
    kwargs: dict = {"timeout": 900}  # с запасом: большие загрузки
    if settings.telegram_api_server:
        kwargs["api"] = TelegramAPIServer.from_base(settings.telegram_api_server, is_local=True)
    return Bot(
        token=settings.bot_token,
        session=AiohttpSession(**kwargs),
        default=DefaultBotProperties(parse_mode=None),
    )


async def send_media(
    bot: Bot,
    chat_id: int,
    media_type: str,
    file: str | FSInputFile,
    title: str | None = None,
    *,
    performer: str | None = None,
    track_title: str | None = None,
    thumb: FSInputFile | None = None,
    duration: int | None = None,
) -> tuple[Message, str]:
    """Отправляет аудио, видео или документ и возвращает ``(message, file_id)``.

    Для аудио ``performer`` / ``track_title`` / ``thumb`` заполняют встроенный музыкальный плеер Telegram. MIME-тип
    Telegram определяет по имени файла ``.mp3`` и содержимому (в Bot API нет параметра MIME).
    """
    caption = (title or "")[:1000] or None
    if media_type == "audio":
        msg = await bot.send_audio(
            chat_id, file, performer=performer, title=track_title or title, thumbnail=thumb, duration=duration
        )
        mime = getattr(msg.audio, "mime_type", None)
        if mime not in (None, "audio/mpeg"):
            log.warning("Telegram reports unexpected mime type %s", mime)
        return msg, msg.audio.file_id
    if media_type == "video":
        msg = await bot.send_video(chat_id, file, caption=caption, supports_streaming=True)
        return msg, msg.video.file_id
    msg = await bot.send_document(chat_id, file, caption=caption)
    return msg, msg.document.file_id
