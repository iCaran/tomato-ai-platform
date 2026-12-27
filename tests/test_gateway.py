import asyncio
import hashlib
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
from tomato import config, control, gateway, limits, routing, web

CHAT = "/v1/chat/completions"
BODY = {"model": config.LITE, "messages": LOOKUP}
USAGE = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}


@pytest.fixture
def setup(monkeypatch):
    state = web.app.state
    routing.initialize(state)
    monkeypatch.setattr(gateway, "backoff", AsyncMock())
    monkeypatch.setattr(limits, "check_rpm", AsyncMock())
    monkeypatch.setattr(limits, "reserve", AsyncMock(return_value=AsyncMock()))
    db = AsyncMock()
    team = dict(id=1, key_id=2, is_eval=False, rpm=10, policy="cheapest")
    db.fetchrow.return_value = team
    for key, value in dict(db=db, traces=asyncio.Queue(), admin_token="admin", gemini_api_key="gem", groq_api_key="gro",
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
@pytest.mark.parametrize("chaos", [False, True])
def test_sdk_stream_and_replay(setup, model, include, chaos):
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
    primary = (config.SMALL if gemini else config.LITE) if chaos else model
    failed = config.MODELS[primary][0]
    headers = {"X-Tomato-Chaos": f"fail-provider={failed}"} if chaos else {}
    with sdk.chat.completions.stream(model=primary, messages=LOOKUP, tools=[TOOL],
                                     extra_headers=headers,
                                     stream_options={"include_usage": include}) as stream:
        parts = [e.chunk for e in stream if e.type == "chunk"]
        result = stream.get_final_completion()
    assert len(requests) == 1 and requests[0]["model"] == model
    assert gateway.backoff.await_count == (2 if chaos else 0)
    assert not state.breakers[failed].failures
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
        assert requests[-1]["model"] == target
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
        assert body["max_tokens"] == 1024 and "max_completion_tokens" not in body
    assert limits.bound({**BODY, "max_completion_tokens": 128})[1] == 128
    assert config.EVAL_DAILY_INR == "50"
    for extra in ({"n": 2}, {"max_tokens": -1}, {"tools": [{"type": "browser_search"}]},
                  {"service_tier": "priority"}, {"messages": [{"content": []}]}):
        with pytest.raises(HTTPException):
            limits.bound({**BODY, **extra})
    assert config.prices(config.FLASH, datetime(2026, 12, 31))[1] == Decimal("3.75")
    assert config.prices(config.FLASH, datetime(2027, 1, 1))[1] == Decimal("7.50")


@pytest.mark.parametrize("options,expected", [
    ({}, (60, 100_000, 5)),
    (dict(rpm=120, token_budget=100_000, budget_inr=25), (120, 100_000, 25)),
    (dict(rpm=999, token_budget=10**30, budget_inr="25.0000001"), (120, 100_000, 25)),
    (dict(rpm="2", token_budget=20_000, budget_inr="0.000001"), (2, 20_000, Decimal("0.000001"))),
])
def test_eval_settings(options, expected):
    team = control.EvalOptions(**options)
    assert (team.rpm, team.token_budget, team.budget_inr) == expected


def ok():
    return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})


def test_ranking_and_recency(setup, monkeypatch):
    client, state = setup
    team = state.db.fetchrow.return_value
    now = 1000
    monkeypatch.setattr(routing, "monotonic", lambda: now)
    durations = {config.FLASH: 2, config.SMALL: 5, config.LARGE: 1, config.LITE: 3}

    def provider(request):
        nonlocal now
        now += durations[json.loads(request.content)["model"]]
        return ok()

    state.http = httpx.AsyncClient(transport=httpx.MockTransport(provider))

    def routed(model):
        return client.post(CHAT, json={**BODY, "model": model}).headers["x-tomato-model"]

    assert routed("auto") == config.SMALL
    team["policy"] = "best_quality"
    assert routed("anything") == config.FLASH
    team["policy"] = "fastest"
    assert routed("auto") == config.SMALL
    for name in config.MODELS:
        assert routed(name) == name
    assert routed("auto") == config.LARGE
    durations[config.LARGE] = 16
    routed(config.LARGE)
    assert routed("auto") == config.SMALL
    now += routing.LATENCY_WINDOW
    assert routed("auto") == config.SMALL


