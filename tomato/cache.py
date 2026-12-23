"""Reuse completed text answers within a team's compatible requests."""

import json
import logging
import math
import re
import time
from contextlib import suppress
from hashlib import sha256

import asyncpg
import httpx

from . import guards, limits
from .config import EMBED_DIM, EMBED_MODEL, EMBED_PREFIX, EMBED_URL, MODELS

SAFE_FIELDS = limits.ALLOWED - {"tools", "tool_choice", "parallel_tool_calls"}
CHANGING = re.compile(
    r"\b(now|current\w*|latest|today|yesterday|tomorrow|live|status|track\w*|weather|"
    r"balance|inventory|stock|random|timestamp|this (?:week|month|year)|where is my|"
    r"what(?:'s| is) the (?:time|date)|my (?:location|orders|account))\b", re.I)
DATES = set("""january february march april may june july august september october november december
    jan feb mar apr jun jul aug sep sept oct nov dec monday tuesday wednesday thursday friday
    saturday sunday mon tue wed thu fri sat sun""".split())
NEGATIONS = {"no", "not", "never", "neither", "nor", "without", "cannot", "none"}
OPENERS = set("""how what what's when where why who is are was were please explain do does did
    can could would should will has have may tell show send use visit check cancel return ship""".split())
ID = re.compile(r"(?:\b(?:id|order|ticket|code|coupon|reference|account|sku|invoice|identifier|ref|"
                r"booking|number)\b[\s:#=]+|#)(?!(?:before|after|for|from|to|on|in|with|by|is)\b)"
                r"([\w.-]+)", re.I)
TOKEN = re.compile(r"[+-]?\w+(?:['./-]\w+)*")
FILLER = set("a an the please could would can do does is are how what what's explain".split())
REQUEST = re.compile(r"^(?:can|could|would) you explain\b", re.I)
POSSIBLE = re.compile(r"^is it possible (?:for me )?to\b", re.I)
# Limit plural folding to simple lowercase words. Leave -ss, -is and -us alone.
PLURAL = re.compile(r"([a-z]{4,})(?<![siu])s")
DB_ERRORS = (OSError, asyncpg.PostgresError, asyncpg.InterfaceError)


def digest(obj):
    return sha256(json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()).digest()


def fact_sets(text):
    # Treat digit-bearing tokens (including ISO dates and alphanumeric IDs) as indivisible.
    # Case also matters for labelled IDs. Ignore routine sentence-initial capitals.
    text = text.replace("’", "'")
    ids = {value.rstrip(".") for value in ID.findall(text)}
    numbers, dates, negatives, names = set(), set(), set(), set()
    for i, word in enumerate(TOKEN.findall(text)):
        lower = word.lower()
        if any(c.isdigit() for c in word):
            numbers.add(word)
        elif lower in DATES:
            dates.add(lower)
        elif lower in NEGATIONS or lower.endswith("n't"):
            negatives.add(lower)
        elif word != "I" and any(c.isupper() for c in word) and (i or lower not in OPENERS):
            names.add(word)
    return numbers, ids, dates, negatives, names


def facts(text):
    # Keep order as well as facts. A lone changed verb or object can reverse intent.
    normalized = REQUEST.sub("explain", text.strip())
    normalized = POSSIBLE.sub("Can I", normalized)
    words = normalized.replace("’", "'").rstrip("?.!").split()
    keep = []
    for i, word in enumerate(words):
        # A short ID can itself be a common word. Preserve labelled values verbatim.
        label = i and words[i-1].lower().rstrip(":") in {
            "id", "order", "ticket", "code", "coupon", "reference", "account", "sku", "invoice",
            "identifier", "ref", "product", "customer", "user", "booking", "number", "#"}
        if not label and (word in FILLER or (i == 0 and word.lower() in FILLER)):
            continue
        plural = None if label else PLURAL.fullmatch(word)
        keep.append(plural[1] if plural else word)
    return digest([keep or text, *map(sorted, fact_sets(text))])


def partition(team, body, route):
    messages = body["messages"]
    if (not team.get("cache_ttl")
            or body.keys() - SAFE_FIELDS or body.get("n", 1) != 1
            or messages[-1]["role"] != "user"
            or any(m["role"] not in ("system", "developer") for m in messages[:-1])
            or any(m.keys() - {"role", "content"} or not isinstance(m.get("content"), str)
                   or CHANGING.search(m["content"]) for m in messages)):
        return None
    text = messages[-1]["content"]
    if not text.strip() or len(text.encode()) > 4096:
        return None
    params = {k: v for k, v in body.items() if k not in ("messages", "stream", "stream_options")}
    scope = digest([EMBED_MODEL, EMBED_PREFIX, route, team["policy"], messages[:-1], params])
    return team["id"], scope, digest(text), team["cache_ttl"]


