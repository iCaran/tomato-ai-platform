import json
import secrets
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

import httpx
import pytest
from fastapi.testclient import TestClient

from tomato import limits
from tomato.config import EMBED_DIM, EMBED_MODEL, EMBED_PREFIX, EMBED_URL, FLASH, LITE, SMALL
from tomato.web import app

pytestmark = pytest.mark.integration
ADMIN = "/api/admin/teams"
CHAT = "/v1/chat/completions"
EVAL = "/api/eval/team"
BODY = {"model": LITE, "messages": [{"role": "user", "content": "test"}]}


def auth(key):
    return {"Authorization": f"Bearer {key}"}


@pytest.fixture
def classifier_models():
    return []


@pytest.fixture
def client(monkeypatch, classifier_models):
    monkeypatch.setenv("ADMIN_TOKEN", "test-admin")
    monkeypatch.setenv("ENABLE_EVAL_HOOKS", "true")
    monkeypatch.setenv("USD_INR", "100")
    monkeypatch.delenv("EVAL_DAILY_INR", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "fake")
    monkeypatch.setenv("GROQ_API_KEY", "fake")

    def provider(request):
        body = json.loads(request.content)
        if str(request.url) == EMBED_URL:
            return httpx.Response(503)
        usage = {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20}
        if body.get("stream"):
            assert body["max_tokens"] == 1024
            chunk = {"choices": [{"delta": {}, "finish_reason": "stop"}], "usage": usage}
            return httpx.Response(200, text=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n")
        decision = body["messages"][0]["role"] == "system"
        if decision:
            classifier_models.append(body["model"])
        answer = "ALLOW" if decision else "ok"
        return httpx.Response(200, json={"choices": [{"message": {"content": answer}}], "usage": usage})

    with TestClient(app) as test:
        monkeypatch.setattr(app.state, "http", httpx.AsyncClient(transport=httpx.MockTransport(provider)))
        yield test


def test_team_keys_and_settings(client, classifier_models):
    admin = auth("test-admin")
    name = secrets.token_hex(12)
    team = client.post(ADMIN, headers=admin, json={"name": name}).json()
    assert team["policy"] == "gemini_first"
    assert team["cache_threshold"] == 0.95
    assert client.post(ADMIN, headers=admin, json={"name": name}).status_code == 409
    url = f"{ADMIN}/{team['id']}"
    assert client.get(url, headers=auth(team["api_key"])).status_code == 401
    settings = dict(policy="best_quality", budget_inr=42, token_budget=500, rpm=8,
                    blocked_topics=["sports"], cache_threshold=0.81, cache_ttl=50)
    assert client.patch(url, headers=admin, json=settings).status_code == 200
    assert client.patch(url, headers=admin, json={"rpm": 9}).status_code == 200
    settings["rpm"] = 9
    saved = client.get(url, headers=admin).json()
    assert settings.items() <= saved.items()
    assert client.get(ADMIN, headers=admin, params={"after": team["id"] - 1}).json()[0] == saved
    assert "api_key" not in saved
    for invalid in ({"rpm": 0}, {"is_eval": False}, {"cache_threshold": 2}, {"policy": "wrong"}):
        assert client.patch(url, headers=admin, json=invalid).status_code == 422
    key = client.post(url + "/keys", headers=admin).json()
    keys = client.get(url + "/keys", headers=admin).json()
    assert len(keys) == 2 and all(set(k) == {"id", "created_at"} for k in keys)
    assert client.post(CHAT, headers=auth(key["api_key"]), json=BODY).status_code == 200
    assert classifier_models == [FLASH]
    assert client.delete(f"{url}/keys/{key['id']}", headers=admin).status_code == 204
    assert client.post(CHAT, headers=auth(key["api_key"]), json=BODY).status_code == 401
    assert client.post(CHAT, headers=auth(team["api_key"]), json=BODY).status_code == 200


def test_eval_limits(client, classifier_models):
    assert client.get("/api/eval/providers").json() == {"providers": ["gemini", "groq"]}
    assert app.state.eval_daily_inr == "50"
    for options, expected in [(None, (60, 100_000, 5)),
                              (dict(rpm=1000, token_budget=500_000, budget_inr=100), (120, 100_000, 25))]:
        response = client.post(EVAL, json=options)
        assert response.status_code == 200
        row = client.portal.call(app.state.db.fetchrow, """SELECT rpm, token_budget, budget_inr, cache_threshold, policy
            FROM teams WHERE is_eval ORDER BY id DESC LIMIT 1""")
        assert tuple(row) == (*expected, 0.95, "gemini_first")
    assert client.post(EVAL, json={"rpm": 0}).status_code == 422
    blocked = client.post(EVAL, json={"blocked_topics": ["test"]}).json()
    denied = client.post(CHAT, headers=auth(blocked["api_key"]), json=BODY)
    assert denied.status_code == 400 and denied.json()["error"]["code"] == "blocked_topic"
    team = client.post(EVAL, json={"rpm": 1, "blocked_topics": ["sports"]}).json()
    assert set(team) == {"api_key"}
    headers = auth(team["api_key"])
    r = client.post(CHAT, headers=headers, json={**BODY, "stream": True, "max_tokens": 8000})
    assert r.status_code == 200 and "[DONE]" in r.text and "usage" not in r.text
    assert client.post(CHAT, headers=headers, json=BODY).status_code == 429
    empty = client.post(EVAL, json={"budget_inr": 0}).json()
    assert client.post(CHAT, headers=auth(empty["api_key"]), json=BODY).status_code == 429
    row = client.portal.call(app.state.db.fetchrow, """SELECT spent_inr, used_tokens, blocked_topics
                       FROM teams WHERE is_eval AND rpm=1 ORDER BY id DESC LIMIT 1""")
    # One RPM slot covers both the Gemini classifier and the Gemini completion.
    assert classifier_models == [LITE]
    assert tuple(row) == (Decimal("0.00560"), 40, ["sports"])


@pytest.mark.parametrize("maximum,age,period", [(200, 0, "hour"), (1000, 7200, "day")])
def test_shared_eval_creation_limit(client, monkeypatch, maximum, age, period):
    key = "test:teams:" + secrets.token_hex(12)
    monkeypatch.setattr(limits, "TEAM_WINDOW_KEY", key)
    redis = app.state.redis
    call = client.portal.call
    now = call(redis.time)[0]
    try:
        call(redis.zadd, key, {str(i): (now-age)*1000 for i in range(maximum-1)})
        with ThreadPoolExecutor(4) as pool:
            results = list(pool.map(lambda i: client.post(EVAL, headers={
                "X-Forwarded-For": f"192.0.2.{i}"}), range(4)))
        assert sorted(r.status_code for r in results) == [200, 429, 429, 429]
        for response in results:
            if response.status_code == 429:
                assert f"{maximum} per {period}" in response.json()["detail"]
                assert 0 < int(response.headers["retry-after"]) <= (3600 if not age else 86400)
        assert call(redis.zcard, key) == maximum
        call(redis.zadd, key, {"0": (now-86401)*1000})
        assert client.post(EVAL).status_code == 200
        assert client.post(EVAL).status_code == 429
    finally:
        call(redis.delete, key)


def test_team_route_settings(client):
    admin = auth("test-admin")
    options = {"name": secrets.token_hex(12), "route_policies": {"refund": "best_quality"}}
    team = client.post(ADMIN, headers=admin, json=options).json()
    other = client.post(ADMIN, headers=admin, json={"name": secrets.token_hex(12)}).json()
    url = f"{ADMIN}/{team['id']}"

    def model(owner, route, requested="auto"):
        headers = {**auth(owner["api_key"]), "X-Tomato-Route": route}
        return client.post(CHAT, headers=headers, json={**BODY, "model": requested}).headers["x-tomato-model"]

    assert model(team, "refund", "unknown") == FLASH
    assert model(team, "refund", LITE) == LITE
    assert model(other, "refund") == model(team, "elsewhere") == LITE
    for invalid in ({"a": "bad"}, {" ": "fastest"}):
        assert client.patch(url, headers=admin, json={"route_policies": invalid}).status_code == 422
    settings = {"policy": "best_quality", "route_policies": {CHAT: "cheapest"}}
    assert client.patch(url, headers=admin, json=settings).status_code == 200
    assert model(team, "") == SMALL and model(team, "refund") == FLASH
    assert client.patch(url, headers=admin, json={"route_policies": {}}).status_code == 200
    assert model(team, "") == FLASH


@pytest.mark.parametrize("chaos", [False, True])
def test_eval_fallback_one_rpm_and_actual_model_cost(client, chaos):
    team = client.post(EVAL, json={"rpm": 1}).json()
    headers = auth(team["api_key"])
    if chaos:
        headers["X-Tomato-Chaos"] = "fail-provider=gemini"

    def provider(request):
        if json.loads(request.content)["model"] == LITE:
            return httpx.Response(429)
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}],
                                         "usage": {"prompt_tokens": 10, "completion_tokens": 10}})

    app.state.http = httpx.AsyncClient(transport=httpx.MockTransport(provider))
    result = client.post(CHAT, headers=headers, json=BODY)
    assert result.status_code == 200 and result.headers["x-tomato-model"] == SMALL
    assert client.post(CHAT, headers=headers, json=BODY).status_code == 429
    row = client.portal.call(app.state.db.fetchrow, """SELECT spent_inr, used_tokens
                       FROM teams WHERE is_eval AND rpm=1 ORDER BY id DESC LIMIT 1""")
    assert tuple(row) == (Decimal("0.00053"), 20)


