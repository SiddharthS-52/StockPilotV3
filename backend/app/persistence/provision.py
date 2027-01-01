"""Infrastructure provisioning: the three database roles and a database owned by the schema owner.

In production a database administrator (or the managed provider's console) does this once. Tests and
local development call it with a superuser connection. Roles:

* `stockpilot_owner`  owns every object and runs migrations. Not a superuser, not BYPASSRLS.
* `stockpilot_app`    what the API connects as. No ownership, no BYPASSRLS, append-only tables stay append-only.
* `stockpilot_worker` what background jobs connect as. Same limits, plus the right to claim jobs of every tenant.
* `stockpilot_backup` (optional, see `provision_backup_role`) reads every row of every tenant to take backups. It can write nothing.
"""
from __future__ import annotations

from typing import Mapping

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

OWNER, APP, WORKER = "stockpilot_owner", "stockpilot_app", "stockpilot_worker"
ROLES = (OWNER, APP, WORKER)
BACKUP = "stockpilot_backup"      # read-only on everything and exempt from row-level security: the ONLY way to take a complete dump


def provision_roles(admin: psycopg.Connection, passwords: Mapping[str, str]) -> None:
    """Create the roles if needed and (re)set their passwords. `admin` must be a superuser (autocommit)."""
    for role in ROLES:
        exists = admin.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone()
        verb = "ALTER" if exists else "CREATE"
        admin.execute(sql.SQL(verb + " ROLE {} LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE PASSWORD {}").format(
            sql.Identifier(role), sql.Literal(passwords[role])))


def provision_backup_role(admin: psycopg.Connection, password: str) -> None:
    """The backup role. Row-level security is FORCED on every tenant table, so a dump taken by anyone else would be
    incomplete (pg_dump refuses); BYPASSRLS plus `pg_read_all_data` lets this one role read everything and change nothing."""
    exists = admin.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (BACKUP,)).fetchone()
    admin.execute(sql.SQL(("ALTER" if exists else "CREATE") + " ROLE {} LOGIN NOSUPERUSER BYPASSRLS NOCREATEDB NOCREATEROLE PASSWORD {}").format(
        sql.Identifier(BACKUP), sql.Literal(password)))
    admin.execute(sql.SQL("GRANT pg_read_all_data TO {}").format(sql.Identifier(BACKUP)))


def create_database(admin: psycopg.Connection, name: str) -> None:
    admin.execute(sql.SQL("CREATE DATABASE {} OWNER {}").format(sql.Identifier(name), sql.Identifier(OWNER)))
    admin.execute(sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(sql.Identifier(name)))
    roles = [APP, WORKER] + ([BACKUP] if admin.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (BACKUP,)).fetchone() else [])
    for role in roles:
        admin.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(sql.Identifier(name), sql.Identifier(role)))


def drop_database(admin: psycopg.Connection, name: str) -> None:
    admin.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))


def role_conninfo(base_conninfo: str, role: str, password: str, dbname: str | None = None) -> str:
    extra = {"dbname": dbname} if dbname else {}
    return make_conninfo(base_conninfo, user=role, password=password, **extra)


def sqlalchemy_url(conninfo: str):
    """A SQLAlchemy URL (psycopg 3 driver) for the same server, user and database."""
    from sqlalchemy.engine import URL
    parts = conninfo_to_dict(conninfo)
    host = parts.get("host", "localhost")
    query = {"host": host} if str(host).startswith("/") else {}
    return URL.create("postgresql+psycopg", username=parts.get("user"), password=parts.get("password"),
                      host=None if query else host, port=int(parts["port"]) if parts.get("port") else None,
                      database=parts.get("dbname"), query=query)
