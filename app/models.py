# language: Python 3.11+, file: app/models.py, target: OpenAI-compatible request/response schemas
"""API contract. The request mirrors the OpenAI images endpoint enough to be a
drop-in for clients that already speak it."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class ImageGenerationRequest(BaseModel):
    prompt: str = Field(min_length=1, max_length=8000)
    n: int = Field(default=1, ge=1, le=4)
    model: str | None = Field(default=None, description="free-form label; forwarded on Gemini-web builds")
    size: str | None = Field(default=None, description="e.g. 1024x1024, 1024x1792, 1:1")
    response_format: Literal["url", "b64_json"] = "url"
    provider: Literal["mock", "web"] | None = None


class GeneratedImage(BaseModel):
    url: str | None = None
    b64_json: str | None = None
    revised_prompt: str | None = None


class ImageGenerationResponse(BaseModel):
    created: int
    model: str
    provider: str
    data: list[GeneratedImage]


class ModelCard(BaseModel):
    id: str
    object: Literal["model"] = "model"
    owned_by: str
    supported_sizes: list[str] = []


class ModelList(BaseModel):
    object: Literal["list"] = "list"
    data: list[ModelCard]


class ErrorResponse(BaseModel):
    error: dict