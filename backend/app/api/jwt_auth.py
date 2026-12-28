"""Verifying identity tokens from any OpenID Connect provider (ADR 0007).

The provider only says WHO the caller is. We accept a token only if all of this holds: it is signed with
one of the provider's published keys (looked up by `kid`), by an ASYMMETRIC algorithm we allow (so the
"sign it with the public key as a shared secret" and "alg: none" attacks fail), it names the expected
issuer and audience, it has not expired and is already valid, and it has a subject. Keys embedded in a
token header are never used. Any failure is one generic 401; the reason is for logs only.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Callable, Mapping, Protocol

import httpx
import jwt
from jwt import PyJWK

ASYMMETRIC_ALGORITHMS = ("RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384")
MAX_TOKEN_CHARS = 8192


class AuthError(Exception):
    """The token cannot be accepted. `reason` is for logs, never for the caller."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class AuthUnavailable(Exception):
    """We cannot reach the provider's keys, so we can neither accept nor reject: a temporary failure."""


@dataclass(frozen=True)
class Claims:
    subject: str
    email: str | None
    email_verified: bool
    name: str | None


class KeySource(Protocol):
    def get(self, kid: str) -> PyJWK | None: ...


def _usable(jwk: dict) -> bool:
    return bool(jwk.get("kid")) and jwk.get("use", "sig") == "sig"


class StaticJwks:
    """A fixed set of public keys (tests, or a provider whose keys are configured by hand)."""

    def __init__(self, keys: list[dict]):
        self._keys = {k["kid"]: PyJWK.from_dict(k) for k in keys if _usable(k)}

    def get(self, kid: str) -> PyJWK | None:
        return self._keys.get(kid)


class HttpJwks:
    """The provider's JWKS endpoint, cached. An unknown `kid` triggers one refresh (keys rotate), but no more
    often than `min_refresh`, so garbage tokens cannot make us hammer the provider."""

    def __init__(self, url: str, *, client: httpx.Client | None = None, ttl: float = 300.0, min_refresh: float = 30.0,
                 clock: Callable[[], float] = time.monotonic):
        self._url, self._client = url, client or httpx.Client(timeout=5.0)
        self._ttl, self._min_refresh, self._clock = ttl, min_refresh, clock
        self._keys: dict[str, PyJWK] = {}
        self._fetched_at: float | None = None
        self._lock = threading.Lock()

    def _fetch(self) -> None:
        try:
            response = self._client.get(self._url)
            response.raise_for_status()
            keys = response.json()["keys"]
            self._keys = {k["kid"]: PyJWK.from_dict(k) for k in keys if _usable(k)}
        except (httpx.HTTPError, ValueError, KeyError, TypeError, jwt.PyJWTError) as exc:
            raise AuthUnavailable(f"cannot load signing keys: {type(exc).__name__}") from None
        self._fetched_at = self._clock()

    def get(self, kid: str) -> PyJWK | None:
        with self._lock:
            now = self._clock()
            if self._fetched_at is None or now - self._fetched_at > self._ttl:
                self._fetch()
            elif kid not in self._keys and now - self._fetched_at >= self._min_refresh:
                self._fetch()
            return self._keys.get(kid)


class TokenVerifier:
    def __init__(self, issuer: str, audience: str, keys: KeySource, *, leeway: float = 30.0):
        self.issuer, self.audience, self.keys, self.leeway = issuer, audience, keys, leeway

    def verify(self, token: str) -> Claims:
        if not token or len(token) > MAX_TOKEN_CHARS:
            raise AuthError("missing or oversized token")
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError:
            raise AuthError("unreadable token") from None
        algorithm, kid = header.get("alg"), header.get("kid")
        if algorithm not in ASYMMETRIC_ALGORITHMS:
            raise AuthError(f"algorithm {algorithm!r} is not allowed")
        if not isinstance(kid, str) or not kid:
            raise AuthError("token has no key id")
        key = self.keys.get(kid)                       # may raise AuthUnavailable
        if key is None:
            raise AuthError("unknown signing key")
        try:
            payload = jwt.decode(token, key.key, algorithms=[algorithm], audience=self.audience, issuer=self.issuer,
                                 leeway=self.leeway, options={"require": ["exp", "iss", "aud", "sub"]})
        except jwt.ExpiredSignatureError:
            raise AuthError("expired") from None
        except jwt.PyJWTError as exc:
            raise AuthError(type(exc).__name__) from None
        subject = payload.get("sub")
        if not isinstance(subject, str) or not subject.strip() or len(subject) > 255:
            raise AuthError("bad subject")
        email = payload.get("email")
        verified = payload.get("email_verified")
        return Claims(subject, email.strip().lower() if isinstance(email, str) and email.strip() else None,
                      verified is True or verified == "true", payload.get("name") if isinstance(payload.get("name"), str) else None)
