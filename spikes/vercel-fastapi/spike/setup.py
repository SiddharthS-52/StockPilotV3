"""Apply the spike schema and set role passwords (run as a Postgres admin)."""
from __future__ import annotations

from pathlib import Path

import psycopg
from psycopg import sql

SCHEMA = Path(__file__).resolve().parent.parent / "sql" / "001_schema.sql"


def apply_schema(admin_url: str, app_password: str, worker_password: str) -> None:
    with psycopg.connect(admin_url, autocommit=True) as conn:
        conn.execute(SCHEMA.read_text(encoding="utf-8"))
        for role, password in (("stockpilot_app", app_password), ("stockpilot_worker", worker_password)):
            conn.execute(sql.SQL("ALTER ROLE {} PASSWORD {}").format(sql.Identifier(role), sql.Literal(password)))


def role_url(admin_url: str, role: str, password: str) -> str:
    return psycopg.conninfo.make_conninfo(admin_url, user=role, password=password)
