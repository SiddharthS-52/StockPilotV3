"""API configuration, read from the environment (never from code or the repository)."""
from __future__ import annotations

import os
from dataclasses import dataclass
from urllib.parse import urlsplit


ENVIRONMENTS = ("dev", "staging", "production")


def _is_local(origin: str) -> bool:
    return urlsplit(origin).hostname in ("localhost", "127.0.0.1", "::1")


def _is_origin(value: str, *, allow_http: bool) -> bool:
    """A browser origin is scheme://host[:port] and nothing else. A wildcard or a path would widen what the browser lets through."""
    try:
        parts = urlsplit(value)
        parts.port                                              # raises on a malformed port
    except ValueError:
        return False
    if parts.scheme not in (("http", "https") if allow_http else ("https",)) or not parts.hostname:
        return False
    return value == f"{parts.scheme}://{parts.netloc}" and "*" not in value and not parts.username
MIN_SECRET_CHARS = 16


@dataclass(frozen=True)
class Settings:
    database_url: str                      # the stockpilot_app role, never the owner
    auth_issuer: str                       # the identity provider's issuer (`iss`)
    auth_audience: str                     # this API's audience (`aud`)
    auth_jwks_url: str | None = None       # where the provider publishes its public keys
    invitation_ttl_days: int = 7
    worker_database_url: str | None = None  # the stockpilot_worker role, for the job drain endpoint
    cron_secret: str | None = None         # shared secret the platform's scheduler sends to /internal/jobs/drain
    storage_dir: str | None = None         # local adapter (development only: a serverless disk does not persist)
    app_env: str = "dev"                   # dev | staging | production; the last two refuse to start half-configured
    storage_backend: str | None = None     # local | s3
    s3_endpoint: str | None = None         # any S3-compatible service (R2, Supabase Storage, MinIO, B2, S3)
    s3_bucket: str | None = None
    s3_region: str | None = None
    s3_access_key_id: str | None = None
    s3_secret_access_key: str | None = None
    log_level: str = "INFO"                # DEBUG | INFO | WARNING | ERROR
    sentry_dsn: str | None = None          # optional error tracker (Sentry or compatible); without it the structured log is the record
    release: str | None = None             # the deployed commit, attached to error reports
    cors_allowed_origins: tuple[str, ...] = ()   # the dashboard's own origin(s), e.g. https://app.example.com; none means no cross-origin calls

    def storage_config(self) -> dict:
        return {"backend": self.storage_backend, "dir": self.storage_dir, "endpoint": self.s3_endpoint, "bucket": self.s3_bucket,
                "region": self.s3_region, "access_key": self.s3_access_key_id, "secret_key": self.s3_secret_access_key}

    def problems(self) -> list[str]:
        """What is missing for this environment. Development may run half-configured; staging and production may not."""
        if self.app_env not in ENVIRONMENTS:
            return [f"APP_ENV must be one of {', '.join(ENVIRONMENTS)}"]
        if self.log_level.upper() not in ("DEBUG", "INFO", "WARNING", "ERROR"):
            return ["LOG_LEVEL must be DEBUG, INFO, WARNING or ERROR"]
        bad = [o for o in self.cors_allowed_origins if not _is_origin(o, allow_http=self.app_env == "dev" or _is_local(o))]
        if bad:
            return [f"CORS_ALLOWED_ORIGINS must list bare origins (scheme and host, https outside localhost, no path or *): {', '.join(bad)}"]
        if self.app_env == "dev":
            return []
        issues = []
        for name, value in (("AUTH_JWKS_URL", self.auth_jwks_url), ("WORKER_DATABASE_URL", self.worker_database_url)):
            if not value:
                issues.append(f"{name} is required in {self.app_env}")
        if not self.cron_secret or len(self.cron_secret) < MIN_SECRET_CHARS:
            issues.append(f"CRON_SECRET is required in {self.app_env} and must be at least {MIN_SECRET_CHARS} characters")
        if self.storage_backend != "s3":
            issues.append(f"STORAGE_BACKEND must be s3 in {self.app_env} (a serverless function's disk does not keep uploaded originals)")
        else:
            issues += [f"{name} is required for s3 storage" for name, value in (("S3_ENDPOINT", self.s3_endpoint), ("S3_BUCKET", self.s3_bucket),
                       ("S3_ACCESS_KEY_ID", self.s3_access_key_id), ("S3_SECRET_ACCESS_KEY", self.s3_secret_access_key)) if not value]
        if self.database_url and self.worker_database_url and self.database_url == self.worker_database_url:
            issues.append("DATABASE_URL and WORKER_DATABASE_URL must be different roles")
        return issues

    @classmethod
    def from_env(cls, environ=None) -> "Settings":
        env = (environ if environ is not None else os.environ).get
        missing = [k for k in ("DATABASE_URL", "AUTH_ISSUER", "AUTH_AUDIENCE") if not env(k)]
        if missing:
            raise RuntimeError("missing environment variables: " + ", ".join(missing))
        settings = cls(env("DATABASE_URL"), env("AUTH_ISSUER"), env("AUTH_AUDIENCE"), auth_jwks_url=env("AUTH_JWKS_URL"),
                       invitation_ttl_days=int(env("INVITATION_TTL_DAYS", "7")), worker_database_url=env("WORKER_DATABASE_URL"),
                       cron_secret=env("CRON_SECRET"), storage_dir=env("STORAGE_DIR"), app_env=(env("APP_ENV") or "dev").lower(),
                       storage_backend=(env("STORAGE_BACKEND") or None), s3_endpoint=env("S3_ENDPOINT"), s3_bucket=env("S3_BUCKET"),
                       s3_region=env("S3_REGION"), s3_access_key_id=env("S3_ACCESS_KEY_ID"), s3_secret_access_key=env("S3_SECRET_ACCESS_KEY"),
                       log_level=(env("LOG_LEVEL") or "INFO").upper(), sentry_dsn=env("SENTRY_DSN") or None, release=env("VERCEL_GIT_COMMIT_SHA"),
                       cors_allowed_origins=tuple(o.strip() for o in (env("CORS_ALLOWED_ORIGINS") or "").split(",") if o.strip()))
        issues = settings.problems()
        deployed = env("VERCEL_ENV")                      # set by the platform itself: preview | production | development
        if deployed in ("preview", "production") and settings.app_env == "dev":
            issues.append("APP_ENV is required on Vercel (staging or production); it is not set, so the application would run as dev")
        if issues:
            raise RuntimeError("configuration problems: " + "; ".join(issues))
        return settings
