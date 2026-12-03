# language: Python 3.11+, file: app/main.py, target: FastAPI application (uvicorn on Render + local)
"""Image generation API + password-gated Admin console.

Public / API-Key routes:
  GET  /                          Admin & testing UI
  GET  /health                    Liveness + provider/accounts summary
  GET  /v1/models                 Model list (API key required when configured)
  POST /v1/images/generations     Generate images with multi-account failover
  GET  /images/{name}             Generated image bytes

Admin routes (require ADMIN_PASSWORD login session):
  GET    /api/admin/status
  POST   /api/admin/login
  POST   /api/admin/logout
  GET    /api/admin/overview
  POST   /api/admin/settings
  POST   /api/admin/accounts
  PATCH  /api/admin/accounts/{id}
  DELETE /api/admin/accounts/{id}
  POST   /api/admin/accounts/{id}/test
  POST   /api/admin/accounts/{id}/reset
  POST   /api/admin/keys
  DELETE /api/admin/keys/{id}
"""
from __future__ import annotations

import hmac
import json
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Callable, Literal

from fastapi import Depends, FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException as StarletteHTTPException

from .client import GeminiWebClient, UpstreamError
from .config import Settings
from .db import Database
from .models import ErrorResponse, ImageGenerationRequest, ImageGenerationResponse, ModelList
from .rpc_profile import ProfileError, RpcProfile
from .service import BadRequestError, ImageService, UpstreamFailure


class AdminLoginBody(BaseModel):
    password: str = Field(min_length=1)


class GlobalSettingsBody(BaseModel):
    provider: Literal["mock", "web"] | None = None
    rpc_profile_raw: str | None = None
    sample_prompt: str = ""
    rpc_id: str | None = None


