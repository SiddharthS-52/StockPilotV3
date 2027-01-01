"""One JSON object per line on stdout (Vercel and every log collector read that), carrying the request/tenant context."""
from __future__ import annotations

import json
import logging
import sys
import traceback
from datetime import datetime, timezone

from . import context
from .redaction import scrub

MAX_STACK_CHARS = 8000
_MARK = "_stockpilot_json_handler"
QUIET_LOGGERS = ("uvicorn.access", "httpx", "httpcore", "asyncio", "urllib3")
BUILTIN = set(vars(logging.LogRecord("", 0, "", 0, "", (), None))) | {"message", "asctime", "fields"}


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry = {"ts": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
                 "level": record.levelname, "logger": record.name, "message": scrub(record.getMessage())}
        entry.update(context.current())
        for key, value in (getattr(record, "fields", None) or {}).items():
            entry[key] = scrub(value) if isinstance(value, str) else value
        if record.exc_info and record.exc_info[1] is not None:
            exc = record.exc_info[1]
            entry["error"] = {"type": type(exc).__name__, "message": scrub(str(exc))[:2000],
                              "stack": scrub("".join(traceback.format_exception(*record.exc_info)))[-MAX_STACK_CHARS:]}
        return json.dumps(entry, default=str, ensure_ascii=False)


def configure_logging(level: str = "INFO", stream=None) -> logging.Handler:
    """Send every log line, ours and the libraries', to one JSON handler. Safe to call again: it replaces, never duplicates."""
    root = logging.getLogger()
    for handler in [h for h in root.handlers if getattr(h, _MARK, False)]:
        root.removeHandler(handler)
    handler = logging.StreamHandler(stream or sys.stdout)
    handler.setFormatter(JsonFormatter())
    setattr(handler, _MARK, True)
    root.addHandler(handler)
    root.setLevel(getattr(logging, level.upper(), None) if isinstance(getattr(logging, level.upper(), None), int) else logging.INFO)
    for noisy in QUIET_LOGGERS:                      # libraries that log full URLs (query strings included) or internals: warnings only
        logging.getLogger(noisy).setLevel(logging.WARNING)
    return handler


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(f"stockpilot.{name}")


def event(logger: logging.Logger, level: int, message: str, *, exc_info=None, **fields) -> None:
    """`event(log, logging.INFO, "import posted", batch_id=..., created=3)`: fields become keys of the JSON line."""
    logger.log(level, message, exc_info=exc_info, extra={"fields": fields})
