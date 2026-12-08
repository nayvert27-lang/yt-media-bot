from __future__ import annotations

from aiogram import F, Router
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from redis.asyncio import Redis

from app.bot.keyboards import keyboard_for_request
from app.common.formats import FORMATS, extract_url
from app.common.requests import load_request, save_request
from app.common.telegram import send_media
from app.common.timestamps import TimestampError, format_seconds, parse_range
from app.config import get_settings
from app.services.jobs import JobService
from app.worker import media

router = Router()

HELP = (
    "Send me a YouTube / SoundCloud (or any yt-dlp supported) link.\n"
    "Pick WAV/MP3 for audio or 720p/1080p MP4 for video.\n"
    "Use ✂️ Clip / Trim to get only a segment, e.g. 00:30-01:15."
)


def _limit() -> int:
    return get_settings().upload_limit_bytes


class TrimStates(StatesGroup):
    waiting_range = State()


@router.message(CommandStart())
@router.message(Command("help"))
async def start(message: Message) -> None:
    await message.answer(f"👋 {HELP}")


@router.message(TrimStates.waiting_range, F.text)
async def receive_range(message: Message, state: FSMContext, redis: Redis) -> None:
    data = await state.get_data()
    req = await load_request(redis, data.get("token", ""))
    if req is None:
        await state.clear()
        await message.answer("This request expired. Please send the link again.")
        return
    try:
        start_s, end_s = parse_range(message.text)
    except TimestampError as exc:
        await message.answer(f"⚠️ {exc}\nTry e.g. 00:30-01:15, 1:30-2:00:10 or 45- (until the end).")
        return
    req["start"], req["end"] = start_s, end_s
    await save_request(redis, req, data["token"])
    await state.clear()
    end_txt = format_seconds(end_s) if end_s is not None else "end"
    await message.answer(
        f"✂️ Clip {format_seconds(start_s)} → {end_txt}\nChoose output format:",
        reply_markup=keyboard_for_request(data["token"], req, _limit(), allow_trim=False),
    )


@router.message(F.text)
async def on_text(message: Message, redis: Redis) -> None:
    url = extract_url(message.text)
    if not url:
        await message.answer("Please send a valid link.\n" + HELP)
        return
    pending = await message.answer("🔍 Checking available formats…")
    info = await media.probe(url)  # запускает yt-dlp в потоке; при сбое возвращается к полному списку
    req: dict = {"url": url, "start": None, "end": None}
    if info:
        req["heights"] = info.heights
        req["est"] = {str(h): size for h, size in info.est.items() if size}
    token = await save_request(redis, req)
    head = f"🎞 {info.title}\n" if info and info.title else ""
    await pending.edit_text(f"{head}Choose output format:", reply_markup=keyboard_for_request(token, req, _limit()))


@router.callback_query(F.data.startswith("trim:"))
async def on_trim(call: CallbackQuery, state: FSMContext, redis: Redis) -> None:
    token = call.data.split(":", 1)[1]
    if await load_request(redis, token) is None:
        await call.answer("Request expired — send the link again.", show_alert=True)
        return
    await state.set_state(TrimStates.waiting_range)
    await state.update_data(token=token)
    await call.message.answer("✂️ Reply with the segment to extract, e.g. 00:30-01:15")
    await call.answer()


@router.callback_query(F.data.startswith("fmt:"))
async def on_format(call: CallbackQuery, service: JobService, redis: Redis, state: FSMContext) -> None:
    _, token, code = call.data.split(":")
    req = await load_request(redis, token)
    if req is None or code not in FORMATS:
        await call.answer("Request expired — send the link again.", show_alert=True)
        return
    await state.clear()
    await call.answer()
    await call.message.edit_text("⏳ Queued…", reply_markup=None)

    u = call.from_user
    result = await service.submit(
        user_id=u.id, username=u.username, first_name=u.first_name,
        chat_id=call.message.chat.id, message_id=call.message.message_id,
        url=req["url"], fmt=code, start=req.get("start"), end=req.get("end"),
    )
    if result.status == "cached":
        await send_media(call.bot, call.message.chat.id, result.media_type, result.file_id, result.title)
        await call.message.edit_text("⚡ Done (instantly, from cache)")
    elif result.status == "rate_limited":
        await call.message.edit_text(
            "🚦 You already have the maximum number of active downloads. Wait for one to finish, then try again.",
            reply_markup=keyboard_for_request(token, req, _limit(), allow_trim=False),
        )
    elif result.status == "error":
        await call.message.edit_text("❌ Could not queue your request. Please try again in a moment.")
