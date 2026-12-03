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
from pathlib import Path
from typing import Callable

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.exceptions import HTTPException as StarletteHTTPException

from .client import GeminiWebClient, UpstreamError
from .config import Settings
from .db import Database
from .models import ErrorResponse, ImageGenerationRequest, ImageGenerationResponse, ModelList
from .service import BadRequestError, ImageService, UpstreamFailure


class SettingsUpdate(BaseModel):
    cookie: str = ""
    provider: str = "mock"


def create_app(service_factory: Callable[[], ImageService] | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        db = Database()
        service = (service_factory or (lambda: ImageService(Settings())))()
        saved_cookie = db.get_setting("gemini_cookie")
        if saved_cookie and not service.settings.cookies_json:
            service.settings.cookies_json = saved_cookie
        saved_provider = db.get_setting("gemini_provider")
        if saved_provider in ("mock", "web"):
            service.settings.provider = saved_provider
        app.state.db = db
        app.state.service = service
        yield

    app = FastAPI(title="Gemini Web Image API", version="1.0.0", lifespan=lifespan)
    app.state.service = None
    app.state.db = None

    def get_service(request: Request) -> ImageService:
        return request.app.state.service

    def get_db(request: Request) -> Database:
        return request.app.state.db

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

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(Path(__file__).parent / "static" / "index.html")

    @app.get("/health", response_model=None)
    async def health(service: ImageService = Depends(get_service)) -> dict:
        return service.health()

    @app.get("/api/settings", response_model=None)
    async def get_settings(
        service: ImageService = Depends(get_service),
        db: Database = Depends(get_db),
    ) -> dict:
        return {
            "provider": service.settings.provider,
            "has_cookie": bool(service.settings.cookies_json or db.get_setting("gemini_cookie")),
            "db_backend": db.backend,
        }

    @app.post("/api/settings", response_model=None)
    async def update_settings(
        body: SettingsUpdate,
        service: ImageService = Depends(get_service),
        db: Database = Depends(get_db),
    ) -> dict:
        if body.cookie.strip():
            db.set_setting("gemini_cookie", body.cookie.strip())
            service.settings.cookies_json = body.cookie.strip()
        if body.provider in ("mock", "web"):
            db.set_setting("gemini_provider", body.provider)
            service.settings.provider = body.provider
        return {"ok": True, "provider": service.settings.provider}

    @app.post("/api/settings/test-cookie", response_model=None)
    async def test_cookie(service: ImageService = Depends(get_service)) -> dict:
        if not service.settings.cookies_json:
            return {"ok": False, "message": "No cookie saved yet."}
        try:
            async with GeminiWebClient(service.settings) as client:
                return {"ok": True, "message": f"Cookie valid! SNlM0e token acquired ({len(client._at_token or '')} chars)."}
        except UpstreamError as exc:
            return {"ok": False, "message": f"Cookie check failed: {exc}"}

    @app.get("/api/history", response_model=None)
    async def history(db: Database = Depends(get_db)) -> dict:
        return {"items": db.list_generations(limit=24)}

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
        db: Database = Depends(get_db),
    ) -> dict:
        images, provider = await service.generate(request)
        model_name = request.model or service.settings.default_model
        if db is not None:
            for img in images:
                if img.url:
                    db.add_generation(request.prompt, provider, model_name, img.url)
        return {
            "created": len(images),
            "model": model_name,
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