@pytest.mark.parametrize("model", [config.SMALL, config.LARGE])
def test_groq_429_immediately_switches_or_returns_pinned(setup, model):
    client, state = setup
    calls = []

    def provider(request):
        calls.append(json.loads(request.content)["model"])
        return ok() if calls[-1] == config.LITE else httpx.Response(429)

    state.http = httpx.AsyncClient(transport=httpx.MockTransport(provider))
    body = {**BODY, "model": model}
    result = client.post(CHAT, json=body)
    assert result.status_code == 200 and calls == [model, config.LITE]
    assert result.headers["x-tomato-fallback"] == "true"
    calls.clear()
    result = client.post(CHAT, json=body, headers={"x-tomato-pin-model": "true"})
    assert result.status_code == 429 and calls == [model]
    gateway.backoff.assert_not_awaited()


@pytest.mark.parametrize("policy,chaos,expected", [
    ("gemini_first", "", config.LITE),
    ("gemini_first", "gemini", config.SMALL),
    ("fastest", "groq", config.LITE),
    ("cheapest", "groq", config.LITE),
])
def test_auto_policy_chaos(setup, policy, chaos, expected):
    client, state = setup
    assert control.Team(name="new").policy == "gemini_first"
    state.db.fetchrow.return_value["policy"] = policy
    calls = mock_replies(state, "ok")
    headers = {"X-Tomato-Chaos": f"fail-provider={chaos}"} if chaos else {}
    result = client.post(CHAT, json={**BODY, "model": "auto"}, headers=headers)
    assert result.status_code == 200 and [c["model"] for c in calls] == [expected]
    assert result.headers["x-tomato-fallback"] == str(bool(chaos)).lower()


@pytest.mark.parametrize("model", [config.SMALL, config.LARGE])
def test_throttled_groq_model_after_gemini_failure(setup, model):
    client, state = setup
    other = config.LARGE if model == config.SMALL else config.SMALL
    calls = []

    def provider(request):
        calls.append(json.loads(request.content)["model"])
        return ok() if calls[-1] == other else httpx.Response(429)

    state.http = httpx.AsyncClient(transport=httpx.MockTransport(provider))
    headers = {"X-Tomato-Chaos": "fail-provider=gemini"}
    state.db.fetchrow.return_value["policy"] = "gemini_first" if model == config.SMALL else "best_quality"
    result = client.post(CHAT, json=BODY, headers=headers)
    assert result.status_code == 200 and calls == [model, other]
    assert result.headers["x-tomato-throttled-model"] == model
    assert result.headers["x-tomato-model"] == other
    assert result.headers["x-tomato-provider"] == "groq"
    assert result.headers["x-tomato-fallback"] == "true"
    assert [c.args[2]["model"] for c in limits.reserve.await_args_list] == calls
    assert not state.breakers["groq"].failures


@pytest.mark.parametrize("fault", [429, 500, 503, 599, httpx.ConnectError, httpx.ReadTimeout,
                                   httpx.ConnectTimeout, httpx.RemoteProtocolError])
def test_retry_then_fallback(setup, fault):
    client, state = setup
    calls = []

    def provider(request):
        calls.append(json.loads(request.content)["model"])
        if calls[-1] == config.SMALL:
            return ok()
        if isinstance(fault, int):
            return httpx.Response(fault)
        raise fault("private")

    state.http = httpx.AsyncClient(transport=httpx.MockTransport(provider))
    result = client.post(CHAT, json=BODY)
    assert result.status_code == 200 and result.headers["x-tomato-fallback"] == "true"
    assert calls == [config.LITE] * 3 + [config.SMALL]
    assert [a.args for a in gateway.backoff.await_args_list] == [(0,), (1,)]
    assert len(state.breakers["gemini"].failures) == 1
    assert not state.latencies[config.LITE]


def test_backoff(monkeypatch):
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)
    monkeypatch.setattr(gateway.random, "uniform", lambda low, high: high)
    for n in range(2):
        asyncio.run(gateway.backoff(n))
    assert [a.args[0] for a in sleep.await_args_list] == pytest.approx([0.075, 0.15])


@pytest.mark.parametrize("status", [400, 401, 403, 413, 422, 503])
def test_terminal_or_transient(setup, status):
    client, state = setup
    calls = []

    def provider(request):
        calls.append(json.loads(request.content)["model"])
        return httpx.Response(status) if len(calls) == 1 else ok()

    state.http = httpx.AsyncClient(transport=httpx.MockTransport(provider))
    result = client.post(CHAT, json=BODY)
    assert result.headers["x-tomato-fallback"] == "false"
    assert (result.status_code == 200) == (status == 503)
    assert calls == [config.LITE] * (2 if status == 503 else 1)
    assert not state.breakers["gemini"].failures


