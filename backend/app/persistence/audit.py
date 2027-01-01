"""The one way the application writes an audit event (plan step 3.3).

An event says WHO (`actor_user_id`), WHERE (tenant, store), WHAT (`action` such as `workflow.approve`, the entity), the state BEFORE and
AFTER, and under which REQUEST. The database adds its own `row.insert / row.update / row.delete` events for every change to business
tables (migration 0010), so the two together answer both "why" and "what exactly changed". Events are append-only.
"""
from __future__ import annotations

import json
import re
from typing import Mapping

from psycopg.types.json import Jsonb

from ..services.analysis import jsonable

ACTION = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$")
SENSITIVE = ("password", "secret", "token", "authorization", "credential", "api_key", "apikey", "private_key")
MAX_JSON_CHARS = 64_000


def clean(value):
    """JSON-safe, without secrets, and never bigger than MAX_JSON_CHARS (a marker says when something was cut)."""
    if value is None:
        return None
    value = _strip(jsonable(value))
    text = json.dumps(value, default=str)
    if len(text) <= MAX_JSON_CHARS:
        return value
    return {"truncated": True, "characters": len(text), "preview": text[:2000]}


def _strip(value):
    if isinstance(value, Mapping):
        return {k: ("[removed]" if any(word in str(k).lower() for word in SENSITIVE) else _strip(v)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_strip(v) for v in value]
    return value


def record(conn, *, tenant_id, store_id=None, actor_user_id=None, action: str, entity_type: str, entity_id=None, before=None, after=None,
           request_id: str | None = None) -> None:
    """Append one audit event. The action must look like `domain.verb` (so the trail stays searchable)."""
    if not ACTION.match(action):
        raise ValueError(f"audit action {action!r} must look like 'domain.verb'")
    if not entity_type:
        raise ValueError("an audit event needs an entity type")
    conn.execute("INSERT INTO audit_events (tenant_id, store_id, actor_user_id, action, entity_type, entity_id, before_json, after_json, request_id) "
                 "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                 (str(tenant_id), str(store_id) if store_id else None, str(actor_user_id) if actor_user_id else None, action, entity_type,
                  None if entity_id is None else str(entity_id), _json(before), _json(after), (request_id or None) and request_id[:64]))


def _json(value):
    cleaned = clean(value)
    return None if cleaned is None else Jsonb(cleaned)


def changed_keys(before, after) -> list[str]:
    """Which top-level fields differ between the two states (for a one-line summary of an event)."""
    before, after = before or {}, after or {}
    if not isinstance(before, Mapping) or not isinstance(after, Mapping):
        return []
    return sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))
