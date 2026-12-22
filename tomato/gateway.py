import json
from uuid import uuid4

import asyncpg
import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from redis.exceptions import RedisError

from . import limits
from .config import DEFAULTS, ENDPOINTS, IMPORTED_SIGNATURE, MODELS, PRIVATE_FIELDS
from .control import bearer, digest

router = APIRouter()
DEPENDENCY_ERRORS = (OSError, asyncpg.PostgresError, asyncpg.InterfaceError, RedisError)
BAD_PAYLOAD = (ValueError, KeyError, TypeError, AttributeError, IndexError, RecursionError)


def error(status, message):
    kind = {401: "authentication_error", 429: "rate_limit_error"}.get(
        status, "server_error" if status >= 500 else "invalid_request_error"
    )
    return {"error": {"message": message, "type": kind, "param": None, "code": status}}


def validate(body):
    if not isinstance(body, dict) or not isinstance(body.get("model"), str) or not body["model"]:
        raise HTTPException(400, "Expected a model")
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        raise HTTPException(400, "Expected a nonempty messages array")
    if (not isinstance(body.get("stream", False), bool)
            or not isinstance(body.get("stream_options") or {}, dict)
            or not isinstance(body.get("tools") or [], list)):
        raise HTTPException(400, "Invalid stream or tools option")
    for message in messages:
        if not isinstance(message, dict) or not message.get("role"):
            raise HTTPException(400, "Expected a role on each message")


def prepare(body, provider):
    """Only scrub protocol fields. Function arguments and user JSON can use the same names."""
    foreign = PRIVATE_FIELDS["groq" if provider == "gemini" else "gemini"]

    def clean(obj):
        for name in foreign:
            obj.pop(name, None)

    clean(body)
    for tool in body.get("tools") or []:
        clean(tool)
        if isinstance(tool.get("function"), dict):
            clean(tool["function"])
    for message in body["messages"]:
        clean(message)
        if isinstance(message.get("content"), list):
            for part in message["content"]:
                clean(part)
        # Groq emits channel in deltas but rejects it on assistant history.
        message.pop("channel", None)
        message.pop("parsed", None)
        calls = message.get("tool_calls") or []
        for call in calls:
            clean(call)
            call.pop("index", None)
            clean(call["function"])
            call["function"].pop("parsed_arguments", None)
        if calls and provider == "gemini":
            first = calls[0].setdefault("extra_content", {}).setdefault("google", {})
            if not first.get("thought_signature"):
                first["thought_signature"] = IMPORTED_SIGNATURE
    if body.get("stream"):
        options = body.get("stream_options") or {}
        body["stream_options"] = {**options, "include_usage": True}
        return options.get("include_usage") is True
    return False


def normalize(chunk, seen, roles):
    for pos, choice in enumerate(chunk["choices"]):
        index = choice.setdefault("index", pos)
        # The SDK concatenates any repeated string, including Gemini's assistant role.
        if index in roles:
            choice["delta"].pop("role", None)
        elif choice["delta"].get("role"):
            roles.add(index)
        calls = choice["delta"].get("tool_calls") or []
        for offset, call in enumerate(calls):
            slots = seen.setdefault(index, {})
            call_id = call.get("id")
            slot = call.get("index")
            if slot is None:
                if call_id:
                    slot = slots.get(call_id, len(slots))
                elif len(calls) == 1:
                    slot = max(slots.values(), default=0)
                else:
                    slot = offset
            call["index"] = int(slot)
            if call_id and call_id in slots:
                call.pop("id")
                call.pop("type", None)
            elif call_id:
                slots[call_id] = int(slot)
            fn = call.get("function") or {}
            if isinstance(fn.get("arguments"), dict):
                fn["arguments"] = json.dumps(fn["arguments"])
        if index in seen and choice.get("finish_reason") == "stop":
            choice["finish_reason"] = "tool_calls"


def event(data):
    return "data: " + json.dumps(data, separators=(",", ":")) + "\n\n"