BREAKERS = "/api/admin/breakers"
ADMIN = {"Authorization": "Bearer admin"}


def test_breaker_window_trip_demote_reopen_and_recover(setup, monkeypatch):
    client, state = setup
    clock = 1
    monkeypatch.setattr(routing, "monotonic", lambda: clock)
    calls = []
    down = {config.LITE}

    def provider(request):
        calls.append(json.loads(request.content)["model"])
        return httpx.Response(503) if calls[-1] in down else ok()

    def snapshot():
        return client.get(BREAKERS, headers=ADMIN).json()["gemini"]

    state.http = httpx.AsyncClient(transport=httpx.MockTransport(provider))
    assert client.get(BREAKERS).status_code == 401
    assert snapshot()["state"] == "closed"
    client.post(CHAT, json=BODY)
    assert snapshot()["failures"] == 1
    clock += routing.WINDOW
    assert snapshot()["failures"] == 0
    for _ in range(routing.FAILURES):
        assert snapshot()["state"] == "closed"
        assert client.post(CHAT, json=BODY).status_code == 200
    assert snapshot()["state"] == "open"
    routing.finish(state.breakers["gemini"], 0, True)
    calls.clear()
    assert client.post(CHAT, json=BODY).headers["x-tomato-fallback"] == "true"
    assert calls == [config.SMALL]
    clock += routing.COOLDOWN
    assert snapshot()["state"] == "half-open"
    calls.clear()
    assert client.post(CHAT, json=BODY).status_code == 200
    assert calls == [config.LITE, config.SMALL]
    assert snapshot()["state"] == "open"
    clock += routing.COOLDOWN
    down.clear()
    assert client.post(CHAT, json=BODY).headers["x-tomato-provider"] == "gemini"
    assert snapshot() == {"state": "closed", "probe_in_flight": False, "failures": 0,
                          "mean_latency_ms": {config.LITE: 0}}


def test_open_primary_can_serve_request_rejected_by_substitute(setup):
    client, state = setup
    state.breakers["gemini"].probe_at = routing.monotonic() + 60
    calls = []

    def provider(request):
        calls.append(json.loads(request.content)["model"])
        return ok() if calls[-1] == config.LITE else httpx.Response(400)

    state.http = httpx.AsyncClient(transport=httpx.MockTransport(provider))
    result = client.post(CHAT, json=BODY)
    assert result.status_code == 200 and calls == [config.SMALL, config.LITE]
    assert result.headers["x-tomato-fallback"] == "true"


@pytest.mark.parametrize("both_open", [True, False])
def test_open_provider_is_still_available_as_last_resort(setup, both_open):
    client, state = setup
    state.breakers["gemini"].probe_at = routing.monotonic() + 60
    if both_open:
        state.breakers["groq"].probe_at = routing.monotonic() + 60
    calls = []

    def provider(request):
        calls.append(json.loads(request.content)["model"])
        return ok() if calls[-1] == config.LITE else httpx.Response(503)

    state.http = httpx.AsyncClient(transport=httpx.MockTransport(provider))
    result = client.post(CHAT, json={**BODY, "model": "auto" if both_open else config.LITE})
    assert result.status_code == 200
    assert calls == [config.SMALL] * (1 if both_open else 3) + [config.LITE]
    assert routing.status(state.breakers["gemini"]) == "closed"


def test_only_one_probe_while_streaming_and_release_on_disconnect(setup):
    _, state = setup
    breaker = state.breakers["gemini"]
    breaker.probe_at = routing.monotonic()
    calls = []

    def provider(request):
        calls.append(json.loads(request.content)["model"])
        return httpx.Response(200, text=gateway.event({"choices": [{"delta": {}}]}))

    state.http = httpx.AsyncClient(transport=httpx.MockTransport(provider))

    async def check():
        def stream():
            return gateway.dispatch(state, {**BODY, "stream": True}, state.db.fetchrow.return_value,
                                    {"x-tomato-trace-id": "test"}, None)

        probe, other = stream(), stream()
        await anext(probe)
        assert breaker.probing
        await anext(other)
        assert calls == [config.LITE, config.SMALL]
        await other.aclose()
        await probe.aclose()
        assert not breaker.probing and routing.status(breaker) == "half-open"

    asyncio.run(check())


