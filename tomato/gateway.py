import asyncio
import json
import logging
import random
import re
from contextlib import aclosing, nullcontext
from copy import deepcopy

import asyncpg
import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from redis.exceptions import RedisError

from . import cache, guards, limits, routing, tracing, prompts
from .config import ENDPOINTS, IMPORTED_SIGNATURE, LARGE, MODELS, PRIVATE_FIELDS, SMALL
from .control import admin, bearer, digest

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
            yield chunk
    if last is None or not any(c.get("finish_reason") for c in last["choices"]):
        raise ValueError
    if settle:
        await settle(usage)
    if include_usage and usage:
        yield {**last, "choices": [], "usage": usage}


class Rejected(HTTPException):
    """An upstream rejection may be specific to the substituted provider."""


class Retryable(HTTPException):
    """Only upstream failures may trigger a second paid request."""


async def throttle(response):
    # Error bodies can include credentials or prompts. Extract only known units and counts.
    await response.aread()
    text = response.text[:16384]
    unit = re.search(r"\b(RPM|RPD|TPM|TPD)\b", text, re.I)
    if not unit:
        unit = re.search(r"(Requests|Tokens)Per(Minute|Day)", text, re.I)
    count = re.search(r'\b(?:limit|quotaValue)"?[: ]+\s*"?([\d,]{1,16})\b', text, re.I)
    retry = response.headers.get("retry-after", "")
    return (f"unit={unit[0] if unit else '-'} limit={count[1] if count else '-'} "
            f"retry_s={retry if re.fullmatch('[0-9]{1,9}', retry) else '-'}")


async def check_response(response, settle, pinned, ref):
    status = response.status_code
    if response.is_success:
        return
    if settle and 400 <= status < 500:
        await settle({"prompt_tokens": 0, "completion_tokens": 0})
    if ref:
        detail = ""
        if status == 429:
            try:
                async with asyncio.timeout(1):
                    detail = await throttle(response)
            except (httpx.HTTPError, TimeoutError, ValueError):
                pass
        logging.warning("trace=%s provider=%s model=%s upstream=%d %s", *ref, status, detail)
    if status in (400, 413, 422):
        raise Rejected(status, "Provider rejected the request")
    if status == 429:
        delay = response.headers.get("retry-after", "")
        if pinned and delay.isdecimal() and int(delay) > 60:
            raise Rejected(429, "Provider quota exhausted", headers={"Retry-After": delay})
        raise Retryable(429, "Provider rate limit exceeded")
    if status >= 500:
        raise Retryable(502, "Provider unavailable")
    raise Rejected(502, "Provider unavailable")


async def attempt(state, body, provider, key, inject, include_usage, team, headers):
    settle = None
    if inject:
        upstream = nullcontext(httpx.Response(503))
    else:
        body = deepcopy(body)
        settle = await limits.reserve(state, team, body, headers["x-tomato-trace-id"])
        upstream = state.http.stream(
            "POST", ENDPOINTS[provider], json=body, headers={"Authorization": f"Bearer {key}"}
        )
    start = routing.monotonic()
    ref = (headers["x-tomato-trace-id"], provider, body["model"])
    try:
        async with upstream as response:
            await check_response(response, settle, team.get("pin_model"), None if inject else ref)
            if body.get("stream"):
                async for item in events(response, include_usage, settle):
                    yield item
            else:
                await response.aread()
                result = response.json()
                for choice in result["choices"]:
                    if choice["message"].get("tool_calls") and choice.get("finish_reason") == "stop":
                        choice["finish_reason"] = "tool_calls"
                if settle:
                    await settle(result.get("usage"))
                yield result
    except httpx.TimeoutException:
        logging.warning("trace=%s provider=%s model=%s timeout", *ref)
        raise Retryable(504, "Provider timed out") from None
    except httpx.HTTPError:
        logging.warning("trace=%s provider=%s model=%s transport error", *ref)
        raise Retryable(502, "Provider unavailable") from None
    except BAD_PAYLOAD:
        logging.warning("trace=%s provider=%s model=%s invalid response", *ref)
        raise Retryable(502, "Invalid provider response") from None
    now = routing.monotonic()
    state.latencies[body["model"]].append((now, now - start))


async def backoff(retry):
    delay = 0.05 * 2**retry
    await asyncio.sleep(delay + random.uniform(0, delay / 2))


