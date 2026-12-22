"""Public eval keys share one durable UTC-day allowance across web replicas."""

import json
from decimal import Decimal, InvalidOperation

from fastapi import HTTPException

from .config import EVAL_MAX_TOKENS, prices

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


async def check_rpm(state, team):
    key = f"eval:rpm:{team['key_id']}"
    async with state.redis.pipeline() as pipe:
        count, _ = await pipe.incr(key).expire(key, 60, nx=True).execute()
    if count > team["rpm"]:
        raise HTTPException(429, "Eval RPM exceeded")


async def reserve(state, team, body):
    prompt, output = bound(body)
    try:
        rate = Decimal(state.usd_inr or "0")
        ceiling = Decimal(state.eval_daily_inr)
        if not all(v.is_finite() and v > 0 for v in (rate, ceiling)):
            raise ValueError
    except (InvalidOperation, ValueError):
        raise HTTPException(503, "Eval pricing unavailable") from None

    price_in, price_out = prices(body["model"])
    cost = (prompt * price_in + output * price_out) * rate / 1_000_000
    tokens = prompt + output
    async with state.db.acquire() as conn, conn.transaction():
        day = await conn.fetchval(
            """INSERT INTO eval_spend AS s (day, spent_inr)
               SELECT (now() AT TIME ZONE 'UTC')::date, $1::numeric WHERE $1 <= $2
               ON CONFLICT (day) DO UPDATE SET spent_inr = s.spent_inr + $1
               WHERE s.spent_inr + $1 <= $2 RETURNING day""", cost, ceiling
        )
        if not day:
            raise HTTPException(429, "Daily eval spend ceiling reached")
        if not await conn.fetchval(
            """UPDATE teams SET spent_inr=spent_inr+$2, used_tokens=used_tokens+$3
               WHERE id=$1 AND spent_inr+$2 <= budget_inr AND used_tokens+$3 <= token_budget
               RETURNING id""", team["id"], cost, tokens
        ):
            raise HTTPException(429, "Eval team budget exceeded")

    async def settle(usage):
        # Keep the reservation on disconnect or missing usage. An uncertain call can cost money.
        if not usage or not all(type(usage.get(k)) is int and usage[k] >= 0
                                for k in ("prompt_tokens", "completion_tokens")):
            return
        actual_in, actual_out = usage["prompt_tokens"], usage["completion_tokens"]
        actual_out = max(actual_out, (usage.get("total_tokens") or 0) - actual_in)
        delta = (actual_in * price_in + actual_out * price_out) * rate / 1_000_000 - cost
        async with state.db.acquire() as conn, conn.transaction():
            await conn.execute("UPDATE eval_spend SET spent_inr=spent_inr+$2 WHERE day=$1", day, delta)
            await conn.execute(
                "UPDATE teams SET spent_inr=spent_inr+$2, used_tokens=used_tokens+$3 WHERE id=$1",
                team["id"], delta, actual_in + actual_out - tokens,
            )

    return settle