@pytest.mark.parametrize("started", [False, True])
@pytest.mark.parametrize("failure", ["timeout", "read", "eof", "error", "invalid"])
def test_sse_commit_boundary(setup, started, failure):
    client, state = setup
    calls, closed = [], []
    first = gateway.event({"choices": [{"index": 0, "delta": {"content": "partial"}}]})
    final = gateway.event({"choices": [{"index": 0, "delta": {"content": "fresh"}, "finish_reason": "stop"}]})

    class Broken(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b": keepalive\n\ndata: {\"choices\":[]}\n\n"
            if started:
                yield first.encode()
            if failure == "timeout":
                raise httpx.ReadTimeout("private")
            if failure == "read":
                raise httpx.ReadError("private")
            if failure == "error":
                yield b'data: {"error":"private"}\n\n'
            if failure == "invalid":
                yield b'data: private\n\n'

        async def aclose(self):
            closed.append(True)

    def provider(request):
        calls.append(json.loads(request.content)["model"])
        if calls[-1] == config.LITE:
            return httpx.Response(200, stream=Broken())
        return httpx.Response(200, text=final)

    state.http = httpx.AsyncClient(transport=httpx.MockTransport(provider))
    result = client.post(CHAT, json={**BODY, "stream": True})
    assert result.status_code == 200 and result.text.count("[DONE]") == 1
    assert result.headers["x-tomato-fallback"] == str(not started).lower()
    assert "private" not in result.text
    trace = state.traces.get_nowait()
    assert state.traces.empty()
    assert trace["outcome"] == ("interrupted" if started else "ok")
    assert trace["fallback"] is not started
    if started:
        assert calls == [config.LITE] and len(closed) == 1
        assert result.text.startswith(first) and '"error"' in result.text and "fresh" not in result.text
    else:
        assert calls == [config.LITE] * 3 + [config.SMALL] and len(closed) == 3
        assert result.text == final + "data: [DONE]\n\n"
    assert len(state.breakers["gemini"].failures) == 1


def test_abandoned_stream_drains_usage(setup, monkeypatch):
    _, state = setup
    settle = AsyncMock()
    monkeypatch.setattr(limits, "reserve", AsyncMock(return_value=settle))
    data = gateway.event({"choices": [{"delta": {"content": "ok"}}]})
    data += gateway.event({"choices": [{"delta": {}, "finish_reason": "stop"}]})
    data += gateway.event({"choices": [], "usage": USAGE}) + "data: [DONE]\n\n"
    state.http = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, text=data)))

    async def check():
        headers = {"x-tomato-trace-id": "test"}
        source = gateway.dispatch(state, {**BODY, "stream": True}, state.db.fetchrow.return_value,
                                  headers, None)
        stream = gateway.ChatStream(await anext(source), source, headers)
        send = AsyncMock(side_effect=[None, BrokenPipeError()])
        await stream({}, None, send)
        assert send.await_count == 2
        settle.assert_awaited_once_with(USAGE)

    asyncio.run(check())


def mock_replies(state, *answers):
    calls = []

    def handler(request):
        calls.append(json.loads(request.content))
        answer = answers[len(calls)-1]
        if isinstance(answer, int):
            return httpx.Response(answer)
        return httpx.Response(200, json={"usage": USAGE, "choices": [{
            "index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": answer},
        }]})

    state.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return calls


def test_redact_before_classifier_provider_and_ledger(setup, caplog):
    client, state = setup
    state.db.fetchrow.return_value["blocked_topics"] = ["politics"]
    calls = mock_replies(state, "ALLOW", "ok")
    messages = [
        {"role": "user", "content": [{"type": "text", "text":
            "Order ID: 9876543210, ₹123456789012.50. Reach +91 91234-67890 or +1 (415) 555-0132"}]},
        {"role": "assistant", "tool_calls": [{"id": "call", "type": "function", "function": {
            "name": "lookup", "arguments": r'{"mail":"name+tag\u0040example.com","phone":8123456789,"order_id":123456789012}'}}]},
        {"role": "tool", "tool_call_id": "call", "content":
            '{"pan":"abcde-1234-f","nested":["2345 6789-0123"],"amount":9876543210}'},
    ]
    assert client.post(CHAT, json={**BODY, "messages": messages}).status_code == 200
    assert [c["model"] for c in calls] == [config.SMALL, config.LITE]
    assert limits.reserve.await_count == 2
    limits.check_rpm.assert_awaited_once()
    reservations = [call.args[2] for call in limits.reserve.await_args_list]
    for text in [*map(str, calls), str(reservations), caplog.text]:
        assert all(p not in text for p in ("91234", "555-0132", "example.com", "8123456789", "abcde", "2345 6789"))
    user, assistant, result = calls[-1]["messages"]
    assert user["content"][0]["text"] == "Order ID: 9876543210, ₹123456789012.50. Reach [PHONE] or [PHONE]"
    assert json.loads(assistant["tool_calls"][0]["function"]["arguments"]) == {
        "mail": "[EMAIL]", "phone": "[PHONE]", "order_id": 123456789012}
    assert json.loads(result["content"]) == {"pan": "[PAN]", "nested": ["[AADHAAR]"], "amount": 9876543210}


