"""Step 2.10: structured logs and error tracking (the parts that need no database)."""
from __future__ import annotations

import ast
import io
import json
import logging
import sys
import threading
from contextvars import copy_context
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from app import observability
from app.observability import (JsonFormatter, NullReporter, SentryReporter, bind, build_reporter, configure_logging, current, register_secrets,
                               report_exception, reset, scrub, set_reporter, start)
from app.observability import redaction as scrub_module
from app.observability.logs import event, get_logger


@pytest.fixture(autouse=True)
def clean():
    scrub_module._SECRETS.clear()
    set_reporter(None)
    yield
    scrub_module._SECRETS.clear()
    set_reporter(None)


# ---------------------------------------------------------------- scrubbing

@pytest.mark.parametrize("text,gone", [
    ("Authorization: Bearer abc.def-123_456", "abc.def-123_456"),
    ("token eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiIxMjM0NSJ9.c2lnbmF0dXJl here", "eyJhbGciOiJSUzI1NiJ9"),
    ("could not connect to postgresql://stockpilot_app:s3cr3t-pw@db.example:5432/app", "s3cr3t-pw"),
    ("could not connect to postgresql://app:plainpw99@localhost:5432/db", "plainpw99"),
    ("host=db user=app password=hunter22 dbname=x", "hunter22"),
    ("password: 'quoted secret'", "quoted secret"),
    ("api_key=ZZZ999 and API-KEY: QQQ111", "ZZZ999"),
    ("key AKIAIOSFODNN7EXAMPLE was used", "AKIAIOSFODNN7EXAMPLE"),
    ("user pat.smith+test@example.co.uk failed", "pat.smith+test@example.co.uk"),
])
def test_secrets_and_personal_data_are_removed_from_text(text, gone):
    assert gone not in scrub(text) and "[" in scrub(text)


@pytest.mark.parametrize("text", ["stock of MILK is 5 units", "import posted: 3 created, 1 reversed", "2026-10-23 DRY1 sale -4", "tenant 7f3c1c6e-0f3a-4d2e-9a43-1b2c3d4e5f60"])
def test_ordinary_text_is_left_alone(text):
    assert scrub(text) == text


def test_registered_secrets_disappear_wherever_they_are_and_short_values_are_not_registered():
    register_secrets("very-long-secret-value", "abc", None, "")
    assert scrub("x very-long-secret-value y") == "x [redacted] y" and scrub("abc stays") == "abc stays"
    assert scrub("prefix-very-long-secret-value-suffix") == "prefix-[redacted]-suffix"


# ---------------------------------------------------------------- the context

def test_the_context_is_one_shared_dict_per_unit_of_work_and_ignores_unknown_names():
    token = start(request_id="r1", secret_thing="no", tenant_id=None)
    bind(tenant_id="t1", user_id="u1", nonsense="x")
    assert current() == {"request_id": "r1", "tenant_id": "t1", "user_id": "u1"}
    current()["tenant_id"] = "tampered"                                              # a copy: the context itself is safe from callers
    assert current()["tenant_id"] == "t1"
    reset(token)
    assert current() == {}


def test_a_worker_thread_running_on_a_copy_of_the_context_still_updates_the_shared_one():
    token = start(request_id="r2")
    copy_context().run(lambda: bind(tenant_id="t-from-thread"))                      # how FastAPI runs dependencies: a copied context in a thread
    assert current() == {"request_id": "r2", "tenant_id": "t-from-thread"}
    reset(token)


def test_binding_without_a_context_starts_one():
    bind(request_id="r3")
    assert current() == {"request_id": "r3"}
    observability.context._CURRENT.set(None)


# ---------------------------------------------------------------- the JSON lines

def format_record(message="hello", level=logging.INFO, exc_info=None, **fields) -> dict:
    logger = logging.Logger("stockpilot.test")
    record = logger.makeRecord("stockpilot.test", level, __file__, 1, message, (), exc_info, extra={"fields": fields})
    line = JsonFormatter().format(record)
    assert "\n" not in line                                                          # one line, one object
    return json.loads(line)


