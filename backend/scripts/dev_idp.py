"""A stand-in identity provider for LOCAL development and tests: OpenID Connect authorization-code flow with PKCE.

It lets the whole stack (dashboard -> sign-in -> API) run on one laptop without any vendor account. It is not a
product: anyone who can reach it can sign in as any listed user, so it refuses to listen anywhere but the loopback
address, and the API in staging or production is configured with a real provider's issuer and keys instead.

What it implements, and nothing more: discovery, the public keys, `/authorize` (a page to pick a user), `/token`
(authorization_code with a PKCE S256 verifier, and refresh_token with rotation), `/logout`. It follows the rules a real
provider must follow, because the dashboard's sign-in code is tested against it: exact redirect-URI matching, single-use
short-lived codes bound to the client, redirect URI and challenge, no `plain` PKCE, refresh tokens that rotate.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import secrets
import time
from dataclasses import dataclass, field
from typing import Callable
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from jwt.algorithms import RSAAlgorithm

CODE_TTL_SECONDS = 60
REFRESH_TTL_SECONDS = 8 * 3600
LOOPBACK = ("127.0.0.1", "::1", "localhost")
DEV_KEY_ID = "dev-key-1"


@dataclass(frozen=True)
class DevUser:
    sub: str
    email: str
    name: str
    about: str = ""


DEFAULT_USERS = (
    DevUser("dev-owner", "owner@maple.test", "Olivia Owner", "owner of Maple Corner Market"),
    DevUser("dev-manager", "manager@maple.test", "Marco Manager", "manager at Maple Corner Market"),
    DevUser("dev-staff", "staff@maple.test", "Sam Staff", "staff at Maple Corner Market"),
    DevUser("dev-multi", "dana@harbour.test", "Dana Dual", "manager at Maple Corner Market and owner of Harbour Foods (two stores)"),
    DevUser("dev-nobody", "nobody@nowhere.test", "Nia Newcomer", "signed in, but belongs to no organisation yet"),
)


@dataclass
class IdpConfig:
    issuer: str
    audience: str                                      # what the API expects in `aud`
    client_id: str = "stockpilot-web"
    redirect_uris: tuple[str, ...] = ("http://localhost:5173/auth/callback",)
    post_logout_uris: tuple[str, ...] = ("http://localhost:5173/",)
    web_origins: tuple[str, ...] = ("http://localhost:5173",)   # the dashboard's origin: the browser calls /token and discovery from there
    users: tuple[DevUser, ...] = DEFAULT_USERS
    access_ttl: int = 3600
    key_path: Path | None = None                       # kept between runs so the API's cached key stays valid
    clock: Callable[[], float] = time.time             # tests move it


def load_or_create_key(path: Path | None) -> rsa.RSAPrivateKey:
    if path is not None and path.exists():
        return serialization.load_pem_private_key(path.read_bytes(), password=None)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    if path is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    return key


def s256(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")


@dataclass
class _Grant:
    sub: str
    client_id: str
    redirect_uri: str
    challenge: str
    scope: str
    expires: float
    refresh_family: str | None = None


@dataclass
class _State:
    codes: dict[str, _Grant] = field(default_factory=dict)
    refresh: dict[str, _Grant] = field(default_factory=dict)


PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Dev sign-in</title><style>
body{{font:16px system-ui,sans-serif;max-width:32rem;margin:2rem auto;padding:0 1rem;color:#1d2433}}
.warn{{background:#fff4d6;border:1px solid #e0b84a;padding:.6rem .8rem;border-radius:8px;font-size:.9rem}}
button{{display:block;width:100%;text-align:left;margin:.6rem 0;padding:.8rem 1rem;font:inherit;border:1px solid #c5ccd8;border-radius:10px;background:#fff;cursor:pointer}}
button:hover,button:focus{{border-color:#2457c5;outline:2px solid #2457c540}} small{{display:block;color:#566075}}
</style></head><body><h1>Development sign-in</h1>
<p class="warn">This is the <b>local development</b> identity provider. It is not secure and is not used in staging or production.</p>
<p>Sign in to <b>{client}</b> as:</p>{buttons}</body></html>"""


