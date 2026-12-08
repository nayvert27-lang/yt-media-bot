"""Отправка задачи: поиск в кэше -> лимит -> сохранение -> постановка в очередь."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone

from redis.asyncio import Redis
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.common.formats import cache_key, normalize_url
from app.common.ratelimit import ActiveJobLimiter, record_cache
from app.db.models import FileCache, Job, JobStatus, User

log = logging.getLogger(__name__)

Enqueue = Callable[[int], Awaitable[None]]


@dataclass
class SubmitResult:
    status: str  # "cached" | "queued" | "rate_limited" | "error"
    job_id: int | None = None
    file_id: str | None = None
    media_type: str | None = None
    title: str | None = None


async def get_cached(session: AsyncSession, key: str) -> FileCache | None:
    return (await session.execute(select(FileCache).where(FileCache.cache_key == key))).scalar_one_or_none()


async def store_cache(
    sessions: async_sessionmaker[AsyncSession],
    *,
    url: str,
    fmt: str,
    start: float | None,
    end: float | None,
    file_id: str,
    media_type: str,
    file_size: int | None,
    title: str | None,
) -> None:
    key = cache_key(url, fmt, start, end)
    async with sessions() as s:
        s.add(
            FileCache(
                cache_key=key, url=normalize_url(url), fmt=fmt, start_sec=start, end_sec=end,
                file_id=file_id, media_type=media_type, file_size=file_size, title=title,
            )
        )
        try:
            await s.commit()
        except IntegrityError:  # параллельная задача уже положила это в кэш
            await s.rollback()


class JobService:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        redis: Redis,
        enqueue: Enqueue,
        max_active_per_user: int,
    ) -> None:
        self.sessions = sessions
        self.redis = redis
        self.enqueue = enqueue
        self.limiter = ActiveJobLimiter(redis, max_active_per_user)

    async def _ensure_user(self, s: AsyncSession, user_id: int, username: str | None, first_name: str | None) -> None:
        if await s.get(User, user_id) is None:
            s.add(User(id=user_id, username=username, first_name=first_name))
            await s.flush()

    async def submit(
        self,
        *,
        user_id: int,
        username: str | None = None,
        first_name: str | None = None,
        chat_id: int,
        message_id: int,
        url: str,
        fmt: str,
        start: float | None = None,
        end: float | None = None,
    ) -> SubmitResult:
        key = cache_key(url, fmt, start, end)

        # 1. Кэш: тот же URL + формат + диапазон -> сразу используем file_id Telegram.
        async with self.sessions() as s:
            await self._ensure_user(s, user_id, username, first_name)
            hit = await get_cached(s, key)
            if hit is not None:
                hit.hits += 1
                s.add(
                    Job(
                        user_id=user_id, chat_id=chat_id, message_id=message_id, url=url, fmt=fmt,
                        start_sec=start, end_sec=end, status=JobStatus.DONE.value, cached=True,
                        title=hit.title, finished_at=datetime.now(timezone.utc),
                    )
                )
                await s.commit()
                await record_cache(self.redis, True)
                return SubmitResult("cached", file_id=hit.file_id, media_type=hit.media_type, title=hit.title)
            await s.commit()
        await record_cache(self.redis, False)

        # 2. Ограничиваем число одновременных задач на пользователя.
        if not await self.limiter.acquire(user_id):
            return SubmitResult("rate_limited")

        # 3. Сохраняем и ставим в очередь; при любом сбое откатываем счётчик лимита.
        job_id: int | None = None
        try:
            async with self.sessions() as s:
                job = Job(
                    user_id=user_id, chat_id=chat_id, message_id=message_id, url=url, fmt=fmt,
                    start_sec=start, end_sec=end, status=JobStatus.QUEUED.value,
                )
                s.add(job)
                await s.commit()
                job_id = job.id
            await self.enqueue(job_id)
        except Exception:
            log.exception("failed to enqueue job")
            await self.limiter.release(user_id)
            if job_id is not None:
                async with self.sessions() as s:
                    await s.execute(
                        update(Job).where(Job.id == job_id).values(status=JobStatus.FAILED.value, error="enqueue failed")
                    )
                    await s.commit()
            return SubmitResult("error", job_id=job_id)
        return SubmitResult("queued", job_id=job_id)
