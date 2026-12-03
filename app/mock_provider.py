# language: Python 3.11+, file: app/mock_provider.py, target: local placeholder renderer for deploy verification
"""Deterministic placeholder images so the deployed service can be verified
end to end (health, DB-free storage, static serving, response format) without
Google session credentials. Not a real generator."""
from __future__ import annotations

import io
import textwrap

from PIL import Image, ImageDraw, ImageFont


def render_mock_image(prompt: str, variant: int = 0, size: tuple[int, int] = (1024, 1024)) -> bytes:
    hue = (hash(prompt) + variant * 37) % 360
    color = _hsv_to_rgb(hue / 360.0, 0.65, 0.85)
    image = Image.new("RGB", size, color=color)
    draw = ImageDraw.Draw(image)
    try:
        font = ImageFont.load_default(size=28)
        small = ImageFont.load_default(size=20)
    except TypeError:  # Pillow < 10.1 has no size argument
        font = ImageFont.load_default()
        small = ImageFont.load_default()

    draw.rectangle([24, 24, size[0] - 24, size[1] - 24], outline=(255, 255, 255), width=3)
    draw.text((48, 48), "MOCK PROVIDER", fill=(255, 255, 255), font=font)
    draw.text((48, 96), f"variant {variant}", fill=(240, 240, 240), font=small)

    lines = textwrap.wrap(prompt or "(empty prompt)", width=28)[:12]
    y = 160
    for line in lines:
        draw.text((48, y), line, fill=(255, 255, 255), font=small)
        y += 34

    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def _hsv_to_rgb(h: float, s: float, v: float) -> tuple[int, int, int]:
    import colorsys

    r, g, b = colorsys.hsv_to_rgb(h, s, v)
    return int(r * 255), int(g * 255), int(b * 255)