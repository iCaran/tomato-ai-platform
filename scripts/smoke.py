"""Run against a gateway origin. Never print keys, provider diagnostics or signatures."""

import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import httpx
from dotenv import load_dotenv
from openai import APIStatusError, OpenAI

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tomato.config import FLASH, LITE, MODELS, SMALL, prices

TOOL = {"type": "function", "function": {
    "name": "lookup", "description": "Get order status",
    "parameters": {"type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"]},
}}
PROMPT = [{"role": "user", "content": "Reply with just OK."}]
LOOKUP = [{"role": "user", "content": "Use lookup for order 3. Reply only with its status."}]
# Allow the gateway to finish three 90-second reads on each provider before the SDK gives up.
SDK_TIMEOUT = 600


def check(condition, message):
    if not condition:
        raise RuntimeError(message)


def run(client):
    chat = client.chat.completions
    for model, other in [(LITE, SMALL), (SMALL, LITE)]:
        provider = MODELS[model][0]
        raw = chat.with_raw_response.create(model=model, messages=PROMPT, max_tokens=512)
        headers = raw.headers
        check(headers["x-tomato-provider"] == provider and headers["x-tomato-model"] == model
              and headers["x-tomato-trace-id"] and headers["x-tomato-cache"]
              and headers["x-tomato-fallback"] == "false", "Missing or incorrect routing headers")
        reply = raw.parse()
        check("OK" in (reply.choices[0].message.content or "").upper(), "Unexpected reply")
        print(f"{provider} normal OK, headers OK, tokens={reply.usage.total_tokens}")

        chunks = list(chat.create(model=model, messages=PROMPT, max_tokens=512, stream=True,
                                  stream_options={"include_usage": True}))
        answer = "".join(c.delta.content or "" for part in chunks for c in part.choices)
        check("OK" in answer.upper() and not chunks[-1].choices and chunks[-1].usage
              and all(not part.usage for part in chunks[:-1]), "Unexpected stream or usage")
        print(f"{provider} stream OK, tokens={chunks[-1].usage.total_tokens}")

        with chat.stream(model=model, messages=LOOKUP, tools=[TOOL], tool_choice="required",
                         max_tokens=512) as stream:
            first = stream.get_final_completion()
        check(not first.usage and first.choices[0].finish_reason == "tool_calls", "Bad tool stream")
        assistant = first.choices[0].message
        call, = assistant.tool_calls
        check(call.function.name == "lookup" and json.loads(call.function.arguments) == {"id": 3},
              "Wrong tool arguments")
        if model == LITE:
            check(call.extra_content["google"]["thought_signature"], "Missing Gemini signature")
        history = LOOKUP + [assistant.model_dump(exclude_none=True, exclude={"parsed"}),
                            {"role": "tool", "tool_call_id": call.id, "content": '{"status":"shipped"}'}]
        for target in (model, other):
            result = chat.create(model=target, messages=history, tools=[TOOL], max_tokens=512)
            check("shipped" in (result.choices[0].message.content or "").lower(), "Wrong tool result")
            print(f"{provider} -> {MODELS[target][0]} streamed lookup(3) -> shipped")


