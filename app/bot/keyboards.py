from __future__ import annotations

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from app.common.formats import FORMATS, STANDARD_HEIGHTS


def _btn(token: str, code: str, est: dict | None, limit: int | None) -> InlineKeyboardButton:
    text = FORMATS[code].label
    size = (est or {}).get(str(FORMATS[code].height))
    if size and FORMATS[code].kind == "video":
        text += f" · ~{size // (1024 * 1024)} MB" + (" ⚠️" if limit and size > limit else "")
    return InlineKeyboardButton(text=text, callback_data=f"fmt:{token}:{code}")


def format_keyboard(
    token: str,
    allow_trim: bool = True,
    heights: list[int] | None = None,
    est: dict | None = None,
    limit: int | None = None,
) -> InlineKeyboardMarkup:
    """Кнопки разрешений для существующих высот (все, если неизвестно), затем MP3 / WAV, затем «Обрезать».

    ``est`` сопоставляет ``str(height)`` -> оценочный размер в байтах; размеры выше ``limit`` помечаются ⚠️.
    """
    shown = [h for h in STANDARD_HEIGHTS if heights is None or h in heights]
    video = [_btn(token, f"{h}p", est, limit) for h in shown]
    rows = [video[i : i + 2] for i in range(0, len(video), 2)]
    rows.append([_btn(token, "mp3", None, None), _btn(token, "wav", None, None)])
    if allow_trim:
        rows.append([InlineKeyboardButton(text="✂️ Clip / Trim", callback_data=f"trim:{token}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def keyboard_for_request(token: str, req: dict, limit: int | None, allow_trim: bool = True) -> InlineKeyboardMarkup:
    return format_keyboard(token, allow_trim, req.get("heights"), req.get("est"), limit)


def fit_keyboard(token: str, suggestion: int | None) -> InlineKeyboardMarkup:
    """Предлагается, когда видео больше лимита загрузки: лучшее разрешение, которое помещается, или MP3."""
    row = []
    if suggestion:
        row.append(InlineKeyboardButton(text=f"✅ Get {suggestion}p instead", callback_data=f"fmt:{token}:{suggestion}p"))
    row.append(InlineKeyboardButton(text=FORMATS["mp3"].label, callback_data=f"fmt:{token}:mp3"))
    return InlineKeyboardMarkup(inline_keyboard=[row])
