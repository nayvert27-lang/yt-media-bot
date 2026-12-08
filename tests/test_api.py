import pytest
from httpx import ASGITransport, AsyncClient

from app.api import main as api
from app.common.ratelimit import record_cache
from app.config import Settings
from app.services.jobs import JobService


@pytest.fixture
async def client(sessions, redis):
    api.app.state.sessions = sessions
    api.app.state.redis = redis
    api.app.dependency_overrides[api.get_settings] = lambda: Settings(queue_name="q", admin_token="")
    async with AsyncClient(transport=ASGITransport(app=api.app), base_url="http://t") as c:
        yield c
    api.app.dependency_overrides.clear()


async def test_health(client):
    r = await client.get("/health")
    assert r.status_code == 200 and r.json()["status"] == "ok"


async def test_stats(client, sessions, redis):
    async def noop(_):
        pass

    svc = JobService(sessions, redis, noop, 2)
    await svc.submit(user_id=1, chat_id=1, message_id=1, url="https://youtu.be/x", fmt="mp3")
    await redis.lpush("q", "task")
    await record_cache(redis, True)
    body = (await client.get("/api/v1/stats")).json()
    assert body["queue_size"] == 1 and body["active_jobs"] == 1
    assert body["cache"]["hits"] == 1 and body["cache"]["misses"] == 1
    assert body["recent_jobs"][0]["status"] == "queued"


async def test_stats_requires_token_when_configured(client):
    api.app.dependency_overrides[api.get_settings] = lambda: Settings(admin_token="s3cret")
    assert (await client.get("/api/v1/stats")).status_code == 401
    assert (await client.get("/api/v1/stats", headers={"X-Admin-Token": "s3cret"})).status_code == 200