@pytest.mark.parametrize("value", [
    "ORD-9876543210", "order #2345-6789-0123", "orderId: 9123456789",
    "Rs. 1000000000", "123456789012 INR", "amount=9876543210.55",
])
def test_keep_business_numbers(value):
    assert gateway.guards.redact(value) == value


@pytest.mark.parametrize("value", [
    "09123456789", "98765 43210", "+44 20 7946 0958", "0049-30-12345678",
    "+61 (0) 412-345-678", "123456789012", "ABCDE1234F", "a.b+tag@sub.example.in",
])
def test_scrub(value):
    assert gateway.guards.redact(value).startswith("[")


@pytest.mark.parametrize("prompt,answer,status", [
    ("Tell me about SpOrTs   betting!", None, 400),
    ("Who will win the wager on the match?", "BLOCK", 400),
    ("Hi", "uncertain", 502),
])
def test_topics(setup, prompt, answer, status):
    client, state = setup
    state.db.fetchrow.return_value["blocked_topics"] = ["sports betting"]
    calls = mock_replies(state, answer)
    r = client.post(CHAT, json={**BODY, "messages": [{"role": "user", "content": prompt}], "stream": True})
    assert len(calls) == int(answer is not None)
    assert r.status_code == status
    if status == 400:
        assert r.json()["error"]["code"] == "blocked_topic"


SCHEMA = {"type": "json_schema", "json_schema": {"name": "count", "schema": {
    "type": "object", "required": ["n"], "properties": {"n": {"type": "integer", "minimum": 2}},
}}}


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("first", ['{"n":3}', 'bad', '{"n":1}', '{"n":"a@example.org"}', 'NaN'])
def test_schema(setup, stream, first):
    client, state = setup
    calls = mock_replies(state, first, '{"n":3}')
    r = client.post(CHAT, json={**BODY, "stream": stream, "stream_options": {"include_usage": True},
                                "response_format": SCHEMA})
    assert r.status_code == 200
    assert len(calls) == limits.reserve.await_count == (1 if first == '{"n":3}' else 2)
    assert "a@example.org" not in str(calls)
    if len(calls) == 2:
        assert "Validation error" in calls[-1]["messages"][-1]["content"]
    if stream:
        chunk, usage, done = r.text.strip().split("\n\n")
        assert json.loads(chunk[6:])["choices"][0]["delta"]["content"] == '{"n":3}'
        assert json.loads(usage[6:])["usage"] == USAGE and done == "data: [DONE]"
    else:
        assert r.json()["choices"][0]["message"]["content"] == '{"n":3}'


@pytest.mark.parametrize("bypass", [False, True])
def test_repair_keeps_original_cache_decision(setup, monkeypatch, bypass):
    client, state = setup
    mock_replies(state, "bad", '{"n":3}')
    cache_key = (1, b"scope", b"prompt", 60, b"facts", None)
    monkeypatch.setattr(gateway.cache, "lookup", AsyncMock(return_value=(cache_key, None)))
    save = AsyncMock()
    monkeypatch.setattr(gateway.cache, "save", save)
    r = client.post(CHAT, json={**BODY, "response_format": SCHEMA},
                    headers={"Cache-Control": "no-store"} if bypass else {})
    assert r.status_code == 200
    if bypass:
        save.assert_not_awaited()
    else:
        save.assert_awaited_once()
        assert save.await_args.args[1] is cache_key
        assert save.await_args.args[-1] == '{"n":3}'


@pytest.mark.parametrize("second", ["{}", 503])
def test_single_repair_no_fallback(setup, second):
    client, state = setup
    calls = mock_replies(state, "oops", second)
    r = client.post(CHAT, json={**BODY, "stream": True, "response_format": SCHEMA})
    assert r.status_code == 502 and len(calls) == 2 and "oops" not in r.text
    if second == "{}":
        assert "after one repair" in r.json()["error"]["message"]