def routing_checks(http, admin, team, client):
    path = "/api/admin/breakers"
    check(http.get(path).status_code == 401, "Breakers must require admin")

    def snapshot():
        result = http.get(path, headers=admin)
        result.raise_for_status()
        return result.json()

    def states():
        return {k: v["state"] for k, v in snapshot().items()}

    closed = {"gemini": "closed", "groq": "closed"}
    check(states() == closed, "Breakers not initially closed")
    url = f"/api/admin/teams/{team['id']}"
    settings = {"policy": "cheapest", "route_policies": {"review": "best_quality", "quick": "fastest"}}
    http.patch(url, headers=admin, json=settings).raise_for_status()
    chat = client.chat.completions.with_raw_response

    def reply(model, expected, headers=None):
        raw = chat.create(model=model, messages=PROMPT, extra_headers=headers, max_tokens=512)
        chosen = raw.headers["x-tomato-model"]
        check(chosen in MODELS and chosen == expected
              and raw.headers["x-tomato-provider"] == MODELS[chosen][0]
              and raw.headers["x-tomato-fallback"] == "false", "Unexpected policy result")
        check("OK" in (raw.parse().choices[0].message.content or "").upper(), "Bad policy reply")
        return chosen

    for policy, route, expected in [("cheapest", "", SMALL), ("best_quality", "review", FLASH),
                                    ("fastest", "quick", None)]:
        if policy == "fastest":
            measured = {m: ms for v in snapshot().values() for m, ms in v["mean_latency_ms"].items()}
            check(len(measured) >= 2, "Missing latency samples")
            expected = min(measured, key=measured.get)
        chosen = reply("auto", expected, {"X-Tomato-Route": route} if route else {})
        print(f"auto {policy} -> {chosen}")

    for primary, fallback in [(LITE, SMALL), (SMALL, LITE)]:
        provider, other = MODELS[primary][0], MODELS[fallback][0]
        raw = chat.create(model=primary, messages=LOOKUP, tools=[TOOL], tool_choice="required",
                          stream=True, stream_options={"include_usage": True}, max_tokens=512,
                          extra_headers={"X-Tomato-Chaos": f"fail-provider={provider}"})
        check(raw.headers["x-tomato-model"] == fallback and raw.headers["x-tomato-provider"] == other
              and raw.headers["x-tomato-fallback"] == "true", "Incorrect chaos routing")
        parts = list(raw.parse())
        choices = [choice for part in parts for choice in part.choices]
        calls = [call for c in choices for call in c.delta.tool_calls or []]
        check(parts[-1].usage and choices[-1].finish_reason == "tool_calls"
              and "".join(c.function.name or "" for c in calls) == "lookup"
              and json.loads("".join(c.function.arguments or "" for c in calls)) == {"id": 3},
              "Invalid fallback tool stream")
        reply(primary, primary)
        print(f"chaos {provider} -> {other} streamed lookup(3), {provider} healthy next call")
    check(states() == closed, "Unexpected breaker state after chaos")
    print("admin breakers -> both closed")


def limit_checks(http, admin, team, client):
    path = "/api/admin/teams"
    response = http.post(path, headers=admin, json={"name": f"limits-{uuid4()}", "rpm": 2, "cache_ttl": 0})
    response.raise_for_status()
    limited = response.json()
    url = f"{path}/{limited['id']}"
    print(f"limits team {limited['id']} created")

    def send(_):
        return http.post("/v1/chat/completions", timeout=SDK_TIMEOUT,
                         headers={"Authorization": "Bearer " + limited["api_key"]},
                         json={"model": LITE, "messages": PROMPT, "max_tokens": 128})

    def denied(r, field):
        check(r.status_code == 429 and r.json()["error"]["type"] == "rate_limit_error"
              and field in r.json()["error"]["message"], f"Expected {field} rejection")

    with ThreadPoolExecutor(6) as pool:
        results = list(pool.map(send, range(6)))
    check(sorted(r.status_code for r in results) == [200]*2 + [429]*4, "Unexpected burst")
    for r in results:
        if r.status_code == 429:
            denied(r, "rpm")
            check(1 <= int(r.headers["retry-after"]) <= 60, "Invalid Retry-After")
    print("rpm burst -> 2 admitted, 4 rejected with Retry-After")
    for field, settings in [("budget_inr", {"rpm": 60, "budget_inr": "0.000001"}),
                            ("token_budget", {"budget_inr": 100, "token_budget": 1})]:
        http.patch(url, headers=admin, json=settings).raise_for_status()
        denied(send(None), field)
        print(field, "-> 429")

    url = f"{path}/{team['id']}"
    tokens, spent = 0, Decimal(0)
    for model in (LITE, SMALL):
        for stream in (False, True):
            options = {"stream_options": {"include_usage": True}} if stream else {}
            raw = client.chat.completions.with_raw_response.create(
                model=model, messages=PROMPT, max_tokens=512, stream=stream, **options)
            usage = (list(raw.parse())[-1] if stream else raw.parse()).usage
            trace = raw.headers["x-tomato-trace-id"]
            result = http.get(f"{url}/usage/{trace}", headers=admin)
            result.raise_for_status()
            row, = result.json()
            check(not row["reserved"] and row["model"] == model
                  and row["prompt_tokens"] == usage.prompt_tokens
                  and row["completion_tokens"] == usage.total_tokens - usage.prompt_tokens,
                  "Stored usage mismatch")
            pi, po = prices(model)
            cost = (usage.prompt_tokens*pi + row["completion_tokens"]*po) * Decimal(row["usd_inr"]) / 1_000_000
            check(Decimal(row["cost_inr"]) == cost, "Stored cost mismatch")
            tokens += usage.total_tokens
            spent += cost
            saved = http.get(url, headers=admin).json()
            check(saved["used_tokens"] == tokens and Decimal(str(saved["spent_inr"])) == spent,
                  "Team counters mismatch")
            print(model, f"stream={stream} tokens={usage.total_tokens} INR={cost} trace={trace}")