class AccountCreateBody(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    cookie: str = Field(min_length=3)
    rpc_profile_raw: str = ""
    sample_prompt: str = ""
    rpc_id: str = ""
    enabled: bool = True


class AccountUpdateBody(BaseModel):
    name: str | None = None
    cookie: str | None = None
    rpc_profile_raw: str | None = None
    sample_prompt: str = ""
    rpc_id: str | None = None
    enabled: bool | None = None


class ApiKeyCreateBody(BaseModel):
    name: str = Field(min_length=1, max_length=80)


def _mask_cookie(raw: str) -> str:
    clean = raw.strip()
    if len(clean) <= 24:
        return "***"
    return f"{clean[:14]}...{clean[-8:]} ({len(clean)} chars)"


def _validate_cookie_syntax(raw: str) -> str:
    stripped = raw.strip()
    if not stripped:
        raise BadRequestError("Cookie cannot be empty")
    if stripped.startswith("[") or stripped.startswith("{"):
        try:
            data = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise BadRequestError(f"Cookie JSON is invalid: {exc}") from exc
        entries = data.get("cookies", []) if isinstance(data, dict) else data
        if not isinstance(entries, list) or not entries:
            raise BadRequestError("Cookie JSON must be a non-empty array or storage_state")
        return stripped
    if stripped.lower().startswith("cookie:"):
        stripped = stripped[7:].strip()
    has_pair = any("=" in p and p.split("=", 1)[0].strip() for p in stripped.split(";"))
    if not has_pair:
        raise BadRequestError("Cookie header must contain at least one name=value pair")
    return stripped


def _normalize_rpc_input(raw: str, sample_prompt: str = "", rpc_id: str = "") -> str:
    text = raw.strip()
    if not text:
        return ""
    try:
        prof = RpcProfile.from_raw_input(text, sample_prompt=sample_prompt, rpc_id=rpc_id)
    except ProfileError as exc:
        raise BadRequestError(str(exc)) from exc
    return json.dumps(prof.to_dict(), ensure_ascii=False)


def create_app(service_factory: Callable[[], ImageService] | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        service = (service_factory or (lambda: ImageService(Settings())))()
        db = service.db or Database(sqlite_path=service.settings.output_dir / "app.db")
        service.db = db

        saved_provider = db.get_setting("gemini_provider")
        if saved_provider in ("mock", "web"):
            service.settings.provider = saved_provider
        saved_rpc = db.get_setting("default_rpc_profile_json")
        if saved_rpc and not service.settings.rpc_profile_json:
            service.settings.rpc_profile_json = saved_rpc
        saved_rpc_id = db.get_setting("default_rpc_id")
        if saved_rpc_id and not service.settings.default_rpc_id:
            service.settings.default_rpc_id = saved_rpc_id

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

    def _extract_admin_token(request: Request) -> str:
        return (
            request.headers.get("x-admin-token", "").strip()
            or request.cookies.get("admin_session", "").strip()
        )

    def is_admin_unlocked(request: Request, db: Database) -> bool:
        token = _extract_admin_token(request)
        return bool(token and db.verify_admin_session(token))

    def require_admin(request: Request, db: Database = Depends(get_db)) -> None:
        settings = Settings()
        if not settings.admin_password:
            raise StarletteHTTPException(
                status_code=503,
                detail="ADMIN_PASSWORD is not configured in environment variables",
            )
        if not is_admin_unlocked(request, db):
            raise StarletteHTTPException(status_code=401, detail="admin authentication required")

    def require_api_auth(request: Request, db: Database = Depends(get_db)) -> None:
        settings = Settings()
        auth_header = request.headers.get("authorization", "").strip()
        bearer = auth_header[7:].strip() if auth_header.lower().startswith("bearer ") else ""
        x_api_key = request.headers.get("x-api-key", "").strip()
        candidate = bearer or x_api_key

        has_db_keys = db.has_active_api_keys()
        auth_required = bool(settings.api_key or has_db_keys or settings.require_api_key)
        if not auth_required:
            return

        if candidate:
            if settings.api_key and hmac.compare_digest(candidate, settings.api_key):
                return
            if db.verify_api_key(candidate):
                return

        if settings.admin_password and is_admin_unlocked(request, db):
            return

        raise StarletteHTTPException(status_code=401, detail="missing or invalid API key")

    # ---- error handling ----

    @app.exception_handler(BadRequestError)
    async def _bad_request(_: Request, exc: BadRequestError) -> JSONResponse:
        return _error(400, "invalid_request", str(exc))

    @app.exception_handler(UpstreamFailure)
    async def _upstream(_: Request, exc: UpstreamFailure) -> JSONResponse:
        return _error(502, "upstream_error", str(exc))

    @app.exception_handler(RequestValidationError)
    async def _validation(_: Request, exc: RequestValidationError) -> JSONResponse:
        msg = exc.errors()[0].get("msg", "invalid body") if exc.errors() else "invalid body"
        return _error(422, "invalid_request", str(msg))

    @app.exception_handler(StarletteHTTPException)
    async def _http(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        return _error(exc.status_code, "http_error", str(exc.detail))

    @app.exception_handler(Exception)
    async def _unhandled(_: Request, exc: Exception) -> JSONResponse:
        return _error(500, "internal_error", f"{type(exc).__name__}: {exc}")

    # ---- public & API routes ----

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(Path(__file__).parent / "static" / "index.html")

    @app.get("/health", response_model=None)
    async def health(service: ImageService = Depends(get_service)) -> dict:
        return service.health()

    @app.get("/v1/models", response_model=ModelList, dependencies=[Depends(require_api_auth)])
    async def models(service: ImageService = Depends(get_service)) -> dict:
        return {"object": "list", "data": service.model_cards()}

    @app.post(
        "/v1/images/generations",
        response_model=ImageGenerationResponse,
        dependencies=[Depends(require_api_auth)],
    )
    async def generate(
        request: ImageGenerationRequest,
        service: ImageService = Depends(get_service),
        db: Database = Depends(get_db),
    ) -> dict:
        images, provider, account_name = await service.generate_with_meta(request)
        model_name = request.model or service.settings.default_model
        for img in images:
            if img.url:
                db.add_generation(
                    request.prompt,
                    provider,
                    model_name,
                    img.url,
                    account_name=account_name,
                )
        return {
            "created": len(images),
            "model": model_name,
            "provider": provider,
            "data": [image.model_dump() for image in images],
        }

    # ---- admin auth & dashboard routes ----

    @app.get("/api/admin/status", response_model=None)
    async def admin_status(request: Request, db: Database = Depends(get_db)) -> dict:
        settings = Settings()
        return {
            "admin_configured": bool(settings.admin_password),
            "unlocked": bool(settings.admin_password and is_admin_unlocked(request, db)),
            "db_backend": db.backend,
            "api_key_required": bool(settings.api_key or db.has_active_api_keys() or settings.require_api_key),
        }

    @app.post("/api/admin/login", response_model=None)
    async def admin_login(
        body: AdminLoginBody,
        response: Response,
        db: Database = Depends(get_db),
    ) -> dict:
        settings = Settings()
        if not settings.admin_password:
            raise StarletteHTTPException(
                status_code=503,
                detail="ADMIN_PASSWORD environment variable is not configured",
            )
        if not hmac.compare_digest(body.password, settings.admin_password):
            raise StarletteHTTPException(status_code=401, detail="Invalid admin password")
        token = db.create_admin_session(ttl_hours=24)
        response.set_cookie(
            key="admin_session",
            value=token,
            httponly=True,
            samesite="lax",
            max_age=86400,
        )
        return {"ok": True, "token": token}

    @app.post("/api/admin/logout", response_model=None)
    async def admin_logout(
        request: Request,
        response: Response,
        db: Database = Depends(get_db),
    ) -> dict:
        db.delete_admin_session(_extract_admin_token(request))
        response.delete_cookie("admin_session")
        return {"ok": True}

    @app.get("/api/admin/overview", response_model=None, dependencies=[Depends(require_admin)])
    async def admin_overview(
        service: ImageService = Depends(get_service),
        db: Database = Depends(get_db),
    ) -> dict:
        accounts = [
            {
                "id": a["id"],
                "name": a["name"],
                "cookie_preview": _mask_cookie(a["cookie"]),
                "has_custom_rpc": bool(a.get("rpc_profile_json")),
                "rpc_id": a.get("rpc_id", ""),
                "enabled": bool(a.get("enabled", 1)),
                "status": a.get("status", "ready"),
                "last_error": a.get("last_error", ""),
                "cooldown_until": a.get("cooldown_until", ""),
                "success_count": a.get("success_count", 0),
                "fail_count": a.get("fail_count", 0),
                "last_used_at": a.get("last_used_at", ""),
            }
            for a in db.list_accounts()
        ]
        global_rpc = ""
        try:
            prof = service.profile
            global_rpc = f"rpc_id={prof.rpc_id} (captured {prof.captured_at or 'configured'})"
        except (BadRequestError, ProfileError):
            global_rpc = ""

        return {
            "provider": service.settings.provider,
            "db_backend": db.backend,
            "global_rpc_status": global_rpc,
            "default_rpc_id": service.settings.default_rpc_id,
            "accounts": accounts,
            "api_keys": db.list_api_keys(),
            "history": db.list_generations(limit=24),
        }

    @app.post("/api/admin/settings", response_model=None, dependencies=[Depends(require_admin)])
    async def admin_save_settings(
        body: GlobalSettingsBody,
        service: ImageService = Depends(get_service),
        db: Database = Depends(get_db),
    ) -> dict:
        if body.provider in ("mock", "web"):
            db.set_setting("gemini_provider", body.provider)
            service.settings.provider = body.provider
        if body.rpc_id is not None:
            clean_id = body.rpc_id.strip()
            db.set_setting("default_rpc_id", clean_id)
            service.settings.default_rpc_id = clean_id
        if body.rpc_profile_raw is not None and body.rpc_profile_raw.strip():
            normalized = _normalize_rpc_input(
                body.rpc_profile_raw,
                sample_prompt=body.sample_prompt,
                rpc_id=(body.rpc_id or service.settings.default_rpc_id),
            )
            db.set_setting("default_rpc_profile_json", normalized)
            service.settings.rpc_profile_json = normalized
            service.invalidate_profile_cache()
        return {"ok": True, "provider": service.settings.provider}

    @app.post("/api/admin/accounts", response_model=None, dependencies=[Depends(require_admin)])
    async def admin_create_account(
        body: AccountCreateBody,
        db: Database = Depends(get_db),
    ) -> dict:
        clean_cookie = _validate_cookie_syntax(body.cookie)
        normalized_rpc = _normalize_rpc_input(
            body.rpc_profile_raw,
            sample_prompt=body.sample_prompt,
            rpc_id=body.rpc_id.strip(),
        )
        row = db.create_account(
            name=body.name.strip(),
            cookie=clean_cookie,
            rpc_profile_json=normalized_rpc,
            rpc_id=body.rpc_id.strip(),
            enabled=body.enabled,
        )
        return {"ok": True, "id": row["id"]}

    @app.patch("/api/admin/accounts/{account_id}", response_model=None, dependencies=[Depends(require_admin)])
    async def admin_update_account(
        account_id: int,
        body: AccountUpdateBody,
        db: Database = Depends(get_db),
    ) -> dict:
        existing = db.get_account(account_id)
        if existing is None:
            raise StarletteHTTPException(status_code=404, detail="Account not found")
        clean_cookie = _validate_cookie_syntax(body.cookie) if body.cookie and body.cookie.strip() else None
        normalized_rpc = None
        if body.rpc_profile_raw is not None:
            normalized_rpc = (
                _normalize_rpc_input(
                    body.rpc_profile_raw,
                    sample_prompt=body.sample_prompt,
                    rpc_id=(body.rpc_id or existing.get("rpc_id", "")),
                )
                if body.rpc_profile_raw.strip()
                else ""
            )
        db.update_account(
            account_id,
            name=body.name.strip() if body.name is not None else None,
            cookie=clean_cookie,
            rpc_profile_json=normalized_rpc,
            rpc_id=body.rpc_id.strip() if body.rpc_id is not None else None,
            enabled=body.enabled,
        )
        return {"ok": True}

    @app.delete("/api/admin/accounts/{account_id}", response_model=None, dependencies=[Depends(require_admin)])
    async def admin_delete_account(account_id: int, db: Database = Depends(get_db)) -> dict:
        if not db.delete_account(account_id):
            raise StarletteHTTPException(status_code=404, detail="Account not found")
        return {"ok": True}

    @app.post("/api/admin/accounts/{account_id}/reset", response_model=None, dependencies=[Depends(require_admin)])
    async def admin_reset_account(account_id: int, db: Database = Depends(get_db)) -> dict:
        if db.get_account(account_id) is None:
            raise StarletteHTTPException(status_code=404, detail="Account not found")
        db.reset_account_health(account_id)
        return {"ok": True}

    @app.post("/api/admin/accounts/{account_id}/test", response_model=None, dependencies=[Depends(require_admin)])
    async def admin_test_account(
        account_id: int,
        service: ImageService = Depends(get_service),
        db: Database = Depends(get_db),
    ) -> dict:
        acct = db.get_account(account_id)
        if acct is None:
            raise StarletteHTTPException(status_code=404, detail="Account not found")
        acct_settings = service.settings.for_account(
            cookie=acct["cookie"],
            rpc_profile_json=acct.get("rpc_profile_json") or "",
            rpc_id=acct.get("rpc_id") or "",
        )
        try:
            async with service._client_cls(acct_settings) as client:
                token_len = len(client._at_token or "")
            db.mark_account_success(account_id)
            return {"ok": True, "message": f"Valid! SNlM0e token acquired ({token_len} chars)."}
        except UpstreamError as exc:
            msg = str(exc)
            is_rate = exc.status == 429 or "limit" in msg.lower() or "quota" in msg.lower()
            db.mark_account_failure(account_id, msg, rate_limited=is_rate)
            return {"ok": False, "message": msg}

    @app.post("/api/admin/keys", response_model=None, dependencies=[Depends(require_admin)])
    async def admin_create_key(body: ApiKeyCreateBody, db: Database = Depends(get_db)) -> dict:
        record, raw_key = db.create_api_key(body.name.strip())
        return {"ok": True, "api_key": raw_key, "record": record}

    @app.delete("/api/admin/keys/{key_id}", response_model=None, dependencies=[Depends(require_admin)])
    async def admin_delete_key(key_id: int, db: Database = Depends(get_db)) -> dict:
        if not db.delete_api_key(key_id):
            raise StarletteHTTPException(status_code=404, detail="API key not found")
        return {"ok": True}

    # ---- static image serving ----
    settings = Settings()
    os.makedirs(settings.output_dir, exist_ok=True)
    app.mount("/images", StaticFiles(directory=settings.output_dir), name="images")

    return app


def _error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=status, content=ErrorResponse(error={"code": code, "message": message}).model_dump())


app = create_app()