def test_a_line_has_time_level_logger_message_and_the_context():
    token = start(request_id="req-1", tenant_id="ten-1")
    bind(user_id="usr-1")
    entry = format_record("import posted", batch_id="b1", created=3)
    reset(token)
    assert entry["level"] == "INFO" and entry["logger"] == "stockpilot.test" and entry["message"] == "import posted"
    assert entry["request_id"] == "req-1" and entry["tenant_id"] == "ten-1" and entry["user_id"] == "usr-1"
    assert entry["batch_id"] == "b1" and entry["created"] == 3 and entry["ts"].endswith("Z") and "T" in entry["ts"]


def test_message_and_fields_are_scrubbed_and_odd_values_do_not_break_the_line():
    entry = format_record("login by pat@example.com with password=hunter22", note="Bearer abc.def", when=object.__class__, n=1.5)
    assert "pat@example.com" not in entry["message"] and "hunter22" not in entry["message"] and "abc.def" not in entry["note"] and entry["n"] == 1.5


def test_an_exception_becomes_type_message_and_stack_without_secrets():
    try:
        raise ValueError("bad thing, password=hunter22, from pat@example.com")
    except ValueError:
        entry = format_record("failed", level=logging.ERROR, exc_info=sys.exc_info())
    assert entry["error"]["type"] == "ValueError" and "hunter22" not in json.dumps(entry) and "pat@example.com" not in json.dumps(entry)
    assert "test_an_exception_becomes_type_message_and_stack_without_secrets" in entry["error"]["stack"]


def test_a_huge_stack_is_cut():
    def deep(n):
        return deep(n - 1) if n else 1 / 0
    try:
        deep(80)
    except ZeroDivisionError:
        entry = format_record("x", exc_info=sys.exc_info())
    assert len(entry["error"]["stack"]) <= 8000


def test_configuring_logging_twice_leaves_one_json_handler_and_honours_the_level():
    root, before = logging.getLogger(), list(logging.getLogger().handlers)
    level = root.level
    try:
        first, second = io.StringIO(), io.StringIO()
        configure_logging("WARNING", first)
        configure_logging("warning", second)
        ours = [h for h in root.handlers if getattr(h, "_stockpilot_json_handler", False)]
        assert len(ours) == 1 and root.level == logging.WARNING
        get_logger("t").info("quiet")
        get_logger("t").warning("loud")
        assert first.getvalue() == "" and json.loads(second.getvalue())["message"] == "loud"
        configure_logging("nonsense", io.StringIO())
        assert root.level == logging.INFO
        assert all(logging.getLogger(n).level == logging.WARNING for n in ("uvicorn.access", "httpx", "httpcore"))   # libraries that log URLs are silenced
    finally:
        for handler in [h for h in root.handlers if h not in before]:
            root.removeHandler(handler)
        root.setLevel(level)


# ---------------------------------------------------------------- the error tracker

class FakeTracker:
    def __init__(self, status=200):
        self.requests, self.status = [], status
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                outer.requests.append((self.path, dict(self.headers), body))
                self.send_response(outer.status)
                self.send_header("Content-Length", "0")
                self.end_headers()

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_port
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def dsn(self, key="pubkey123", project="42", prefix=""):
        return f"http://{key}@127.0.0.1:{self.port}{prefix}/{project}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def tracker():
    t = FakeTracker()
    yield t
    t.close()


def boom():
    raise RuntimeError("it broke, password=hunter22 for pat@example.com")


def test_an_error_is_sent_with_tenant_request_user_and_a_scrubbed_stack(tracker):
    reporter = SentryReporter(tracker.dsn(), environment="staging", release="abc1234")
    try:
        boom()
    except RuntimeError as exc:
        event_id = reporter.capture(exc, tenant_id="ten-1", request_id="req-1", user_id="usr-1", store_id="sto-1", method="POST", route="/imports/sales", email="x@y.z")
    path, headers, body = tracker.requests[0]
    header, item, payload = (json.loads(line) for line in body.decode().splitlines())
    assert path == "/api/42/envelope/" and headers["X-Sentry-Auth"].endswith("sentry_key=pubkey123") and headers["Content-Type"] == "application/x-sentry-envelope"
    assert header["event_id"] == event_id == payload["event_id"] and item == {"type": "event"}
    assert payload["tags"] == {"tenant_id": "ten-1", "request_id": "req-1", "store_id": "sto-1"} and payload["user"] == {"id": "usr-1"}
    assert payload["environment"] == "staging" and payload["release"] == "abc1234" and payload["request"] == {"method": "POST", "url": "/imports/sales"}
    value = payload["exception"]["values"][0]
    assert value["type"] == "RuntimeError" and "hunter22" not in json.dumps(payload) and "pat@example.com" not in json.dumps(payload) and "x@y.z" not in json.dumps(payload)
    assert value["stacktrace"]["frames"][-1]["function"] == "boom"


