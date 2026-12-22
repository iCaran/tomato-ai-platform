"""Local ASGI benchmark. No sockets, credentials, or production lifespan."""
import asyncio
import json
from contextlib import nullcontext
from math import ceil
from statistics import median
from time import perf_counter


import httpx
from fastapi import FastAPI

from tomato import config, gateway, routing, tracing


class Storage:
    def acquire(self):
        return nullcontext(self)

    transaction = acquire

    async def fetchrow(self, sql, *args):
        if "FOR UPDATE" in sql:
            return 1000000, 100
        return dict(id=1, key_id=1, is_eval=False, rpm=100, policy="cheapest")

    async def fetchval(self, *args):
        return 1

    async def execute(self, *args):
        return 0

    eval = execute


async def burst():
    waits = {}
    ready = asyncio.Event()

    class Reply(httpx.AsyncByteStream):
        async def __aiter__(self):
            start = perf_counter()
            await ready.wait()
            waits[self.label] = 1000 * (perf_counter() - start)
            # Charge timer overshoot and scheduling delays to the gateway.
            for word in ("hello", self.label):
                await asyncio.sleep(.025)
                waits[self.label] += 25
                chunk = {"choices": [{"delta": {"content": word}, "finish_reason": "stop" if word == self.label else None}]}
                yield f"data: {json.dumps(chunk)}\n\n".encode()
            yield b'data: {"choices":[],"usage":{"prompt_tokens":2,"completion_tokens":2}}\n\ndata: [DONE]\n\n'

    def provider(request):
        reply = Reply()
        reply.label = json.loads(request.content)["messages"][0]["content"]
        waits[reply.label] = 0
        if len(waits) == 50:
            ready.set()
        return httpx.Response(200, stream=reply)

    app = FastAPI()
    app.add_middleware(tracing.TraceRequests)
    app.include_router(gateway.router)
    state = app.state
    routing.initialize(state)
    state.db = state.redis = Storage()
    state.usd_inr = "80"
    state.gemini_api_key = state.groq_api_key = "local"
    state.traces = asyncio.Queue()

    async def chat(label):
        response = await client.post("/v1/chat/completions", headers={
            "Authorization": "Bearer local", "Cache-Control": "no-store"}, json={
            "model": config.LITE, "stream": True, "messages": [{"role": "user", "content": label}]})
        response.raise_for_status()
        frames = response.text.strip().split("\n\n")
        assert frames[-1] == "data: [DONE]"
        assert [json.loads(f[6:])["choices"][0]["delta"]["content"] for f in frames[:-1]] == ["hello", label]
        return response.headers["x-tomato-trace-id"], label

    async with asyncio.timeout(10), httpx.AsyncClient(transport=httpx.MockTransport(provider)) as state.http, \
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
        labels = dict(await asyncio.gather(*(chat(f"stream{i}") for i in range(50))))
    assert len(labels) == len(waits) == state.traces.qsize() == 50
    traces = [state.traces.get_nowait() for _ in labels]
    elapsed = [t["latency_ms"] for t in traces]
    upstream = [waits[labels[t["id"]]] for t in traces]
    return elapsed, upstream, [t - w for t, w in zip(elapsed, upstream)]


if __name__ == "__main__":
    for name, times in zip(("total", "provider wait", "gateway"), asyncio.run(burst())):
        print(f"{name} n={len(times)} p50={median(times):.2f} p95={sorted(times)[ceil(.95*len(times))-1]:.2f} ms")
