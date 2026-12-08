"""Кратковременное хранение ожидающего запроса пользователя (URL, диапазон клипа, проверенные форматы) за токеном callback."""

from __future__ import annotations

import json
import secrets

from redis.asyncio import Redis

REQ_TTL = 3600


def _key(token: str) -> str:
    return f"ytbot:req:{token}"


async def save_request(redis: Redis, data: dict, token: str | None = None) -> str:
    token = token or secrets.token_urlsafe(6)
    await redis.set(_key(token), json.dumps(data), ex=REQ_TTL)
    return token


async def load_request(redis: Redis, token: str) -> dict | None:
    raw = await redis.get(_key(token))
    return json.loads(raw) if raw else None