def test_eval_concurrency(client, monkeypatch):
    # Missing usage keeps the full reservation even if another key races on a different worker.
    headers = [auth(client.post(EVAL).json()["api_key"]) for _ in range(2)]
    def no_usage(request):
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    app.state.http = httpx.AsyncClient(transport=httpx.MockTransport(no_usage))
    spent = client.portal.call(app.state.db.fetchval, """
        SELECT coalesce(sum(spent_inr),0) FROM eval_spend WHERE day=(now() AT TIME ZONE 'UTC')::date""")
    monkeypatch.setattr(app.state, "eval_daily_inr", str(spent + Decimal("0.35")))
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda h: client.post(CHAT, json=BODY, headers=h), headers))
    assert sorted(r.status_code for r in results) == [200, 429]
    monkeypatch.setattr(app.state, "usd_inr", "")
    assert client.post(CHAT, json=BODY, headers=headers[0]).status_code == 503


def test_rpm_burst_and_budgets(client):
    admin = auth("test-admin")
    team = client.post(ADMIN, headers=admin, json={"name": secrets.token_hex(12), "rpm": 2}).json()
    url = f"{ADMIN}/{team['id']}"
    headers = auth(team["api_key"])
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(lambda _: client.post(CHAT, headers=headers, json=BODY), range(8)))
    assert sorted(r.status_code for r in results) == [200]*2 + [429]*6
    for r in results:
        if r.status_code == 429:
            assert 1 <= int(r.headers["retry-after"]) <= 60
            assert "rpm" in r.json()["error"]["message"]
    # Age one entry without sleeping. Only one new request should fit.
    redis = app.state.redis
    key = f"rpm:{team['key_id']}"
    oldest = client.portal.call(redis.zrange, key, 0, 0)[0]
    client.portal.call(redis.zadd, key, {oldest: 1})
    assert client.post(CHAT, headers=headers, json=BODY).status_code == 200
    assert client.post(CHAT, headers=headers, json=BODY).status_code == 429
    second = auth(client.post(url + "/keys", headers=admin).json()["api_key"])
    assert client.post(CHAT, headers=second, json=BODY).status_code == 200
    for field, value in [("budget_inr", "0.000001"), ("token_budget", 80)]:
        client.patch(url, headers=admin, json={"rpm": 10, "budget_inr": 10, field: value})
        r = client.post(CHAT, headers=second, json=BODY)
        assert r.status_code == 429 and field in r.json()["error"]["message"]
        assert r.json()["error"]["type"] == "rate_limit_error"
    assert client.get(url, headers=admin).json()["used_tokens"] == 80


