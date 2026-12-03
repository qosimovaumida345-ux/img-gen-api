#!/usr/bin/env python3
# language: Python 3.11+, file: scripts/dump_cookies.py
"""Print cookies from a Playwright storage_state as the env-var JSON the service
accepts (GEMINI_COOKIES_JSON). Use it after scripts/capture_rpc.py if you prefer
an env var over a file.

    python scripts/dump_cookies.py secrets/playwright_state.json
"""
import json
import sys
from pathlib import Path


def main() -> int:
    if len(sys.argv) < 2:
        print("usage: python scripts/dump_cookies.py <storage_state.json>")
        return 2
    raw = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    cookies = raw.get("cookies", raw) if isinstance(raw, dict) else raw
    trimmed = [
        {"name": c.get("name"), "value": c.get("value"), "domain": c.get("domain", ".google.com"), "path": c.get("path", "/")}
        for c in cookies
        if c.get("name") and c.get("value")
    ]
    print(json.dumps(trimmed, ensure_ascii=False))
    print(f"# {len(trimmed)} cookies", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())