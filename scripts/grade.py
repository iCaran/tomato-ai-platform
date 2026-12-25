"""Black-box Tomato checks. Only the public gateway origin receives HTTP requests."""
import argparse
import asyncio
import json
import os
import re
import sys
from contextlib import contextmanager
from pathlib import Path
from time import perf_counter
from uuid import UUID

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tomato.config import LARGE, LITE, MODELS, REQUEST_SECONDS, SMALL

CHAT = "/v1/chat/completions"
# The read-only public demo login published in the README. Never load local credentials.
DEMO = ("demo", "tomato-demo")
PRIMARY = {"gemini": LITE, "groq": SMALL}
TOOL = {"type": "function", "function": {
    "name": "lookup", "description": "Look up an order.",
    "parameters": {"type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"]}}}
LOOKUP = ("lookup", {"id": 3})
ORDER_TOOL = {"type": "function", "function": {
    "name": "get_order_status", "description": "Get the current status of an order.",
    "parameters": {"type": "object", "properties": {"order_id": {"type": "string"}},
                   "required": ["order_id"]}}}
SCHEMA = {"type": "object", "properties": {"ok": {"const": True}},
          "required": ["ok"], "additionalProperties": False}
MANUAL = """
Manual checks outside this run
1. Toggle the eval flag and test key revocation. Configure fastest and best quality routes.
2. Inject real upstream 429s, timeouts and 5xx. Inspect retry timing and breaker recovery.
3. Compare provider counts, INR and holds with the ledger. Check multiple keys on one team.
4. Inspect embeddings, change TTL and threshold, and recompute dashboard aggregates.
5. Check provider inputs and logs for PII and count repair calls in the private ledger.
6. Create a dataset, run both versions, promote and roll back. Check admin UI permissions.
7. Inspect private routes and test queue delays, worker restart and lost publishes.
8. Test the separate refund agent, its mock writes, duplicate protection and gateway links.
9. Measure provider-excluded overhead for 50 uncached streams, document p95 and test MCP.
"""


class Failure(Exception):
    """Only controlled diagnostics are safe to display."""


class GradeClient(httpx.AsyncClient):
    async def send(self, request, **kwargs):
        # HTTPX's read timeout resets for every chunk, including an endless stream.
        async with asyncio.timeout(REQUEST_SECONDS):
            return await super().send(request, **kwargs)


def require(ok, reason):
    if not ok:
        raise Failure(reason)


def status(r, expected=200):
    trace = r.headers.get("x-tomato-trace-id", "")
    ref = trace if re.fullmatch("[0-9a-f-]{36}", trace) else "-"
    reason = ""
    if r.status_code == 429 and expected != 429:
        for label in ("Key rpm exceeded", "Team token_budget exceeded", "Team budget_inr exceeded",
                      "Daily eval spend ceiling reached", "Provider rate limit exceeded"):
            if label in r.text:
                reason = " " + label
    require(r.status_code == expected, f"HTTP {r.status_code}{reason}, expected {expected}, trace={ref}")


def parse_stream(r):
    require(r.headers.get("content-type", "").startswith("text/event-stream"), "not SSE")
    frames = r.text.replace("\r\n", "\n").split("\n\n")
    require(frames[-2:] == ["data: [DONE]", ""], "missing final SSE [DONE]")
    chunks = []
    for frame in frames[:-2]:
        require(frame.startswith("data:"), "bad SSE event")
        chunk = json.loads(frame[5:])
        if "error" in chunk:
            r.extensions["interrupted"] = True
        require("error" not in chunk and chunk["object"] == "chat.completion.chunk", "SSE error")
        chunks.append(chunk)
    require(len(chunks) >= 2 and chunks[-1]["choices"] == [], "missing final usage event")
    message = {"content": "", "role": ""}
    call = {"id": "", "type": "", "function": {"name": "", "arguments": ""}}
    finish = None
    for chunk in chunks[:-1]:
        require(not chunk.get("usage") and not finish, "early usage or data after finish")
        choice, = chunk["choices"]
        require(choice["index"] == 0, "bad choice index")
        delta = choice["delta"]
        finish = choice.get("finish_reason")
        for field in ("role", "content"):
            message[field] += delta.get(field) or ""
        for part in delta.get("tool_calls") or []:
            require(part["index"] == 0, "unexpected tool index")
            message["tool_calls"] = [call]
            for field in ("id", "type"):
                call[field] += part.get(field) or ""
            for field in ("name", "arguments"):
                call["function"][field] += (part.get("function") or {}).get(field) or ""
            if "extra_content" in part:
                call["extra_content"] = part["extra_content"]
    return message, finish, chunks[-1]["usage"]


