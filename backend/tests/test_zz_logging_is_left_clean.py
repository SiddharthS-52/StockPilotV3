"""Runs last: no test may leave a structured-logging handler (or an error reporter) behind for the rest of the session."""
import logging

from app.observability import errors


def test_no_test_left_the_global_logging_set_up_changed():
    leaked = [h for h in logging.getLogger().handlers if getattr(h, "_stockpilot_json_handler", False)]
    assert leaked == [] and errors._reporter.__class__.__name__ == "NullReporter"