def create_idp(config: IdpConfig) -> FastAPI:
    key = load_or_create_key(config.key_path)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    jwk = {**json.loads(RSAAlgorithm.to_jwk(key.public_key())), "kid": DEV_KEY_ID, "use": "sig", "alg": "RS256"}
    users = {u.sub: u for u in config.users}
    state = _State()
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.state.idp = state
    app.add_middleware(CORSMiddleware, allow_origins=list(config.web_origins), allow_methods=["GET", "POST"], allow_headers=["Content-Type"], max_age=600)

    def access_token(sub: str) -> str:
        user, now = users[sub], int(config.clock())
        claims = {"iss": config.issuer, "aud": config.audience, "sub": sub, "email": user.email, "email_verified": True, "name": user.name,
                  "iat": now, "exp": now + config.access_ttl, "client_id": config.client_id}
        return jwt.encode(claims, pem, algorithm="RS256", headers={"kid": DEV_KEY_ID})

    def error(status: int, code: str, description: str) -> JSONResponse:
        return JSONResponse({"error": code, "error_description": description}, status_code=status, headers={"Cache-Control": "no-store"})

    def authorize_problem(q: dict) -> str | None:
        """Why this authorization request cannot be served. Problems with the client or redirect URI are shown, never redirected to."""
        if q.get("client_id") != config.client_id:
            return "unknown client_id"
        if q.get("redirect_uri") not in config.redirect_uris:
            return "redirect_uri is not registered for this client"
        if q.get("response_type") != "code":
            return "only response_type=code is supported"
        if q.get("code_challenge_method") != "S256" or not (43 <= len(q.get("code_challenge", "")) <= 128):
            return "PKCE with code_challenge_method=S256 is required"
        if not q.get("state"):
            return "state is required"
        return None

    @app.get("/.well-known/openid-configuration")
    def discovery():
        return {"issuer": config.issuer, "authorization_endpoint": f"{config.issuer}authorize", "token_endpoint": f"{config.issuer}token",
                "jwks_uri": f"{config.issuer}jwks.json", "end_session_endpoint": f"{config.issuer}logout", "response_types_supported": ["code"],
                "grant_types_supported": ["authorization_code", "refresh_token"], "code_challenge_methods_supported": ["S256"],
                "id_token_signing_alg_values_supported": ["RS256"], "subject_types_supported": ["public"]}

    @app.get("/jwks.json")
    def jwks():
        return {"keys": [jwk]}

    @app.get("/authorize")
    def authorize(request: Request):
        q = dict(request.query_params)
        problem = authorize_problem(q)
        if problem:
            return HTMLResponse(f"<h1>Cannot sign in</h1><p>{html.escape(problem)}</p>", status_code=400)
        keep = "".join(f'<input type="hidden" name="{html.escape(k)}" value="{html.escape(q.get(k, ""))}">'
                       for k in ("client_id", "redirect_uri", "response_type", "code_challenge", "code_challenge_method", "state", "scope"))
        buttons = "".join(f'<form method="post" action="/authorize">{keep}<input type="hidden" name="sub" value="{html.escape(u.sub)}">'
                          f'<button type="submit">{html.escape(u.name)}<small>{html.escape(u.email)} · {html.escape(u.about)}</small></button></form>'
                          for u in config.users)
        return HTMLResponse(PAGE.format(client=html.escape(config.client_id), buttons=buttons), headers={"Cache-Control": "no-store"})

    @app.post("/authorize")
    async def authorize_choice(request: Request):
        q = {k: v[0] for k, v in parse_qs((await request.body()).decode("utf-8", "replace")).items()}
        problem = authorize_problem(q)
        if problem or q.get("sub") not in users:
            return HTMLResponse(f"<h1>Cannot sign in</h1><p>{html.escape(problem or 'unknown user')}</p>", status_code=400)
        code = secrets.token_urlsafe(32)
        state.codes[code] = _Grant(q["sub"], q["client_id"], q["redirect_uri"], q["code_challenge"], q.get("scope", ""), config.clock() + CODE_TTL_SECONDS)
        return RedirectResponse(f"{q['redirect_uri']}?{urlencode({'code': code, 'state': q['state']})}", status_code=303, headers={"Cache-Control": "no-store"})

    def tokens(grant: _Grant) -> JSONResponse:
        refresh = secrets.token_urlsafe(32)
        state.refresh[refresh] = _Grant(grant.sub, grant.client_id, grant.redirect_uri, grant.challenge, grant.scope, config.clock() + REFRESH_TTL_SECONDS)
        return JSONResponse({"access_token": access_token(grant.sub), "token_type": "Bearer", "expires_in": config.access_ttl, "refresh_token": refresh,
                             "scope": grant.scope}, headers={"Cache-Control": "no-store"})

    @app.post("/token")
    async def token(request: Request):
        form = {k: v[0] for k, v in parse_qs((await request.body()).decode("utf-8", "replace")).items()}
        if form.get("client_id") != config.client_id:
            return error(401, "invalid_client", "unknown client_id")
        kind = form.get("grant_type")
        if kind == "authorization_code":
            grant = state.codes.pop(form.get("code", ""), None)              # popped first: a code works once, even if the rest fails
            if grant is None or grant.expires < config.clock():
                return error(400, "invalid_grant", "the code is unknown, used or expired")
            if grant.client_id != form.get("client_id") or grant.redirect_uri != form.get("redirect_uri"):
                return error(400, "invalid_grant", "the code was issued to a different client or redirect_uri")
            if not hmac.compare_digest(s256(form.get("code_verifier", "")), grant.challenge):
                return error(400, "invalid_grant", "PKCE verification failed")
            return tokens(grant)
        if kind == "refresh_token":
            grant = state.refresh.pop(form.get("refresh_token", ""), None)   # rotation: the old one stops working at once
            if grant is None or grant.expires < config.clock() or grant.client_id != form.get("client_id"):
                return error(400, "invalid_grant", "the refresh token is unknown, used or expired")
            return tokens(grant)
        return error(400, "unsupported_grant_type", "use authorization_code or refresh_token")

    @app.get("/logout")
    def logout(request: Request):
        target = request.query_params.get("post_logout_redirect_uri", "")
        if target in config.post_logout_uris:
            return RedirectResponse(target, status_code=303)
        return HTMLResponse("<h1>Signed out</h1>")

    return app


def main(argv: list[str] | None = None) -> None:
    import argparse
    import uvicorn

    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--port", type=int, default=8081)
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--audience", default="stockpilot-api")
    p.add_argument("--web-origin", default="http://localhost:5173", help="the dashboard's origin")
    p.add_argument("--key", default=str(Path(__file__).resolve().parents[1] / ".dev" / "idp-key.pem"))
    args = p.parse_args(argv)
    if args.host not in LOOPBACK:
        raise SystemExit("the development identity provider lets anyone sign in as anyone: it may only listen on the loopback address")
    issuer = f"http://localhost:{args.port}/"
    web = args.web_origin.rstrip("/")
    config = IdpConfig(issuer, args.audience, redirect_uris=(f"{web}/auth/callback",), post_logout_uris=(f"{web}/",), web_origins=(web,), key_path=Path(args.key))
    print(f"Development identity provider: {issuer}  (audience {args.audience}; dashboard {web})")
    uvicorn.run(create_idp(config), host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