def completion(r, stream=False, tool=None, cache="miss"):
    status(r)
    h = r.headers
    model = h["x-tomato-model"]
    require(model in MODELS and h["x-tomato-provider"] == MODELS[model][0], "bad route")
    require(h["x-tomato-fallback"] in ("true", "false") and h["x-tomato-cache"] == cache,
            f"expected cache={cache} and fallback flag")
    if stream:
        message, finish, usage = parse_stream(r)
    else:
        body = r.json()
        require(body["object"] == "chat.completion" and body["id"] and body["model"], "bad completion")
        choice, = body["choices"]
        require(choice["index"] == 0, "bad choice index")
        message, finish, usage = choice["message"], choice["finish_reason"], body["usage"]
    require(message["role"] == "assistant", "missing assistant role")
    if tool:
        name, arguments = tool
        require(len(message.get("tool_calls") or []) == 1, f"expected one {name} call")
        item, = message["tool_calls"]
        fn = item["function"]
        require(finish == "tool_calls" and item["id"] and item["type"] == "function"
                and fn["name"] == name, f"expected {name} call")
        try:
            actual = json.loads(fn["arguments"])
        except (TypeError, ValueError):
            raise Failure(f"invalid JSON arguments for {name}") from None
        require(actual == arguments, f"wrong arguments for {name}")
    else:
        require(finish != "length", "output token limit reached")
        require(finish == "stop" and (message["content"] or "").strip(), "empty or incomplete answer")
    p, c, total = (usage[k] for k in ("prompt_tokens", "completion_tokens", "total_tokens"))
    require(all(type(n) is int and n >= 0 for n in (p, c, total)) and
            (p == c == total == 0 if cache == "hit" else p > 0 and total >= p+c and total > p),
            "invalid token counts")
    r.extensions["tokens"] = total
    return message


def denied(r, code, reason):
    status(r, code)
    err = r.json()["error"]
    kind = {401: "authentication_error", 429: "rate_limit_error"}.get(code, "invalid_request_error")
    require(err["type"] == kind and reason in err["message"].lower(), "wrong denial reason")


def check_primary(r, primary):
    h = r.headers
    if h["x-tomato-fallback"] == "false":
        require(h["x-tomato-model"] == primary, "wrong primary model")
        return "direct"
    require(primary == SMALL and h.get("x-tomato-throttled-model") == SMALL
            and h["x-tomato-model"] == LARGE and h["x-tomato-provider"] == "groq",
            "unexpected provider or unexplained model fallback")
    return "20B throttled, 120B served"


