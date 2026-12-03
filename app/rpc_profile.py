# language: Python 3.11+, file: app/rpc_profile.py, target: replay profile for the Gemini web batchexecute image RPC
"""Replay profile for the Gemini web batchexecute image-generation RPC.

The web RPC wire format is undocumented and rotates without notice, so the
service does not guess a payload. It replays a *captured* one:

  secrets/rpc_profile.json = {
    "f_req_template": "[[[\"kktxmr\",\"[\\\"__PROMPT__\\\"]\",null,\"generic\"]]]",
    "rpc_id": "kktxmr",
    "captured_at": "2025-01-01T00:00:00Z",
    "notes": "DevTools copy of the image POST"
  }

Capture it once with scripts/capture_rpc.py while signed in to
gemini.google.com, or by hand: DevTools -> Network -> the batchexecute POST that
returns generated image URLs -> copy its `f.req` body. See README.

The template holds the prompt as `"__PROMPT__"` (a JSON string whose *content*
was replaced). Rendering re-injects an escaped prompt and, if present,
`__COUNT__` for the requested number of images.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, unquote_plus

PLACEHOLDER_PROMPT = "__PROMPT__"
PLACEHOLDER_COUNT = "__COUNT__"


class ProfileError(RuntimeError):
    """Profile missing or malformed — caller maps this to HTTP 400."""


@dataclass(frozen=True)
class RpcProfile:
    f_req_template: str
    rpc_id: str
    captured_at: str = ""
    notes: str = ""

    def render_f_req(self, prompt: str, count: int = 1) -> str:
        rendered = self.f_req_template.replace(PLACEHOLDER_PROMPT, _json_string_body(prompt))
        return rendered.replace(PLACEHOLDER_COUNT, str(count))

    @classmethod
    def from_dict(cls, data: dict) -> "RpcProfile":
        template = data.get("f_req_template")
        if not isinstance(template, str) or PLACEHOLDER_PROMPT not in template:
            raise ProfileError("f_req_template missing or has no __PROMPT__ placeholder")
        rpc_id = data.get("rpc_id") or ""
        if not rpc_id:
            rpc_id = _extract_rpc_id(template)
        if not rpc_id:
            raise ProfileError("rpc_id missing and not derivable from f_req_template")
        return cls(
            f_req_template=template,
            rpc_id=str(rpc_id),
            captured_at=str(data.get("captured_at", "")),
            notes=str(data.get("notes", "")),
        )

    @classmethod
    def from_file(cls, path: str | Path) -> "RpcProfile":
        p = Path(path)
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise ProfileError(f"RPC profile not found: {p}") from exc
        except json.JSONDecodeError as exc:
            raise ProfileError(f"RPC profile is not valid JSON: {p} ({exc})") from exc
        if not isinstance(raw, dict):
            raise ProfileError(f"RPC profile must be a JSON object: {p}")
        return cls.from_dict(raw)

    @classmethod
    def build(
        cls,
        f_req: str,
        prompt: str,
        notes: str = "",
    ) -> "RpcProfile":
        """Derive a profile from a raw captured f.req plus the prompt it contained."""
        template = make_template(f_req, prompt)
        return cls(
            f_req_template=template,
            rpc_id=_extract_rpc_id(f_req),
            captured_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            notes=notes,
        )

    @classmethod
    def from_raw_input(cls, raw_text: str, sample_prompt: str = "", rpc_id: str = "") -> "RpcProfile":
        """Accept either a profile JSON object, a raw f.req template, or URL-encoded F12 form data."""
        text = raw_text.strip()
        if not text:
            raise ProfileError("RPC profile text is empty")
        if text.startswith("{"):
            try:
                data = json.loads(text)
            except json.JSONDecodeError as exc:
                raise ProfileError(f"RPC profile is not valid JSON: {exc}") from exc
            if not isinstance(data, dict):
                raise ProfileError("RPC profile must be a JSON object")
            if rpc_id and not data.get("rpc_id"):
                data["rpc_id"] = rpc_id
            return cls.from_dict(data)

        # Handle URL-encoded F12 Payload copy like "f.req=%5B%5B%5B...&at=..."
        if text.startswith("f.req=") or "&f.req=" in text:
            parsed = parse_qs(text, keep_blank_values=True)
            if "f.req" in parsed and parsed["f.req"]:
                text = parsed["f.req"][0]
            else:
                text = unquote_plus(text)

        if PLACEHOLDER_PROMPT in text:
            derived_id = rpc_id or _extract_rpc_id(text)
            if not derived_id:
                raise ProfileError("rpc_id missing and could not be extracted from f.req")
            return cls(
                f_req_template=text,
                rpc_id=derived_id,
                captured_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                notes="UI F12 template",
            )

        if sample_prompt.strip():
            prof = cls.build(text, sample_prompt.strip(), notes="UI F12 capture")
            if rpc_id and not prof.rpc_id:
                return cls(
                    f_req_template=prof.f_req_template,
                    rpc_id=rpc_id,
                    captured_at=prof.captured_at,
                    notes=prof.notes,
                )
            return prof

        raise ProfileError(
            "Raw f.req must contain __PROMPT__, or provide the sample prompt text you used in that F12 capture"
        )

    def to_dict(self) -> dict:
        return {
            "f_req_template": self.f_req_template,
            "rpc_id": self.rpc_id,
            "captured_at": self.captured_at,
            "notes": self.notes,
        }


def _json_string_body(value: str) -> str:
    """Escaped text for embedding inside a JSON string literal (no outer quotes)."""
    return json.dumps(value, ensure_ascii=False)[1:-1]


def make_template(f_req: str, prompt: str) -> str:
    inner = _json_string_body(prompt)
    if inner and inner in f_req:
        return f_req.replace(inner, PLACEHOLDER_PROMPT)
    quoted = json.dumps(prompt, ensure_ascii=False)[1:-1]
    if quoted and quoted in f_req:
        return f_req.replace(quoted, PLACEHOLDER_PROMPT)
    raise ProfileError("captured f.req does not contain the prompt text; check the PROMPT constant")


def _extract_rpc_id(f_req: str) -> str:
    """f.req parses as [[[rpc_id, json_payload, null, "generic"], ...]]. RPC id is [0][0][0]."""
    try:
        parsed = json.loads(f_req)
        rpc_id = parsed[0][0][0]
        return str(rpc_id)
    except (ValueError, IndexError, TypeError):
        return ""