# language: Python 3.11+, file: app/config.py, target: FastAPI service (local Windows + Render Docker)
"""Runtime configuration, read from the environment.

Kept dependency-free on purpose: plain os.environ so the service has no
pydantic-settings requirement and every knob has a sane default for local runs.
"""
from __future__ import annotations

import os
from pathlib import Path


def _csv(raw: str) -> list[str]:
    return [item.strip() for item in raw.split(",") if item.strip()]


class Settings:
    """Effective configuration. Construct fresh per test with monkeypatched env."""

    def __init__(self) -> None:
        self.gemini_base_url = os.getenv("GEMINI_BASE_URL", "https://gemini.google.com").rstrip("/")
        self.app_page_path = os.getenv("GEMINI_APP_PAGE_PATH", "/app")
        self.batchexecute_path = os.getenv("GEMINI_BATCHEXECUTE_PATH", "/_/BardChatUi/data/batchexecute")

        # web = real Gemini session, mock = local placeholder renderer
        self.provider = os.getenv("GEMINI_PROVIDER", "web").strip().lower()

        self.cookies_json = os.getenv("GEMINI_COOKIES_JSON", "").strip()
        self.cookies_file = os.getenv("GEMINI_COOKIES_FILE", "secrets/gemini_cookies.json")
        # RPC profile may come from a file (local) or an env var (Render — no
        # persistent disk on the free plan).
        self.rpc_profile_json = os.getenv("GEMINI_RPC_PROFILE_JSON", "").strip()
        self.rpc_profile_file = os.getenv("GEMINI_RPC_PROFILE_FILE", "secrets/rpc_profile.json")
        self.default_rpc_id = os.getenv("GEMINI_RPC_ID", "").strip()

        self.image_url_pattern = os.getenv(
            "GEMINI_IMAGE_URL_PATTERN",
            r"https?://[^\s\"'\\)\]\}]+?\.(?:png|jpg|jpeg|webp)",
        )
        self.preferred_image_hosts = _csv(os.getenv("GEMINI_PREFERRED_HOSTS", "gstatic.com,googleusercontent.com"))

        self.api_key = os.getenv("API_KEY", "").strip()
        self.output_dir = Path(os.getenv("OUTPUT_DIR", "outputs"))
        self.request_timeout = float(os.getenv("REQUEST_TIMEOUT_SECONDS", "180"))

    @property
    def default_model(self) -> str:
        return os.getenv("GEMINI_DEFAULT_MODEL", "gemini-web-image")