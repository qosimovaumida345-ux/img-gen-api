# language: Python 3.11+, file: app/client.py, target: reverse-engineered Gemini web client (batchexecute replay)
"""Authenticated Gemini web client.

Two-step flow, mirroring what gemini.google.com does in the browser:

1. bootstrap() — GET the app page with the session cookies and scrape the
   `SNlM0e` value. That value is the `at` parameter that authorizes RPCs.
2. generate_images() — POST a captured `f.req` payload to the batchexecute
   endpoint with `at`, parse the streamed JSON-Lines response for the RPC
   payload, pull image URLs out of it, and download each image.

Nothing here guesses a payload. The template comes from secrets/rpc_profile.json
(captured by scripts/capture_rpc.py) because the wire format is undocumented and
rotates — re-capture when Google changes it.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import httpx

from .config import Settings

PLACEHOLDER_PROMPT = "__PROMPT__"
PLACEHOLDER_COUNT = "__COUNT__"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_IMAGE_MAGIC = {
    b"\x89PNG\r\n\x1a\n": "png",
    b"\xff\xd8\xff": "jpg",
    b"RIFF": "webp",
    b"GIF87a": "gif",
    b"GIF89a": "gif",
}

# Gemini image URLs are mostly extension-less CDN links (encrypted-tbn0.gstatic.com,
# lh3.googleusercontent.com/...), so host-shape matching comes first and the
# extension-based pattern is only a fallback for direct asset URLs.
_IMAGE_HOST_RE = re.compile(
    r"https?://[a-z0-9.-]*(?:gstatic\.com|googleusercontent\.com)[^\s\"'<>\\)]+", re.IGNORECASE
)


class UpstreamError(RuntimeError):
    """Failure talking to Gemini (or parsing its response). Caller maps to 502."""

    def __init__(self, message: str, status: int | None = None, body: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.body = body[:2000]


_COOKIE_NAME_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")


def extract_cookie_string(raw: str) -> str:
    """Normalize JSON, raw Cookie header, or Copy-as-cURL input; raise UpstreamError if invalid."""
    stripped = raw.strip()
    if not stripped:
        raise UpstreamError("cookie input is empty")
    if stripped.startswith("[") or stripped.startswith("{"):
        return stripped

    # Extract -b '...' / --cookie '...' / -H 'cookie: ...' if user pasted a Copy-as-cURL snippet
    if stripped.lower().startswith("curl ") or stripped.lower().startswith("curl\n"):
        patterns = (
            r"(?:^|\s)(?:-b|--cookie)\s+'([^']+)'",
            r'(?:^|\s)(?:-b|--cookie)\s+"([^"]+)"',
            r"(?:^|\s)-H\s+'[Cc]ookie:\s*([^']+)'",
            r'(?:^|\s)-H\s+"[Cc]ookie:\s*([^"]+)"',
        )
        for pat in patterns:
            m = re.search(pat, stripped, flags=re.DOTALL)
            if m:
                stripped = m.group(1).strip()
                break
        else:
            raise UpstreamError(
                "pasted curl command contains no cookies (-b / Cookie header). "
                "Copy the 'cookie:' value from DevTools -> Network -> Headers."
            )

    if stripped.lower().startswith("cookie:"):
        stripped = stripped[7:].strip()

    if "\n" in stripped or "\r" in stripped:
        raise UpstreamError("cookie header must not contain newlines")

    return stripped


def parse_cookie_pairs(raw: str) -> list[tuple[str, str, str, str]]:
    """Return list of (name, value, domain, path) or raise UpstreamError."""
    normalized = extract_cookie_string(raw)
    if normalized.startswith("[") or normalized.startswith("{"):
        try:
            data = json.loads(normalized)
        except json.JSONDecodeError as exc:
            raise UpstreamError(f"cookie payload is not valid JSON: {exc}") from exc
        entries: Any = data.get("cookies", []) if isinstance(data, dict) else data
        if not isinstance(entries, list) or not entries:
            raise UpstreamError("cookie payload is not a non-empty cookie array")
        out: list[tuple[str, str, str, str]] = []
        for cookie in entries:
            if not isinstance(cookie, dict) or "name" not in cookie or "value" not in cookie:
                continue
            name = str(cookie["name"]).strip()
            value = str(cookie["value"]).strip()
            if not _COOKIE_NAME_RE.fullmatch(name) or "\n" in value or "\r" in value:
                raise UpstreamError(f"invalid cookie name or value for {name!r}")
            out.append((name, value, cookie.get("domain", ".google.com"), cookie.get("path", "/")))
        if not out:
            raise UpstreamError("cookie payload contained no valid cookie entries")
        return out

    pairs: list[tuple[str, str, str, str]] = []
    for part in normalized.split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        name, value = part.split("=", 1)
        name, value = name.strip(), value.strip()
        if not _COOKIE_NAME_RE.fullmatch(name):
            raise UpstreamError(
                f"invalid cookie name {name!r} — paste only the cookie header value or a curl command with -b"
            )
        if "\n" in value or "\r" in value:
            raise UpstreamError(f"cookie value for {name} contains newline characters")
        pairs.append((name, value, ".google.com", "/"))
    if not pairs:
        raise UpstreamError("cookie header had no valid name=value pairs")
    return pairs


class GeminiWebClient:
    def __init__(self, settings: Settings, transport: httpx.BaseTransport | None = None) -> None:
        self._s = settings
        self._transport = transport
        self._client: httpx.AsyncClient | None = None
        self._at_token: str | None = None
        self._bl: str = "boq_gemini-web-uiserver_20261202.17_p0"
        self._f_sid: str = ""
        self._cookie_map: dict[str, str] = {}
        self._image_re = re.compile(settings.image_url_pattern)

    # ---- lifecycle -----------------------------------------------------

    async def __aenter__(self) -> "GeminiWebClient":
        await self.start()
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.close()

    async def start(self) -> None:
        self._client = httpx.AsyncClient(
            timeout=self._s.request_timeout,
            transport=self._transport,
            follow_redirects=True,
            headers={
                "user-agent": USER_AGENT,
                "accept-language": "en-US,en;q=0.9",
                "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            },
        )
        self._load_cookies()
        await self.bootstrap()

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    # ---- session -------------------------------------------------------

    def _load_cookies(self) -> None:
        """Accept JSON cookie array, Playwright storage_state, raw F12 Cookie header, or curl."""
        raw = self._s.cookies_json
        if not raw:
            path = Path(self._s.cookies_file)
            if path.exists():
                raw = path.read_text(encoding="utf-8")
        if not raw:
            raise UpstreamError(
                "no cookies configured — paste your F12 Cookie header in the UI or set GEMINI_COOKIES_JSON"
            )

        assert self._client is not None
        for name, value, domain, path in parse_cookie_pairs(raw):
            self._cookie_map[name] = value
            self._client.cookies.set(name, value, domain=domain, path=path)

    async def bootstrap(self) -> str:
        """Scrape the `at` token (SNlM0e) that authorizes batchexecute RPCs."""
        assert self._client is not None
        response = await self._client.get(self._s.gemini_base_url + self._s.app_page_path)
        if "accounts.google.com" in str(response.url):
            raise UpstreamError(
                "redirected to Google Sign-In (accounts.google.com) — cookies are expired, incomplete, or rejected for this session",
                status=response.status_code,
                body=str(response.url),
            )
        if response.status_code != 200:
            raise UpstreamError(
                f"app page returned HTTP {response.status_code}",
                status=response.status_code,
                body=response.text,
            )
        match = re.search(r'"?SNlM0e"?\s*:\s*"([^"]+)"', response.text)
        if not match:
            raise UpstreamError(
                "SNlM0e token not found in app page — cookies are expired, revoked, or "
                "the page layout changed; re-export cookies and retry",
                status=response.status_code,
                body=response.text,
            )
        bl_match = re.search(r'"?cfb2h"?\s*:\s*"([^"]+)"', response.text)
        if bl_match:
            self._bl = bl_match.group(1)
        fs_match = re.search(r'"?FdrFJe"?\s*:\s*"([^"]+)"', response.text)
        if fs_match:
            self._f_sid = fs_match.group(1)
        self._at_token = match.group(1)
        return self._at_token

    # ---- RPC -----------------------------------------------------------

    async def _post_batchexecute(self, f_req: str) -> str:
        assert self._client is not None
        if not self._at_token:
            raise UpstreamError("client not started: call start() before making RPCs")
        response = await self._client.post(
            self._s.gemini_base_url + self._s.batchexecute_path,
            data={"f.req": f_req, "at": self._at_token},
            headers={
                "content-type": "application/x-www-form-urlencoded;charset=UTF-8",
                "referer": self._s.gemini_base_url + self._s.app_page_path,
                "x-same-domain": "1",
            },
        )
        if response.status_code != 200:
            raise UpstreamError(
                f"batchexecute returned HTTP {response.status_code}",
                status=response.status_code,
                body=response.text,
            )
        return response.text

    @staticmethod
    def _iter_chunks(text: str):
        """batchexecute answers with JSON-Lines prefixed by the XSSI guard )]}'."""
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith(")]}'"):
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                continue

    @staticmethod
    def _find_rpc_payload(text: str, rpc_id: str) -> Any:
        """Locate ["wrb.fr", rpc_id, <payload string>, ...] and return parsed payload."""
        for chunk in GeminiWebClient._iter_chunks(text):
            stack: list[Any] = [chunk]
            while stack:
                node = stack.pop()
                if not isinstance(node, list):
                    continue
                if len(node) >= 3 and node[1] == rpc_id:
                    payload = node[2]
                    if isinstance(payload, str):
                        try:
                            return json.loads(payload)
                        except json.JSONDecodeError:
                            return payload
                    return payload
                stack.extend(item for item in node if isinstance(item, list))
        raise UpstreamError("rpc payload not found in response — template likely stale", body=text)

    def extract_image_urls(self, haystack: str, limit: int | None = None) -> list[str]:
        """Extract image URLs, preferred hosts first, order preserved."""
        seen: set[str] = set()
        preferred: list[str] = []
        other: list[str] = []

        def push(url: str) -> None:
            url = url.replace("\\u003d", "=").replace("\\u0026", "&").replace("\\/", "/").rstrip("\\")
            if not url or url in seen:
                return
            seen.add(url)
            if _IMAGE_HOST_RE.fullmatch(url) or any(host in url for host in self._s.preferred_image_hosts):
                preferred.append(url)
            else:
                other.append(url)

        for match in _IMAGE_HOST_RE.finditer(haystack):
            push(match.group(0))
        for match in self._image_re.finditer(haystack):
            push(match.group(0))

        ordered = preferred + other
        return ordered[:limit] if limit else ordered

    async def download_image(self, url: str) -> tuple[bytes, str]:
        """Download image bytes; returns (bytes, extension inferred from magic bytes)."""
        assert self._client is not None
        target = url
        if "lh3.googleusercontent.com/gg-dl/" in target and "=" not in target.split("/")[-1]:
            target = target + "=s2048"

        # Exclude gemini.google.com-only cookies (OSID, COMPASS, _ga*) so googleusercontent CDN accepts redirects.
        cdn_cookies = {
            k: v
            for k, v in self._cookie_map.items()
            if k not in ("OSID", "__Secure-OSID", "COMPASS") and not k.startswith("_ga")
        }
        async with httpx.AsyncClient(
            cookies=cdn_cookies,
            follow_redirects=True,
            timeout=self._s.request_timeout,
            transport=self._transport,
            headers={"user-agent": USER_AGENT},
        ) as dl_client:
            response = await dl_client.get(target)
        if response.status_code != 200:
            raise UpstreamError(
                f"image download returned HTTP {response.status_code}",
                status=response.status_code,
                body=str(response.headers),
            )
        blob = response.content
        if not blob:
            raise UpstreamError("image download returned an empty body")
        ext = _sniff_extension(blob)
        if not ext:
            raise UpstreamError("image download is not a recognized image format", body=target)
        return blob, ext

    # ---- generation ----------------------------------------------------

    async def generate_images(
        self,
        prompt: str,
        count: int,
        profile_f_req_template: str,
        rpc_id: str,
    ) -> list[tuple[bytes, str]]:
        """Run the image RPC and download every generated image."""
        if PLACEHOLDER_PROMPT not in profile_f_req_template:
            raise UpstreamError("rpc profile template has no __PROMPT__ placeholder")
        rendered = profile_f_req_template.replace(
            PLACEHOLDER_PROMPT, _json_string_body(prompt)
        )
        rendered = rendered.replace(PLACEHOLDER_COUNT, str(count))

        text = await self._post_batchexecute(rendered)
        payload = self._find_rpc_payload(text, rpc_id or self._s.default_rpc_id)
        payload_text = json.dumps(payload, ensure_ascii=False) if isinstance(payload, (dict, list)) else str(payload)
        urls = self.extract_image_urls(payload_text, limit=count)
        if not urls:
            raise UpstreamError("no image URLs found in rpc payload", body=payload_text)

        images: list[tuple[bytes, str]] = []
        for url in urls:
            images.append(await self.download_image(url))
        return images

    async def generate_images_stream(self, prompt: str, count: int = 1) -> list[tuple[bytes, str]]:
        """Generate images directly via Gemini StreamGenerate (no RPC profile needed)."""
        assert self._client is not None
        if not self._at_token:
            raise UpstreamError("client not started: call start() before StreamGenerate")

        stream_prompt = prompt if count <= 1 else f"{prompt} (generate {count} images)"
        inner = json.dumps([[stream_prompt], None, None], ensure_ascii=False)
        f_req = json.dumps([None, inner], ensure_ascii=False)
        params: dict[str, str] = {"bl": self._bl, "_reqid": "123456", "rt": "c"}
        if self._f_sid:
            params["f.sid"] = self._f_sid

        response = await self._client.post(
            self._s.gemini_base_url + "/_/BardChatUi/data/assistant.lamda.BardFrontendService/StreamGenerate",
            params=params,
            data={"at": self._at_token, "f.req": f_req},
            headers={
                "content-type": "application/x-www-form-urlencoded;charset=UTF-8",
                "origin": self._s.gemini_base_url,
                "referer": self._s.gemini_base_url + "/",
                "x-same-domain": "1",
            },
        )
        if response.status_code != 200:
            raise UpstreamError(
                f"StreamGenerate returned HTTP {response.status_code}",
                status=response.status_code,
                body=response.text,
            )

        urls = self._extract_stream_image_urls(response.text, limit=count)
        if not urls:
            # Check for explicit error/rate-limit codes in StreamGenerate chunks
            for chunk in self._iter_chunks(response.text):
                if isinstance(chunk, list) and chunk and isinstance(chunk[0], list) and chunk[0][0] == "er":
                    err_code = chunk[0][5] if len(chunk[0]) > 5 else None
                    raise UpstreamError(
                        f"Gemini StreamGenerate error (code {err_code})",
                        status=int(err_code) if isinstance(err_code, int) else 502,
                        body=response.text,
                    )
            raise UpstreamError("Gemini returned text without generated image URLs", body=response.text)

        images: list[tuple[bytes, str]] = []
        for url in urls:
            images.append(await self.download_image(url))
        return images

    @staticmethod
    def _extract_stream_image_urls(text: str, limit: int = 1) -> list[str]:
        seen: set[str] = set()
        urls: list[str] = []
        for match in re.finditer(r"https://lh[0-9]+\.googleusercontent\.com/[^\s\"'<>\\]+", text):
            url = match.group(0).replace("\\u003d", "=").replace("\\u0026", "&").replace("\\/", "/").rstrip("\\")
            if url not in seen:
                seen.add(url)
                urls.append(url)
                if len(urls) >= limit:
                    break
        return urls


def _json_string_body(value: str) -> str:
    """Escaped text for embedding inside a JSON string literal (no outer quotes)."""
    return json.dumps(value, ensure_ascii=False)[1:-1]


def _sniff_extension(blob: bytes) -> str:
    for magic, ext in _IMAGE_MAGIC.items():
        if blob.startswith(magic):
            return ext
    return ""