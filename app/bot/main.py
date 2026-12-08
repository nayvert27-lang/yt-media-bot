from __future__ import annotations

import asyncio
import logging

from aiogram import Dispatcher
from aiogram.fsm.storage.redis import RedisStorage
from redis.asyncio import Redis

from app.bot.handlers import router
from app.common.telegram import make_bot
from app.config import get_settings
from app.db.session import get_sessionmaker
from app.services.jobs import JobService
from app.worker.broker import broker
from app.worker.tasks import process_job


async def enqueue(job_id: int) -> None:
    await process_job.kiq(job_id)


async def main() -> None:
    logging.basicConfig(level=logging.INFO)
    settings = get_settings()
    redis = Redis.from_url(settings.redis_url, decode_responses=True)
    bot = make_bot(settings)
    await broker.startup()

    dp = Dispatcher(storage=RedisStorage(Redis.from_url(settings.redis_url)))
    dp.include_router(router)
    dp["redis"] = redis
    dp["service"] = JobService(get_sessionmaker(), redis, enqueue, settings.max_active_jobs_per_user)
    try:
        await dp.start_polling(bot)
    finally:
        await broker.shutdown()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
