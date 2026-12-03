"""Pytest environment: fixed output dir + provider defaults before app import."""
import os
import tempfile
from pathlib import Path

TEST_ROOT = Path(tempfile.gettempdir()) / "img-gen-api-test-outputs"
TEST_ROOT.mkdir(parents=True, exist_ok=True)

os.environ.setdefault("OUTPUT_DIR", str(TEST_ROOT))
os.environ.setdefault("API_KEY", "")
os.environ.setdefault("GEMINI_PROVIDER", "mock")
os.environ.setdefault("REQUEST_TIMEOUT_SECONDS", "10")