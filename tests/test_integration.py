import asyncio
import os

import asyncpg
import pytest
from dotenv import load_dotenv
from fastapi.testclient import TestClient

from tomato.web import app, apply_schema

pytestmark = pytest.mark.skipif(
    os.getenv("INTEGRATION") != "1", reason="Set INTEGRATION=1 to apply schema and test services"
)


def test_schema():
    async def check():
        async with asyncpg.create_pool(os.environ["DATABASE_URL"], min_size=1, max_size=2) as pool:
            await asyncio.gather(apply_schema(pool), apply_schema(pool))
            assert await pool.fetchval("SELECT vector_dims('[1,2]'::vector)") == 2
            await pool.execute("SELECT id, created_at FROM teams LIMIT 0")

    load_dotenv()
    asyncio.run(check())


def test_startup_and_health():
    load_dotenv()
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
