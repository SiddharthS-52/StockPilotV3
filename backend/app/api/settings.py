"""API configuration, read from the environment (never from code or the repository)."""
from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    database_url: str                      # the stockpilot_app role, never the owner
    auth_issuer: str                       # the identity provider's issuer (`iss`)
    auth_audience: str                     # this API's audience (`aud`)
    auth_jwks_url: str | None = None       # where the provider publishes its public keys
    invitation_ttl_days: int = 7
    storage_dir: str | None = None         # where original uploads are kept (local adapter; a cloud adapter replaces it, ADR 0002)

    @classmethod
    def from_env(cls) -> "Settings":
        missing = [k for k in ("DATABASE_URL", "AUTH_ISSUER", "AUTH_AUDIENCE") if not os.environ.get(k)]
        if missing:
            raise RuntimeError("missing environment variables: " + ", ".join(missing))
        return cls(os.environ["DATABASE_URL"], os.environ["AUTH_ISSUER"], os.environ["AUTH_AUDIENCE"],
                   os.environ.get("AUTH_JWKS_URL"), int(os.environ.get("INVITATION_TTL_DAYS", "7")), os.environ.get("STORAGE_DIR"))
