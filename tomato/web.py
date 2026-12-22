import asyncio
import hashlib
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

import asyncpg
from fastapi import FastAPI, HTTPException
from redis.asyncio import Redis
from redis.exceptions import RedisError


async def apply_schema(conn, agent_key):
    sql = Path(__file__).with_name("schema.sql").read_text()
    async with conn.transaction():
        # Overlapping deployments can race even with IF NOT EXISTS.
        await conn.execute("SELECT pg_advisory_xact_lock(hashtext('tomato.schema'))")
        await conn.execute(sql)
        if not agent_key.strip():
            logging.warning("AGENT_API_KEY missing, skipping refund-agent setup")
            return
        await conn.execute(
            """INSERT INTO teams (name, api_key_hash, budget_inr)
               VALUES ('refund-agent', $1, 100)
               ON CONFLICT (name) DO NOTHING""",
            hashlib.sha256(agent_key.encode()).digest(),
        )


@asynccontextmanager
async def lifespan(app):
    app.state.enable_eval_hooks = os.getenv("ENABLE_EVAL_HOOKS", "").lower() in {"true", "1"}
    app.state.usd_inr = os.getenv("USD_INR")
    app.state.gemini_api_key = os.getenv("GEMINI_API_KEY")
    app.state.groq_api_key = os.getenv("GROQ_API_KEY")
    app.state.admin_token = os.getenv("ADMIN_TOKEN")
    app.state.dashboard_admin_password = os.getenv("DASHBOARD_ADMIN_PASSWORD")
    app.state.dashboard_demo_password = os.getenv("DASHBOARD_DEMO_PASSWORD")
    async with asyncpg.create_pool(
        os.environ["DATABASE_URL"], min_size=1, max_size=5, timeout=10
    ) as pool:
        async with pool.acquire() as conn:
            await apply_schema(conn, os.getenv("AGENT_API_KEY", ""))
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