async def embed(http, key, text):
    response = await http.post(
        EMBED_URL, headers={"Authorization": f"Bearer {key}"},
        json={"model": EMBED_MODEL, "input": EMBED_PREFIX + text, "dimensions": EMBED_DIM},
        timeout=8,
    )
    response.raise_for_status()
    vector = response.json()["data"][0]["embedding"]
    if (not isinstance(vector, list) or len(vector) != EMBED_DIM or not any(vector)
            or not all(type(x) in (float, int) and math.isfinite(x) for x in vector)):
        raise ValueError("Invalid embedding")
    return vector


ACTIVE = """team_id=$1 AND scope=$2 AND expires_at > now()
            AND created_at > now() - $4::int * interval '1 second'"""


async def lookup(state, team, body, route, trace_id=None):
    key = partition(team, body, route)
    if not key:
        return None, None
    text = body["messages"][-1]["content"]
    vector = None
    with suppress(*DB_ERRORS):
        row = await state.db.fetchrow(
            f"SELECT model, answer FROM chat_cache WHERE {ACTIVE} AND prompt=$3", *key)
        if (not row and team["cache_threshold"] < 1 and state.gemini_api_key
                and await limits.allow_embedding(state, team, text)):
            # An unavailable embedding service still permits exact reuse.
            try:
                vector = json.dumps(await embed(state.http, state.gemini_api_key, text))
            except (httpx.HTTPError, ValueError, TypeError, IndexError, KeyError, OverflowError) as exc:
                status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else "-"
                logging.warning("trace=%s provider=gemini model=%s upstream=%s embedding=%s",
                                trace_id, EMBED_MODEL, status, type(exc).__name__)
            if vector:
                row = await state.db.fetchrow(
                    f"""SELECT model, answer FROM chat_cache WHERE {ACTIVE} AND facts=$3
                        AND 1 - (embedding <=> $5::text::vector) > $6
                        ORDER BY embedding <=> $5::text::vector LIMIT 1""",
                    key[0], key[1], facts(text), key[3], vector, team["cache_threshold"])
        await state.db.execute(
            """UPDATE teams SET cache_lookups=cache_lookups+1, cache_hits=cache_hits+$2
               WHERE id=$1""", team["id"], int(row is not None))
        if row:
            return None, row
        return (*key, facts(text), vector), None
    return None, None


async def save(db, key, headers, answer):
    if (not key or headers["x-tomato-fallback"] != "false" or not answer.strip()
            or len(answer) > 65536 or guards.redact(answer) != answer):
        return
    with suppress(*DB_ERRORS):
        await db.execute(
            """INSERT INTO chat_cache (team_id, scope, prompt, expires_at, facts, embedding, model, answer)
               VALUES ($1,$2,$3,now()+$4::int * interval '1 second',$5,$6::text::vector,$7,$8)
               ON CONFLICT (team_id, scope, prompt) DO UPDATE
               SET created_at=now(), expires_at=excluded.expires_at, facts=excluded.facts,
                   embedding=excluded.embedding, model=excluded.model, answer=excluded.answer""",
            *key, headers["x-tomato-model"], answer)
        await db.execute("""DELETE FROM chat_cache WHERE ctid IN
                            (SELECT ctid FROM chat_cache WHERE expires_at <= now() LIMIT 100)""")


def replay(row, headers):
    model = row["model"]
    headers.update({"x-tomato-model": model, "x-tomato-provider": MODELS[model][0],
                    "x-tomato-cache": "hit"})
    return {
        "id": "chatcmpl-" + headers["x-tomato-trace-id"], "created": int(time.time()),
        "object": "chat.completion", "model": model,
        "choices": [{"index": 0, "finish_reason": "stop",
                     "message": {"role": "assistant", "content": row["answer"]}}],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    }


def content(result, field):
    if "error" in result or result.get("blocked") or len(result.get("choices", [])) != 1:
        return None
    choice = result["choices"][0]
    message = choice[field]
    if (choice.get("finish_reason") not in (None, "stop") or message.get("role", "assistant") != "assistant"
            or any(message.get(k) for k in ("tool_calls", "function_call", "refusal", "blocked", "audio"))):
        return None
    value = message.get("content") or ""
    return value if isinstance(value, str) else None