async def events(response, include_usage, settle):
    seen, roles, usage, last = {}, set(), None, None
    try:
        async for line in response.aiter_lines():
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            chunk = json.loads(data)
            if "error" in chunk:
                raise ValueError
            # Gemini attaches cumulative usage to choices. Groq can repeat it in x_groq.
            nested = (chunk.get("x_groq") or {}).pop("usage", None)
            usage = chunk.pop("usage", None) or nested or usage
            normalize(chunk, seen, roles)
            if chunk["choices"]:
                last = chunk
                yield event(chunk)
        if last is None or not any(c.get("finish_reason") for c in last["choices"]):
            raise ValueError
        if settle:
            await settle(usage)
        if include_usage and usage:
            yield event({**last, "choices": [], "usage": usage})
    except (httpx.HTTPError, *BAD_PAYLOAD, *DEPENDENCY_ERRORS):
        yield event(error(502, "Provider stream interrupted"))
    finally:
        await response.aclose()
    yield "data: [DONE]\n\n"


async def forward(state, body, provider, include_usage, team, headers):
    key = getattr(state, f"{provider}_api_key")
    if not key:
        raise HTTPException(503, "Provider is not configured")
    settle = await limits.reserve(state, team, body) if team["is_eval"] else None
    request = state.http.build_request(
        "POST", ENDPOINTS[provider], json=body, headers={"Authorization": f"Bearer {key}"}
    )
    response = await state.http.send(request, stream=True)
    streaming = False
    try:
        if not response.is_success:
            status = response.status_code
            # Provider diagnostics can contain credentials, prompt text or tool arguments.
            if settle and 400 <= status < 500:
                await settle({"prompt_tokens": 0, "completion_tokens": 0})
            if status in (400, 413, 422):
                raise HTTPException(status, "Provider rejected the request")
            if status == 429:
                raise HTTPException(429, "Provider rate limit exceeded")
            raise HTTPException(502, "Provider unavailable")
        if body.get("stream"):
            streaming = True
            return StreamingResponse(events(response, include_usage, settle), headers=headers,
                                     media_type="text/event-stream")
        await response.aread()
        try:
            result = response.json()
            for choice in result["choices"]:
                if choice["message"].get("tool_calls") and choice.get("finish_reason") == "stop":
                    choice["finish_reason"] = "tool_calls"
            if settle:
                await settle(result.get("usage"))
            return JSONResponse(result, headers=headers)
        except BAD_PAYLOAD:
            raise HTTPException(502, "Invalid provider response") from None
    finally:
        if not streaming:
            await response.aclose()


@router.post("/v1/chat/completions")
async def completions(request: Request):
    state = request.app.state
    headers = {"x-tomato-trace-id": str(uuid4()), "x-tomato-cache": "miss",
               "x-tomato-fallback": "false", "x-tomato-provider": "", "x-tomato-model": ""}
    try:
        key = bearer(request)
        team = key and await state.db.fetchrow(
            """SELECT t.id, t.policy, t.rpm, t.is_eval, k.id AS key_id
               FROM team_keys k JOIN teams t ON t.id=k.team_id WHERE k.digest=$1""", digest(key)
        )
        if not team or (team["is_eval"] and not state.enable_eval_hooks):
            raise HTTPException(401, "Invalid API key")
        body = await request.json()
        validate(body)
        if body["model"] not in MODELS:
            body["model"] = DEFAULTS[team["policy"]]
        provider = MODELS[body["model"]][0]
        headers.update({"x-tomato-model": body["model"], "x-tomato-provider": provider})
        include_usage = prepare(body, provider)
        return await forward(state, body, provider, include_usage, team, headers)
    except HTTPException as exc:
        status, message = exc.status_code, exc.detail
    except httpx.TimeoutException:
        status, message = 504, "Provider timed out"
    except httpx.HTTPError:
        status, message = 502, "Provider unavailable"
    except DEPENDENCY_ERRORS:
        status, message = 503, "Gateway storage unavailable"
    except BAD_PAYLOAD:
        status, message = 400, "Invalid chat request"
    return JSONResponse(error(status, message), status_code=status, headers=headers)