@pytest.mark.parametrize("dsn,url", [("https://key@o1.ingest.example.io/123", "https://o1.ingest.example.io/api/123/envelope/"),
                                     ("http://key@localhost:9000/7", "http://localhost:9000/api/7/envelope/"),
                                     ("https://key@host.example/prefix/sub/9", "https://host.example/prefix/sub/api/9/envelope/")])
def test_the_tracker_address_is_understood(dsn, url):
    assert SentryReporter(dsn).url == url


@pytest.mark.parametrize("dsn", ["", "not a url", "ftp://key@host/1", "https://host/1", "https://key@host/"])
def test_a_bad_tracker_address_is_refused_at_start_up(dsn):
    with pytest.raises(ValueError, match="DSN"):
        SentryReporter(dsn)


def test_reporting_never_raises_into_the_failing_code(tracker):
    tracker.status = 500
    assert SentryReporter(tracker.dsn()).capture(RuntimeError("x")) is None                 # a refusing tracker: reported as not delivered, nothing raised
    tracker.close()
    assert SentryReporter(tracker.dsn(), timeout=1).capture(RuntimeError("x")) is None       # an unreachable one is not either


def test_reports_are_rate_limited_so_a_storm_cannot_flood_the_tracker_or_slow_the_function(tracker):
    reporter = SentryReporter(tracker.dsn(), max_per_minute=3)
    results = [reporter.capture(RuntimeError(str(n))) for n in range(6)]
    assert [r is not None for r in results] == [True, True, True, False, False, False] and len(tracker.requests) == 3


def test_report_exception_adds_the_current_context_and_swallows_a_broken_reporter(tracker):
    set_reporter(SentryReporter(tracker.dsn()))
    token = start(request_id="req-9", tenant_id="ten-9")
    report_exception(RuntimeError("x"))
    reset(token)
    assert json.loads(tracker.requests[0][2].decode().splitlines()[2])["tags"] == {"request_id": "req-9", "tenant_id": "ten-9"}

    for failure in (ZeroDivisionError, KeyError, OSError, ValueError):
        class Broken:
            def capture(self, exc, **fields):
                raise failure("the tracker client is broken")

        set_reporter(Broken())
        assert report_exception(RuntimeError("y")) is None


def test_without_a_dsn_nothing_is_sent_and_the_log_is_the_record():
    assert isinstance(build_reporter(None), NullReporter) and build_reporter("", environment="x") .__class__ is NullReporter
    assert report_exception(RuntimeError("x")) is None
    assert isinstance(build_reporter("https://k@h/1"), SentryReporter)


# ---------------------------------------------------------------- layering

def test_the_observability_package_uses_only_the_standard_library_and_no_application_layer():
    for path in (Path(observability.__file__).parent).glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            modules = [a.name.split(".")[0] for a in node.names] if isinstance(node, ast.Import) else \
                      [(node.module or "").split(".")[0]] if isinstance(node, ast.ImportFrom) and not node.level else []
            for module in modules:
                assert module in sys.stdlib_module_names or module == "__future__", f"{path.name} imports {module}"
            if isinstance(node, ast.ImportFrom) and node.level > 1:
                raise AssertionError(f"{path.name} reaches into another layer")


def test_the_domain_does_not_log_and_does_not_import_observability():
    for path in (Path(observability.__file__).parents[1] / "domain").glob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert "observability" not in text and "import logging" not in text, path.name
