"""Error tracking: every unexpected failure is reported with its tenant and request, to a tracker if one is configured.

`SentryReporter` speaks Sentry's envelope protocol over plain HTTP (also understood by GlitchTip and other compatible trackers), so no SDK
is bundled. Reporting is best-effort: it has a short timeout, is rate limited, and can never raise into the code that failed.
"""
from __future__ import annotations

import json
import logging
import os
import time
import traceback
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from typing import Protocol
from urllib.parse import urlsplit

from . import context
from .redaction import scrub

log = logging.getLogger("stockpilot.errors")
TAG_FIELDS = ("tenant_id", "request_id", "store_id", "job_id", "job_kind", "origin_request_id", "role")


class ErrorReporter(Protocol):
    def capture(self, exc: BaseException, **context_fields) -> str | None: ...


class NullReporter:
    """No tracker configured: the structured log line (with the same identifiers) is the record."""

    def capture(self, exc: BaseException, **context_fields) -> str | None:
        return None


class SentryReporter:
    def __init__(self, dsn: str, *, environment: str = "production", release: str | None = None, timeout: float = 2.0,
                 max_per_minute: int = 30):
        parts = urlsplit(dsn)
        project = parts.path.rstrip("/").rsplit("/", 1)[-1]
        if parts.scheme not in ("http", "https") or not parts.username or not project:
            raise ValueError("the error tracker address (DSN) must look like https://<key>@<host>/<project>")
        prefix = parts.path.rstrip("/").rsplit("/", 1)[0]
        host = parts.hostname + (f":{parts.port}" if parts.port else "")
        self.url = f"{parts.scheme}://{host}{prefix}/api/{project}/envelope/"
        self._key, self._environment, self._release, self._timeout = parts.username, environment, release, timeout
        self._limit, self._window, self._sent = max_per_minute, 60.0, []

    def _allowed(self) -> bool:
        now = time.monotonic()
        self._sent = [t for t in self._sent if now - t < self._window]
        if len(self._sent) >= self._limit:
            return False
        self._sent.append(now)
        return True

    def build_event(self, exc: BaseException, fields: dict) -> dict:
        frames = [{"filename": f.filename.replace("\\", "/").split("/app/")[-1] if "/app/" in f.filename.replace("\\", "/") else os.path.basename(f.filename),
                   "function": f.name, "lineno": f.lineno, "in_app": "/app/" in f.filename.replace("\\", "/")}
                  for f in traceback.extract_tb(exc.__traceback__)]
        tags = {k: str(v) for k, v in fields.items() if k in TAG_FIELDS and v is not None}
        event = {"event_id": uuid.uuid4().hex, "timestamp": datetime.now(timezone.utc).isoformat(), "platform": "python", "level": "error",
                 "logger": "stockpilot", "environment": self._environment, "tags": tags,
                 "exception": {"values": [{"type": type(exc).__name__, "value": scrub(str(exc))[:2000], "stacktrace": {"frames": frames}}]}}
        if self._release:
            event["release"] = self._release
        if fields.get("user_id"):
            event["user"] = {"id": str(fields["user_id"])}                         # an id, never an email
        if fields.get("method") or fields.get("route"):
            event["request"] = {"method": fields.get("method"), "url": fields.get("route")}   # the route template: no query string, no ids, no body
        return event

    def capture(self, exc: BaseException, **fields) -> str | None:
        if not self._allowed():
            log.warning("error report dropped: rate limit reached")
            return None
        event = self.build_event(exc, fields)
        body = "\n".join(json.dumps(part, separators=(",", ":")) for part in (
            {"event_id": event["event_id"], "sent_at": event["timestamp"]}, {"type": "event"}, event)).encode() + b"\n"
        request = urllib.request.Request(self.url, data=body, method="POST", headers={
            "Content-Type": "application/x-sentry-envelope",
            "X-Sentry-Auth": f"Sentry sentry_version=7, sentry_client=stockpilot/1.0, sentry_key={self._key}"})
        try:
            with urllib.request.urlopen(request, timeout=self._timeout):
                return event["event_id"]
        except (urllib.error.URLError, TimeoutError, OSError) as exc2:
            log.warning("error report could not be delivered: %s", scrub(str(getattr(exc2, "reason", exc2))))
            return None


_reporter: ErrorReporter = NullReporter()


def set_reporter(reporter: ErrorReporter | None) -> None:
    global _reporter
    _reporter = reporter or NullReporter()


def build_reporter(dsn: str | None, *, environment: str = "production", release: str | None = None) -> ErrorReporter:
    return SentryReporter(dsn, environment=environment, release=release) if dsn else NullReporter()


def report_exception(exc: BaseException, **fields) -> str | None:
    """Report to the configured tracker with the current tenant/request context. Never raises."""
    try:
        return _reporter.capture(exc, **{**context.current(), **fields})
    except Exception:                                                                  # a broken tracker must not break the failing request
        log.warning("error reporting failed", exc_info=False)
        return None
