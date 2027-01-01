"""Roles, permissions and the permission matrix (plan step 2.4, ADR 0007 and ADR 0003 Q2/Q3).

A user's role in a tenant comes from the database (`memberships`), never from the identity token.
Every endpoint declares ONE permission from this list; tests check the whole matrix against every
route, so an endpoint added without a permission fails the build.

Roles: `owner` (everything), `manager` (runs the store but cannot manage the team), `staff` (reads
stock, counts shelves, scans). Approval workflows (Phase 3) will add "needs a second person" on top
of these permissions; they do not widen them.
"""
from __future__ import annotations

from datetime import date, timedelta
from enum import Enum


class Role(str, Enum):
    OWNER = "owner"
    MANAGER = "manager"
    STAFF = "staff"


class Permission(str, Enum):
    INVENTORY_READ = "inventory:read"
    SCAN_RESOLVE = "scan:resolve"
    COUNTS_RECORD = "counts:record"
    SALES_IMPORT = "sales:import"
    RECEIPTS_IMPORT = "receipts:import"
    INVOICES_IMPORT = "invoices:import"
    IMPORTS_READ = "imports:read"
    JOBS_READ = "jobs:read"
    JOBS_RETRY = "jobs:retry"
    ANALYSIS_RUN = "analysis:run"
    PLANNING_READ = "planning:read"
    WORKFLOW_POLICY = "workflow:policy"
    INVOICES_POST = "invoices:post"
    ORDERS_PREPARE = "orders:prepare"
    ORDERS_PLACE = "orders:place"
    DISPOSITIONS_RECORD = "dispositions:record"
    PRICES_CHANGE = "prices:change"
    COSTS_CHANGE = "costs:change"
    CATALOG_MANAGE = "catalog:manage"
    ENTRIES_REVERSE = "entries:reverse"
    AUDIT_READ = "audit:read"
    TEAM_READ = "team:read"
    TEAM_MANAGE = "team:manage"


STAFF = {Permission.INVENTORY_READ, Permission.SCAN_RESOLVE, Permission.COUNTS_RECORD}
MANAGER = STAFF | {
    Permission.SALES_IMPORT, Permission.RECEIPTS_IMPORT, Permission.INVOICES_IMPORT, Permission.IMPORTS_READ, Permission.JOBS_READ, Permission.JOBS_RETRY, Permission.ANALYSIS_RUN, Permission.PLANNING_READ, Permission.INVOICES_POST,
    Permission.ORDERS_PREPARE, Permission.ORDERS_PLACE, Permission.DISPOSITIONS_RECORD, Permission.PRICES_CHANGE,
    Permission.COSTS_CHANGE, Permission.CATALOG_MANAGE, Permission.ENTRIES_REVERSE, Permission.AUDIT_READ,
    Permission.TEAM_READ,
}
OWNER = MANAGER | {Permission.TEAM_MANAGE, Permission.WORKFLOW_POLICY}

MATRIX: dict[Role, frozenset[Permission]] = {
    Role.STAFF: frozenset(STAFF), Role.MANAGER: frozenset(MANAGER), Role.OWNER: frozenset(OWNER)}


class PermissionDenied(PermissionError):
    pass


def parse_role(value) -> Role:
    if isinstance(value, Role):
        return value
    try:
        return Role(value)
    except ValueError:
        raise PermissionDenied(f"unknown role {value!r}") from None


def can(role: Role | str, permission: Permission) -> bool:
    return permission in MATRIX[parse_role(role)]


def require(role: Role | str, permission: Permission) -> None:
    if not can(role, permission):
        raise PermissionDenied(f"role {parse_role(role).value} may not {permission.value}")


# ---------------------------------------------------------------- how far back a business date may be (ADR 0003 Q3)

BACKDATING_DAYS: dict[Role, int | None] = {Role.OWNER: None, Role.MANAGER: 30, Role.STAFF: 1}


def backdating_limit_days(role: Role | str) -> int | None:
    """None means "back to the opening balance". Staff: today and yesterday; managers: 30 days."""
    return BACKDATING_DAYS[parse_role(role)]


def check_backdating(role: Role | str, occurred_on: date, today: date) -> None:
    """Raise if `role` may not record something dated `occurred_on`. The store's date is passed in (ADR 0004)."""
    limit = backdating_limit_days(role)
    if occurred_on > today:
        raise PermissionDenied(f"{occurred_on} is in the future (store date is {today})")
    if limit is not None and occurred_on < today - timedelta(days=limit):
        raise PermissionDenied(f"role {parse_role(role).value} may not record entries older than {limit} day(s); ask the owner")
