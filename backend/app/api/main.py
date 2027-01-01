"""Application factory. Dependencies (settings, token verifier) are injected so tests need no environment."""
from __future__ import annotations

import logging
import re
import time
import uuid
from datetime import datetime
from urllib.parse import urlsplit
from typing import Callable

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from ..observability import build_reporter, configure_logging, register_secrets, report_exception, set_reporter
from ..observability.context import reset as context_reset, start as context_start
from ..observability.logs import event, get_logger
from ..persistence.job_handlers import DEFAULT_HANDLERS
from ..persistence.jobs import Handler
from ..persistence.storage import ObjectStorage, storage_from_config
from .jwt_auth import HttpJwks, TokenVerifier
from .routes import router
from .settings import Settings

REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{8,64}$")
log = get_logger("api")
SECURITY_HEADERS = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer"}


def create_app(settings: Settings, verifier: TokenVerifier, storage: ObjectStorage | None = None,
               now_fn: Callable[[], datetime] | None = None, job_handlers: dict[str, Handler] | None = None) -> FastAPI:
    app = FastAPI(title="StockPilot API", docs_url=None, redoc_url=None, openapi_url=None)   # no public schema until we choose to publish one
    app.state.settings = settings
    app.state.verifier = verifier
    app.state.storage = storage or storage_from_config(settings.storage_config())
    app.state.job_handlers = DEFAULT_HANDLERS if job_handlers is None else job_handlers
    app.state.now_fn = now_fn                                          # tests pin the store's clock; None means the real one

    register_secrets(settings.database_url, settings.worker_database_url, settings.cron_secret, settings.s3_access_key_id, settings.s3_secret_access_key,
                     settings.sentry_dsn)
    for url in (settings.database_url, settings.worker_database_url):                    # the password inside a connection string, on its own
        register_secrets(urlsplit(url).password if url else None)

    @app.middleware("http")
    async def request_context(request: Request, call_next):
        incoming = request.headers.get("X-Request-Id", "")
        request_id = incoming if REQUEST_ID.match(incoming) else uuid.uuid4().hex        # a caller's id is kept only if it is a plain token
        request.state.request_id = request_id                                              # recorded in audit events and returned to the caller
        token = context_start(request_id=request_id)
        started = time.perf_counter()
        status, response = 500, None
        try:
            response = await call_next(request)
            status = response.status_code
        except Exception as exc:                                                           # unexpected: log it, report it, answer safely
            route = getattr(request.scope.get("route"), "path", None)
            event(log, logging.ERROR, "unhandled error", exc_info=(type(exc), exc, exc.__traceback__), method=request.method, route=route)
            await run_in_threadpool(report_exception, exc, method=request.method, route=route)
            response = JSONResponse({"detail": "internal error", "request_id": request_id}, status_code=500)
        finally:
            route = getattr(request.scope.get("route"), "path", None) or "unmatched"
            quiet = route in ("/health", "/ready") and status < 400
            event(log, logging.DEBUG if quiet else (logging.WARNING if status >= 500 else logging.INFO), "request", method=request.method, route=route,
                  status=status, duration_ms=round((time.perf_counter() - started) * 1000, 1),
                  **({"auth_failure": request.state.auth_failure} if getattr(request.state, "auth_failure", None) else {}))
            context_reset(token)
        response.headers["X-Request-Id"] = request_id
        for key, value in SECURITY_HEADERS.items():
            response.headers[key] = value
        return response

    app.include_router(router)
    if settings.cors_allowed_origins:                    # added last, so it is outermost: preflights are answered before anything else, errors carry the headers too
        app.add_middleware(CORSMiddleware, allow_origins=list(settings.cors_allowed_origins), allow_credentials=False, max_age=600,
                           allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
                           allow_headers=["Authorization", "Content-Type", "Idempotency-Key", "X-Tenant-Id", "X-Store-Id", "X-Request-Id"],
                           expose_headers=["X-Request-Id", "Content-Disposition"])
    return app


def create_app_from_env() -> FastAPI:
    settings = Settings.from_env()
    if not settings.auth_jwks_url:
        raise RuntimeError("AUTH_JWKS_URL is required")
    configure_logging(settings.log_level)
    set_reporter(build_reporter(settings.sentry_dsn, environment=settings.app_env, release=settings.release))
    return create_app(settings, TokenVerifier(settings.auth_issuer, settings.auth_audience, HttpJwks(settings.auth_jwks_url)))
