# language: Python 3.11+, file: app/storage.py, target: local image store + public URL mapping
"""Content-addressed image storage with a stable public URL path."""
from __future__ import annotations

import hashlib
from pathlib import Path
from uuid import uuid4


class ImageStore:
    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def save(self, blob: bytes, ext: str = "png") -> tuple[str, Path]:
        digest = hashlib.sha256(blob).hexdigest()[:16]
        name = f"{digest}-{uuid4().hex[:6]}.{ext}"
        path = self.root / name
        path.write_bytes(blob)
        return name, path

    @staticmethod
    def public_url(name: str) -> str:
        return f"/images/{name}"