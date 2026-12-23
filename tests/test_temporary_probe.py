import json

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tomato.config import EMBED_MODEL, LITE
from tomato.web import app as web
from tomato.temporary_probe import suffix_tag


@pytest.mark.parametrize("denied", [True, False])
def test_admin_probe(denied):
    app = FastAPI()
    app.router.routes.extend(web.router.routes)
    app.state.admin_token = "test-admin"
    app.state.gemini_api_key = "test-provider"
    calls = []

    def send(request):
        assert request.headers["authorization"] == "Bearer test-provider"
        body = json.loads(request.content)
        calls.append(body["model"])
        if body["model"] == LITE:
            return httpx.Response(200, json={"choices": [{"message": {"content": "private"}}]})
        assert body["dimensions"] == 768
        if body["model"] == EMBED_MODEL and denied:
            return httpx.Response(403, json=[{"error": {"status": "PERMISSION_DENIED",
                                                       "message": "denied test-provider"}}])
        return httpx.Response(200, json={"data": [{"embedding": [1] * 768}]})

    app.state.http = httpx.AsyncClient(transport=httpx.MockTransport(send))
    path = "/api/admin/temporary-gemini-check"
    with TestClient(app) as client:
        assert client.post(path).status_code == 401 and not calls
        tag = suffix_tag("other-ider" if denied else "other-1234", "test-admin")
        response = client.post(path, headers={"Authorization": "Bearer test-admin",
                                             "X-Suffix-Tag": tag})
        assert "test-provider" not in response.text and "private" not in response.text
        assert response.json()["suffix_match"] is denied
        results = response.json()["results"]
        assert results[0]["has_text"] and results[-1]["dimensions"] == 768
        assert calls == [LITE, EMBED_MODEL] + (["gemini-embedding-001"] if denied else [])
        if denied:
            assert results[1]["message"] == "denied [redacted]"
            assert results[1]["status"] == "PERMISSION_DENIED"
