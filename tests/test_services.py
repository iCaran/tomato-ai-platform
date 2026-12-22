import asyncio
import sys
from unittest.mock import AsyncMock, Mock

import asyncpg
import pytest
from fastapi.testclient import TestClient
from redis.exceptions import RedisError

from tomato import __main__, agent, web, worker


@pytest.mark.parametrize("service,port", [("web", 8000), ("agent", 8001)])
def test_launch(monkeypatch, service, port):
    monkeypatch.setattr(sys, "argv", ["tomato", service])
    monkeypatch.setattr(__main__, "load_dotenv", Mock())
    monkeypatch.delenv("PORT", raising=False)
    launch = Mock()
    monkeypatch.setattr(__main__.uvicorn, "run", launch)
    for expected in [port, 9090]:
        __main__.main()
        launch.assert_called_with(f"tomato.{service}:app", host="0.0.0.0", port=expected)
        monkeypatch.setenv("PORT", "9090")


def test_agent():
    with TestClient(agent.app) as client:
        assert client.get("/health").json() == {"status": "ok", "service": "agent"}


def test_worker_waits(capsys):
    async def check():
        task = asyncio.create_task(worker.run())
        await asyncio.sleep(0)
        assert not task.done()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(check())
    assert "Worker ready" in capsys.readouterr().out


@pytest.mark.parametrize("error", [None, RedisError, asyncpg.PostgresError, TimeoutError])
def test_web_health(monkeypatch, error):
    db, redis = AsyncMock(), AsyncMock()
    monkeypatch.setattr(web.app.state, "db", db, raising=False)
    monkeypatch.setattr(web.app.state, "redis", redis, raising=False)
    if error:
        probe = redis.ping if error is RedisError else db.fetchval
        probe.side_effect = error("private details")
    response = TestClient(web.app).get("/health")
    assert response.status_code == (503 if error else 200)
    assert "private details" not in response.text
    if not error:
        assert response.json() == {"status": "ok", "service": "web"}
        db.fetchval.assert_awaited_once()
        redis.ping.assert_awaited_once()
