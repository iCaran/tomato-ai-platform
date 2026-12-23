"""Charge RPM once per request and reserve team funds before each paid attempt."""

import json
from decimal import Decimal, InvalidOperation

from fastapi import HTTPException
from redis.exceptions import RedisError

from .config import EMBED_PREFIX, EMBED_USD_PER_MILLION, EVAL_MAX_TOKENS, prices

# Exclude paid hosted tools, premium service tiers, media URLs and provider overrides.
ALLOWED = set("""model messages stream stream_options tools tool_choice parallel_tool_calls
                 temperature top_p stop seed response_format max_tokens max_completion_tokens
                 n reasoning_effort frequency_penalty presence_penalty user""".split())


def bound(body):
    if (body.keys() - ALLOWED or body.get("n", 1) != 1
            or any(not isinstance(m.get("content", ""), (str, type(None))) for m in body["messages"])
            or any(t.get("type") != "function" or set(t) - {"type", "function"}
                   for t in body.get("tools") or [])):
        raise HTTPException(400, "Eval supports single-choice text and local functions only")
    maximum = body.pop("max_completion_tokens", body.get("max_tokens", EVAL_MAX_TOKENS))
    if type(maximum) is not int or maximum < 1:
        raise HTTPException(400, "Invalid token limit")
    body["max_tokens"] = min(maximum, EVAL_MAX_TOKENS)
    # Reserve for the entire encoded prompt, including tool schemas and chat framing.
    size = len(json.dumps(body).encode())
    if size > 16_384:
        raise HTTPException(400, "Eval prompt too large")
    return size * 2 + 512, body["max_tokens"]


WINDOW = """
local t = redis.call('TIME')
local now = t[1]*1000000 + t[2]
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now-60000000)
local excess = redis.call('ZCARD', KEYS[1]) - tonumber(ARGV[1])
if excess >= 0 then
    local expiry = redis.call('ZRANGE', KEYS[1], excess, excess, 'WITHSCORES')[2]
    return math.ceil((expiry+60000000-now)/1000000)
end
redis.call('ZADD', KEYS[1], now, ARGV[2])
redis.call('EXPIRE', KEYS[1], 60)
return 0
"""


async def check_rpm(state, team, trace):
    retry = await state.redis.eval(WINDOW, 1, f"rpm:{team['key_id']}", team["rpm"], trace)
    if retry:
        raise HTTPException(429, "Key rpm exceeded", headers={"Retry-After": str(retry)})


TEAM_WINDOW_KEY = "eval:team-creations"
TEAM_WINDOW = """
local t = redis.call('TIME')
local now = t[1]*1000 + math.floor(t[2]/1000)
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now-86400000)
local retry, limit = 0, ''
-- The Nth most recent admission must age out before another team fits.
for _, window in ipairs({{200, 3600000, '200 per hour'}, {1000, 86400000, '1000 per day'}}) do
    local score = redis.call('ZRANGE', KEYS[1], -window[1], -window[1], 'WITHSCORES')[2]
    if score and score + window[2] - now > retry then
        retry, limit = score + window[2] - now, window[3]
    end
end
if retry > 0 then return {math.ceil(retry/1000), limit} end
redis.call('ZADD', KEYS[1], now, ARGV[1])
redis.call('EXPIRE', KEYS[1], 86400)
return {0, ''}
"""


async def check_team_creation(redis, name):
    try:
        retry, limit = await redis.eval(TEAM_WINDOW, 1, TEAM_WINDOW_KEY, name)
    except (RedisError, OSError):
        raise HTTPException(503, "Eval team creation temporarily unavailable") from None
    if retry:
        if isinstance(limit, bytes):
            limit = limit.decode()
        raise HTTPException(429, f"Global eval team creation limit reached ({limit})",
                            headers={"Retry-After": str(retry)})


def rates(state, public):
    try:
        rate = Decimal(state.usd_inr or "0")
        ceiling = Decimal(state.eval_daily_inr) if public else rate
        if not all(v.is_finite() and v > 0 for v in (rate, ceiling)):
            raise ValueError
    except (InvalidOperation, ValueError):
        raise HTTPException(503, "Pricing unavailable") from None
    return rate, ceiling


