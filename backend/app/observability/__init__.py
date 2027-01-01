"""Structured logs and error tracking (plan step 2.10). Standard library only, so every layer may use it.

What a log line carries: when, how bad, what happened, and WHO/WHERE it happened for: request id, tenant id, user id, store id (or the job
id and kind). Never an email address, a token, a password, a request body or a query string. Every error is reported with the same
identifiers, so a failure reported to the error tracker or seen in the logs leads straight to a tenant and a request.
"""
from .context import bind, current, reset, start   # noqa: F401
from .errors import NullReporter, SentryReporter, build_reporter, report_exception, set_reporter   # noqa: F401
from .logs import JsonFormatter, configure_logging, get_logger   # noqa: F401
from .redaction import register_secrets, scrub   # noqa: F401
