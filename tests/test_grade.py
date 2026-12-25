import asyncio
import json
from uuid import UUID, uuid4

import httpx
import pytest

from scripts import grade


def stream(*chunks):
    return httpx.Response(200, headers={"content-type": "text/event-stream", "x-tomato-cache": "miss",
                          "x-tomato-fallback": "true", "x-tomato-model": grade.LITE,
                          "x-tomato-provider": "gemini"},
                          text="".join("data: " + json.dumps({"object": "chat.completion.chunk", **chunk})
                                       + "\n\n" for chunk in chunks) + "data: [DONE]\n\n")


USAGE = {"choices": [], "usage": {"prompt_tokens": 3, "completion_tokens": 5, "total_tokens": 8}}
START = {"choices": [{"index": 0, "delta": {"role": "assistant", "tool_calls": [
    {"index": 0, "id": "call", "type": "function", "function": {"name": "look", "arguments": '{"id":'},
     "extra_content": {"google": {"thought_signature": "fixture"}}}]}}]}
END = {"choices": [{"index": 0, "finish_reason": "tool_calls", "delta": {"tool_calls": [
    {"index": 0, "function": {"name": "up", "arguments": "3}"}}]}}]}


def test_split_arguments_preserve_tool_metadata():
    r = stream(START, END, USAGE)
    msg = grade.completion(r, stream=True, tool=grade.LOOKUP)
    call, = msg["tool_calls"]
    assert call["function"] == {"name": "lookup", "arguments": '{"id":3}'}
    assert call["extra_content"]["google"]["thought_signature"] == "fixture"
    assert r.extensions["tokens"] == 8


@pytest.mark.parametrize("events", [
    (START, END), (START, USAGE), (START, {"error": {}}, END, USAGE),
    (START, END, {**USAGE, "usage": {**USAGE["usage"], "total_tokens": 4}}),
])
def test_bad_stream_cannot_pass(events):
    with pytest.raises(grade.Failure):
        grade.completion(stream(*events), stream=True, tool=grade.LOOKUP)


def test_auto_order_status_round_trips(capsys):
    requests = []
    call = {"id": "order-call", "type": "function", "function": {
        "name": "get_order_status", "arguments": '{"order_id":"ORD-123"}'}}

    def handler(request):
        if request.url.path == "/api/eval/team":
            return httpx.Response(200, json={"api_key": str(uuid4())})
        body = json.loads(request.content) if request.url.path == grade.CHAT else {}
        if not body.get("tools"):
            # A dashboard 404 would trigger the grader's trace publication retries.
            return httpx.Response(401, headers={"x-tomato-trace-id": str(uuid4())})
        requests.append(body)
        first = len(body["messages"]) == 1
        finish = "tool_calls" if first else "stop"
        message = {"role": "assistant", "content": "" if first else "Shipped."}
        if first:
            message["tool_calls"] = [call]
        if body["stream"]:
            if first:
                message["tool_calls"] = [{**call, "index": 0, "function": {
                    "name": "get_order_status", "arguments": '{"order_id":'}}]
            tail = {"tool_calls": [{"index": 0, "function": {"arguments": '"ORD-123"}'}}]} if first else {}
            r = stream({"choices": [{"index": 0, "delta": message}]},
                       {"choices": [{"index": 0, "delta": tail, "finish_reason": finish}]}, USAGE)
        else:
            r = httpx.Response(200, json={"object": "chat.completion", "model": grade.LITE, "id": "test",
                "choices": [{"index": 0, "message": message, "finish_reason": finish}], "usage": USAGE["usage"]})
            r.headers.update({k: v for k, v in stream().headers.items() if k.startswith("x-tomato-")})
        r.headers["x-tomato-trace-id"] = str(uuid4())
        return r

    async def run():
        async with grade.GradeClient(base_url="https://test", transport=httpx.MockTransport(handler)) as client:
            await grade.grade(client)

    asyncio.run(run())
    output = capsys.readouterr().out
    assert [r["stream"] for r in requests] == [False, False, True, True]
    for body in requests:
        assert body["model"] == "auto" and "tool_choice" not in body
        tool, = body["tools"]
        assert tool["type"] == "function" and tool["function"]["name"] == "get_order_status"
        assert tool["function"]["parameters"] == {
            "type": "object", "properties": {"order_id": {"type": "string"}}, "required": ["order_id"]}
    for mode, first, second in zip(("JSON", "SSE"), requests[::2], requests[1::2]):
        assert f"PASS M1 auto get_order_status {mode}" in output
        user, = first["messages"]
        assert user["role"] == "user" and "ORD-123" in user["content"] and "status" in user["content"]
        assert second["messages"] == [user, {"role": "assistant", "content": "", "tool_calls": [call]},
                                      {"role": "tool", "tool_call_id": "order-call", "content": '{"status":"shipped"}'}]