def test_team_usage(client):
    admin = auth("test-admin")
    team = client.post(ADMIN, headers=admin, json={"name": secrets.token_hex(12)}).json()
    url = f"{ADMIN}/{team['id']}"
    for i, stream in enumerate([False, True], 1):
        r = client.post(CHAT, headers=auth(team["api_key"]), json={
            **BODY, "stream": stream, "max_tokens": 1024, "stream_options": {"include_usage": True}})
        usage = (json.loads(r.text.splitlines()[2][6:]) if stream else r.json())["usage"]
        path = url + "/usage/" + r.headers["x-tomato-trace-id"]
        assert client.get(path).status_code == 401
        row, = client.get(path, headers=admin).json()
        assert not row["reserved"] and Decimal(row["cost_inr"]) == Decimal("0.0028")
        assert row["prompt_tokens"] + row["completion_tokens"] == usage["total_tokens"]
        saved = client.get(url, headers=admin).json()
        assert saved["used_tokens"] == i * usage["total_tokens"]
        assert Decimal(str(saved["spent_inr"])) == i * Decimal("0.0028")


def test_concurrent_team_hold(client):
    admin = auth("test-admin")
    team = client.post(ADMIN, headers=admin, json={"name": secrets.token_hex(12), "token_budget": 500}).json()
    url = f"{ADMIN}/{team['id']}"
    second = client.post(url + "/keys", headers=admin).json()
    calls = []

    def provider(request):
        if str(request.url) == EMBED_URL:
            return httpx.Response(503)
        calls.append(json.loads(request.content)["max_tokens"])
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    app.state.http = httpx.AsyncClient(transport=httpx.MockTransport(provider))
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda k: client.post(CHAT, headers=auth(k["api_key"]), json=BODY),
                                [team, second]))
    assert sorted(r.status_code for r in results) == [200, 429]
    assert len(calls) == 1 and 0 < calls[0] < 500
    assert client.get(url, headers=admin).json()["used_tokens"] == 500