async def dispatch(state, body, team, headers, chaos, route="", bypass=False, trace=None):
    await limits.check_rpm(state, team, headers["x-tomato-trace-id"])
    topics = team.get("blocked_topics")
    if topics:
        query = guards.classifier(body["messages"], topics)
        async with aclosing(route_chat(state, query, team, headers.copy(), chaos)) as source:
            decision = (await anext(source))["choices"][0]["message"].get("content")
        verdict = str(decision).strip().upper()
        if verdict == "BLOCK":
            raise HTTPException(400, "Blocked topic")
        if verdict != "ALLOW":
            raise HTTPException(502, "Topic classifier gave no decision")

    original = body
    body = {**body, "messages": list(body["messages"])}
    stream = body.get("stream")
    usage = (body.get("stream_options") or {}).get("include_usage")
    validator = guards.structured(body)
    key = hit = None
    if not bypass and not chaos and not topics:
        if team["is_eval"] and team.get("cache_ttl"):
            limits.bound(dict(body))
        key, hit = await cache.lookup(state, team, original, route, headers["x-tomato-trace-id"])
        if trace is not None and (key or hit):
            trace["cache"] = "hit" if hit else "miss"
    if hit:
        result = cache.replay(hit, headers)
    else:
        async with aclosing(route_chat(state, body, team, headers, chaos)) as source:
            if body.get("stream"):
                # Forward immediately, but publish to other callers only after a clean finish.
                parts, finished, size = [], False, 0
                async for item in source:
                    if key and item.get("choices") != []:
                        part = cache.content(item, "delta")
                        if part is None or finished or size + len(part) > 65536:
                            key = None
                        else:
                            parts.append(part)
                            size += len(part)
                            finished = item["choices"][0].get("finish_reason") == "stop"
                    if trace is not None and "error" in item:
                        trace["outcome"] = "interrupted"
                    yield event(item)
                if key and finished:
                    await cache.save(state.db, key, headers, "".join(parts))
                yield "data: [DONE]\n\n"
                return
            result = await anext(source)
    if validator and not hit:
        issue = guards.problem(validator, result)
        if issue:
            # One paid repair on the winning model, outside retries and fallback.
            provider = headers["x-tomato-provider"]
            body["model"] = headers["x-tomato-model"]
            body["messages"].extend([
                {"role": "assistant", "content": guards.redact(result["choices"][0]["message"].get("content") or "")},
                {"role": "user", "content": "Repair the JSON. Validation error: " + issue},
            ])
            prepare(body, provider)
            credential = getattr(state, f"{provider}_api_key")
            repair = attempt(state, body, provider, credential, False, False, team, headers)
            async with aclosing(repair):
                result = await anext(repair)
            if guards.problem(validator, result):
                raise HTTPException(502, "Response failed JSON Schema validation after one repair")
    if key:
        answer = cache.content(result, "message")
        if answer and result["choices"][0].get("finish_reason") == "stop":
            await cache.save(state.db, key, headers, answer)
    if stream:
        chunk = {**result, "object": "chat.completion.chunk"}
        counts = chunk.pop("usage", None)
        for choice in chunk["choices"]:
            choice["delta"] = choice.pop("message")
        yield event(chunk)
        if usage and counts:
            yield event({**chunk, "choices": [], "usage": counts})
        yield "data: [DONE]\n\n"
    else:
        yield JSONResponse(result, headers=headers)


async def route_chat(state, body, team, headers, chaos):
    candidates = routing.rank(state, body["model"], team["policy"])
    primary = next(iter(candidates))
    if team.get("pin_model") and body["model"] in MODELS:
        candidates = {primary: body["model"]}
    if body["model"] in MODELS and not getattr(state, f"{primary}_api_key"):
        raise HTTPException(503, "Provider is not configured")
    failure = HTTPException(503, "No provider available")
    sent = False
    attempted = False
    # Demote open circuits but still try them if every preferred option fails.
    for provider in sorted(candidates, key=lambda p: routing.status(state.breakers[p]) == "open"):
        breaker = state.breakers[provider]
        key = getattr(state, f"{provider}_api_key")
        inject = chaos == f"fail-provider={provider}"
        if not key or breaker.probing:
            continue
        model = candidates[provider]
        payload = deepcopy(body)
        payload["model"] = model
        include_usage = prepare(payload, provider)
        headers.update({"x-tomato-model": model, "x-tomato-provider": provider,
                        "x-tomato-fallback": str(attempted or provider != primary).lower()})
        last_resort = attempted or not state.gemini_api_key
        attempted = True
        # Claim before the next await. A half-open probe gets one wire attempt.
        probing = routing.status(breaker) != "closed"
        generation = breaker.generation
        if not inject:
            breaker.probing = probing
        success = None
        try:
            attempts = 1 if probing else 3
            for retry in range(attempts):
                if retry and payload["model"] == model:
                    if team.get("pin_model") and failure.status_code == 429:
                        # Keep throttled attempts inside the original trace and ledger.
                        await asyncio.sleep(10 * retry)
                    else:
                        await backoff(retry - 1)
                try:
                    source = attempt(state, payload, provider, key, inject, include_usage, team, headers)
                    async with aclosing(source):
                        async for item in source:
                            if body.get("stream"):
                                sent = True
                                yield item
                            else:
                                reply = item
                    success = True
                    break
                except Retryable as exc:
                    failure = exc
                    if sent or retry + 1 == attempts or payload["model"] != model:
                        success = False
                        break
                    if provider == "groq" and exc.status_code == 429:
                        # Prefer Gemini immediately. If it already failed, the other
                        # Groq model has an independent quota and gets one shot.
                        if last_resort and not team.get("pin_model"):
                            payload["model"] = LARGE if model == SMALL else SMALL
                            headers.update({"x-tomato-throttled-model": model,
                                            "x-tomato-model": payload["model"],
                                            "x-tomato-fallback": "true"})
                            continue
                        success = False
                        break
        except Rejected as exc:
            # If the substitute rejects the payload, still let the requested model try it.
            if provider == primary:
                raise
            failure = exc
        except DEPENDENCY_ERRORS:
            if not sent:
                raise
        finally:
            # A caller with the chaos header cannot trip a breaker for other teams.
            if not inject:
                routing.finish(breaker, generation, success)
        if sent:
            if not success:
                yield error(502, "Provider stream interrupted")
            return
        if success:
            yield reply
            return
    raise failure


