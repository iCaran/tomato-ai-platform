"""Run against a gateway origin. Never print keys, provider diagnostics or signatures."""

import json
import os
import sys
from pathlib import Path
from uuid import uuid4

import httpx
from dotenv import load_dotenv
from openai import APIStatusError, OpenAI

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tomato.config import LITE, MODELS, SMALL

TOOL = {"type": "function", "function": {
    "name": "lookup", "description": "Get order status",
    "parameters": {"type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"]},
}}
PROMPT = [{"role": "user", "content": "Reply with just OK."}]
LOOKUP = [{"role": "user", "content": "Use lookup for order 3. Reply only with its status."}]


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
              and headers["x-tomato-fallback"], "Missing or incorrect routing headers")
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


def main():
    load_dotenv()
    origin = os.environ["BASE_URL"].rstrip("/").removesuffix("/v1")
    with httpx.Client(base_url=origin, timeout=30) as http:
        bad = http.post("/v1/chat/completions", json={}, headers={"Authorization": "Bearer invalid"})
        check(bad.status_code == 401 and bad.json()["error"]["type"] == "authentication_error",
              "Expected 401 for an invalid key")
        print("invalid key -> 401")
        providers = http.get("/api/eval/providers")
        if providers.status_code == 200:
            names = providers.json()["providers"]
            check(set(names) == {"gemini", "groq"}, "Unexpected providers")
            print("eval providers:", ", ".join(names))
            team = http.post("/api/eval/team", json={})
        else:
            check(providers.status_code == 404 and http.post("/api/eval/team").status_code == 404,
                  "Unexpected eval route status")
            print("eval routes -> 404")
            check(os.getenv("ADMIN_TOKEN"), "Set ADMIN_TOKEN when eval hooks are off")
            team = http.post("/api/admin/teams", json={"name": f"smoke-{uuid4()}"},
                             headers={"Authorization": "Bearer " + os.environ["ADMIN_TOKEN"]})
        team.raise_for_status()
        print("team created")
        with OpenAI(api_key=team.json()["api_key"], base_url=origin + "/v1",
                    timeout=90, max_retries=0) as client:
            run(client)


if __name__ == "__main__":
    try:
        main()
    except (APIStatusError, httpx.HTTPStatusError) as exc:
        sys.exit(f"HTTP {exc.response.status_code}, trace={exc.response.headers.get('x-tomato-trace-id', '-')}")
    except RuntimeError as exc:
        sys.exit(str(exc))
    except Exception as exc:
        sys.exit(type(exc).__name__)
