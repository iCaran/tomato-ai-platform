import sys
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import asyncpg
import pytest
from fastapi.testclient import TestClient
from redis.exceptions import RedisError

from tomato import __main__, agent, web, worker


@pytest.mark.parametrize("service,port", [("web", 8000), ("agent", 8001), ("worker", 8002)])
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


def test_agent(monkeypatch):
    monkeypatch.setenv("GATEWAY_BASE_URL", "http://web:8000/")
    monkeypatch.setenv("AGENT_API_KEY", "test-only")
    with TestClient(agent.app) as client:
        assert agent.app.state.gateway_base_url == "http://web:8000"
        assert agent.app.state.api_key == "test-only"
        assert client.get("/health").json() == {"status": "ok", "service": "agent"}


def test_worker(capsys):
    with TestClient(worker.app) as client:
        assert client.get("/health").json() == {"status": "ok", "service": "worker"}
    assert "Worker ready" in capsys.readouterr().out


def test_environment_contract():
    from dotenv import dotenv_values

    assert set(dotenv_values(".env.example")) == {
        "DATABASE_URL", "REDIS_URL", "GEMINI_API_KEY", "GROQ_API_KEY", "ADMIN_TOKEN",
        "DASHBOARD_ADMIN_PASSWORD", "DASHBOARD_DEMO_PASSWORD", "AGENT_API_KEY",
        "ENABLE_EVAL_HOOKS", "USD_INR", "GATEWAY_BASE_URL", "EVAL_DAILY_INR", "BASE_URL",
    }
    assert Path("tomato/schema.sql").read_text().startswith("CREATE EXTENSION IF NOT EXISTS vector;")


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
