import asyncio
import json
import os
from time import perf_counter

import httpx

from .control import issue
from .config import MODELS, REQUEST_SECONDS
from .prompts import STREAM, render

QUOTA = "HTTP 429 (retry after more than a minute)"
SKIPPED = "Skipped after quota limit"


async def evaluate(client, key, model, text):
    start = perf_counter()
    trace = answer = error = None
    try:
        async with asyncio.timeout(REQUEST_SECONDS):
            response = await client.post("/v1/chat/completions", headers={
                "Authorization": f"Bearer {key}", "Cache-Control": "no-store",
                "X-Tomato-Pin-Model": "true", "X-Tomato-Route": "prompt-eval"},
                json={"model": model, "temperature": 0, "max_tokens": 512,
                      "messages": [{"role": "user", "content": text}]})
        trace = response.headers.get("x-tomato-trace-id")
        if response.is_error:
            error = f"HTTP {response.status_code}"
            delay = response.headers.get("retry-after", "")
            if response.status_code == 429 and delay.isdecimal() and int(delay) > 60:
                error = QUOTA
        elif response.headers.get("x-tomato-model") != model or response.headers.get("x-tomato-cache") == "hit":
            error = "Unexpected model or cache hit"
        else:
            answer = response.json()["choices"][0]["message"]["content"]
            if not isinstance(answer, str):
                answer, error = None, "No text"
    except (TimeoutError, httpx.TimeoutException):
        error = "Gateway request timed out"
    except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError):
        error = "Gateway request failed"
    return answer, error, (perf_counter()-start)*1000, trace


async def process(db, client):
    async with db.acquire() as conn:
        # Pool release drops the session lock, including on cancellation during a deploy.
        if not await conn.fetchval("SELECT pg_try_advisory_lock(hashtext('tomato.runs'))"):
            return False
        run = await conn.fetchrow("""SELECT r.*,p.versions templates,d.cases FROM runs r
            JOIN prompts p ON p.name=r.prompt JOIN datasets d ON d.name=r.dataset
            WHERE NOT finished ORDER BY id LIMIT 1""")
        if not run:
            return False
        rid = run["id"]
        async with conn.transaction():
            await conn.execute("DELETE FROM team_keys WHERE id=$1", run["key_id"])
            key = await issue(conn, run["team_id"])
            await conn.execute("UPDATE runs SET key_id=$2 WHERE id=$1", rid, key["id"])
        done = {tuple(r) for r in await conn.fetch(
            "SELECT model,version,num FROM results WHERE run_id=$1", rid)}
        cases = json.loads(run["cases"])
        write = asyncio.Lock()

        async def compare(model):
            exhausted = False
            for num, case in enumerate(cases, 1):
                # Alternate which version goes first, with one in-flight request per provider.
                for version in run["versions"][::1 if num % 2 else -1]:
                    if (model, version, num) in done:
                        continue
                    text = render(run["templates"][version-1], case["variables"])
                    result = ((None, SKIPPED, 0, None) if exhausted else
                              await evaluate(client, key["api_key"], model, text))
                    async with write:
                        await conn.execute("INSERT INTO results VALUES ($1,$2,$3,$4,$5,$6,$7,$8)",
                                           rid, version, model, num, *result)
                    # Do not keep hammering a provider that explicitly asked us to stop.
                    exhausted = exhausted or result[1] == QUOTA
                    if not exhausted:
                        await asyncio.sleep(5 if MODELS[model][0] == "groq" else 2.1)

        try:
            async with asyncio.TaskGroup() as group:
                for model in run["models"]:
                    group.create_task(compare(model))
            await conn.execute("UPDATE runs SET finished=true WHERE id=$1", rid)
        finally:
            await conn.execute("DELETE FROM team_keys WHERE id=$1", key["id"])
        return True


async def drain(db, redis, consumer):
    async with httpx.AsyncClient(base_url=os.environ["GATEWAY_BASE_URL"], timeout=REQUEST_SECONDS) as client:
        while True:
            if not await process(db, client):
                await redis.xread({STREAM: "$"}, block=5000)
