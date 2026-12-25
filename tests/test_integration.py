import asyncio
import hashlib
import os
import secrets

import asyncpg
import httpx
import pytest
from dotenv import load_dotenv
from fastapi.testclient import TestClient

from tomato.web import app, apply_schema, configure_connection

pytestmark = pytest.mark.integration


def test_dashboard_windows(monkeypatch):
    async def check():
        # One connection keeps the temporary history isolated from other tests and the worker.
        async with asyncpg.create_pool(os.environ["DATABASE_URL"], min_size=1, max_size=1,
                                       init=configure_connection) as pool:
            monkeypatch.setattr(app.state, "db", pool, raising=False)
            monkeypatch.setattr(app.state, "dashboard_demo_password", "public", raising=False)
            await pool.execute("CREATE TEMP TABLE traces (LIKE public.traces)")
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                         auth=("demo", "public")) as client:
                empty = (await client.get("/dashboard")).text
                assert "No traces yet" in empty
                assert "Server error rate<b>—" in empty and "Rejected by policy<b>—" in empty
                await pool.execute("CREATE TEMP TABLE request_usage (LIKE public.request_usage INCLUDING DEFAULTS)")
                await pool.execute("""INSERT INTO traces
                    SELECT gen_random_uuid(), now(), 1, code, n, 0, 0, false,
                           jsonb_build_object('outcome', outcome, 'provider', 'groq', 'cache', 'miss', 'fallback', false)
                    FROM (VALUES (1,401,'error'), (2,400,'blocked'), (3,400,'error'),
                                 (4,429,'limited'), (5,429,'limited'), (6,502,'error'),
                                 (7,200,'interrupted'), (8,429,'limited'), (9,400,'error'), (10,200,'ok'))
                         sample(n,code,outcome)""")
                await pool.execute("""INSERT INTO request_usage
                    (id,trace_id,team_id,key_id,model,prompt_tokens,completion_tokens,usd_inr,cost_inr,reserved)
                    SELECT latency_ms::bigint,id,1,1,'test',CASE WHEN latency_ms=5 THEN 10 ELSE 0 END,
                           0,1,0,false FROM traces WHERE latency_ms IN (5,8,9,10)""")
                mixed = (await client.get("/dashboard")).text
                assert "Server error rate<b>40.0%</b><small>4 failures" in mixed
                assert "Rejected by policy<b>50.0%</b><small>5 requests" in mixed
                await pool.execute("TRUNCATE pg_temp.traces")
                await pool.execute("""INSERT INTO traces
                    SELECT gen_random_uuid(), now() - interval '5 minutes' - n * interval '2 hours', 1, 200, n, 1, 1, false,
                    '{"outcome":"ok","provider":"groq","cache":"hit","fallback":false}'
                    FROM generate_series(1, 101) n""")
                default = (await client.get("/dashboard")).text
                assert 'value="7d" selected' in default and "Requests<b>83</b>" in default
                for window, count in [("1h", 100), ("24h", 11), ("7d", 83), ("all", 101)]:
                    html = (await client.get("/dashboard?window=" + window)).text
                    assert f'value="{window}" selected' in html and f"Requests<b>{count}</b>" in html
                    assert f"Team 1<td>{count}<td>₹{count}.000000" in html
                    assert ("No traffic" in html) == (window == "1h")
                    if window == "1h":
                        assert html.count('<td><a href="/dashboard/') == 100
                        assert "<td>1.0 ms<" in html and "<td>101.0 ms<" not in html

    asyncio.run(check())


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
                await conn.execute("""CREATE TEMP TABLE traces (at timestamptz, detail jsonb);
                    INSERT INTO traces(detail) VALUES ('{"prompt":"old","status":200}')""")
                await apply_schema(conn, " ")
                await conn.execute("""INSERT INTO traces(detail) VALUES ('{"prompt":"late","status":200}')""")
                assert await conn.fetchval("""SELECT count(*) FROM traces
                    WHERE detail = '{"status":200}'::jsonb""") == 2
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

def test_worker_restart(monkeypatch):
    import json
    from contextlib import suppress
    from uuid import uuid4

    from redis.asyncio import Redis
    from tomato import worker

    async def check():
        trace = uuid4()
        stream = f"test:{trace}"
        monkeypatch.setattr(worker, "STREAM", stream)
        event = json.dumps(dict(id=str(trace), at="2026-01-01T00:00:00Z", status=401, latency_ms=10))
        async with Redis.from_url(os.environ["REDIS_URL"], decode_responses=True, protocol=2) as redis, \
                asyncpg.create_pool(os.environ["DATABASE_URL"], min_size=1, max_size=2) as db:
            await redis.xadd(stream, {"event": event})
            await redis.xgroup_create(stream, worker.GROUP, id="0")
            await redis.xreadgroup(worker.GROUP, "crashed", {stream: ">"})
            # Simulate death after commit and before XACK. Also leave a fresh entry.
            await db.execute(worker.INSERT, event)
            other = uuid4()
            await redis.xadd(stream, {"event": event.replace(str(trace), str(other))})
            task = asyncio.create_task(worker.drain(db, redis, "restart", idle=0))
            try:
                async with asyncio.timeout(5):
                    while await redis.xlen(stream):
                        if task.done():
                            await task
                        await asyncio.sleep(.05)
                assert (await redis.xpending(stream, worker.GROUP))["pending"] == 0
                assert await db.fetchval("SELECT count(*) FROM traces WHERE id IN ($1,$2)", trace, other) == 2
            finally:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
                await redis.delete(stream)
                await db.execute("DELETE FROM traces WHERE id IN ($1,$2)", trace, other)

    asyncio.run(check())


def test_prompt_versions(monkeypatch):
    from uuid import uuid4

    load_dotenv()
    token = secrets.token_hex(32)
    monkeypatch.setenv("ADMIN_TOKEN", token)
    name = str(uuid4())
    with TestClient(app, headers={"Authorization": f"Bearer {token}"}) as client:
        for version, template in enumerate(["Hello {name}", "Hi {name}"], 1):
            response = client.post("/api/admin/prompts", json=dict(name=name, template=template))
            assert response.json() == dict(name=name, version=version, live=1)
        promote = f"/api/admin/prompts/{name}/promote/"
        assert client.post(promote+"3").status_code == 404
        assert client.post(promote+"2").json()["live"] == 2
        assert next(p for p in client.get("/api/admin/prompts").json() if p["name"] == name)["live"] == 2
        cases = [dict(variables={"name": "Tomato"}, expected="Hi Tomato")]
        data = dict(name=name, cases=cases)
        assert client.post("/api/admin/datasets", json=data).status_code == 201
        assert client.post("/api/admin/datasets", json=data).status_code == 409
        assert client.get(f"/api/admin/datasets/{name}").json() == cases