async def hold_daily(conn, cost, ceiling):
    return await conn.fetchval(
        """INSERT INTO eval_spend AS s (day, spent_inr)
           SELECT (now() AT TIME ZONE 'UTC')::date, $1::numeric WHERE $1 <= $2
           ON CONFLICT (day) DO UPDATE SET spent_inr = s.spent_inr + $1
           WHERE s.spent_inr + $1 <= $2 RETURNING day""", cost, ceiling)


async def allow_embedding(state, team, text):
    if not team.get("has_budget", True):
        return False
    if not team["is_eval"]:
        return True
    # No token counts arrive for embeddings. Keep a conservative byte-based hold
    # against the public ceiling without inventing usage for the chat ledger.
    rate, ceiling = rates(state, True)
    cost = len((EMBED_PREFIX + text).encode()) * EMBED_USD_PER_MILLION * rate / 1_000_000
    return bool(await hold_daily(state.db, cost, ceiling))


async def reserve(state, team, body, trace):
    public = team["is_eval"]
    rate, ceiling = rates(state, public)

    price_in, price_out = prices(body["model"])
    unit_in, unit_out = price_in * rate / 1_000_000, price_out * rate / 1_000_000
    if public:
        prompt, output = bound(body)
    else:
        # Include tool schemas and chat framing. Bytes overestimate most text prompts.
        prompt = len(json.dumps(body, ensure_ascii=False).encode()) + 32
        field = "max_completion_tokens" if "max_completion_tokens" in body else "max_tokens"
        output = body.get(field, 4096)
        if type(output) is not int or output < 1 or body.get("n", 1) != 1:
            raise HTTPException(400, "Expected a positive token limit and one choice")

    async with state.db.acquire() as conn, conn.transaction():
        tokens_left, funds = await conn.fetchrow(
            """SELECT token_budget-used_tokens, budget_inr-spent_inr
               FROM teams WHERE id=$1 FOR UPDATE""", team["id"])
        if not public:
            output = min(output, tokens_left - prompt)
            if output < 1:
                raise HTTPException(429, "Team token_budget exceeded")
            output = min(output, int(((funds or 0) - prompt * unit_in) / unit_out))
            if output < 1:
                raise HTTPException(429, "Team budget_inr exceeded")
            body[field] = output
        tokens = prompt + output
        cost = prompt * unit_in + output * unit_out
        if tokens > tokens_left:
            raise HTTPException(429, "Team token_budget exceeded")
        if cost > (funds or 0):
            raise HTTPException(429, "Team budget_inr exceeded")
        if public:
            day = await hold_daily(conn, cost, ceiling)
            if not day:
                raise HTTPException(429, "Daily eval spend ceiling reached")
        await conn.execute(
            "UPDATE teams SET spent_inr=spent_inr+$2, used_tokens=used_tokens+$3 WHERE id=$1",
            team["id"], cost, tokens)
        attempt = await conn.fetchval(
            """INSERT INTO request_usage
               (trace_id, team_id, key_id, model, prompt_tokens, completion_tokens, usd_inr, cost_inr)
               VALUES ($1,$2,$3,$4,$5,$6,$7,$8) RETURNING id""",
            trace, team["id"], team["key_id"], body["model"], prompt, output, rate, cost)

    async def settle(usage):
        # Missing usage leaves a visible hold. Never infer free service from a timeout.
        if not isinstance(usage, dict) or not all(type(usage.get(k)) is int and usage[k] >= 0
                                                for k in ("prompt_tokens", "completion_tokens")):
            return
        actual_in, actual_out = usage["prompt_tokens"], usage["completion_tokens"]
        # Some responses include thinking tokens only in the total.
        actual_out = max(actual_out, (usage.get("total_tokens") or 0) - actual_in)
        actual = actual_in * unit_in + actual_out * unit_out
        async with state.db.acquire() as conn, conn.transaction():
            if not await conn.fetchval(
                """UPDATE request_usage SET prompt_tokens=$2, completion_tokens=$3, cost_inr=$4,
                   reserved=false WHERE id=$1 AND reserved RETURNING id""",
                attempt, actual_in, actual_out, actual):
                return
            await conn.execute(
                "UPDATE teams SET spent_inr=spent_inr+$2, used_tokens=used_tokens+$3 WHERE id=$1",
                team["id"], actual - cost, actual_in + actual_out - tokens)
            if public:
                await conn.execute("UPDATE eval_spend SET spent_inr=spent_inr+$2 WHERE day=$1",
                                   day, actual - cost)

    return settle