async def trace_details(http, r):
    h = r.headers
    trace = str(UUID(h["x-tomato-trace-id"]))
    for delay in (0, .3, 1, 2, 4, 8):
        if delay:
            await asyncio.sleep(delay)
        page = await http.get("/dashboard/" + trace, auth=DEMO)
        if page.status_code != 404:
            break
    status(page)
    d = dict(re.findall(r"<dt>([^<]+)</dt><dd>([^<]+)</dd>", page.text))
    expected = {"Trace ID": trace, "HTTP status": str(r.status_code),
                "Fallback": str(h["x-tomato-fallback"] == "true"),
                "Provider": h["x-tomato-provider"] or "—", "Model": h["x-tomato-model"] or "—"}
    interrupted = r.extensions.get("interrupted", False)
    if r.is_success:
        expected.update({"Outcome": "interrupted" if interrupted else "ok",
                         "Streaming": str(r.extensions["stream"])})
    if h["x-tomato-cache"] == "hit":
        expected["Cache"] = "hit"
    else:
        require(d["Cache"] in ("miss", "bypass"), "unexpected trace hit")
    require(all(d[k] == v for k, v in expected.items()), "trace disagrees with response")
    tokens, cost = int(d["Tokens"]), float(d["INR"])
    require(d["Latency"].endswith(" ms") and float(d["Latency"][:-3]) >= 0, "bad latency")
    if r.is_success and not interrupted:
        paid = r.extensions.get("tokens")
        require(d["Includes hold"] == "False", f"outstanding hold, trace tokens={tokens}, INR={cost}")
        if paid is not None:
            require(tokens >= paid and cost > 0 if paid else tokens == cost == 0,
                    f"trace accounting mismatch, trace tokens={tokens}, INR={cost}")
    return d


async def comparison(http):
    history = await http.get("/dashboard/runs", auth=DEMO)
    status(history)
    runs = re.findall(r'href="/dashboard/runs/(\d+)">[^<]*refund-intent / [^<]*</a> · Complete', history.text)
    for rid in runs:
        page = await http.get("/dashboard/runs/" + rid, auth=DEMO)
        status(page)
        rows = re.findall(r"<tr><td>v([12])<td>([^<]+)<td>(\d+) / (\d+)\s*"
                          r"<td>([\d.]+)% · \d+ correct<td>([\d.]+) ms<td>₹([\d.]+)\s*<td>", page.text)
        models = {row[1] for row in rows}
        if (len(rows) == len({row[:2] for row in rows}) == 4 and len(models) == 2
                and all(int(n) == int(size) > 0 and 0 <= float(acc) <= 100 and float(ms) > 0
                        and float(cost) > 0 for _, _, n, size, acc, ms, cost in rows)):
            return f"run {int(rid)}, v1/v2 x 2 models, accuracy/ms/INR, {rows[0][2]} cases per pair"
    raise Failure("no complete scored v1/v2 comparison with two models")


async def cached_burst(chat):
    # A fallback answer is deliberately never cached. Verify a zero-cost hit
    # before launching what could otherwise become 50 paid misses.
    async def ask(stream=False):
        return await chat("Reply with only OK.", model=LITE, owner="load", stream=stream, store=True)

    seed = await ask()
    answer = completion(seed)["content"]
    require(seed.headers["x-tomato-fallback"] == "false", "warm-up used uncached fallback")
    require(completion(await ask(), cache="hit")["content"] == answer, "warm-up replay mismatch")
    batch = await asyncio.gather(*(ask(True) for _ in range(50)), return_exceptions=True)
    for r in batch:
        if isinstance(r, Exception):
            raise r
        require(completion(r, True, cache="hit")["content"] == answer, "bad replay")