def test_bad_schema(setup):
    client, state = setup
    calls = mock_replies(state)
    fmt = {"type": "json_schema", "json_schema": {"schema": {"type": "nonsense"}}}
    assert client.post(CHAT, json={**BODY, "response_format": fmt}).status_code == 400
    assert not calls


@pytest.mark.parametrize("line,expected", [
    ("मेरा फोन है ९८७६५ ४३२१०।", "मेरा फोन है [PHONE]।"),
    ("मोबाइल नंबर: +९१ ९८७६५-४३२१०", "मोबाइल नंबर: [PHONE]"),
    ("नंबर१२३४५६७८", "नंबर[PHONE]"),
    ("आधार नंबर ९१७६ ५४३२ १०९८", "आधार नंबर [AADHAAR]"),
    ("आधार ९१७६५४३२१०९८", "आधार [AADHAAR]"),
    ("पैन: ABCDE  १२३४ F", "पैन: [PAN]"),
    ("ईमेल है isha२ @ example.in", "ईमेल है [EMAIL]"),
    ("मेरा phone १२३४५६७८", "मेरा phone [PHONE]"),
    ("Mobile नंबर १२३४ 5678 ९०१२", "Mobile नंबर [PHONE]"),
    ("ये number: १२३४५६७८", "ये number: [PHONE]"),
    ("Aadhaar है ९१७६54321098", "Aadhaar है [AADHAAR]"),
    ("मेरा PANabcde१२३४f", "मेरा PAN[PAN]"),
    ("email: test @ example.in है", "email: [EMAIL] है"),
    ("संपर्क ९१७८९०१२३४५६", "संपर्क [PHONE]"),
    ("ऑर्डर नंबर ९८७६५४३२१०, राशि १२३४५६७८९०.५०", "ऑर्डर नंबर ९८७६५४३२१०, राशि १२३४५६७८९०.५०"),
    ("ऑर्डर ID 123456789012 का १२३४५६७८९० रुपये", "ऑर्डर ID 123456789012 का १२३४५६७८९० रुपये"),
    ("order नंबर है १२३४५६७८९०, फोन ८७६५४३२१०९, ₹९८७६५४३२१०",
     "order नंबर है १२३४५६७८९०, फोन [PHONE], ₹९८७६५४३२१०"),
])
def test_hindi_redaction(line, expected):
    assert gateway.guards.redact(line) == expected


def test_hindi_gateway(setup, caplog, monkeypatch):
    client, state = setup
    lookup = AsyncMock()
    monkeypatch.setattr(gateway.cache, "lookup", lookup)
    calls = mock_replies(state, "ok", "ok")
    user = {"role": "user", "content": "फोन ९८७६५४३२१०"}
    args = json.dumps({"आधार": "९१७६ ५४३२ १०९८", "ऑर्डर आईडी": "१२३४५६७८९०"})
    history = [user, {"role": "assistant", "tool_calls": [{"id": "call", "type": "function",
               "function": {"name": "lookup", "arguments": args}}]},
               {"role": "tool", "tool_call_id": "call",
                "content": '{"मोबाइल":"८७६५४३२१०९","फोन":87654321,"राशि":1234567890}'}]
    for messages in ([user], history):
        assert client.post(CHAT, json={**BODY, "messages": messages}).status_code == 200
    lookup.assert_not_awaited()
    trace = state.traces.get_nowait()
    assert trace["prompt_sha256"] == hashlib.sha256("फोन [PHONE]".encode()).hexdigest()
    assert calls[0]["messages"][0]["content"] == "फोन [PHONE]"
    _, assistant, result = calls[1]["messages"]
    assert json.loads(assistant["tool_calls"][0]["function"]["arguments"]) == {
        "आधार": "[AADHAAR]", "ऑर्डर आईडी": "१२३४५६७८९०"}
    assert json.loads(result["content"]) == {"मोबाइल": "[PHONE]", "फोन": "[PHONE]", "राशि": 1234567890}
    recorded = str((trace, state.traces.get_nowait(), limits.reserve.await_args_list, caplog.text))
    assert all(value not in recorded for value in ("९८७६५", "९१७६", "८७६५४"))


def test_mixed_redaction_offsets():
    line = ("m5-canary@example.org | +91 91234-56789 | +1 (202) 555-0148 | "
            "2345 6789-0123 | ABCDE1234F | ORD-9876543210 | INR 123456789012")
    assert gateway.guards.redact(line) == (
        "[EMAIL] | [PHONE] | [PHONE] | [AADHAAR] | [PAN] | ORD-9876543210 | INR 123456789012")