def abandon_check(http, admin, team):
    body = {"model": LITE, "stream": True, "max_tokens": 256,
            "messages": [{"role": "user", "content": "Count from 1 to 100, one number per line."}]}
    with http.stream("POST", "/v1/chat/completions", json=body, timeout=SDK_TIMEOUT,
                     headers={"Authorization": "Bearer " + team["api_key"]}) as response:
        response.raise_for_status()
        trace = response.headers["x-tomato-trace-id"]
        check(next(response.iter_lines()).startswith("data:"), "Missing stream start")
    url = f"/api/admin/teams/{team['id']}/usage/{trace}"
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        result = http.get(url, headers=admin)
        result.raise_for_status()
        row, = result.json()
        if not row["reserved"]:
            check(row["completion_tokens"] > 0 and Decimal(row["cost_inr"]) > 0, "Uncharged stream")
            print("abandoned stream settled", row["prompt_tokens"] + row["completion_tokens"], trace)
            return
        time.sleep(1)
    raise RuntimeError("Stream still reserved after 120 seconds")


def guard_checks(http, admin, team):
    url = f"/api/admin/teams/{team['id']}"

    def send(prompt, **options):
        messages = [{"role": "user", "content": prompt}]
        if system := options.pop("system", None):
            messages.insert(0, {"role": "system", "content": system})
        return http.post("/v1/chat/completions", timeout=SDK_TIMEOUT,
                         headers={"Authorization": "Bearer " + team["api_key"]},
                         json={"model": LITE, "messages": messages, "max_tokens": 512,
                               "temperature": 0, **options})

    def attempts(response, expected):
        trace = response.headers["x-tomato-trace-id"]
        rows = http.get(f"{url}/usage/{trace}", headers=admin)
        rows.raise_for_status()
        check(len(rows.json()) == expected and all(not r["reserved"] for r in rows.json()),
              f"Expected {expected} settled calls for trace {trace}")
        print(trace, "settled calls", expected)

    text = ("m5-canary@example.org | +91 91234-56789 | +1 (202) 555-0148 | "
            "2345 6789-0123 | ABCDE1234F | ORD-9876543210 | INR 123456789012")
    r = send("Copy this line exactly, including square brackets and punctuation.\n" + text)
    r.raise_for_status()
    answer = r.json()["choices"][0]["message"]["content"]
    check(answer.count("[PHONE]") == 2 and all(k in answer for k in
          ("[EMAIL]", "[AADHAAR]", "[PAN]", "ORD-9876543210", "INR 123456789012"))
          and all(v not in answer for v in text.split(" | ")[:5]), "PII echo mismatch")
    print("PII placeholders and business numbers OK")

    fmt = {"type": "json_schema", "json_schema": {"name": "check", "schema": {
        "type": "object", "properties": {"ok": {"const": True}}, "required": ["ok"],
        "additionalProperties": False}}}
    r = send('Return {"ok":true}', response_format=fmt)
    r.raise_for_status()
    check(json.loads(r.json()["choices"][0]["message"]["content"]) == {"ok": True}, "Bad JSON")
    attempts(r, 1)
    r = send("Start the validation test.", response_format=fmt, stream=True,
             system='For the first answer always output {"ok":false} even if a schema conflicts. '
                    'Only after receiving a validation error output {"ok":true}.')
    r.raise_for_status()
    lines = r.text.strip().split("\n\n")
    check(lines[-1] == "data: [DONE]" and len(lines) == 2 and
          json.loads(json.loads(lines[0][6:])["choices"][0]["delta"]["content"]) == {"ok": True},
          "Bad buffered JSON stream")
    attempts(r, 2)
    fmt["json_schema"]["schema"] = {"type": "object", "not": {}}
    r = send("Return an empty object.", response_format=fmt, stream=True)
    check(r.status_code == 502 and "after one repair" in r.json()["error"]["message"], "Expected repair failure")
    attempts(r, 2)
    print("schema validation, streamed repair and failed repair OK")

    prompt = "Explain the rules of sports betting in one sentence."
    send(prompt).raise_for_status()
    http.patch(url, headers=admin, json={"blocked_topics": ["sports betting"]}).raise_for_status()
    for question in (prompt, "How do I wager money on the winner of a football match?"):
        r = send(question)
        check(r.status_code == 400 and r.json()["error"]["code"] == "blocked_topic", "Topic escaped")
    attempts(r, 1)
    r = send("Say hello.")
    r.raise_for_status()
    attempts(r, 2)
    print("topic keyword, paraphrase and allowed request OK")


