import json
from datetime import datetime
from decimal import Decimal
from unittest.mock import AsyncMock
from uuid import UUID

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from openai import OpenAI

from scripts.smoke import LOOKUP, TOOL
from tomato import config, control, gateway, limits, web

CHAT = "/v1/chat/completions"
BODY = {"model": config.LITE, "messages": LOOKUP}
USAGE = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}


@pytest.fixture
def setup(monkeypatch):
    state = web.app.state
    db = AsyncMock()
    team = dict(id=1, key_id=2, is_eval=False, rpm=10, policy="cheapest")
    db.fetchrow.return_value = team
    for key, value in dict(db=db, admin_token="admin", gemini_api_key="gem", groq_api_key="gro",
                           enable_eval_hooks=False, http=None).items():
        monkeypatch.setattr(state, key, value, raising=False)
    with_client = TestClient(web.app, headers={"Authorization": "Bearer test"})
    return with_client, state


def test_denied(setup):
    client, state = setup
    state.db.fetchrow.return_value = None
    for header in ("", "Basic test", "Bearer unknown"):
        r = client.post(CHAT, json=BODY, headers={"Authorization": header})
        assert r.status_code == 401 and r.json()["error"]["type"] == "authentication_error"
    state.db.fetchrow.assert_awaited_once()
    assert state.db.fetchrow.call_args.args[1] == control.digest("unknown")
    for url, method in [("/api/eval/providers", client.get), ("/api/eval/team", client.post)]:
        assert method(url).status_code == 404
    assert client.get("/api/admin/teams").status_code == 401
    state.admin_token = ""
    assert client.get("/api/admin/teams").status_code == 401
    state.db.fetchrow.return_value = {"is_eval": True}
    assert client.post(CHAT, json=BODY).status_code == 401


@pytest.mark.parametrize("body", [{}, None, {**BODY, "messages": []}, {**BODY, "stream": "yes"}])
def test_validation(setup, body):
    r = setup[0].post(CHAT, json=body)
    assert r.status_code == 400 and r.json()["error"]["type"] == "invalid_request_error"


def test_nonstream_auto_and_headers(setup):
    client, state = setup

    def handler(request):
        assert request.headers["authorization"] == "Bearer gro"
        assert str(request.url) == config.ENDPOINTS["groq"]
        assert json.loads(request.content)["model"] == config.SMALL
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok", "reasoning": "x"}}]})

    state.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    r = client.post(CHAT, json={**BODY, "model": "auto"})
    assert r.json()["choices"][0]["message"]["reasoning"] == "x"
    assert UUID(r.headers["x-tomato-trace-id"])
    assert [r.headers[f"x-tomato-{k}"] for k in ("model", "provider", "fallback", "cache")] == [
        config.SMALL, "groq", "false", "miss"]


def test_unconfigured_provider_does_not_debit_eval(setup, monkeypatch):
    client, state = setup
    state.enable_eval_hooks = True
    state.db.fetchrow.return_value["is_eval"] = True
    state.gemini_api_key = None
    reserve = AsyncMock()
    monkeypatch.setattr(limits, "reserve", reserve)
    assert client.post(CHAT, json=BODY).status_code == 503
    reserve.assert_not_awaited()


def test_nested_metadata_and_parallel_signatures():
    properties = {"extra_content": {"type": "string"}}
    part = {"type": "text", "text": "test", "extra_content": {"google": {}}}
    calls = [{"id": name, "function": {"name": name}} for name in ("one", "two")]
    body = {"messages": [{"role": "assistant", "content": [part], "tool_calls": calls}],
            "tools": [{"function": {"parameters": {"properties": properties}}}]}
    gateway.prepare(body, "gemini")
    assert "extra_content" in calls[0] and "extra_content" not in calls[1]
    gateway.prepare(body, "groq")
    assert "extra_content" not in part and "extra_content" not in calls[0]
    assert "extra_content" in properties


@pytest.mark.parametrize("status,expected", [(400, 400), (401, 502), (429, 429), (503, 502), (0, 504)])
def test_errors(setup, status, expected):
    client, state = setup

    def handler(request):
        if not status:
            raise httpx.ReadTimeout("private")
        return httpx.Response(status, json={"error": {"message": "private"}})

    state.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    r = client.post(CHAT, json={**BODY, "stream": True})
    assert r.status_code == expected and "private" not in r.text
    assert r.json()["error"]["message"]