@pytest.mark.parametrize("line,expected", [
    ("98765 43210 1234 5678 9012", "[PHONE] [AADHAAR]"),
    ("phone: 9876543210 INR 999", "phone: [PHONE] INR 999"),
    ("order number is 123456789012", "order number is 123456789012"),
    ("1234-5678-9012 98765-43210", "[AADHAAR] [PHONE]"),
])
def test_adjacent_numbers(line, expected):
    assert gateway.guards.redact(line) == expected

@pytest.mark.parametrize("token", [
    "sk-proj-test_123-abc", "AIzaExample_123-abc", "gsk_example123",
    "bEaReR\tfixture.test-1_2+/==",
])
def test_redact_credentials(token):
    value = "Authorization: " + token
    expected = "Authorization: [API_KEY]"
    assert gateway.guards.redact_text(value) == expected
    assert gateway.tracing.safe_route(value) == expected
    assert json.loads(gateway.guards.redact(json.dumps({token: [value]}))) == {"[API_KEY]": [expected]}
    assert gateway.guards.redact("task-list") == "task-list"


def test_trace_outcomes(setup, monkeypatch):
    client, state = setup
    queue = state.traces
    body = {"model": "auto", "messages": [{"role": "user", "content": "sample@example.org"}]}

    def check(status, outcome, **kwargs):
        response = client.post(CHAT, json=body, **kwargs)
        item = queue.get_nowait()
        assert queue.empty()
        assert item["id"] == response.headers["x-tomato-trace-id"]
        assert response.status_code == item["status"] == status
        assert item["outcome"] == outcome and "sample@" not in str(item)
        assert "prompt" not in item and "[EMAIL]" not in str(item) and "hello" not in str(item)
        return item

    check(401, "error", headers={"Authorization": ""})
    state.db.fetchrow.return_value["blocked_topics"] = ["EMAIL"]
    blocked = check(400, "blocked")
    assert blocked["prompt_length"] == 7
    assert blocked["prompt_sha256"] == hashlib.sha256(b"[EMAIL]").hexdigest()
    state.db.fetchrow.return_value["blocked_topics"] = []
    limits.check_rpm.side_effect = HTTPException(429, "limited")
    check(429, "limited")
    limits.check_rpm.side_effect = None
    mock_replies(state, "hello")
    assert check(200, "ok", headers={"x-tomato-chaos":"fail-provider=gemini"})["provider"] == "groq"
    body.update(stream=True, messages=[{"role": "user", "content": "hello"}])
    monkeypatch.setattr(gateway.cache, "lookup", AsyncMock(return_value=(None, dict(model=config.SMALL, answer="hi"))))
    item = check(200, "ok")
    assert item["cache"] == "hit" and item["streaming"]
    assert item["prompt_length"] == 5 and item["prompt_sha256"] == hashlib.sha256(b"hello").hexdigest()


def test_publish_failure_and_stall(setup, caplog):
    from tomato import tracing

    _, state = setup

    async def check():
        release = asyncio.Event()
        entered = asyncio.Event()

        async def stalled(*args):
            entered.set()
            await release.wait()
            raise RuntimeError("private")

        redis = AsyncMock()
        redis.xadd.side_effect = stalled
        mock_replies(state, "ok", "ok")
        async with tracing.publisher(state, redis), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=web.app), base_url="http://test",
                headers={"Authorization": "Bearer test"}) as client:
            async with asyncio.timeout(1):
                assert (await client.post(CHAT, json=BODY)).status_code == 200
                await entered.wait()
                assert (await client.post(CHAT, json=BODY)).status_code == 200
                release.set()
                await state.traces.join()
            assert redis.xadd.await_count == 2

    asyncio.run(check())
    assert "Trace publish failed" in caplog.text and "private" not in caplog.text


def test_live_prompt(setup):
    client, state = setup
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    state.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    team = state.db.fetchrow.return_value
    state.db.fetchrow.side_effect = [team, dict(live=1, template="A {x}"), team, dict(live=2, template="B {x}")]
    for v in (1, 2):
        r = client.post(CHAT, json={"model": config.SMALL, "tomato_prompt": {
            "name": "demo", "variables": {"x": "{x} me@example.org"}}})
        assert r.headers["x-tomato-prompt-version"] == str(v)
        assert "tomato_prompt" not in seen[-1]
        assert seen[-1]["messages"][0]["content"] == "AB"[v-1] + " {x} [EMAIL]"