def test_pgvector_cache(client):
    admin = auth("test-admin")
    def create():
        return client.post(ADMIN, headers=admin, json={
            "name": secrets.token_hex(12), "cache_threshold": 0}).json()

    team, other = create(), create()
    url = f"{ADMIN}/{team['id']}"
    embeds, chats = [], []

    def provider(request):
        body = json.loads(request.content)
        if str(request.url) == EMBED_URL:
            assert body["model"] == EMBED_MODEL and body["dimensions"] == EMBED_DIM
            assert body["input"].startswith(EMBED_PREFIX)
            embeds.append(body["input"])
            # Force cosine 1 even for changed facts. One orthogonal pair tests strict > 0.
            v = [0, 1] if "Please explain" in embeds[-1] else [1, 0]
            return httpx.Response(200, json={"data": [{"embedding": v + [0] * (EMBED_DIM-2)}]})
        chats.append(body)
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {
            "role": "assistant", "content": f"reply {len(chats)}"}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5}})

    app.state.http = httpx.AsyncClient(transport=httpx.MockTransport(provider))

    def ask(text, expected="miss", owner=team, **options):
        body = {"messages": [{"role": "user", "content": text}], "model": LITE, **options}
        r = client.post(CHAT, headers=auth(owner["api_key"]), json=body)
        assert r.status_code == 200 and r.headers["x-tomato-cache"] == expected
        if expected == "hit":
            trace = r.headers["x-tomato-trace-id"]
            assert client.get(url + "/usage/" + trace, headers=admin).json() == []
        return r

    q = "What is your return policy?"
    ask(q)
    assert ask(q, "hit").json()["usage"]["total_tokens"] == 0
    assert len(embeds) == len(chats) == 1
    r = ask("What's your return policy?", "hit", stream=True, stream_options={"include_usage": True})
    assert "reply 1" in r.text and '"completion_tokens":0' in r.text and "[DONE]" in r.text
    assert len(embeds) == 2 and len(chats) == 1
    saved = client.get(url, headers=admin).json()
    assert saved["cache_hits"] == 2 and saved["cache_lookups"] == 3 and saved["cache_hit_rate"] == 2/3
    assert saved["used_tokens"] == 15
    ask(q, owner=other)
    ask("Please explain your return policy.")
    assert client.get(url + "/cache", headers=auth(team["api_key"])).status_code == 401
    entries = client.get(url + "/cache", headers=admin).json()
    assert len(entries) == 2 and all(e["embedded"] for e in entries)
    assert all(set(e) == {"created_at", "embedded", "previous_similarity"} for e in entries)
    assert [e["previous_similarity"] for e in entries] == [0, None]
    for text in ["order 123", "order 124", "cancel", "don't cancel", "coupon A", "coupon B",
                 "return by May 12", "return by June 12"]:
        ask(text)
    # Even at cosine 1, reject a changed action and allow a regular plural.
    ask("Can I export a report?")
    ask("Is it possible to export reports?", "hit")
    ask("Can I print a report?")
    ask(q, temperature=0.5)
    ask(q, response_format={"type": "json_object"})
    client.portal.call(app.state.db.execute,
                       "UPDATE chat_cache SET expires_at=now() WHERE team_id=$1", team["id"])
    ask(q)
    client.patch(url, headers=admin, json={"blocked_topics": ["return policy"]}).raise_for_status()
    denied = client.post(CHAT, headers=auth(team["api_key"]), json={
        "model": LITE, "messages": [{"role": "user", "content": q}]})
    assert denied.status_code == 400 and denied.json()["error"]["code"] == "blocked_topic"
    client.patch(url, headers=admin, json={"blocked_topics": [], "cache_ttl": 0}).raise_for_status()
    ask(q)

def test_dashboard_pipeline(client):
    import time

    client.app.state.dashboard_demo_password = "published"
    team = client.post(ADMIN, headers=auth("test-admin"), json={"name": secrets.token_hex(12)}).json()
    response = client.post(CHAT, headers=auth(team["api_key"]), json=BODY)
    assert response.status_code == 200
    trace = response.headers["x-tomato-trace-id"]
    for _ in range(100):
        page = client.get("/dashboard", auth=("demo", "published"))
        if trace in page.text:
            break
        time.sleep(.1)
    assert page.status_code == 200 and page.text.count(trace) == 1
    assert "p50 latency" in page.text and "p95 latency" in page.text
    detail = client.get(f"/dashboard/{trace}", auth=("demo", "published"))
    assert "<dt>Tokens</dt><dd>20</dd>" in detail.text
