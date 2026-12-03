#!/usr/bin/env python3
# language: Python 3.11+, file: scripts/capture_rpc.py, run once locally while signed in to gemini.google.com
"""One-time capture of the Gemini web image-generation RPC.

    pip install playwright && python -m playwright install chromium
    python scripts/capture_rpc.py

What happens:
  1. A visible Chromium opens gemini.google.com/app (reusing
     secrets/playwright_state.json if it exists, otherwise you sign in by hand).
  2. The script types CAPTURE_PROMPT and submits it.
  3. It intercepts the `batchexecute` POST that carries the prompt and writes:
       secrets/gemini_cookies.json  — session cookies for the service
       secrets/rpc_profile.json     — replay template + rpc id

Google rotates this wire format without notice. When image generation starts
failing with "rpc payload not found", re-run this script.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from urllib.parse import parse_qs

CAPTURE_PROMPT = "a single ripe strawberry on white porcelain, studio light"
BATCHEXECUTE_MARKER = "batchexecute"


def parse_f_req(post_body: str) -> str:
    fields = parse_qs(post_body)
    if "f.req" not in fields:
        raise SystemExit("captured request has no f.req field — not a batchexecute payload")
    return fields["f.req"][0]


async def capture(args: argparse.Namespace) -> int:
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        print("playwright not installed: pip install playwright && python -m playwright install chromium")
        return 2

    state = Path(args.storage_state)
    out_profile = Path(args.out)
    out_cookies = Path(args.cookies_out)
    out_profile.parent.mkdir(parents=True, exist_ok=True)
    out_cookies.parent.mkdir(parents=True, exist_ok=True)

    captured: dict[str, str] = {}

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=False)
        context = await browser.new_context(
            storage_state=str(state) if state.exists() else None,
            viewport={"width": 1280, "height": 900},
        )
        page = await context.new_page()

        def on_request(request) -> None:
            if request.method != "POST" or BATCHEXECUTE_MARKER not in request.url:
                return
            body = request.post_data or ""
            if CAPTURE_PROMPT in body and "f.req" in body:
                captured["f_req"] = parse_f_req(body)

        page.on("request", on_request)

        await page.goto("https://gemini.google.com/app", wait_until="domcontentloaded")
        print("If you are not signed in, complete the Google login in the opened window, then wait.")
        await page.wait_for_timeout(4000)

        composer = page.locator("div[contenteditable='true'], rich-textarea div[contenteditable='true']").first
        await composer.wait_for(state="visible", timeout=60_000)
        await composer.click()
        await page.keyboard.type(CAPTURE_PROMPT, delay=15)
        await page.keyboard.press("Enter")
        print(f"Submitted capture prompt. Waiting for the image RPC (up to {args.timeout}s)...")

        deadline = args.timeout
        for _ in range(deadline):
            if captured:
                break
            await page.wait_for_timeout(1000)

        await context.storage_state(path=str(state))
        cookies = (await context.cookies()) if hasattr(context, "cookies") else []
        await browser.close()

    if "f_req" not in captured:
        print("No RPC captured. Signs to check:")
        print("  - you were signed in when the prompt was submitted")
        print("  - the submitted prompt matched CAPTURE_PROMPT exactly (UI rewrite can alter it)")
        print("  - the request really was an image generation (try adding 'create an image of ...')")
        return 1

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from app.rpc_profile import ProfileError, RpcProfile

    try:
        profile = RpcProfile.build(captured["f_req"], CAPTURE_PROMPT, notes="captured by scripts/capture_rpc.py")
    except ProfileError as exc:
        print(f"capture succeeded but template build failed: {exc}")
        return 1

    out_profile.write_text(json.dumps(profile.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8")
    out_cookies.write_text(json.dumps({"cookies": cookies}, ensure_ascii=False), encoding="utf-8")
    print(f"wrote {out_profile} (rpc_id={profile.rpc_id})")
    print(f"wrote {out_cookies} ({len(cookies)} cookies)")
    print("keep secrets/ out of git — these are account credentials.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--storage-state", default="secrets/playwright_state.json")
    parser.add_argument("--out", default="secrets/rpc_profile.json")
    parser.add_argument("--cookies-out", default="secrets/gemini_cookies.json")
    parser.add_argument("--timeout", type=int, default=300, help="seconds to wait for the RPC")
    return asyncio.run(capture(parser.parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())