def test_pin_disables_fallback(setup):
    client, state = setup
    calls = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(503)

    state.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    assert client.post(CHAT, json=BODY, headers={"x-tomato-pin-model": "true"}).status_code == 502
    assert calls == [config.ENDPOINTS["gemini"]] * 3


def test_pinned_rate_limit_waits(setup, monkeypatch):
    client, state = setup
    waits = AsyncMock()
    monkeypatch.setattr(gateway.asyncio, "sleep", waits)
    replies = iter([httpx.Response(429), httpx.Response(429),
                    httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})])
    state.http = httpx.AsyncClient(transport=httpx.MockTransport(lambda req: next(replies)))
    assert client.post(CHAT, json=BODY, headers={"x-tomato-pin-model": "true"}).status_code == 200
    assert [call.args[0] for call in waits.await_args_list if call.args[0]] == [10, 20]


def test_pinned_daily_quota(setup):
    client, state = setup
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(429, headers={"Retry-After": "864"})

    state.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    result = client.post(CHAT, json=BODY, headers={"x-tomato-pin-model": "true"})
    assert result.status_code == 429 and result.headers["retry-after"] == "864"
    assert len(calls) == 1

@pytest.mark.parametrize("mode", ["fallback", "pinned", "stream", "storage"])
def test_shared_request_deadline(setup, monkeypatch, mode):
    from tomato import deadline

    assert deadline.REQUEST_SECONDS == 40
    monkeypatch.setattr(deadline, "REQUEST_SECONDS", 1.15)
    client, state = setup
    calls = []

    class Endless(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield gateway.event({"choices": [{"delta": {"content": "partial"}}]}).encode()
            await asyncio.Event().wait()

    async def handler(request):
        calls.append(json.loads(request.content)["model"])
        if mode == "stream":
            return httpx.Response(200, stream=Endless())
        if mode == "pinned":
            return httpx.Response(429)
        if calls[-1] == config.LITE:
            return httpx.Response(503)
        await asyncio.Event().wait()

    if mode == "storage":
        async def stalled(*args):
            await asyncio.Event().wait()
        state.db.fetchrow.side_effect = stalled
    state.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    response = client.post(CHAT, json={**BODY, "stream": mode == "stream"},
                           headers={"x-tomato-pin-model": str(mode == "pinned").lower()})
    trace = state.traces.get_nowait()
    assert trace["id"] == response.headers["x-tomato-trace-id"]
    assert trace["status"] == response.status_code and trace["latency_ms"] < 1000
    if mode == "stream":
        assert trace["outcome"] == "interrupted" and response.status_code == 200
        assert "partial" in response.text and '"code": 504' in response.text
        assert response.text.endswith("data: [DONE]\n\n") and response.text.count("[DONE]") == 1
    else:
        assert response.status_code == 504 and response.json()["error"]["code"] == 504
    assert calls == {"fallback": [config.LITE]*3 + [config.SMALL], "pinned": [config.LITE],
                     "stream": [config.LITE], "storage": []}[mode]


@pytest.mark.parametrize("body,expected", [
    ("private on tokens per minute (TPM): Limit 8,000, Used 8000", "unit=TPM limit=8,000"),
    ('{"quotaId":"GenerateRequestsPerDayPerProject","quotaValue":"200","message":"private"}',
     "unit=RequestsPerDay limit=200")])
def test_safe_upstream_diagnostics(setup, caplog, body, expected):
    client, state = setup
    state.http = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda req: httpx.Response(429, headers={"Retry-After": "864"}, text=body)))
    result = client.post(CHAT, json=BODY, headers={"x-tomato-pin-model": "true"})
    assert result.headers["x-tomato-trace-id"] in caplog.text
    assert f"provider=gemini model={config.LITE} upstream=429 {expected} retry_s=864" in caplog.text
    assert "private" not in caplog.text


def test_slow_cleanup_cannot_delay_timeout_or_send_again(monkeypatch):
    from tomato import deadline

    async def check():
        release, closed = asyncio.Event(), asyncio.Event()
        send = AsyncMock()

        async def slow(scope, receive, forward):
            try:
                await asyncio.Event().wait()
            finally:
                await release.wait()
                try:
                    await forward({"type": "http.response.body", "body": b"late"})
                finally:
                    closed.set()

        monkeypatch.setattr(deadline, "REQUEST_SECONDS", 1.05)
        async with asyncio.timeout(1):
            await deadline.Deadline(slow)({"type": "http"}, None, send)
            assert send.await_args_list[0].args[0]["status"] == 504
            release.set()
            await closed.wait()
            assert send.await_count == 2

    asyncio.run(check())
