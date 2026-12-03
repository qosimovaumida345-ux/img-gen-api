# language: Python 3.11+, file: tests/test_client.py
"""Offline unit tests for the Gemini web client (mock transport, no network)."""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from app.client import GeminiWebClient, UpstreamError
from app.config import Settings
from app.rpc_profile import RpcProfile

RPC_ID = "kktxmr"
IMAGE_URL = "https://encrypted-tbn0.gstatic.com/images?q=tbn:ANdG_Test"
PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"rest-of-a-png"

APP_PAGE = (
    "<html><script>window.WIZ_global_data = {\"SNlM0e\":\"tok_abc123\"};</script></html>"
)


def batchexecute_body(f_req: str) -> str:
    payload = json.dumps([IMAGE_URL])
    chunk = json.dumps([["wrb.fr", RPC_ID, payload, None, None, None, "generic"]])
    return ")]}'\n\n" + chunk


def make_transport(*, fail_rpc: bool = False, no_urls: bool = False) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/app":
            return httpx.Response(200, text=APP_PAGE)
        if request.url.path.startswith("/_/BardChatUi/data/batchexecute"):
            if fail_rpc:
                return httpx.Response(500, text="boom")
            if no_urls:
                return httpx.Response(200, text=")]}'\n\n" + json.dumps([["wrb.fr", RPC_ID, json.dumps(["no image here"])]]))
            return httpx.Response(200, text=batchexecute_body(request.content.decode() if request.content else ""))
        if "gstatic.com" in str(request.url.netloc):
            return httpx.Response(200, content=PNG_BYTES)
        return httpx.Response(404, text="unexpected")

    return httpx.MockTransport(handler)


def make_settings(**overrides) -> Settings:
    env = {
        "GEMINI_BASE_URL": "https://gemini.google.com",
        "GEMINI_COOKIES_JSON": json.dumps(
            [{"name": "__Secure-1PSID", "value": "cookie-value", "domain": ".google.com", "path": "/"}]
        ),
    }
    for key, value in overrides.items():
        env_key = f"GEMINI_{key.upper()}" if not key.startswith("GEMINI_") else key.upper()
        env[env_key] = str(value)
    import os

    old = {k: os.environ.get(k) for k in env}
    os.environ.update(env)
    try:
        return Settings()
    finally:
        for key, value in old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def make_profile() -> RpcProfile:
    prompt = "a lone cyberpunk alley at night"
    return RpcProfile.from_dict(
        {
            "f_req_template": json.dumps(
                [[[RPC_ID, json.dumps([prompt, 0, None, [["__PROMPT__"]]]), None, "generic"]]],
                ensure_ascii=False,
            ),
            "rpc_id": RPC_ID,
        }
    )


def run(coro):
    return asyncio.run(coro)


def test_bootstrap_scrapes_snlm0e_token():
    settings = make_settings()
    client = GeminiWebClient(settings, transport=make_transport())
    run(client.start())
    try:
        assert client._at_token == "tok_abc123"
    finally:
        run(client.close())


def test_extract_image_urls_prefers_gstatic():
    settings = make_settings()
    client = GeminiWebClient(settings, transport=make_transport())
    urls = client.extract_image_urls(
        json.dumps(
            [
                "https://example.com/other.png",
                IMAGE_URL,
                "https://lh3.googleusercontent.com/second.png",
            ]
        )
    )
    # preferred image hosts come first (order preserved), extension-only URLs trail
    assert urls[0] == IMAGE_URL
    assert urls[1].startswith("https://lh3.googleusercontent.com")
    assert urls[-1] == "https://example.com/other.png"


def test_generate_images_downloads_bytes():
    settings = make_settings()
    profile = make_profile()
    client = GeminiWebClient(settings, transport=make_transport())
    run(client.start())
    try:
        images = run(client.generate_images("a lone cyberpunk alley at night", 1, profile.f_req_template, profile.rpc_id))
        assert images == [(PNG_BYTES, "png")]
    finally:
        run(client.close())


def test_generate_images_raises_when_no_urls():
    settings = make_settings()
    profile = make_profile()
    client = GeminiWebClient(settings, transport=make_transport(no_urls=True))
    run(client.start())
    try:
        with pytest.raises(UpstreamError):
            run(client.generate_images("a lone cyberpunk alley at night", 1, profile.f_req_template, profile.rpc_id))
    finally:
        run(client.close())


def test_generate_images_raises_on_upstream_500():
    settings = make_settings()
    profile = make_profile()
    client = GeminiWebClient(settings, transport=make_transport(fail_rpc=True))
    run(client.start())
    try:
        with pytest.raises(UpstreamError):
            run(client.generate_images("a lone cyberpunk alley at night", 1, profile.f_req_template, profile.rpc_id))
    finally:
        run(client.close())


def test_missing_cookies_raises_config_error(tmp_path, monkeypatch):
    monkeypatch.delenv("GEMINI_COOKIES_JSON", raising=False)
    monkeypatch.setenv("GEMINI_COOKIES_FILE", str(tmp_path / "missing.json"))
    from app.config import Settings as S

    settings = S()
    client = GeminiWebClient(settings)
    with pytest.raises(UpstreamError):
        run(client.start())


def test_bootstrap_fails_without_token():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/app":
            return httpx.Response(200, text="<html>no token here</html>")
        return httpx.Response(404)

    settings = make_settings()
    client = GeminiWebClient(settings, transport=httpx.MockTransport(handler))
    with pytest.raises(UpstreamError):
        run(client.start())


def test_bootstrap_rejects_google_signin_redirect():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "gemini.google.com":
            return httpx.Response(
                302,
                headers={"location": "https://accounts.google.com/v3/signin/identifier"},
            )
        if request.url.host == "accounts.google.com":
            return httpx.Response(200, text=APP_PAGE)
        return httpx.Response(404)

    settings = make_settings()
    client = GeminiWebClient(settings, transport=httpx.MockTransport(handler))
    with pytest.raises(UpstreamError, match="Sign-In"):
        run(client.start())


def test_parse_cookie_pairs_extracts_curl_and_rejects_missing_cookies():
    from app.client import parse_cookie_pairs

    curl_with_b = "curl --url 'https://gemini.google.com/app' \\\n -H 'accept: */*' \\\n -b '__Secure-1PSID=abc123; SID=xyz'"
    pairs = parse_cookie_pairs(curl_with_b)
    assert [(n, v) for n, v, _, _ in pairs] == [("__Secure-1PSID", "abc123"), ("SID", "xyz")]

    curl_no_cookie = "curl --url 'https://gemini.google.com/app?rpcids=I4z33b' \\\n -H 'Referer: https://gemini.google.com/'"
    with pytest.raises(UpstreamError, match="no cookies"):
        parse_cookie_pairs(curl_no_cookie)