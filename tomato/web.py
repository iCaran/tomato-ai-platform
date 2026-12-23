import asyncio
import hashlib
import json
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

import asyncpg
import httpx
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from redis.asyncio import Redis
from redis.exceptions import RedisError

from . import control, gateway, routing, tracing, dashboard, prompts
from .config import EVAL_DAILY_INR
from .deadline import Deadline
from .validation import handlers
from .temporary_probe import diagnostic


async def apply_schema(conn, agent_key):
    sql = Path(__file__).with_name("schema.sql").read_text()
    async with conn.transaction():
        # Overlapping deployments can race even with IF NOT EXISTS.
        await conn.execute("SELECT pg_advisory_xact_lock(hashtext('tomato.schema'))")
        await conn.execute(sql)
        if not agent_key.strip():
            logging.warning("AGENT_API_KEY missing, skipping refund-agent setup")
        else:
            await conn.execute(
                """INSERT INTO teams (name, api_key_hash, budget_inr)
                   VALUES ('refund-agent', $1, 100)
                   ON CONFLICT (name) DO NOTHING""",
                hashlib.sha256(agent_key.encode()).digest(),
            )
        # Move legacy keys once. A revoked refund key must stay revoked on restart.
        await conn.execute("""
            INSERT INTO team_keys (team_id, digest)
            SELECT id, api_key_hash FROM teams WHERE api_key_hash IS NOT NULL;
            UPDATE teams SET api_key_hash = NULL WHERE api_key_hash IS NOT NULL;
        """)


async def configure_connection(conn):
    await conn.set_type_codec("jsonb", schema="pg_catalog", encoder=json.dumps, decoder=json.loads)


@asynccontextmanager
async def lifespan(app):
    routing.initialize(app.state)
    app.state.enable_eval_hooks = os.getenv("ENABLE_EVAL_HOOKS", "").lower() == "true"
    app.state.eval_daily_inr = os.getenv("EVAL_DAILY_INR", EVAL_DAILY_INR)
    app.state.usd_inr = os.getenv("USD_INR")
    app.state.gemini_api_key = os.getenv("GEMINI_API_KEY")
    app.state.groq_api_key = os.getenv("GROQ_API_KEY")
    app.state.admin_token = os.getenv("ADMIN_TOKEN")
    app.state.dashboard_admin_password = os.getenv("DASHBOARD_ADMIN_PASSWORD")
    app.state.dashboard_demo_password = os.getenv("DASHBOARD_DEMO_PASSWORD")
    async with asyncpg.create_pool(
        os.environ["DATABASE_URL"], min_size=1, max_size=5, timeout=10, init=configure_connection
    ) as pool:
        async with pool.acquire() as conn:
            await apply_schema(conn, os.getenv("AGENT_API_KEY", ""))
        async with Redis.from_url(os.environ["REDIS_URL"]) as redis, httpx.AsyncClient(
            timeout=httpx.Timeout(10, read=20)
        ) as client:
            app.state.http = client
            app.state.db = pool
            app.state.redis = redis
            async with tracing.publisher(app.state, redis):
                yield


app = FastAPI(lifespan=lifespan, exception_handlers=handlers)
app.add_middleware(Deadline)
app.add_middleware(tracing.TraceRequests)
app.include_router(prompts.router)
app.include_router(dashboard.router)
app.include_router(control.router)
app.include_router(gateway.router)
app.post("/api/admin/temporary-gemini-check", include_in_schema=False)(diagnostic)


@app.get("/", response_class=HTMLResponse)
async def home():
    return """<!doctype html><html lang="en"><meta charset="utf-8">
    <meta name="viewport" content="width=device-width,initial-scale=1">
    <title>Tomato</title><style>
    body{max-width:36rem;margin:10vh auto;padding:0 1.2rem;background:#f6f6f2;color:#202e29;
    font:1.1rem/1.6 system-ui}h1{color:#b43822;letter-spacing:-.04em;margin:0}
    nav{background:white;border:1px solid #dedfd9;border-radius:12px;padding:0 1.2rem}
    a{color:#00654f;font-weight:600}small{display:block;color:#49564e}
    </style><main><h1>Tomato</h1>
    <p>Tomato gives teams one OpenAI-compatible gateway for Gemini and Groq with budgets, guardrails and request tracing.</p>
    <nav><p><a href="/dashboard">Dashboard</a>
    <small>Hosted read-only login · Username <code>demo</code> · Password <code>tomato-demo</code></small></p>
    <p><a href="https://agent-production-90d2697b.up.railway.app/">Refund agent</a></p>
    <p><a href="/health">Gateway health</a></p>
    <p><a href="https://github.com/iCaran/tomato-ai-platform">GitHub repository</a></p></nav></main></html>"""


@app.get("/health")
async def health():
    try:
        async with asyncio.timeout(5):
            await app.state.db.fetchval("SELECT 1")
            await app.state.redis.ping()
    except (OSError, asyncpg.PostgresError, asyncpg.InterfaceError, RedisError):
        raise HTTPException(503, "Dependency unavailable") from None
    return {"status": "ok", "service": "web"}
