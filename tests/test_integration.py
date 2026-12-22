import asyncio
import hashlib
import os
import secrets

import asyncpg
import pytest
from dotenv import load_dotenv
from fastapi.testclient import TestClient

from tomato.web import app, apply_schema

pytestmark = pytest.mark.integration


def test_schema():
    async def check():
        async with asyncpg.create_pool(os.environ["DATABASE_URL"], min_size=1, max_size=2) as pool:
            key = os.environ["AGENT_API_KEY"]
            async with pool.acquire() as a, pool.acquire() as b:
                await asyncio.gather(apply_schema(a, key), apply_schema(b, key))
            assert await pool.fetchval("SELECT vector_dims('[1,2]'::vector)") == 2
            # Exercise the upgrade in a temporary table without touching real budgets.
            async with pool.acquire() as conn:
                await conn.execute("CREATE TEMP TABLE teams (id serial PRIMARY KEY)")
                await conn.execute("CREATE TEMP TABLE team_keys (LIKE public.team_keys INCLUDING ALL)")
                await apply_schema(conn, " ")
                assert await conn.fetchval("SELECT count(*) FROM teams") == 0
                test_key = secrets.token_hex(32)
                await apply_schema(conn, test_key)
                assert await conn.fetchval("SELECT budget_inr FROM teams") == 100
                await conn.execute("UPDATE teams SET budget_inr = 37")
                await apply_schema(conn, secrets.token_hex(32))
                rows = await conn.fetch("""SELECT name, digest, budget_inr FROM teams
                                           JOIN team_keys ON team_id=teams.id""")
                assert len(rows) == 1
                assert tuple(rows[0]) == ("refund-agent", hashlib.sha256(test_key.encode()).digest(), 37)
                await conn.execute("DELETE FROM team_keys")
                await apply_schema(conn, test_key)
                assert not await conn.fetchval("SELECT count(*) FROM team_keys")

    load_dotenv()
    asyncio.run(check())


def test_startup_and_health(monkeypatch):
    load_dotenv()
    monkeypatch.setenv("ENABLE_EVAL_HOOKS", "true")
    monkeypatch.setenv("USD_INR", "90")
    with TestClient(app) as client:
        assert app.state.enable_eval_hooks
        assert app.state.usd_inr == "90"
        assert client.get("/health").status_code == 200