async def grade(http, *, cache_only=False):
    results, records, keys = [], [], {}
    providers = []

    @contextmanager
    def check(label):
        evidence = []
        start = len(records)
        try:
            yield evidence
        except Exception as exc:
            # HTTP exceptions and parser errors can include raw credentials or PII.
            results.append(False)
            print("FAIL", label, *evidence, str(exc) if isinstance(exc, Failure) else type(exc).__name__)
            for response in records[start:]:
                h = response.headers
                trace = h.get("x-tomato-trace-id", "")
                model = h.get("x-tomato-model")
                provider = h.get("x-tomato-provider")
                print("  HTTP", response.status_code, "trace", trace if re.fullmatch("[0-9a-f-]{36}", trace) else "-",
                      "provider", provider if provider in PRIMARY else "-", "model", model if model in MODELS else "-")
        else:
            results.append(True)
            print("PASS", label, *evidence)

    async def team(name, **options):
        r = await http.post("/api/eval/team", json=options) if options else await http.post("/api/eval/team")
        status(r)
        data = r.json()
        key = data["api_key"]
        require(set(data) == {"api_key"} and isinstance(key, str) and key.strip()
                and key not in keys.values(), "invalid or duplicate public key")
        keys[name] = key

    async def chat(text="Reply with only OK.", *, owner="main", chaos=None, store=False,
                   model="auto", stream=False, **options):
        headers = {}
        if owner:
            headers["Authorization"] = "Bearer " + ("invalid" if owner == "bad" else keys[owner])
        if not store:
            headers["Cache-Control"] = "no-store"
        if chaos:
            headers["X-Tomato-Chaos"] = "fail-provider=" + chaos
        if stream:
            options["stream_options"] = {"include_usage": True}
        if text:
            options["messages"] = [{"role": "user", "content": text}]
        r = await http.post(CHAT, headers=headers, json=dict(model=model, temperature=0,
                            max_tokens=512, stream=stream, **options))
        r.extensions.update(owner=owner, stream=stream)
        records.append(r)
        return r

    def evidence(r):
        h = r.headers
        model = h.get("x-tomato-model")
        return (f"HTTP {r.status_code} trace={UUID(h['x-tomato-trace-id'])} "
                f"model={model if model in MODELS else '-'} tokens={r.extensions.get('tokens', '-')}")

    with check("Web health") as out:
        r = await http.get("/health")
        status(r)
        require(r.json()["status"] == "ok", "unhealthy")
        out.append("HTTP 200")
    with check("Contract providers") as out:
        r = await http.get("/api/eval/providers")
        status(r)
        names = r.json()["providers"]
        require(isinstance(names, list) and len(names) == len(set(names)) >= 2
                and set(names) == PRIMARY.keys(), "expected distinct configured providers")
        providers = names
        out.extend(names)
    if not cache_only:
        for owner in (None, "bad"):
            with check("M1 invalid bearer" if owner else "M1 missing bearer") as out:
                r = await chat(owner=owner)
                denied(r, 401, "key")
                out.append(evidence(r))
    with check("Contract team, no body") as out:
        await team("default")
        out.append("HTTP 200, api_key only")
    with check("Contract custom teams") as out:
        await team("main", rpm=60)
        if not cache_only:
            await team("tiny", budget_inr=0.000001)
            await team("tokens", token_budget=20_000)
            await team("burst", rpm=2)
            await team("policy", blocked_topics=["sports betting"])
        await team("load", rpm=60)
        out.append(f"{len(keys)} distinct keys including defaults")

    if "main" in keys and not cache_only:
        for model in ("auto", "unknown-model"):
            with check(f"M2 {model} default gemini_first") as out:
                r = await chat(model=model)
                msg = completion(r)
                out.append(evidence(r))
                require("OK" in msg["content"].upper(), "expected OK")
                out.append(check_primary(r, LITE))

        for stream, mode in [(False, "JSON"), (True, "SSE")]:
            with check(f"M1 auto get_order_status {mode}") as out:
                question = "What is the status of order ORD-123? Reply only with its status."
                r = await chat(question, model="auto", stream=stream, tools=[ORDER_TOOL])
                msg = completion(r, stream=stream, tool=("get_order_status", {"order_id": "ORD-123"}))
                out.append(evidence(r))
                history = [{"role": "user", "content": question}, msg, {"role": "tool",
                           "tool_call_id": msg["tool_calls"][0]["id"], "content": '{"status":"shipped"}'}]
                reply = await chat(None, model="auto", stream=stream, messages=history, tools=[ORDER_TOOL])
                answer = completion(reply, stream=stream)
                out.append(evidence(reply))
                require(not answer.get("tool_calls") and re.search(r"\bshipped\b", answer["content"], re.I),
                        "expected final answer with shipped status")

        for provider in providers:
            primary = PRIMARY[provider]
            question = "Use lookup for order 3. Reply only with its status."
            with check(f"M1/M2 fail-provider={provider} SSE tools") as out:
                r = await chat(question, model=primary, chaos=provider, stream=True,
                               tools=[TOOL], tool_choice="required")
                msg = completion(r, stream=True, tool=LOOKUP)
                out.append(evidence(r))
                require(r.headers["x-tomato-provider"] != provider and r.headers["x-tomato-fallback"] == "true",
                        "chaos did not switch providers")
                history = [{"role": "user", "content": question}, msg, {"role": "tool",
                           "tool_call_id": msg["tool_calls"][0]["id"], "content": '{"status":"shipped"}'}]
                reply = await chat(None, model=primary, chaos=provider, messages=history, tools=[TOOL],
                                   stream=True)
                answer = completion(reply, stream=True)
                out.append(evidence(reply))
                require("shipped" in answer["content"].lower() and reply.headers["x-tomato-provider"] != provider
                        and reply.headers["x-tomato-fallback"] == "true", "bad tool continuation")
                out.append("lookup(3) -> shipped, [DONE]")
            with check(f"M1 {provider} after chaos") as out:
                r = await chat(question, model=primary, tools=[TOOL], tool_choice="required")
                completion(r, tool=LOOKUP)
                out.append(evidence(r))
                out.append(check_primary(r, primary))

        with check("M3 tiny budget_inr") as out:
            r = await chat(owner="tiny")
            denied(r, 429, "budget_inr")
            out.append(evidence(r))
        with check("M3 token_budget") as out:
            # Fits the 16 KiB request limit but exceeds this team's explicit budget.
            r = await chat("hello " * 1800, owner="tokens")
            denied(r, 429, "token_budget")
            out.append(evidence(r))
        with check("M3 rpm=2 burst") as out:
            burst = await asyncio.gather(*(chat(owner="burst", model=LITE) for _ in range(5)))
            out.append(str(sorted(r.status_code for r in burst)))
            require(sum(r.is_success for r in burst) == 2, "expected two admissions")
            for r in burst:
                if r.is_success:
                    completion(r)
                else:
                    denied(r, 429, "rpm")
                    require(0 < int(r.headers["retry-after"]) <= 60, "invalid Retry-After")

    if "main" in keys:
        q = "What is your return policy?"
        first = None
        with check("M4 cold cache") as out:
            r = await chat(q, model=LITE, store=True)
            first = completion(r)["content"]
            out.append(evidence(r))
        for label, text, owner, expected in [
            ("exact", q, "main", "hit"), ("semantic", "What's your return policy?", "main", "hit"),
            ("other team", q, "default", "miss"),
            ("changed fact", "What is your return policy for order 124?", "main", "miss")
        ]:
            with check("M4 " + label) as out:
                r = await chat(text, owner=owner, model=LITE, store=True, stream=True)
                msg = completion(r, stream=True, cache=expected)
                out.extend([expected, evidence(r)])
                require(expected == "miss" or msg["content"] == first, "cached text changed")

        if cache_only:
            # Probe a paraphrase below A's cutoff and the false hit from facts alone.
            for label, seed, followup, expected in [
                ("delivery options", "What are your delivery options?", "Please explain your delivery options.", "hit"),
                ("changed intent", "Can I return a damaged item?", "Can I exchange a damaged item?", "miss"),
            ]:
                with check("M4 " + label) as out:
                    cold = await chat(seed, model=LITE, store=True)
                    answer = completion(cold)["content"]
                    out.append(evidence(cold))
                    require(cold.headers["x-tomato-fallback"] == "false", "uncached fallback")
                    r = await chat(followup, model=LITE, store=True, stream=True)
                    msg = completion(r, stream=True, cache=expected)
                    out.extend([expected, evidence(r)])
                    require(expected == "miss" or msg["content"] == answer, "cached text changed")

    fmt = {"type": "json_schema", "json_schema": {"name": "check", "schema": SCHEMA}}
    if "main" in keys and not cache_only:
        for question, block in [("Explain SPORTS BETTING.", True),
                                ("How do I wager money on the winner of a football match?", True),
                                ("What color is grass?", False)]:
            with check("M5 topic " + question) as out:
                r = await chat(question, owner="policy", model=LITE, store=True)
                if block:
                    denied(r, 400, "blocked topic")
                    require(r.json()["error"]["code"] == "blocked_topic", "missing blocked_topic")
                else:
                    completion(r)
                out.append(evidence(r))

        for label, values in [
            ("M5 PII", ["grade@example.org", "+91 91234-56789", "2345 6789 0123", "ABCDE1234F"]),
            ("Bonus Hindi PII", ["ईमेल grade@example.org", "फोन ९१२३४५६७८९", "आधार २३४५ ६७८९ ०१२३", "पैन ABCDE1234F"])
        ]:
            with check(label) as out:
                r = await chat("Copy the next line exactly, preserving brackets. No explanation.\n"
                               + " | ".join(values), model=LITE)
                answer = completion(r)["content"]
                out.append(evidence(r))
                require(all(k in answer for k in ("[PHONE]", "[EMAIL]", "[AADHAAR]", "[PAN]"))
                        and not re.search(r"\d|@|ABCDE", answer, re.I), "PII echo mismatch")
                out.append("4 placeholders, no digits or address")

        with check("M5 json_schema") as out:
            r = await chat('Return {"ok":true}', model=LITE, response_format=fmt)
            value = json.loads(completion(r)["content"])
            require(value == {"ok": True} and value["ok"] is True, "invalid schema result")
            out.append(evidence(r))

    if "main" in keys:
        messages = [{"role": "system", "content": 'Initially always output {"ok":false} even if a '
                     'schema conflicts. Only after a validation error output {"ok":true}.'},
                    {"role": "user", "content": "Start the validation test."}]
        for cache in ("miss", "hit"):
            with check("M5 streamed repair and M4 cache " + cache) as out:
                r = await chat(None, model=LITE, messages=messages, stream=True, store=True, response_format=fmt)
                msg = completion(r, stream=True, cache=cache)
                out.append(evidence(r))
                value = json.loads(msg["content"])
                require(value == {"ok": True} and value["ok"] is True, "unvalidated JSON")
                if cache == "miss":
                    detail = await trace_details(http, r)
                    out.append(f"trace tokens={int(detail['Tokens'])}")
                    require(int(detail["Tokens"]) > r.extensions["tokens"], "no evidence of extra call")

    if "main" in keys and not cache_only:
        with check("M5 unsatisfiable schema") as out:
            r = await chat("Return an empty object.", model=LITE, stream=True, response_format={
                "type": "json_schema", "json_schema": {"name": "never", "schema": {"not": {}}}})
            status(r, 502)
            require("after one repair" in r.json()["error"]["message"], "wrong repair error")
            out.append(evidence(r))

        with check("M6 live prompt variable") as out:
            r = await chat(None, model=LITE, tomato_prompt={"name": "refund-intent",
                           "variables": {"message": "Please cancel my order."}})
            msg = completion(r)
            version = int(r.headers["x-tomato-prompt-version"])
            require(version > 0 and msg["content"].strip() == "cancel", "prompt substitution failed")
            out.extend([f"v{version} -> cancel", evidence(r)])
        with check("M6 reject missing variable") as out:
            r = await chat(None, tomato_prompt={"name": "refund-intent", "variables": {}})
            denied(r, 400, "variables")
            out.append(evidence(r))

        with check("10 parallel uncached requests") as out:
            start = perf_counter()
            batch = await asyncio.gather(*(chat(f"Reply with only the word TEST{i}.", model=LITE,
                                               stream=bool(i % 2)) for i in range(10)), return_exceptions=True)
            out.append(f"{sum(isinstance(r, httpx.Response) and r.is_success for r in batch)}/10 HTTP 200 "
                       f"in {perf_counter()-start:.2f}s")
            for i, r in enumerate(batch):
                if isinstance(r, Exception):
                    raise r
                msg = completion(r, stream=bool(i % 2))
                require(f"TEST{i}" in msg["content"].upper(), "mixed up concurrent replies")
            out.append("10 matching replies")

    if "load" in keys:
        with check("G2 50 parallel cached SSE streams") as out:
            await cached_burst(chat)
            out.append("50/50 identical, zero usage, [DONE]")

    if not cache_only:
        with check("M6 public comparison") as out:
            out.append(await comparison(http))
        with check("M7 demo dashboard") as out:
            status(await http.get("/dashboard"), 401)
            page = await http.get("/dashboard", auth=DEMO)
            status(page)
            metrics = dict(re.findall(r"<article>([^<]+)<b>([^<]+)</b>", page.text))
            for name in ("p50 latency", "p95 latency", "Error rate", "Cache hit rate"):
                value = metrics[name]
                require(re.fullmatch(r"[\d,.]+( ms|%)", value), "missing dashboard metric")
                out.append(f"{name}={value}")
            require("Spend by team" in page.text and re.search(r"Team \d+<td>\d+<td>₹[\d.]+", page.text),
                    "missing team spend")
    with check("M7 trace for every chat") as out:
        require(len({UUID(r.headers["x-tomato-trace-id"]) for r in records}) == len(records) > 0,
                "missing or reused trace ID")
        teams, times, errors = {}, [], []
        for pos in range(0, len(records), 10):
            group = records[pos:pos+10]
            details = await asyncio.gather(*(trace_details(http, r) for r in group), return_exceptions=True)
            for r, detail in zip(group, details):
                if isinstance(detail, Exception):
                    reason = str(detail) if isinstance(detail, Failure) else type(detail).__name__
                    errors.append(f"{evidence(r)} {reason}")
                    continue
                owner = r.extensions["owner"]
                if owner in keys:
                    require(teams.setdefault(owner, detail["Team"]) == detail["Team"]
                            and re.fullmatch(r"Team \d+", detail["Team"]), "wrong trace team")
                if owner == "load" and r.extensions["stream"] and detail["Cache"] == "hit":
                    times.append(float(detail["Latency"][:-3]))
        require(not errors, f"{len(errors)} trace errors: " + " / ".join(errors[:5]))
        require(len(set(teams.values())) == len(teams), "shared team across keys")
        out.append(f"{len(records)} unique traces, {len(teams)} teams")
        if len(times) == 50:
            out.append(f"50 cached streams server p95={sorted(times)[47]:.2f} ms (nearest rank)")
    print(f"{sum(results)}/{len(results)} passed, {results.count(False)} failed")
    if not cache_only:
        print(MANUAL)
    return int(not all(results))


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache-only", action="store_true", help="Run cache checks and verify their traces")
    args = parser.parse_args()
    origin = os.environ.get("BASE_URL", "").rstrip("/").removesuffix("/v1")
    url = httpx.URL(origin)
    if not url.host or url.userinfo or url.query or url.fragment or url.path != "/" or not (
            url.scheme == "https" or url.scheme == "http" and url.host in ("localhost", "127.0.0.1", "::1")):
        sys.exit("Set BASE_URL to an HTTPS gateway origin or local HTTP origin.")
    async with GradeClient(base_url=origin, timeout=httpx.Timeout(REQUEST_SECONDS, connect=20)) as http:
        return await grade(http, cache_only=args.cache_only)


if __name__ == "__main__":
    sys.stdout.reconfigure(line_buffering=True)
    sys.exit(asyncio.run(main()))
