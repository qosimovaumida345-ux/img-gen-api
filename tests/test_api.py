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
def mock_client(monkeypatch, tmp_path) -> TestClient:
    monkeypatch.setenv("OUTPUT_DIR", str(tmp_path / "outputs"))
    settings = Settings()
    settings.provider = "mock"
    with TestClient(create_app(service_factory=lambda: ImageService(settings))) as client:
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

    monkeypatch.setenv("OUTPUT_DIR", str(tmp_path / "outputs"))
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


def test_web_missing_profile_returns_400(monkeypatch, tmp_path):
    monkeypatch.setenv("OUTPUT_DIR", str(tmp_path / "outputs"))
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


def test_auth_enforcement(monkeypatch, tmp_path):
    monkeypatch.setenv("OUTPUT_DIR", str(tmp_path / "outputs"))
    monkeypatch.setenv("API_KEY", "secret-token")
    settings = Settings()
    settings.provider = "mock"
    with TestClient(create_app(service_factory=lambda: ImageService(settings))) as client:
        assert client.post("/v1/images/generations", json={"prompt": "x"}).status_code == 401
        assert client.post(
            "/v1/images/generations",
            json={"prompt": "x"},
            headers={"Authorization": "Bearer secret-token"},
        ).status_code == 200


def test_admin_login_and_api_key_lifecycle(monkeypatch, tmp_path):
    monkeypatch.setenv("OUTPUT_DIR", str(tmp_path / "outputs"))
    monkeypatch.setenv("ADMIN_PASSWORD", "super-admin-pass")
    monkeypatch.setenv("REQUIRE_API_KEY", "true")
    settings = Settings()
    settings.provider = "mock"

    with TestClient(create_app(service_factory=lambda: ImageService(settings))) as client:
        # Unauthenticated API call blocked
        assert client.post("/v1/images/generations", json={"prompt": "x"}).status_code == 401
        # Admin endpoints blocked before login
        assert client.get("/api/admin/overview").status_code == 401
        # Wrong password rejected
        assert client.post("/api/admin/login", json={"password": "wrong"}).status_code == 401
        # Correct password unlocks admin session
        login_res = client.post("/api/admin/login", json={"password": "super-admin-pass"})
        assert login_res.status_code == 200
        # Create an API key
        key_res = client.post("/api/admin/keys", json={"name": "External Bot"})
        assert key_res.status_code == 200
        raw_key = key_res.json()["api_key"]
        key_id = key_res.json()["record"]["id"]
        assert raw_key.startswith("gk_")

        # Logout admin session so only API key can authorize /v1/*
        client.post("/api/admin/logout")
        assert client.post("/v1/images/generations", json={"prompt": "x"}).status_code == 401

        # Generated API key works on /v1/images/generations
        gen_res = client.post(
            "/v1/images/generations",
            json={"prompt": "a teapot"},
            headers={"Authorization": f"Bearer {raw_key}"},
        )
        assert gen_res.status_code == 200
        assert gen_res.json()["created"] == 1

        # Re-login and revoke key -> key stops working
        client.post("/api/admin/login", json={"password": "super-admin-pass"})
        assert client.delete(f"/api/admin/keys/{key_id}").status_code == 200
        client.post("/api/admin/logout")
        assert (
            client.post(
                "/v1/images/generations",
                json={"prompt": "a teapot"},
                headers={"Authorization": f"Bearer {raw_key}"},
            ).status_code
            == 401
        )


