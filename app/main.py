# language: Python 3.11+, file: app/main.py, target: FastAPI application (uvicorn on Render + local)
"""Image generation API. Routes:

  GET  /health                    liveness + provider/profile state
  GET  /v1/models                 model list
  POST /v1/images/generations     generate images (url or b64_json)
  GET  /images/{name}             previously generated image bytes

Optional auth: set API_KEY and clients must send "Authorization: Bearer <key>".
"""
from __future__ import annotations

import os
from contextlib import asynccontextmanager
from typing import Callable

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from .client import GeminiWebClient
from .config import Settings
from .models import ErrorResponse, ImageGenerationRequest, ImageGenerationResponse, ModelList
from .service import BadRequestError, ImageService, UpstreamFailure


def create_app(service_factory: Callable[[], ImageService] | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.service = (service_factory or (lambda: ImageService(Settings())))()
        yield

    app = FastAPI(title="Gemini Web Image API", version="1.0.0", lifespan=lifespan)
    app.state.service = None

    def get_service(request: Request) -> ImageService:
        return request.app.state.service

    def require_auth(request: Request) -> None:
        settings = Settings()
        if not settings.api_key:
            return
        if request.headers.get("authorization", "") != f"Bearer {settings.api_key}":
            raise StarletteHTTPException(status_code=401, detail="missing or invalid bearer token")

    # ---- error handling ----

    @app.exception_handler(BadRequestError)
    async def _bad_request(_: Request, exc: BadRequestError) -> JSONResponse:
        return _error(400, "invalid_request", str(exc))

    @app.exception_handler(UpstreamFailure)
    async def _upstream(_: Request, exc: UpstreamFailure) -> JSONResponse:
        return _error(502, "upstream_error", str(exc))

    @app.exception_handler(RequestValidationError)
    async def _validation(_: Request, exc: RequestValidationError) -> JSONResponse:
        return _error(422, "invalid_request", str(exc.errors()[0].get("msg", "invalid body") if exc.errors() else "invalid body"))

    @app.exception_handler(StarletteHTTPException)
    async def _http(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        return _error(exc.status_code, "http_error", str(exc.detail))

    @app.exception_handler(Exception)
    async def _unhandled(_: Request, exc: Exception) -> JSONResponse:
        return _error(500, "internal_error", f"{type(exc).__name__}: {exc}")

    # ---- routes ----

    @app.get("/health", response_model=None)
    async def health(service: ImageService = Depends(get_service)) -> dict:
        return service.health()

    @app.get("/v1/models", response_model=ModelList, dependencies=[Depends(require_auth)])
    async def models(service: ImageService = Depends(get_service)) -> dict:
        return {"object": "list", "data": service.model_cards()}

    @app.post(
        "/v1/images/generations",
        response_model=ImageGenerationResponse,
        dependencies=[Depends(require_auth)],
    )
    async def generate(
        request: ImageGenerationRequest,
        service: ImageService = Depends(get_service),
    ) -> dict:
        images, provider = await service.generate(request)
        return {
            "created": len(images),
            "model": request.model or service.settings.default_model,
            "provider": provider,
            "data": [image.model_dump() for image in images],
        }

    # ---- static image serving ----
    settings = Settings()
    os.makedirs(settings.output_dir, exist_ok=True)
    app.mount("/images", StaticFiles(directory=settings.output_dir), name="images")

    return app


def _error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=status, content=ErrorResponse(error={"code": code, "message": message}).model_dump())


app = create_app()