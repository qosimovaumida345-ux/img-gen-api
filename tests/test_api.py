# language: Python 3.11+, file: tests/test_api.py
"""API surface tests. Mock provider for route behavior; web provider driven by
a mock transport for the full request path."""
from __future__ import annotations

import asyncio
import json
import os

import httpx
import pytest
from fastapi.testclient import TestClient

from app.client import GeminiWebClient
from app.config import Settings
from app.main import create_app
from app.rpc_profile import RpcProfile
from app.service import ImageService

RPC_ID = "kktxmr"
IMAGE_URL = "https://encrypted-tbn0.gstatic.com/images?q=tbn:ANdG_Test"
PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"rest-of-a-png"
APP_PAGE = "<html><script>\"SNlM0e\":\"tok_abc123\"</script></html>"


@pytest.fixture()
def mock_client() -> TestClient:
    settings = Settings()
    settings.provider = "mock"
    service = ImageService(settings)
    with TestClient(create_app(service_factory=lambda: service)) as client:
        yield client


@pytest.fixture()
def web_client(tmp_path, monkeypatch) -> TestClient:
    profile_file = tmp_path / "rpc_profile.json"
    prompt = "a lone cyberpunk alley at night"
    profile_file.write_text(
        json.dumps(
            {
                "f_req_template": json.dumps(
                    [[[RPC_ID, json.dumps([prompt, 0, None, [["__PROMPT__"]]]), None, "generic"]]],
                    ensure_ascii=False,
                ),
                "rpc_id": RPC_ID,
            }
        ),
        encoding="utf-8",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/app":
            return httpx.Response(200, text=APP_PAGE)
        if request.url.path.startswith("/_/BardChatUi/data/batchexecute"):
            payload = json.dumps([IMAGE_URL])
            chunk = json.dumps([["wrb.fr", RPC_ID, payload, None, None, None, "generic"]])
            return httpx.Response(200, text=")]}'\n\n" + chunk)
        if "gstatic.com" in str(request.url.netloc):
            return httpx.Response(200, content=PNG_BYTES)
        return httpx.Response(404, text="unexpected")

    settings = Settings()
    settings.provider = "web"
    settings.cookies_json = json.dumps(
        [{"name": "__Secure-1PSID", "value": "cookie-value", "domain": ".google.com", "path": "/"}]
    )
    settings.rpc_profile_file = str(profile_file)

    service = ImageService(settings, client_cls=lambda s: GeminiWebClient(s, transport=httpx.MockTransport(handler)))
    with TestClient(create_app(service_factory=lambda: service)) as client:
        yield client


def test_health_reports_mock_provider(mock_client: TestClient):
    response = mock_client.get("/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["provider"] == "mock"
    assert "version" in body


def test_models_lists_one_card(mock_client: TestClient):
    body = mock_client.get("/v1/models").json()
    assert body["object"] == "list"
    assert body["data"][0]["id"]


def test_mock_generation_url(mock_client: TestClient):
    response = mock_client.post("/v1/images/generations", json={"prompt": "a teapot", "n": 2})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["created"] == 2
    assert all(item["url"].startswith("/images/") for item in body["data"])
    assert all(item["b64_json"] is None for item in body["data"])

    saved = mock_client.get(body["data"][0]["url"])
    assert saved.status_code == 200
    assert saved.content.startswith(b"\x89PNG")


def test_mock_generation_b64(mock_client: TestClient):
    body = mock_client.post(
        "/v1/images/generations",
        json={"prompt": "a teapot", "response_format": "b64_json"},
    ).json()
    assert body["data"][0]["url"] is None
    assert body["data"][0]["b64_json"]


def test_empty_prompt_is_rejected(mock_client: TestClient):
    assert mock_client.post("/v1/images/generations", json={"prompt": ""}).status_code == 422


def test_n_out_of_range_is_rejected(mock_client: TestClient):
    assert mock_client.post("/v1/images/generations", json={"prompt": "x", "n": 9}).status_code == 422


def test_web_missing_profile_returns_400(tmp_path):
    settings = Settings()
    settings.provider = "web"
    settings.rpc_profile_file = str(tmp_path / "missing.json")
    service = ImageService(settings, client_cls=lambda s: GeminiWebClient(s, transport=httpx.MockTransport(lambda r: httpx.Response(200, text=APP_PAGE))))
    with TestClient(create_app(service_factory=lambda: service)) as client:
        response = client.post("/v1/images/generations", json={"prompt": "an owl"})
    assert response.status_code == 400
    assert "rpc profile" in response.json()["error"]["message"].lower()


def test_web_generation_end_to_end(web_client: TestClient):
    response = web_client.post("/v1/images/generations", json={"prompt": "a lone cyberpunk alley at night"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["provider"] == "gemini-web"
    assert body["created"] == 1
    file_response = web_client.get(body["data"][0]["url"])
    assert file_response.status_code == 200
    assert file_response.content == PNG_BYTES


def test_auth_enforcement(monkeypatch):
    monkeypatch.setenv("API_KEY", "secret-token")
    settings = Settings()
    settings.provider = "mock"
    with TestClient(create_app(service_factory=lambda: ImageService(settings))) as client:
        assert client.post("/v1/images/generations", json={"prompt": "x"}).json()["error"]["message"]
        assert client.post(
            "/v1/images/generations",
            json={"prompt": "x"},
            headers={"Authorization": "Bearer secret-token"},
        ).status_code == 200