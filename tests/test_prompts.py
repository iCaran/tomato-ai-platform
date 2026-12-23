import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from scripts.refund_eval import CASES, TEMPLATES
from tomato import evals, prompts, web
from tomato.config import LITE, SMALL


def test_dataset_and_render():
    assert len(dict(CASES)) == len(CASES) == 20
    for msg, expected in CASES:
        for template in TEMPLATES:
            assert expected in template and prompts.render(template, {"message": msg}).endswith(msg)
    for bad in [{}, {"x": 5}, {"x": "a", "z": "b"}]:
        with pytest.raises(HTTPException):
            prompts.render("{x}", bad)


def test_comparison(monkeypatch):
    db = AsyncMock()
    for key, value in dict(db=db, admin_token="token", dashboard_admin_password="a",
                           dashboard_demo_password="b", redis=AsyncMock()).items():
        monkeypatch.setattr(web.app.state, key, value, raising=False)
    client = TestClient(web.app)
    url = "/dashboard/runs/1"
    admin = ("admin", "a")
    demo = ("demo", "b")
    assert client.post("/api/admin/runs", json={}).status_code == 401
    client.headers.update({"Authorization": "Bearer token"})
    data = dict(prompt="p", dataset="d", team_id=1)
    db.fetchrow.return_value = dict(**data, versions=["a {x}", "b {x}"],
        cases=[dict(variables={"x": "private"}, expected="yes")])
    assert client.post("/api/admin/runs", json=dict(**data, models=[LITE, LITE])).status_code == 400
    db.fetchval.return_value = 1
    assert client.post("/api/admin/runs", json=data).status_code == 202
    web.app.state.redis.xadd.assert_awaited_once()
    db.fetchrow.return_value.update(versions=[1,2], models=[LITE,SMALL], live=1, finished=True,
                                   templates=["<first> {x}", "second {x}"])
    db.fetch.return_value = [dict(version=v, model=m, num=1, answer=" yes " if v==1 else "<bad>",
        error=None, ms=42, cost=0.25, held=False) for v in [1,2] for m in [LITE,SMALL]]
    html = client.get(url, auth=admin).text
    assert "100.0%" in html and "&lt;bad&gt;" in html and "Promote v2" in html
    assert "42.0 ms" in html and "₹0.250000" in html
    assert "&lt;first&gt;" in html and "second {x}" in html
    html = client.get(url, auth=demo).text
    assert "private" not in html and "Promote" not in html and "second {x}" not in html
    assert client.post(url+"/2", auth=admin).status_code == 403
    client.headers["sec-fetch-site"] = "same-origin"
    assert client.post(url+"/2", auth=demo).status_code == 403
    db.fetchval.side_effect = ["p", 2]
    assert client.post(url+"/2", auth=admin, follow_redirects=False).status_code == 303


def test_eval_errors():
    client = AsyncMock()
    for code in [200, 429]:
        client.post.return_value = httpx.Response(code)
        answer, error, ms, trace = asyncio.run(evals.evaluate(client, "test", LITE, "text"))
        assert answer is None and error and ms >= 0
        assert client.post.call_args.kwargs["headers"]["Cache-Control"] == "no-store"


def test_worker_resumes_and_bounds_concurrency(monkeypatch):
    from unittest.mock import MagicMock
    import json

    async def check():
        pool = MagicMock()
        conn = MagicMock()
        pool.acquire.return_value.__aenter__.return_value = conn
        conn.fetchval = AsyncMock(return_value=True)
        conn.fetchrow = AsyncMock(return_value=dict(id=1, team_id=2, key_id=None,
            models=[LITE, SMALL], versions=[1,2], templates=["a{x}", "b{x}"],
            cases=json.dumps([dict(variables={"x": x}) for x in ["1","2"]])))
        conn.fetch = AsyncMock(return_value=[(LITE,1,1)])
        conn.execute = AsyncMock()
        monkeypatch.setattr(evals, "issue", AsyncMock(return_value=dict(id=5, api_key="test")))
        sleep = asyncio.sleep
        monkeypatch.setattr(evals.asyncio, "sleep", AsyncMock())
        active = set()
        seen = []
        peak = 0

        async def call(client, key, model, text):
            nonlocal peak
            assert model not in active
            active.add(model)
            peak = max(peak, len(active))
            seen.append((model, text))
            await sleep(0)
            active.remove(model)
            return "yes", None, 2, None

        monkeypatch.setattr(evals, "evaluate", call)
        assert await evals.process(pool, None)
        assert peak == 2
        assert [t for m,t in seen if m==LITE] == ["b1","b2","a2"]
        assert [t for m,t in seen if m==SMALL] == ["a1","b1","b2","a2"]
        writes = conn.execute.await_args_list
        assert sum("INSERT INTO results" in w.args[0] for w in writes) == 7
        assert "finished=true" in writes[-2].args[0] and "DELETE" in writes[-1].args[0]

    asyncio.run(check())


def test_worker_recognizes_long_delay():
    client = AsyncMock()
    client.post.return_value = httpx.Response(429, headers={"Retry-After": "864"})
    assert asyncio.run(evals.evaluate(client, "test", SMALL, "hello"))[1] == evals.QUOTA


def test_worker_deadline_records_failed_case(monkeypatch):
    async def stalled(*args, **kwargs):
        await asyncio.Event().wait()

    assert evals.REQUEST_SECONDS == 40
    monkeypatch.setattr(evals, "REQUEST_SECONDS", 0.05)
    client = AsyncMock()
    client.post.side_effect = stalled
    answer, error, ms, trace = asyncio.run(evals.evaluate(client, "test", SMALL, "hello"))
    assert answer is trace is None and error == "Gateway request timed out" and ms < 1000
    client.post.assert_awaited_once()
