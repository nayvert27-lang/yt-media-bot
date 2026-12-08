from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.responses import JSONResponse
from redis.asyncio import Redis
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.common.ratelimit import cache_stats
from app.config import Settings, get_settings
from app.db.models import FileCache, Job, JobStatus
from app.db.session import get_sessionmaker


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    app.state.redis = Redis.from_url(settings.redis_url, decode_responses=True)
    app.state.sessions = get_sessionmaker()
    yield
    await app.state.redis.aclose()


app = FastAPI(title="yt-media-bot admin API", lifespan=lifespan)


def _redis() -> Redis:
    return app.state.redis


def _sessions() -> async_sessionmaker[AsyncSession]:
    return app.state.sessions


async def require_admin(
    x_admin_token: str | None = Header(default=None), settings: Settings = Depends(get_settings)
) -> None:
    if settings.admin_token and x_admin_token != settings.admin_token:
        raise HTTPException(status_code=401, detail="invalid admin token")


@app.get("/health")
async def health() -> JSONResponse:
    checks: dict[str, str] = {}
    try:
        async with _sessions()() as s:
            await s.execute(text("SELECT 1"))
        checks["postgres"] = "ok"
    except Exception as exc:
        checks["postgres"] = f"error: {type(exc).__name__}"
    try:
        await _redis().ping()
        checks["redis"] = "ok"
    except Exception as exc:
        checks["redis"] = f"error: {type(exc).__name__}"
    ok = all(v == "ok" for v in checks.values())
    return JSONResponse({"status": "ok" if ok else "degraded", **checks}, status_code=200 if ok else 503)


@app.get("/api/v1/stats", dependencies=[Depends(require_admin)])
async def stats(
    recent: int = Query(default=10, ge=1, le=100), settings: Settings = Depends(get_settings)
) -> dict:
    redis = _redis()
    queue_size = await redis.llen(settings.queue_name)
    async with _sessions()() as s:
        active = (
            await s.execute(select(func.count()).select_from(Job).where(Job.status.in_([x.value for x in JobStatus.active()])))
        ).scalar_one()
        total_jobs = (await s.execute(select(func.count()).select_from(Job))).scalar_one()
        cache_entries = (await s.execute(select(func.count()).select_from(FileCache))).scalar_one()
        rows = (await s.execute(select(Job).order_by(Job.id.desc()).limit(recent))).scalars().all()
    return {
        "queue_size": queue_size,
        "active_jobs": active,
        "total_jobs": total_jobs,
        "cache": {"entries": cache_entries, **await cache_stats(redis)},
        "recent_jobs": [
            {
                "id": j.id, "user_id": j.user_id, "url": j.url, "format": j.fmt, "status": j.status,
                "cached": j.cached, "title": j.title, "error": j.error,
                "created_at": j.created_at.isoformat() if j.created_at else None,
                "finished_at": j.finished_at.isoformat() if j.finished_at else None,
            }
            for j in rows
        ],
    }
