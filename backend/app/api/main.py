"""Application factory. Dependencies (settings, token verifier) are injected so tests need no environment."""
from __future__ import annotations

import uuid

from fastapi import FastAPI, Request

from .jwt_auth import HttpJwks, TokenVerifier
from .routes import router
from .settings import Settings

SECURITY_HEADERS = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer"}


def create_app(settings: Settings, verifier: TokenVerifier) -> FastAPI:
    app = FastAPI(title="StockPilot API", docs_url=None, redoc_url=None, openapi_url=None)   # no public schema until we choose to publish one
    app.state.settings = settings
    app.state.verifier = verifier

    @app.middleware("http")
    async def request_context(request: Request, call_next):
        request.state.request_id = uuid.uuid4().hex                 # recorded in audit events and returned to the caller
        response = await call_next(request)
        response.headers["X-Request-Id"] = request.state.request_id
        for key, value in SECURITY_HEADERS.items():
            response.headers[key] = value
        return response

    app.include_router(router)
    return app


def create_app_from_env() -> FastAPI:
    settings = Settings.from_env()
    if not settings.auth_jwks_url:
        raise RuntimeError("AUTH_JWKS_URL is required")
    return create_app(settings, TokenVerifier(settings.auth_issuer, settings.auth_audience, HttpJwks(settings.auth_jwks_url)))