@pytest.mark.parametrize("name,args", [("lookup", '{"order_id":"ORD-123"}'),
                                       ("get_order_status", "{"), ("get_order_status", '{"order_id":123}')])
def test_reject_wrong_order_call(name, args):
    call = {"index": 0, "id": "call", "type": "function", "function": {"name": name, "arguments": args}}
    r = stream({"choices": [{"index": 0, "finish_reason": "tool_calls",
                             "delta": {"role": "assistant", "tool_calls": [call]}}]}, USAGE)
    with pytest.raises(grade.Failure, match="get_order_status"):
        grade.completion(r, stream=True, tool=("get_order_status", {"order_id": "ORD-123"}))


def test_quota_fallback_requires_evidence_and_same_provider():
    r = stream(START, END, USAGE)
    r.headers["x-tomato-model"] = grade.LARGE
    r.headers["x-tomato-provider"] = "groq"
    with pytest.raises(grade.Failure):
        grade.check_primary(r, grade.SMALL)
    r.headers["x-tomato-throttled-model"] = grade.SMALL
    assert "throttled" in grade.check_primary(r, grade.SMALL)
    with pytest.raises(grade.Failure):
        grade.check_primary(r, grade.LITE)


def test_wrong_reason_and_charged_cache_hit_fail():
    r = httpx.Response(429, json={"error": {"type": "rate_limit_error", "message": "Key rpm exceeded"}})
    grade.denied(r, 429, "rpm")
    with pytest.raises(grade.Failure):
        grade.denied(r, 429, "budget_inr")
    r = stream(START, END, USAGE)
    r.headers["x-tomato-cache"] = "hit"
    with pytest.raises(grade.Failure):
        grade.completion(r, stream=True, tool=grade.LOOKUP, cache="hit")


def test_only_known_limit_reasons_are_printed():
    r = httpx.Response(429, text="Provider rate limit exceeded: private-fixture")
    with pytest.raises(grade.Failure, match="Provider rate limit exceeded") as exc:
        grade.status(r)
    assert "private-fixture" not in str(exc.value)


def test_trace_with_unsettled_hold_is_flagged():
    r = stream(START, END, USAGE)
    grade.completion(r, stream=True, tool=grade.LOOKUP)
    trace = str(uuid4())
    r.headers["x-tomato-trace-id"] = trace
    r.extensions["stream"] = True
    fields = {"Trace ID": trace, "HTTP status": 200, "Fallback": True, "Provider": "gemini",
              "Model": grade.LITE, "Outcome": "ok", "Streaming": True, "Cache": "bypass",
              "Latency": "12 ms", "Tokens": 100, "INR": 0.1, "Includes hold": True}

    def handler(request):
        assert request.url.path == "/dashboard/" + trace
        return httpx.Response(200, text="".join(f"<dt>{k}</dt><dd>{v}</dd>" for k, v in fields.items()))

    async def run():
        async with httpx.AsyncClient(base_url="https://test", transport=httpx.MockTransport(handler)) as client:
            return await grade.trace_details(client, r)

    with pytest.raises(grade.Failure, match="outstanding hold"):
        asyncio.run(run())
    fields["Includes hold"] = False
    assert asyncio.run(run())["Tokens"] == "100"


def test_bad_hooks_report_failure_without_leaking_or_calling_private_routes(capsys):
    seen = []

    def handler(request):
        seen.append((request.url.host, request.url.path))
        if request.url.path == "/api/eval/team":
            return httpx.Response(200, json={"api_key": "private-fixture"})
        if request.url.path.startswith("/dashboard/") and request.url.path != "/dashboard/runs":
            return httpx.Response(401)
        return httpx.Response(404, text="private-fixture", headers={"x-tomato-trace-id": str(uuid4())})

    async def run():
        async with httpx.AsyncClient(base_url="https://test", transport=httpx.MockTransport(handler)) as client:
            return await grade.grade(client)

    assert asyncio.run(run()) == 1
    output = capsys.readouterr().out
    assert "FAIL Contract providers HTTP 404" in output
    assert "duplicate public key" in output and "private-fixture" not in output
    for host, path in seen:
        assert host == "test"
        if path not in {"/health", "/api/eval/team", "/api/eval/providers",
                        grade.CHAT, "/dashboard", "/dashboard/runs"}:
            assert path.startswith("/dashboard/") and UUID(path.removeprefix("/dashboard/"))