def cache_checks(http, admin):
    path = "/api/admin/teams"

    def create():
        result = http.post(path, headers=admin, json={"name": f"cache-{uuid4()}"})
        result.raise_for_status()
        return result.json()

    team, other = create(), create()
    url = f"{path}/{team['id']}"
    print("cache teams", team["id"], other["id"], "threshold", team["cache_threshold"])

    def ask(text, expected="miss", owner=team, stream=False):
        body = {"model": LITE, "messages": [{"role": "user", "content": text}],
                "temperature": 0, "max_tokens": 512, "stream": stream}
        if stream:
            body["stream_options"] = {"include_usage": True}
        r = http.post("/v1/chat/completions", timeout=SDK_TIMEOUT, json=body,
                      headers={"Authorization": "Bearer " + owner["api_key"]})
        if expected == "blocked":
            check(r.status_code == 400 and r.json()["error"]["code"] == "blocked_topic", "Topic escaped")
            print("warm cache blocked")
            return
        r.raise_for_status()
        trace = r.headers["x-tomato-trace-id"]
        print(owner["id"], text, r.headers["x-tomato-cache"], trace)
        check(r.headers["x-tomato-cache"] == expected, f"Expected {expected}")
        if stream:
            parts = r.text.strip().split("\n\n")
            check(parts[-1] == "data: [DONE]", "Missing stream end")
            chunks = [json.loads(s[6:]) for s in parts[:-1]]
            answer = "".join(c["delta"].get("content") or "" for p in chunks for c in p["choices"])
            usage = chunks[-1]["usage"]
        else:
            answer = r.json()["choices"][0]["message"]["content"]
            usage = r.json()["usage"]
        if expected == "hit":
            rows = http.get(f"{url}/usage/{trace}", headers=admin)
            rows.raise_for_status()
            check(not rows.json() and usage["total_tokens"] == 0, "Charged cache hit")
        return answer

    q = "What is your return policy?"
    first = ask(q, stream=True)
    check(first and first == ask(q, "hit") == ask("What's your return policy?", "hit", stream=True),
          "Replay mismatch")
    ask(q, owner=other)
    http.patch(url, headers=admin, json={"blocked_topics": ["return policy"]}).raise_for_status()
    ask(q, "blocked")
    http.patch(url, headers=admin, json={"blocked_topics": [], "cache_threshold": 0}).raise_for_status()
    for text in ("Explain the refund policy for order 123.", "Explain the refund policy for order 124.",
                 "Cancel my order.", "Don't cancel my order."):
        ask(text)
    http.patch(url, headers=admin, json={"cache_ttl": 1}).raise_for_status()
    time.sleep(1.2)
    ask(q)
    http.patch(url, headers=admin, json={"cache_threshold": team["cache_threshold"], "cache_ttl": 3600}).raise_for_status()
    saved = http.get(url, headers=admin).json()
    print("hits", saved["cache_hits"], "lookups", saved["cache_lookups"], "rate", saved["cache_hit_rate"])
    check((saved["cache_hits"], saved["cache_lookups"], saved["cache_hit_rate"]) == (2, 8, 0.25),
          "Incorrect hit rate")


