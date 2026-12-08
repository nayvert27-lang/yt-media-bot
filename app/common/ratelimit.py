from __future__ import annotations

from redis.asyncio import Redis


class ActiveJobLimiter:
    """Ограничивает число одновременно активных задач на пользователя атомарным счётчиком в Redis."""

    def __init__(self, redis: Redis, limit: int, ttl: int = 6 * 3600) -> None:
        self.redis = redis
        self.limit = limit
        self.ttl = ttl  # страховка: упавший воркер не заблокирует пользователя навсегда

    @staticmethod
    def _key(user_id: int) -> str:
        return f"ytbot:active:{user_id}"

    async def acquire(self, user_id: int) -> bool:
        key = self._key(user_id)
        count = await self.redis.incr(key)
        await self.redis.expire(key, self.ttl)
        if count > self.limit:
            await self.redis.decr(key)
            return False
        return True

    async def release(self, user_id: int) -> None:
        key = self._key(user_id)
        if await self.redis.decr(key) <= 0:
            await self.redis.delete(key)

    async def active(self, user_id: int) -> int:
        return int(await self.redis.get(self._key(user_id)) or 0)


HITS_KEY = "ytbot:stats:cache_hits"
MISSES_KEY = "ytbot:stats:cache_misses"


async def record_cache(redis: Redis, hit: bool) -> None:
    await redis.incr(HITS_KEY if hit else MISSES_KEY)


async def cache_stats(redis: Redis) -> dict[str, float | int]:
    hits = int(await redis.get(HITS_KEY) or 0)
    misses = int(await redis.get(MISSES_KEY) or 0)
    total = hits + misses
    return {"hits": hits, "misses": misses, "hit_rate": round(hits / total, 4) if total else 0.0}
