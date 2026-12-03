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
    ) -> None:
        self.settings = settings
        self.store = ImageStore(settings.output_dir)
        self._client_cls = client_cls or GeminiWebClient
        self._profile: RpcProfile | None = None

    # ---- rpc profile ---------------------------------------------------

    @property
    def profile(self) -> RpcProfile:
        if self._profile is None:
            # Render has no persistent disk, so an env-var profile wins over the file.
            if self.settings.rpc_profile_json:
                try:
                    self._profile = RpcProfile.from_dict(json.loads(self.settings.rpc_profile_json))
                except (json.JSONDecodeError, ProfileError) as exc:
                    raise BadRequestError(f"invalid GEMINI_RPC_PROFILE_JSON: {exc}") from exc
                return self._profile
            path = Path(self.settings.rpc_profile_file)
            if not path.exists():
                raise BadRequestError(
                    f"RPC profile not found at {path} and GEMINI_RPC_PROFILE_JSON is unset. "
                    "Capture it once with scripts/capture_rpc.py while signed in to "
                    "gemini.google.com (README §Capture the RPC profile), or paste the "
                    "profile JSON into the GEMINI_RPC_PROFILE_JSON environment variable."
                )
            try:
                self._profile = RpcProfile.from_file(path)
            except ProfileError as exc:
                raise BadRequestError(f"invalid RPC profile {path}: {exc}") from exc
        return self._profile

    # ---- generation ----------------------------------------------------

    async def generate(self, request: ImageGenerationRequest) -> tuple[list[GeneratedImage], str]:
        active_provider = request.provider or self.settings.provider
        if active_provider == "mock":
            provider = "mock"
            blobs = [
                render_mock_image(request.prompt, variant=i)
                for i in range(request.n)
            ]
        else:
            provider = "gemini-web"
            blobs = await self._generate_via_web(request)

        images = self._persist(blobs, request)
        return images, provider

    async def _generate_via_web(self, request: ImageGenerationRequest) -> list[bytes]:
        profile = self.profile
        if not profile.rpc_id and not self.settings.default_rpc_id:
            raise BadRequestError("rpc profile has no rpc_id and GEMINI_RPC_ID is unset")
        client = self._client_cls(self.settings)
        try:
            async with client:
                pairs = await client.generate_images(
                    prompt=request.prompt,
                    count=request.n,
                    profile_f_req_template=profile.f_req_template,
                    rpc_id=profile.rpc_id or self.settings.default_rpc_id,
                )
        except UpstreamError as exc:
            raise UpstreamFailure(str(exc)) from exc
        return [blob for blob, _ext in pairs]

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
            profile_state = "missing — capture with scripts/capture_rpc.py"
        return {
            "status": "ok",
            "provider": self.settings.provider,
            "rpc_profile": profile_state,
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