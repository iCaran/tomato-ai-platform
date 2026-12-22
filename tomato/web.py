import asyncio
import os
from contextlib import asynccontextmanager
from pathlib import Path

import asyncpg
from fastapi import FastAPI, HTTPException
from redis.asyncio import Redis
from redis.exceptions import RedisError


async def apply_schema(pool):
    sql = Path(__file__).with_name("schema.sql").read_text()
    async with pool.acquire() as conn, conn.transaction():
        # Overlapping deployments can race even with IF NOT EXISTS.
        await conn.execute("SELECT pg_advisory_xact_lock(hashtext('tomato.schema'))")
        await conn.execute(sql)


@asynccontextmanager
async def lifespan(app):
    async with asyncpg.create_pool(
        os.environ["DATABASE_URL"], min_size=1, max_size=5, timeout=10
    ) as pool:
        await apply_schema(pool)
        async with Redis.from_url(os.environ["REDIS_URL"]) as redis:
            app.state.db = pool
            app.state.redis = redis
            yield


app = FastAPI(lifespan=lifespan)


@app.get("/health")
async def health():
    try:
        async with asyncio.timeout(5):
            await app.state.db.fetchval("SELECT 1")
            await app.state.redis.ping()
    except (OSError, asyncpg.PostgresError, asyncpg.InterfaceError, RedisError):
        raise HTTPException(503, "Dependency unavailable") from None
    return {"status": "ok", "service": "web"}
