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
        launch.assert_called_with(f"tomato.{service}:app", host="0.0.0.0", port=expected, access_log=False)
        monkeypatch.setenv("PORT", "9090")


def test_validation_privacy(monkeypatch, caplog):
    monkeypatch.setattr(web.app.state, "admin_token", "admin", raising=False)
    client = TestClient(web.app, headers={"Authorization": "Bearer admin"})
    url = "/api/admin/teams"
    secret = "private-sentinel"
    responses = [
        (client.post(url, json={"name": secret, "rpm": secret, secret: secret,
                                "route_policies": {secret: secret}}), ["body", "route_policies", "rpm"]),
        (client.post(url, content='{"name": "private-sentinel"'), ["body"]),
        (client.get(url, params={"after": secret}), ["after"]),
        (client.get(f"{url}/{secret}"), ["team_id"]),
        (TestClient(agent.app).post("/chat", json={"message": [secret]}), ["message"]),
    ]
    for response, fields in responses:
        assert response.status_code == 422
        assert response.json() == {"detail": "Invalid request", "fields": fields}
    assert secret not in caplog.text


def test_creation_limit_before_issuing_key(monkeypatch):
    from tomato import control, limits

    redis, create = AsyncMock(), AsyncMock()
    monkeypatch.setattr(control, "create", create)
    monkeypatch.setattr(web.app.state, "redis", redis, raising=False)
    monkeypatch.setattr(web.app.state, "enable_eval_hooks", True, raising=False)
    client = TestClient(web.app)
    redis.eval.return_value = [37, b"200 per hour"]
    result = client.post("/api/eval/team")
    assert result.status_code == 429 and result.headers["retry-after"] == "37"
    assert "200 per hour" in result.json()["detail"]
    assert redis.eval.call_args.args[1:3] == (1, limits.TEAM_WINDOW_KEY)
    redis.eval.side_effect = RedisError()
    assert client.post("/api/eval/team").status_code == 503
    create.assert_not_awaited()


def test_agent(monkeypatch):
    monkeypatch.setenv("GATEWAY_BASE_URL", "http://web:8000/")
    monkeypatch.setenv("AGENT_API_KEY", "test-only")
    with TestClient(agent.app) as client:
        assert agent.app.state.gateway_base_url == "http://web:8000"
        assert agent.app.state.api_key == "test-only"
        assert client.get("/health").json() == {"status": "ok", "service": "agent"}


def test_worker(capsys, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://localhost/test")
    monkeypatch.setenv("REDIS_URL", "redis://localhost:1")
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

def test_public_home(monkeypatch):
    for name in ("dashboard_demo_password", "dashboard_admin_password", "admin_token", "gemini_api_key"):
        monkeypatch.setattr(web.app.state, name, "private-value", raising=False)
    response = TestClient(web.app).get("/")
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/html")
    assert "<h1>Tomato</h1>" in response.text and "private-value" not in response.text
    assert "read-only" in response.text and "<code>demo</code>" in response.text and "tomato-demo" in response.text
    for url in ("/dashboard", "/health", "https://agent-production-90d2697b.up.railway.app/",
                "https://github.com/iCaran/tomato-ai-platform"):
        assert f'href="{url}"' in response.text


def test_dashboard_roles(monkeypatch):
    from uuid import uuid4

    state = web.app.state
    db = AsyncMock()
    trace_id = uuid4()
    db.fetchrow.return_value = dict(at="now", team_id=1, status=200, latency_ms=12, tokens=3,
        cost_inr=0, reserved=False, detail=dict(provider="groq", model="small", cache="hit",
        route="private", prompt="<script>[EMAIL]", prompt_length=15, prompt_sha256="digest-only",
        streaming=False, fallback=False, outcome="ok"))
    for key, value in dict(db=db, admin_token="api", dashboard_admin_password="one", dashboard_demo_password="two").items():
        monkeypatch.setattr(state, key, value, raising=False)
    client = TestClient(web.app)
    url = f"/dashboard/{trace_id}"
    assert client.get("/dashboard").status_code == 401
    assert client.get("/dashboard?window=invalid", auth=("demo", "two")).status_code == 422
    assert client.get(url, auth=("admin","two")).status_code == 401
    demo = client.get(url, auth=("demo","two"))
    assert "groq" in demo.text and "private" not in demo.text and "EMAIL" not in demo.text
    assert client.post("/api/admin/teams", auth=("demo","two"), json={"name":"bad"}).status_code == 401
    admin = client.get(url, auth=("admin","one"))
    assert "private" in admin.text and "EMAIL" not in admin.text
    assert "digest-only" in admin.text and "digest-only" not in demo.text
    state.dashboard_admin_password = "two"
    assert client.get(url, auth=("admin","two")).status_code == 401
