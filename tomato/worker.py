import asyncio
import logging
import os
from contextlib import asynccontextmanager, suppress
from uuid import uuid4

import asyncpg
from fastapi import FastAPI
from redis.asyncio import Redis
from redis.exceptions import ResponseError

from . import evals
from .tracing import STREAM
from .validation import handlers

GROUP = "postgres"
INSERT = """
    INSERT INTO traces (id, at, team_id, status, latency_ms, tokens, cost_inr, reserved, detail)
    SELECT (d->>'id')::uuid, (d->>'at')::timestamptz, (d->>'team_id')::bigint,
           (d->>'status')::int, (d->>'latency_ms')::float, coalesce(tokens,0),
           coalesce(cost,0), coalesce(held,false), d
    FROM (SELECT $1::text::jsonb d) event
    CROSS JOIN LATERAL (
        SELECT sum(prompt_tokens + completion_tokens)::bigint tokens, sum(cost_inr) cost,
               bool_or(reserved) held FROM request_usage
        WHERE team_id=(d->>'team_id')::bigint AND trace_id=(d->>'id')::uuid
    ) usage_totals
    ON CONFLICT (id) DO NOTHING
"""


async def drain(db, redis, consumer, idle=30000):
    try:
        await redis.xgroup_create(STREAM, GROUP, id="0", mkstream=True)
    except ResponseError as exc:
        if "BUSYGROUP" not in str(exc):
            raise
    cursor = "0-0"
    while True:
        cursor, pending, *_ = await redis.xautoclaim(STREAM, GROUP, consumer, idle, cursor, count=50)
        fresh = await redis.xreadgroup(GROUP, consumer, {STREAM: ">"}, count=50,
                                       block=1 if pending else 1000)
        for key, fields in [*pending, *(fresh[0][1] if fresh else [])]:
            # Autocommit before ACK. A crash in between replays the same primary key.
            await db.execute(INSERT, fields["event"])
            async with redis.pipeline() as pipe:
                pipe.xack(STREAM, GROUP, key)
                pipe.xdel(STREAM, key)
                await pipe.execute()


async def run():
    consumer = str(uuid4())
    async with asyncpg.create_pool(os.environ["DATABASE_URL"], min_size=0, max_size=2,
                                   timeout=10, command_timeout=15) as db, Redis.from_url(
            os.environ["REDIS_URL"], decode_responses=True, protocol=2) as redis:
        async def consume(fn):
            while True:
                try:
                    await fn(db, redis, consumer)
                except Exception as exc:
                    logging.warning("%s retry after %s", fn.__module__, type(exc).__name__)
                    await asyncio.sleep(2)

        async with asyncio.TaskGroup() as group:
            group.create_task(consume(drain))
            if os.getenv("GATEWAY_BASE_URL"):
                group.create_task(consume(evals.drain))


@asynccontextmanager
async def lifespan(app):
    task = asyncio.create_task(run())
    print("Worker ready", flush=True)
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


app = FastAPI(lifespan=lifespan, exception_handlers=handlers)


@app.get("/health")
async def health():
    return {"status": "ok", "service": "worker"}
