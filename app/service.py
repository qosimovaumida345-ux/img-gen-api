# language: Python 3.11+, file: app/service.py, target: provider-agnostic image gateway
"""Orchestration layer: translate an API request into provider calls, persist the
resulting images, and shape the response. The provider (mock vs. the real Gemini
web session) is a config switch, so callers never change."""
from __future__ import annotations

import base64
import json
import time
from pathlib import Path
from typing import Callable

from .client import GeminiWebClient, UpstreamError
from .config import Settings
from .db import Database
from .models import GeneratedImage, ImageGenerationRequest
from .mock_provider import render_mock_image
from .rpc_profile import ProfileError, RpcProfile
from .storage import ImageStore

SERVICE_VERSION = "1.0.0"


class BadRequestError(Exception):
    """Bad client/config input — mapped to HTTP 400."""


class UpstreamFailure(Exception):
    """Upstream provider failed — mapped to HTTP 502 with a safe message."""


class ImageService:
    def __init__(
        self,
        settings: Settings,
        client_cls: Callable[..., GeminiWebClient] | None = None,
        db: Database | None = None,
    ) -> None:
        self.settings = settings
        self.store = ImageStore(settings.output_dir)
        self._client_cls = client_cls or GeminiWebClient
        self.db = db
        self._profile: RpcProfile | None = None

    def invalidate_profile_cache(self) -> None:
        self._profile = None

    # ---- rpc profile ---------------------------------------------------

    def _resolve_profile(self, rpc_profile_json: str = "", rpc_id: str = "") -> RpcProfile:
        if rpc_profile_json:
            try:
                return RpcProfile.from_raw_input(rpc_profile_json, rpc_id=rpc_id)
            except ProfileError as exc:
                raise BadRequestError(f"invalid RPC profile: {exc}") from exc
        return self.profile

    def _try_resolve_profile(self, rpc_profile_json: str = "", rpc_id: str = "") -> RpcProfile | None:
        try:
            return self._resolve_profile(rpc_profile_json=rpc_profile_json, rpc_id=rpc_id)
        except (BadRequestError, ProfileError):
            return None

    @property
    def profile(self) -> RpcProfile:
        if self._profile is None:
            # DB setting / env var wins over file.
            raw_json = self.settings.rpc_profile_json
            if not raw_json and self.db is not None:
                raw_json = self.db.get_setting("default_rpc_profile_json") or ""
            if raw_json:
                try:
                    self._profile = RpcProfile.from_raw_input(raw_json, rpc_id=self.settings.default_rpc_id)
                except ProfileError as exc:
                    raise BadRequestError(f"invalid RPC profile: {exc}") from exc
                return self._profile
            path = Path(self.settings.rpc_profile_file)
            if not path.exists():
                raise BadRequestError(
                    f"RPC profile not found at {path} and no RPC profile configured in DB/env."
                )
            try:
                self._profile = RpcProfile.from_file(path)
            except ProfileError as exc:
                raise BadRequestError(f"invalid RPC profile {path}: {exc}") from exc
        return self._profile

    # ---- generation ----------------------------------------------------

    async def generate(self, request: ImageGenerationRequest) -> tuple[list[GeneratedImage], str]:
        images, provider, _account = await self.generate_with_meta(request)
        return images, provider

    async def generate_with_meta(self, request: ImageGenerationRequest) -> tuple[list[GeneratedImage], str, str]:
        active_provider = request.provider or self.settings.provider
        if active_provider == "mock":
            provider = "mock"
            account_name = "mock"
            blobs = [
                render_mock_image(request.prompt, variant=i)
                for i in range(request.n)
            ]
        else:
            provider = "gemini-web"
            blobs, account_name = await self._generate_via_web(request)

        images = self._persist(blobs, request)
        return images, provider, account_name

    async def _generate_via_web(self, request: ImageGenerationRequest) -> tuple[list[bytes], str]:
        candidates = self.db.list_failover_candidates() if self.db is not None else []
        if not candidates:
            has_cookies = bool(self.settings.cookies_json or Path(self.settings.cookies_file).exists())
            profile = self._try_resolve_profile()
            if profile is None and not has_cookies:
                # Preserve explicit 400 when neither cookies nor RPC profile exist.
                _ = self.profile
            client = self._client_cls(self.settings)
            try:
                async with client:
                    if profile is not None:
                        rpc_id = profile.rpc_id or self.settings.default_rpc_id
                        if not rpc_id:
                            raise BadRequestError("rpc profile has no rpc_id and GEMINI_RPC_ID is unset")
                        pairs = await client.generate_images(
                            prompt=request.prompt,
                            count=request.n,
                            profile_f_req_template=profile.f_req_template,
                            rpc_id=rpc_id,
                        )
                    else:
                        pairs = await client.generate_images_stream(
                            prompt=request.prompt,
                            count=request.n,
                        )
            except UpstreamError as exc:
                raise UpstreamFailure(str(exc)) from exc
            return [blob for blob, _ext in pairs], "env"

        errors: list[str] = []
        only_bad_requests = True
        for acct in candidates:
            acct_name = acct.get("name") or f"account-{acct['id']}"
            try:
                profile = self._try_resolve_profile(
                    rpc_profile_json=acct.get("rpc_profile_json") or "",
                    rpc_id=acct.get("rpc_id") or "",
                )
                effective_rpc_id = (
                    acct.get("rpc_id")
                    or (profile.rpc_id if profile else "")
                    or self.settings.default_rpc_id
                )
                acct_settings = self.settings.for_account(
                    cookie=acct["cookie"],
                    rpc_profile_json=acct.get("rpc_profile_json") or "",
                    rpc_id=effective_rpc_id,
                )
                only_bad_requests = False
                client = self._client_cls(acct_settings)
                async with client:
                    if profile is not None and effective_rpc_id:
                        pairs = await client.generate_images(
                            prompt=request.prompt,
                            count=request.n,
                            profile_f_req_template=profile.f_req_template,
                            rpc_id=effective_rpc_id,
                        )
                    else:
                        pairs = await client.generate_images_stream(
                            prompt=request.prompt,
                            count=request.n,
                        )
                if self.db is not None:
                    self.db.mark_account_success(acct["id"])
                return [blob for blob, _ext in pairs], acct_name
            except (BadRequestError, ProfileError) as exc:
                msg = str(exc)
                errors.append(f"{acct_name}: {msg}")
                if self.db is not None:
                    self.db.mark_account_failure(acct["id"], msg, rate_limited=False)
            except UpstreamError as exc:
                only_bad_requests = False
                msg = str(exc)
                low = (msg + " " + exc.body).lower()
                is_rate_limit = exc.status == 429 or any(
                    tok in low for tok in ("rate limit", "too many", "quota", "429", "resource_exhausted")
                )
                errors.append(f"{acct_name}: {msg}")
                if self.db is not None:
                    self.db.mark_account_failure(acct["id"], msg, rate_limited=is_rate_limit)

        summary = "All Gemini accounts failed: " + " | ".join(errors)
        if only_bad_requests:
            raise BadRequestError(summary)
        raise UpstreamFailure(summary)

    def _persist(self, blobs: list[bytes], request: ImageGenerationRequest) -> list[GeneratedImage]:
        images: list[GeneratedImage] = []
        for blob in blobs:
            name, _path = self.store.save(blob, ext="png")
            if request.response_format == "b64_json":
                images.append(GeneratedImage(b64_json=base64.b64encode(blob).decode("ascii")))
            else:
                images.append(GeneratedImage(url=self.store.public_url(name)))
        return images

    # ---- introspection -------------------------------------------------

    def health(self) -> dict:
        profile_state = "missing"
        try:
            profile = self.profile
            profile_state = f"loaded (rpc {profile.rpc_id or '?'}, captured {profile.captured_at or 'unknown'})"
        except (BadRequestError, ProfileError):
            profile_state = "missing — add in UI or RPC profile JSON"
        accounts = self.db.list_accounts() if self.db is not None else []
        ready_count = sum(1 for a in accounts if a.get("enabled") and a.get("status") == "ready")
        return {
            "status": "ok",
            "provider": self.settings.provider,
            "rpc_profile": profile_state,
            "accounts_total": len(accounts),
            "accounts_ready": ready_count,
            "db_backend": self.db.backend if self.db is not None else "none",
            "output_dir": str(self.settings.output_dir.resolve()),
            "uptime_seconds": round(time.monotonic() - _START_MONOTONIC, 3),
            "version": SERVICE_VERSION,
        }

    def model_cards(self) -> list[dict]:
        return [
            {
                "id": self.settings.default_model,
                "object": "model",
                "owned_by": "gemini-web",
                "supported_sizes": ["1024x1024", "1024x1792", "1792x1024", "1:1", "16:9", "9:16"],
            }
        ]


_START_MONOTONIC = time.monotonic()