class ChatStream(StreamingResponse):
    def __init__(self, first, source, headers):
        self.source = source

        async def chunks():
            yield first
            async for chunk in source:
                yield chunk

        super().__init__(chunks(), headers=headers, media_type="text/event-stream")

    async def __call__(self, scope, receive, send):
        # Keep reading through the final usage frame after the socket closes.
        # Starlette's usual disconnect listener would cancel the upstream iterator.
        connected = True

        async def forward(message):
            nonlocal connected
            if connected:
                try:
                    await send(message)
                except OSError:
                    connected = False

        async with aclosing(self.source):
            await self.stream_response(forward)


@router.get("/api/admin/breakers", dependencies=[Depends(admin)])
async def breakers(request: Request):
    state = request.app.state
    snapshot = {name: {"state": routing.status(b), "failures": len(b.failures),
                       "probe_in_flight": b.probing, "mean_latency_ms": {}}
                for name, b in state.breakers.items()}
    for model, samples in state.latencies.items():
        duration = routing.latency(samples)
        if samples:
            snapshot[MODELS[model][0]]["mean_latency_ms"][model] = duration * 1000
    return snapshot


@router.post("/v1/chat/completions")
async def completions(request: Request):
    state = request.app.state
    headers = request.state.routing_headers
    trace = request.state.trace
    try:
        key = bearer(request)
        route = request.headers.get("x-tomato-route", "").strip() or request.url.path
        team = key and await state.db.fetchrow(
            """SELECT t.id, COALESCE(t.route_policies ->> $2::text, t.policy) AS policy,
                      t.rpm, t.is_eval, t.blocked_topics, k.id AS key_id, t.cache_ttl, t.cache_threshold,
                      t.token_budget > t.used_tokens AND t.budget_inr > t.spent_inr AS has_budget
               FROM team_keys k JOIN teams t ON t.id=k.team_id WHERE k.digest=$1""", digest(key), route
        )
        if not team or (team["is_eval"] and not state.enable_eval_hooks):
            raise HTTPException(401, "Invalid API key")
        trace.update(team_id=team["id"], route=tracing.safe_route(route))
        original = await request.json()
        if isinstance(original, dict) and "tomato_prompt" in original:
            await prompts.expand(state.db, original, headers)
        if request.headers.get("x-tomato-pin-model") == "true":
            team = {**team, "pin_model": True}
        body = guards.redact(original)
        validate(body)
        trace["streaming"] = body.get("stream", False)
        last = body["messages"][-1]
        if last["role"] == "user" and isinstance(text := last.get("content"), str):
            trace.update(prompt_length=len(text), prompt_sha256=digest(text).hex())
        # Similar wording across versions must never replay a previous release.
        bypass = (team.get("pin_model") or "x-tomato-prompt-version" in headers or body != original
                  or "no-" in request.headers.get("cache-control", "").lower())
        source = dispatch(state, body, team, headers, request.headers.get("x-tomato-chaos"), route, bypass, trace)
        # Do not commit HTTP headers until a provider yields a usable response.
        first = await anext(source)
        if body.get("stream"):
            return ChatStream(first, source, headers)
        await source.aclose()
        return first
    except HTTPException as exc:
        headers.update(exc.headers or {})
        status, message = exc.status_code, exc.detail
    except DEPENDENCY_ERRORS:
        status, message = 503, "Gateway storage unavailable"
    except BAD_PAYLOAD:
        status, message = 400, "Invalid chat request"
    payload = error(status, message)
    if message == "Blocked topic":
        trace["outcome"] = "blocked"
        payload["error"]["code"] = "blocked_topic"
    return JSONResponse(payload, status_code=status, headers=headers)