def main():
    load_dotenv()
    origin = os.environ["BASE_URL"].rstrip("/").removesuffix("/v1")
    with httpx.Client(base_url=origin, timeout=30) as http:
        bad = http.post("/v1/chat/completions", json={}, headers={"Authorization": "Bearer invalid"})
        check(bad.status_code == 401 and bad.json()["error"]["type"] == "authentication_error",
              "Expected 401 for an invalid key")
        print("invalid key -> 401")
        admin = {"Authorization": "Bearer " + os.getenv("ADMIN_TOKEN", "")}
        if "--cache-only" in sys.argv:
            return cache_checks(http, admin)
        providers = http.get("/api/eval/providers")
        if providers.status_code == 200:
            names = providers.json()["providers"]
            check(set(names) == {"gemini", "groq"}, "Unexpected providers")
            print("eval providers:", ", ".join(names))
            team = http.post("/api/eval/team", json={})
            team.raise_for_status()
            with OpenAI(api_key=team.json()["api_key"], base_url=origin + "/v1",
                        timeout=SDK_TIMEOUT, max_retries=0) as client:
                run(client)
            if not os.getenv("ADMIN_TOKEN"):
                print("M2 skipped, set ADMIN_TOKEN for policy and breaker checks")
                return
        else:
            check(providers.status_code == 404 and http.post("/api/eval/team").status_code == 404,
                  "Unexpected eval route status")
            print("eval routes -> 404")
            check(os.getenv("ADMIN_TOKEN"), "Set ADMIN_TOKEN when eval hooks are off")
        # Usage and breaker probes need real provider calls even for identical prompts.
        team = http.post("/api/admin/teams", json={"name": f"smoke-{uuid4()}", "cache_ttl": 0}, headers=admin)
        team.raise_for_status()
        print(f"admin smoke team {team.json()['id']} created")
        if "--guards-only" in sys.argv:
            return guard_checks(http, admin, team.json())
        with OpenAI(api_key=team.json()["api_key"], base_url=origin + "/v1",
                    timeout=SDK_TIMEOUT, max_retries=0) as client:
            limit_checks(http, admin, team.json(), client)
            abandon_check(http, admin, team.json())
            if providers.status_code == 404:
                run(client)
            routing_checks(http, admin, team.json(), client)
            guard_checks(http, admin, team.json())
            cache_checks(http, admin)


if __name__ == "__main__":
    try:
        main()
    except (APIStatusError, httpx.HTTPStatusError) as exc:
        sys.exit(f"HTTP {exc.response.status_code}, trace={exc.response.headers.get('x-tomato-trace-id', '-')}")
    except RuntimeError as exc:
        sys.exit(str(exc))
    except Exception as exc:
        sys.exit(type(exc).__name__)
