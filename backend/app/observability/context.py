"""Who and what the current work is for, visible to every log line without passing it around.

The context is ONE mutable dict per unit of work (a request, a job). Code that runs in a worker thread (FastAPI runs sync endpoints and
dependencies in a thread pool, on a copy of the context) updates that shared dict, so what the request dependencies learn (tenant, user,
store) is visible to the request's access log afterwards.
"""
from __future__ import annotations

from contextvars import ContextVar, Token

FIELDS = ("request_id", "tenant_id", "user_id", "store_id", "role", "job_id", "job_kind", "origin_request_id")
_CURRENT: ContextVar[dict | None] = ContextVar("stockpilot_log_context", default=None)


def start(**fields) -> Token:
    """Begin a new unit of work with its own context. Returns the token for `reset`."""
    return _CURRENT.set({k: v for k, v in fields.items() if v is not None and k in FIELDS})


def bind(**fields) -> None:
    """Add what has been learned (e.g. the tenant after authentication). Creates a context if there is none."""
    holder = _CURRENT.get()
    if holder is None:
        holder = {}
        _CURRENT.set(holder)
    holder.update({k: str(v) for k, v in fields.items() if v is not None and k in FIELDS})


def current() -> dict:
    """A copy of the current context (empty if none)."""
    return dict(_CURRENT.get() or {})


def reset(token: Token) -> None:
    _CURRENT.reset(token)
