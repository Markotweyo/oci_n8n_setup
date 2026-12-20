"""FastAPI entrypoint: wiring, CORS, middleware and exception handlers."""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections import defaultdict, deque
from typing import Deque, Dict, Optional

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.api import routes_aux, routes_free, routes_pro
from app.auth import QuotaService
from app.config import Settings, get_settings
from app.database import Database, Repos
from app.engine.export_control import ExportScreener
from app.engine.fta_origin import FTAEngine
from app.engine.gri_graph import GeminiClient, ClassificationService, LLM, LLMCallError, LLMUnavailableError
from app.engine.tariff_stacker import TariffStacker

log = logging.getLogger("trade-compliance")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


class FixedWindowLimiter:
    """Minimal in-process per-IP limiter for the free tools (swap for Redis when running >1 worker)."""

    def __init__(self, per_minute: int):
        self.per_minute = per_minute
        self.hits: Dict[str, Deque[float]] = defaultdict(deque)

    def allow(self, ip: str) -> bool:
        now = time.monotonic()
        q = self.hits[ip]
        while q and now - q[0] > 60:
            q.popleft()
        if len(q) >= self.per_minute:
            return False
        q.append(now)
        return True


def create_app(settings: Optional[Settings] = None, llm: Optional[LLM] = None) -> FastAPI:
    settings = settings or get_settings()
    db = Database(settings.database_path)
    db.init_schema()
    repos = Repos.create(db)
    llm = llm or GeminiClient(settings)

    app = FastAPI(
        title=settings.app_name, version=settings.app_version,
        description="GRI 1-6 customs classification with audit trails, stacked-duty engineering, FTA/origin validation "
                    "and EAR/ECCN screening. Free tools are deterministic; pro endpoints are metered (X-API-Key).")
    app.state.settings = settings
    app.state.repos = repos
    app.state.llm = llm
    app.state.classifier = ClassificationService(repos, llm, settings)
    app.state.screener = ExportScreener(repos, llm, settings)
    app.state.stacker = TariffStacker(repos, settings)
    app.state.fta = FTAEngine(repos, settings)
    app.state.quota = QuotaService(repos, settings)
    limiter = FixedWindowLimiter(settings.free_tools_rate_limit_per_minute)

    app.add_middleware(CORSMiddleware, allow_origins=settings.cors_origin_list, allow_credentials=False,
                       allow_methods=["*"], allow_headers=["*"], expose_headers=["X-Request-ID", "X-Process-Time-Ms"])

    @app.middleware("http")
    async def request_context(request: Request, call_next):
        rid = request.headers.get("X-Request-ID") or uuid.uuid4().hex
        start = time.perf_counter()
        if request.url.path.startswith("/v1/free") and not limiter.allow(request.client.host if request.client else "unknown"):
            return JSONResponse({"error": "rate_limited", "message": "Free tools are limited per IP; use an API key for higher limits."},
                                status_code=429, headers={"Retry-After": "60", "X-Request-ID": rid})
        response = await call_next(request)
        response.headers["X-Request-ID"] = rid
        response.headers["X-Process-Time-Ms"] = f"{(time.perf_counter() - start) * 1000:.1f}"
        return response

    # ---- exception handlers
    @app.exception_handler(RequestValidationError)
    async def _validation(_: Request, exc: RequestValidationError):
        return JSONResponse({"error": "validation_error", "details": jsonable_encoder(exc.errors(), custom_encoder={Exception: str})},
                            status_code=422)

    @app.exception_handler(StarletteHTTPException)
    async def _http(_: Request, exc: StarletteHTTPException):
        body = exc.detail if isinstance(exc.detail, dict) else {"error": "http_error", "message": exc.detail}
        return JSONResponse(body, status_code=exc.status_code, headers=getattr(exc, "headers", None))

    @app.exception_handler(LookupError)
    async def _not_found(_: Request, exc: LookupError):
        return JSONResponse({"error": "not_found", "message": str(exc.args[0]) if exc.args else "not found"}, status_code=404)

    @app.exception_handler(LLMUnavailableError)
    async def _llm_unavailable(_: Request, exc: LLMUnavailableError):
        return JSONResponse({"error": "llm_unavailable", "message": str(exc)}, status_code=503)

    @app.exception_handler(LLMCallError)
    async def _llm_failed(_: Request, exc: LLMCallError):
        return JSONResponse({"error": "llm_upstream_error", "message": str(exc)}, status_code=502)

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception):
        log.exception("Unhandled error on %s %s", request.method, request.url.path)
        return JSONResponse({"error": "internal_error", "message": "Unexpected server error"}, status_code=500)

    # ---- routes
    app.include_router(routes_free.router)
    app.include_router(routes_pro.router)
    app.include_router(routes_aux.router)

    @app.get("/health", tags=["meta"])
    async def health():
        counts = await asyncio.to_thread(repos.meta.counts)
        return {"status": "ok", "version": settings.app_version, "llm_configured": bool(getattr(llm, "configured", True)),
                "dataset_version": await asyncio.to_thread(repos.meta.get, "dataset_version"),
                "sample_data": (await asyncio.to_thread(repos.meta.get, "dataset_is_sample")) == "1", "records": counts}

    @app.get("/", include_in_schema=False)
    async def root():
        return {"name": settings.app_name, "docs": "/docs", "health": "/health"}

    return app


app = create_app()
