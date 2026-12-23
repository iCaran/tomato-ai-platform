"""One wall-clock budget through the last response byte, including SSE."""

import asyncio
import json

from fastapi.responses import JSONResponse

from .config import REQUEST_SECONDS


class Deadline:
    def __init__(self, app):
        self.app = app
        self.pending = set()

    def release(self, task):
        self.pending.discard(task)
        if not task.cancelled():
            task.exception()

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        end = asyncio.get_running_loop().time() + REQUEST_SECONDS
        started = streaming = finished = expired = False

        async def forward(message):
            nonlocal started, streaming, finished
            if expired:
                raise asyncio.CancelledError
            if message["type"] == "http.response.start":
                started = True
                streaming = dict(message["headers"]).get(b"content-type", b"").startswith(b"text/event-stream")
            elif message["type"] == "http.response.body":
                finished = not message.get("more_body", False)
            await send(message)

        # Pool release and upstream cleanup may outlive cancellation. Never wait
        # for them to finish before telling the caller the budget ran out.
        work = asyncio.create_task(self.app(scope, receive, forward))
        self.pending.add(work)
        work.add_done_callback(self.release)
        try:
            done, _ = await asyncio.wait([work], timeout=REQUEST_SECONDS - 1)
            if done:
                return work.result()
        finally:
            expired = True
            work.cancel()

        # Reserve the last second for an error response, even on a slow socket.
        async with asyncio.timeout_at(end):
            state = scope.get("state", {})
            error = {"error": {"message": "Request deadline exceeded", "type": "server_error",
                               "param": None, "code": 504}}
            if not started:
                await JSONResponse(error, 504, headers=state.get("routing_headers"))(scope, receive, send)
            elif not finished:
                state.get("trace", {})["outcome"] = "interrupted"
                body = f"data: {json.dumps(error)}\n\ndata: [DONE]\n\n" if streaming else ""
                await send({"type": "http.response.body", "body": body.encode()})