@pytest.mark.parametrize("model", [config.LITE, config.SMALL])
@pytest.mark.parametrize("include", [False, True])
def test_sdk_stream_and_replay(setup, model, include):
    client, state = setup
    gemini = model == config.LITE
    requests = []

    def handler(request):
        body = json.loads(request.content)
        requests.append(body)
        if not body.get("stream"):
            return httpx.Response(200, json={"choices": [{"message": {"role": "assistant"}}]})
        assert body["stream_options"]["include_usage"]
        call = {"id": "abc", "type": "function", "function": {"name": "lookup", "arguments": '{"id":'}}
        delta = {"role": "assistant", "tool_calls": [call]}
        if gemini:
            call["extra_content"] = {"google": {"thought_signature": "signed"}}
        else:
            delta["reasoning"] = "thinking"
            delta["channel"] = "analysis"
            call["index"] = 0
        base = {"model": model, "object": "chat.completion.chunk", "created": 1, "id": "a"}
        tail = {"tool_calls": [{"index": 0, "id": "abc", "type": "function",
                                "function": {"arguments": "3}"}}]}
        chunks = [{**base, "choices": [{"delta": d, "index": 0, "finish_reason": end}]}
                  for d, end in [(delta, None), (tail, None), ({"role": "assistant"}, "stop")]]
        if gemini:
            for chunk in chunks:
                chunk["usage"] = USAGE
        else:
            chunks[-1]["x_groq"] = {"usage": USAGE}
            chunks.append({**base, "choices": [], "usage": USAGE})
        data = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks)
        return httpx.Response(200, text=data + "data: [DONE]\n\n")

    state.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    sdk = OpenAI(api_key="test", base_url="http://testserver/v1", http_client=client)
    with sdk.chat.completions.stream(model=model, messages=LOOKUP, tools=[TOOL],
                                     stream_options={"include_usage": include}) as stream:
        parts = [e.chunk for e in stream if e.type == "chunk"]
        result = stream.get_final_completion()
    assert len(parts) == 3 + include
    assert not any(p.usage or (getattr(p, "x_groq", {}) or {}).get("usage") for p in parts[:3])
    if include:
        assert parts[-1].usage.total_tokens == 15 and not parts[-1].choices
    msg = result.choices[0].message
    assert msg.role == "assistant" and result.choices[0].finish_reason == "tool_calls"
    assert msg.tool_calls[0].function.arguments == '{"id":3}'
    assert msg.tool_calls[0].id == "abc" and msg.tool_calls[0].type == "function"
    for target in (config.LITE, config.SMALL):
        r = client.post(CHAT, json={"model": target, "messages": [msg.model_dump(exclude_none=True)]})
        assert r.status_code == 200
        sent = requests[-1]["messages"][0]
        assert "channel" not in sent
        call = sent["tool_calls"][0]
        if target == config.LITE:
            assert "reasoning" not in sent
            assert call["extra_content"]["google"]["thought_signature"] == (
                "signed" if gemini else config.IMPORTED_SIGNATURE)
        else:
            assert "extra_content" not in call
            assert ("reasoning" in sent) == (not gemini)


def test_eval_bounds_and_prices():
    for extra in ({}, {"max_tokens": 5000}, {"max_completion_tokens": 5000, "max_tokens": 10}):
        body = {**BODY, **extra}
        limits.bound(body)
        assert body["max_tokens"] == 512 and "max_completion_tokens" not in body
    for extra in ({"n": 2}, {"max_tokens": -1}, {"tools": [{"type": "browser_search"}]},
                  {"service_tier": "priority"}, {"messages": [{"content": []}]}):
        with pytest.raises(HTTPException):
            limits.bound({**BODY, **extra})
    assert config.prices(config.FLASH, datetime(2026, 12, 31))[1] == Decimal("3.75")
    assert config.prices(config.FLASH, datetime(2027, 1, 1))[1] == Decimal("7.50")
