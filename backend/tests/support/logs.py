"""Capture the application's structured log lines in a test."""
from __future__ import annotations

import io
import json
import logging
from contextlib import contextmanager

from app.observability import JsonFormatter


@contextmanager
def capture_logs(level: int = logging.DEBUG):
    """Yields a list that fills with the parsed JSON lines (one dict per log record) written while the block runs."""
    stream, lines = io.StringIO(), []
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    previous = root.level
    root.addHandler(handler)
    root.setLevel(level)
    try:
        yield lines
    finally:
        root.removeHandler(handler)
        root.setLevel(previous)
        lines.extend(json.loads(line) for line in stream.getvalue().splitlines() if line.strip())


@contextmanager
def preserve_logging():
    """Undo whatever a test does to the global logging set-up (handlers, levels, the error reporter), so it cannot leak into other tests
    or leave a handler on a closed stream (which makes Python complain at exit)."""
    from app.observability import set_reporter
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    quiet = {name: logging.getLogger(name).level for name in ("uvicorn.access", "httpx", "httpcore", "asyncio", "urllib3")}
    try:
        yield
    finally:
        for handler in [h for h in root.handlers if h not in handlers]:
            root.removeHandler(handler)
        root.setLevel(level)
        for name, value in quiet.items():
            logging.getLogger(name).setLevel(value)
        set_reporter(None)
