import hmac
import re

import httpx
from fastapi import Depends, Request

from .config import EMBED_DIM, EMBED_MODEL, EMBED_PREFIX, EMBED_URL, ENDPOINTS, LITE
from .control import admin


def suffix_tag(key, token):
    return hmac.new(token.encode(), b"gemini-probe:" + key[-4:].encode(), "sha256").hexdigest()


async def probe(client, key, model):
    if model == LITE:
        url = ENDPOINTS["gemini"]
        body = {"model": model, "messages": [{"role": "user", "content": "Reply only OK."}],
                "max_tokens": 64}
    else:
        url = EMBED_URL
        body = {"model": model, "input": EMBED_PREFIX + "Where is my order?", "dimensions": EMBED_DIM}
    result = dict(model=model, http=None, status=None, message=None)
    try:
        r = await client.post(url, headers={"Authorization": f"Bearer {key}"}, json=body, timeout=12)
        result["http"] = r.status_code
        data = r.json()
        if isinstance(data, list):
            data = data[0]
        if r.is_success:
            if model == LITE:
                result["has_text"] = bool(data["choices"][0]["message"]["content"])
            else:
                result["dimensions"] = len(data["data"][0]["embedding"])
        else:
            error = data.get("error", data)
            for field in ("status", "message"):
                value = error.get(field)
                if isinstance(value, str):
                    value = value.replace(key, "[redacted]")
                    result[field] = re.sub(r"AIza[\w-]+|AQ\.[\w.-]+", "[redacted]", value)[:2500]
    except (httpx.HTTPError, ValueError, TypeError, IndexError, KeyError, AttributeError) as exc:
        result["diagnostic"] = type(exc).__name__
    return result


async def diagnostic(request: Request, _: None = Depends(admin)):
    state = request.app.state
    key = state.gemini_api_key
    tag = request.headers.get("x-suffix-tag", "")
    match = hmac.compare_digest(tag.encode(), suffix_tag(key, state.admin_token).encode())
    chat = await probe(state.http, key, LITE)
    embedding = await probe(state.http, key, EMBED_MODEL)
    results = [chat, embedding]
    if embedding["http"] == 403 or request.headers.get("x-local-403") == "yes":
        results.append(await probe(state.http, key, "gemini-embedding-001"))
    return {"suffix_match": match, "results": results}