def test_multi_account_failover_on_rate_limit(monkeypatch, tmp_path):
    monkeypatch.setenv("ADMIN_PASSWORD", "pw123")
    sample_prompt = "red apple"
    raw_f_req = json.dumps([[[RPC_ID, json.dumps([sample_prompt, 0, None, [[sample_prompt]]]), None, "generic"]]])

    def handler(request: httpx.Request) -> httpx.Response:
        cookie_header = request.headers.get("cookie", "")
        if request.url.path == "/app":
            return httpx.Response(200, text=APP_PAGE)
        if request.url.path.startswith("/_/BardChatUi/data/batchexecute"):
            if "acc1" in cookie_header:
                return httpx.Response(429, text="Too Many Requests")
            payload = json.dumps([IMAGE_URL])
            chunk = json.dumps([["wrb.fr", RPC_ID, payload, None, None, None, "generic"]])
            return httpx.Response(200, text=")]}'\n\n" + chunk)
        if "gstatic.com" in str(request.url.netloc):
            return httpx.Response(200, content=PNG_BYTES)
        return httpx.Response(404, text="unexpected")

    monkeypatch.setenv("OUTPUT_DIR", str(tmp_path / "outputs"))
    settings = Settings()
    settings.provider = "web"
    settings.output_dir = tmp_path / "outputs"
    service = ImageService(settings, client_cls=lambda s: GeminiWebClient(s, transport=httpx.MockTransport(handler)))

    with TestClient(create_app(service_factory=lambda: service)) as client:
        assert client.post("/api/admin/login", json={"password": "pw123"}).status_code == 200
        # Save global raw F12 f.req + sample_prompt
        assert (
            client.post(
                "/api/admin/settings",
                json={"provider": "web", "rpc_profile_raw": raw_f_req, "sample_prompt": sample_prompt},
            ).status_code
            == 200
        )
        # Add two accounts using raw F12 Cookie header strings
        assert (
            client.post(
                "/api/admin/accounts",
                json={"name": "Account 1", "cookie": "Cookie: __Secure-1PSID=acc1; SID=s1"},
            ).status_code
            == 200
        )
        assert (
            client.post(
                "/api/admin/accounts",
                json={"name": "Account 2", "cookie": "__Secure-1PSID=acc2; SID=s2"},
            ).status_code
            == 200
        )

        # Generate image: Account 1 hits 429, automatically fails over to Account 2
        res = client.post("/v1/images/generations", json={"prompt": "cybernetic owl"})
        assert res.status_code == 200, res.text
        assert res.json()["provider"] == "gemini-web"

        overview = client.get("/api/admin/overview").json()
        by_name = {a["name"]: a for a in overview["accounts"]}
        assert by_name["Account 1"]["status"] == "rate_limited"
        assert by_name["Account 1"]["fail_count"] == 1
        assert by_name["Account 2"]["status"] == "ready"
        assert by_name["Account 2"]["success_count"] == 1


def test_stream_generate_works_with_cookie_only_no_rpc_profile(monkeypatch, tmp_path):
    monkeypatch.setenv("OUTPUT_DIR", str(tmp_path / "outputs"))
    monkeypatch.setenv("ADMIN_PASSWORD", "pw123")
    lh3_url = "https://lh3.googleusercontent.com/gg-dl/test-generated-image"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/app":
            return httpx.Response(200, text='<html>"SNlM0e":"tok1","cfb2h":"bl1","FdrFJe":"fs1"</html>')
        if "StreamGenerate" in request.url.path:
            payload = json.dumps([None, None, None, None, [[None, ["http://googleusercontent.com/image_generation_content/0"], None, None, None, None, None, None, None, None, None, None, [None, None, None, None, None, None, None, [[[[None, None, None, [None, 1, "img.png", lh3_url]]]]]]]]])
            chunk = json.dumps([["wrb.fr", None, payload]])
            return httpx.Response(200, text=")]}'\n\n" + chunk)
        if "lh3.googleusercontent.com" in str(request.url.netloc):
            return httpx.Response(200, content=PNG_BYTES)
        return httpx.Response(404, text="unexpected")

    settings = Settings()
    settings.provider = "web"
    service = ImageService(settings, client_cls=lambda s: GeminiWebClient(s, transport=httpx.MockTransport(handler)))

    with TestClient(create_app(service_factory=lambda: service)) as client:
        assert client.post("/api/admin/login", json={"password": "pw123"}).status_code == 200
        assert (
            client.post(
                "/api/admin/accounts",
                json={"name": "Cookie Only", "cookie": "__Secure-1PSID=abc; __Secure-1PSIDTS=def"},
            ).status_code
            == 200
        )
        res = client.post("/v1/images/generations", json={"prompt": "a red apple"})
        assert res.status_code == 200, res.text
        assert res.json()["provider"] == "gemini-web"
        img_res = client.get(res.json()["data"][0]["url"])
        assert img_res.status_code == 200
        assert img_res.content == PNG_BYTES