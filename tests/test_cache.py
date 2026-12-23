import asyncio
import json
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient

from scripts.cache_pairs import NEAR_MISSES, PARAPHRASES
from scripts.cache_scores import cases, decisions, fact_sets
from tomato import cache, config, gateway, guards, limits, routing, web

TEAM = dict(id=1, policy="cheapest", cache_ttl=60, cache_threshold=0.95, is_eval=False)
CHAT = "/v1/chat/completions"


def request(text="What is your return policy?", **options):
    return {"model": config.LITE, "messages": [{"role": "user", "content": text}], **options}


def test_partition():
    key = cache.partition(TEAM, request(), CHAT)
    assert key == cache.partition(TEAM, request(stream=True, stream_options={"include_usage": True}), CHAT)
    assert key != cache.partition({**TEAM, "id": 2}, request(), CHAT)
    assert key != cache.partition({**TEAM, "policy": "fastest"}, request(), CHAT)
    assert key != cache.partition(TEAM, request(), "agent")
    for field in cache.SAFE_FIELDS - {"messages", "stream", "stream_options", "n"}:
        assert key != cache.partition(TEAM, request(**{field: "different"}), CHAT)
    a, b = request(), request()
    for body, text in [(a, "A"), (b, "B")]:
        body["messages"].insert(0, {"role": "system", "content": text})
    assert cache.partition(TEAM, a, CHAT) != cache.partition(TEAM, b, CHAT)


def test_comparison_sample():
    assert len(PARAPHRASES) == sum(map(len, NEAR_MISSES.values())) == 30
    assert len({frozenset((a, b)) for _, a, b in cases()}) == 60
    for category, a, b in cases():
        assert a != b
        for text in (a, b):
            assert guards.redact(text) == text
            assert cache.partition(TEAM, request(text), CHAT)
        # The original five sets alone cannot see these intent changes.
        if category != "Paraphrase":
            assert decisions(a, b, 1) == (False, False)
        assert (fact_sets(a) == fact_sets(b)) == (category in ("Paraphrase", "Intent"))


def test_comparison_rules():
    pair = PARAPHRASES[0]
    assert decisions(*pair, 0.95) == (False, False)
    assert decisions(*pair, 0.98) == (False, True)
    assert decisions(*pair, 0.981) == (True, True)
    assert fact_sets("Send 10 to 20") == fact_sets("Send 20 to 10")
    assert fact_sets("Visit Paris and London") == fact_sets("Visit London then Paris")
    assert fact_sets("Use id a") != fact_sets("Use id the")
    assert fact_sets("don't cancel") == fact_sets("don’t cancel")


@pytest.mark.parametrize("pair", [pair for pairs in NEAR_MISSES.values() for pair in pairs] + [
    ("Can I freeze a membership?", "Can I transfer a membership?"),
    ("How do I edit my email?", "How do I edit my phone?"),
    ("Can I change plans?", "Can I change plans abroad?"),
    ("Check ticket pets", "Check ticket pet"),
    ("Send 10 to 20", "Send 20 to 10"), ("Use +5", "Use -5"), ("Use 1.20", "Use 1.21"),
    ("Return by 2026-12-25", "Return by 2026-12-26"), ("Ship Monday", "Ship Tuesday"),
    ("Check ticket ABC", "Check ticket abc"), ("Use id a", "Use id the"),
    ("cancel", "don’t cancel"), ("Do not ship", "Do ship"), ("Never cancel", "Cancel"),
    ("Do not ship or refund", "Do ship or not refund"), ("No delivery", "delivery"),
])
def test_protected_facts(pair):
    assert cache.facts(pair[0]) != cache.facts(pair[1])


@pytest.mark.parametrize("a,b", [
    ("How do I download statements?", "How can I download a statement?"),
    ("Could you explain the tariffs?", "What are the tariffs?"),
    ("Is it possible to export files?", "Can I export a file?"),
])
def test_regular_plurals_and_question_frames(a, b):
    assert decisions(a, b, 0.96) == (False, True)
    assert cache.facts(a) == cache.facts(b)


@pytest.mark.parametrize("vector", [[], [1], [0] * config.EMBED_DIM, [float("nan")] * config.EMBED_DIM])
def test_malformed_embedding(vector):
    http = AsyncMock()
    http.post.return_value = httpx.Response(
        200, request=httpx.Request("POST", config.EMBED_URL),
        text=json.dumps({"data": [{"embedding": vector}]}))
    with pytest.raises(ValueError):
        asyncio.run(cache.embed(http, "test", "hello"))