@pytest.mark.parametrize("fallback,hit,expected", [(True, False, 1), (False, False, 2), (False, True, 52)])
def test_cached_burst_requires_verified_hit(fallback, hit, expected):
    requests = []
    make_stream = stream

    async def ask(text, *, model, owner, stream, store):
        requests.append(stream)
        assert text == "Reply with only OK." and owner == "load" and store
        cached = len(requests) > 1 and hit
        headers = {"x-tomato-model": model, "x-tomato-provider": "gemini",
                   "x-tomato-cache": "hit" if cached else "miss", "x-tomato-fallback": str(fallback).lower()}
        msg = {"role": "assistant", "content": "OK"}
        usage = {k: 0 if cached else v for k, v in USAGE["usage"].items()}
        choice = {"finish_reason": "stop", "index": 0}
        if stream:
            r = make_stream({"choices": [{**choice, "delta": msg}]}, {"choices": [], "usage": usage})
            r.headers.update(headers)
            return r
        return httpx.Response(200, headers=headers, json={"model": model, "object": "chat.completion",
                              "id": "test", "choices": [{**choice, "message": msg}], "usage": usage})

    if hit:
        asyncio.run(grade.cached_burst(ask))
    else:
        with pytest.raises(grade.Failure):
            asyncio.run(grade.cached_burst(ask))
    assert len(requests) == expected and sum(requests) == (50 if hit else 0)


def test_interrupted_stream_fails_completion_but_matches_interrupted_trace():
    r = stream(START, {"error": {"code": 502}})
    trace = str(uuid4())
    r.headers["x-tomato-trace-id"] = trace
    r.extensions["stream"] = True
    with pytest.raises(grade.Failure, match="SSE error"):
        grade.completion(r, stream=True)

    async def check(outcome):
        fields = {"Trace ID": trace, "HTTP status": 200, "Fallback": True, "Provider": "gemini",
                  "Model": grade.LITE, "Outcome": outcome, "Streaming": True, "Cache": "miss",
                  "Latency": "12 ms", "Tokens": 100, "INR": 0.1, "Includes hold": True}
        html = "".join(f"<dt>{k}</dt><dd>{v}</dd>" for k, v in fields.items())
        transport = httpx.MockTransport(lambda req: httpx.Response(200, text=html))
        async with grade.GradeClient(base_url="https://test", transport=transport) as client:
            return await grade.trace_details(client, r)
    assert asyncio.run(check("interrupted"))["Includes hold"] == "True"
    with pytest.raises(grade.Failure, match="disagrees"):
        asyncio.run(check("ok"))


def test_grade_timeout_includes_reading_body(monkeypatch):
    timeout = asyncio.timeout
    def short(seconds):
        assert seconds == 40
        return timeout(0.05)
    monkeypatch.setattr(grade.asyncio, "timeout", short)

    class Endless(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"partial"
            await asyncio.Event().wait()

    async def run():
        transport = httpx.MockTransport(lambda req: httpx.Response(200, stream=Endless()))
        async with grade.GradeClient(base_url="https://test", transport=transport) as client:
            await client.get("/test")

    with pytest.raises(TimeoutError):
        asyncio.run(run())


def test_cache_only_grade_limits_teams_and_requests(capsys):
    teams, chats = [], []

    def handler(request):
        if request.url.path == "/api/eval/team":
            teams.append(request.content)
            return httpx.Response(200, json={"api_key": f"fixture-{len(teams)}"})
        if request.url.path == grade.CHAT:
            chats.append(request)
        return httpx.Response(404, headers={"x-tomato-trace-id": str(uuid4())})

    async def run():
        async with grade.GradeClient(base_url="https://test", transport=httpx.MockTransport(handler)) as client:
            return await grade.grade(client, cache_only=True)

    assert asyncio.run(run()) == 1
    assert len(teams) == 3
    assert len(chats) == 10  # Five standard, two failed seeds, two repairs, one burst seed.
    assert all("cache-control" not in r.headers for r in chats)
    out = capsys.readouterr().out
    for label in ["M4 semantic", "M4 changed intent", "M4 delivery options", "M5 streamed repair",
                  "G2 50 parallel", "M7 trace"]:
        assert "FAIL " + label in out
    assert "M3 " not in out and "M6 " not in out and "fixture-" not in out
