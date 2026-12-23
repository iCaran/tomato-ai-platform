"""Finish one event after the last SSE frame. Only the publisher waits on Redis."""

import asyncio
import json
import logging
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timezone
from time import perf_counter
from uuid import uuid4

from . import guards

STREAM = "tomato:traces"


async def publish(redis, queue):
    while True:
        event = await queue.get()
        try:
            async with asyncio.timeout(2):
                await redis.xadd(STREAM, {"event": json.dumps(event)})
        except Exception:
            logging.warning("Trace publish failed trace=%s", event["id"])
        finally:
            queue.task_done()


@asynccontextmanager
async def publisher(state, redis):
    state.traces = asyncio.Queue(maxsize=1024)
    task = asyncio.create_task(publish(redis, state.traces))
    try:
        yield
    finally:
        with suppress(TimeoutError):
            await asyncio.wait_for(state.traces.join(), 3)
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


def safe_route(text):
    if not isinstance(text, str) or len(text) > 4096:
        return ""
    return guards.redact_text(text).replace("\x00", "").encode("utf8", "replace").decode()[:240]


class TraceRequests:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if (scope["type"] != "http" or scope["method"] != "POST"
                or scope["path"] != "/v1/chat/completions"):
            return await self.app(scope, receive, send)
        start = perf_counter()
        trace = scope.setdefault("state", {})["trace"] = dict(
            id=str(uuid4()), at=datetime.now(timezone.utc).isoformat(), status=500,
            route=scope["path"], cache="bypass", streaming=False)
        headers = scope["state"]["routing_headers"] = {
            "x-tomato-trace-id": trace["id"], "x-tomato-cache": "miss",
            "x-tomato-fallback": "false", "x-tomato-provider": "", "x-tomato-model": ""}

        async def forward(message):
            if message["type"] == "http.response.start":
                trace["status"] = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, forward)
        except BaseException:
            trace["status"] = 500
            raise
        finally:
            trace.update(latency_ms=round((perf_counter()-start)*1000, 2),
                         provider=headers["x-tomato-provider"], model=headers["x-tomato-model"],
                         fallback=headers["x-tomato-fallback"] == "true")
            trace.setdefault("outcome", {429: "limited"}.get(trace["status"],
                             "error" if trace["status"] >= 400 else "ok"))
            try:
                scope["app"].state.traces.put_nowait(trace)
            except (AttributeError, asyncio.QueueFull):
                logging.warning("Trace queue unavailable trace=%s", trace["id"])