@pytest.fixture
def client(monkeypatch):
    state = web.app.state
    routing.initialize(state)
    db = AsyncMock()
    db.fetchrow.side_effect = lambda sql, *_: TEAM if "team_keys" in sql else None
    for name, value in dict(db=db, gemini_api_key="test", groq_api_key="test", http=None).items():
        monkeypatch.setattr(state, name, value, raising=False)
    monkeypatch.setattr(limits, "check_rpm", AsyncMock())
    monkeypatch.setattr(limits, "reserve", AsyncMock(return_value=AsyncMock()))
    monkeypatch.setattr(gateway, "backoff", AsyncMock())
    return TestClient(web.app, headers={"Authorization": "Bearer test"})


def response(answer="OK", finish="stop", **extra):
    return httpx.Response(200, json={"choices": [{"finish_reason": finish, "message": {
        "role": "assistant", "content": answer, **extra}}]})


@pytest.mark.parametrize("body", [
    request("Contact test@example.org"), request(tools=[]), request(tool_choice="auto"),
    request(tools=[{"type": "function", "function": {"name": "lookup"}}]),
    request(messages=[{"role": "tool", "content": "ok"}, *request()["messages"]]),
    request("What is the latest balance?"), request("What is the weather today?"),
])
def test_bypass_does_not_read_write_or_embed(client, body):
    state = web.app.state
    def handler(req):
        assert str(req.url) == config.ENDPOINTS["gemini"]
        assert b"example.org" not in req.content
        return response()

    state.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    assert client.post(CHAT, json=body).status_code == 200
    state.db.fetchrow.assert_awaited_once()
    state.db.execute.assert_not_awaited()


@pytest.mark.parametrize("result", [
    response(finish="length"), response(finish="content_filter"), response(refusal="blocked"),
    response(answer="test@example.org"), response(tool_calls=[{"id": "one"}]), httpx.Response(400),
])
def test_no_unsafe_writes(client, result):
    state = web.app.state
    state.http = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda req: httpx.Response(503) if str(req.url) == config.EMBED_URL else result))
    assert client.post(CHAT, json=request()).status_code == result.status_code
    state.db.execute.assert_awaited_once()
    assert "cache_lookups" in state.db.execute.call_args.args[0]


@pytest.mark.parametrize("broken", [False, True])
def test_stream_write_requires_success(client, broken, caplog):
    def handler(req):
        if str(req.url) == config.EMBED_URL:
            raise httpx.ReadTimeout("embed offline")
        data = gateway.event({"choices": [{"delta": {"content": "alpha"}}]})
        if not broken:
            data += gateway.event({"choices": [{"delta": {"content": "beta"}, "finish_reason": "stop"}]})
        return httpx.Response(200, text=data + "data: [DONE]\n\n")

    state = web.app.state
    state.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    r = client.post(CHAT, json=request(stream=True))
    assert r.headers["x-tomato-trace-id"] in caplog.text
    assert config.EMBED_MODEL in caplog.text and "ReadTimeout" in caplog.text and "embed offline" not in caplog.text
    assert ('"error"' in r.text) == broken
    writes = [args.args[-1] for args in state.db.execute.await_args_list if "INSERT" in args.args[0]]
    assert writes == ([] if broken else ["alphabeta"])


def test_exact_replay_after_rpm_without_provider(client):
    db = web.app.state.db
    db.fetchrow.side_effect = [TEAM, {"model": config.LITE, "answer": "ok"}]
    r = client.post(CHAT, json=request(stream=True, stream_options={"include_usage": True}))
    assert r.headers["x-tomato-cache"] == "hit" and r.headers["x-tomato-model"] == config.LITE
    assert r.text.endswith("data: [DONE]\n\n") and '"completion_tokens":0' in r.text
    limits.check_rpm.assert_awaited_once()
    limits.reserve.assert_not_awaited()


def test_public_embeddings_respect_daily_ceiling():
    db = AsyncMock()
    db.fetchrow.return_value = None
    db.fetchval.return_value = None
    state = SimpleNamespace(usd_inr="90", eval_daily_inr="1", db=db, http=AsyncMock(), gemini_api_key="test")
    team = {**TEAM, "is_eval": True}
    asyncio.run(cache.lookup(state, team, request("hello"), CHAT))
    expected = len(config.EMBED_PREFIX + "hello") * config.EMBED_USD_PER_MILLION * 90 / 1_000_000
    assert db.fetchval.call_args.args[1:] == (expected, Decimal("1"))
    state.http.post.assert_not_awaited()
    db.fetchval.return_value = "held"
    assert asyncio.run(limits.allow_embedding(state, team, "hello"))
    assert not asyncio.run(limits.allow_embedding(state, {**team, "has_budget": False}, "hello"))
