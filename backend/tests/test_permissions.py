"""The permission matrix and backdating limits (pure rules; the endpoints are tested in tests/api)."""
from __future__ import annotations

from datetime import date, timedelta

import pytest

from app.domain.permissions import (BACKDATING_DAYS, MATRIX, Permission, PermissionDenied, Role, backdating_limit_days,
                                    can, check_backdating, parse_role, require)

TODAY = date(2026, 10, 23)


def test_each_role_includes_everything_the_role_below_it_may_do():
    assert MATRIX[Role.STAFF] < MATRIX[Role.MANAGER] < MATRIX[Role.OWNER]


def test_the_owner_has_every_permission_and_only_the_owner_manages_the_team():
    assert MATRIX[Role.OWNER] == frozenset(Permission)
    assert {p for p in Permission if can(Role.MANAGER, p) is False} == {Permission.TEAM_MANAGE, Permission.WORKFLOW_POLICY}   # only the owner manages the team and the approval policy


def test_staff_can_read_stock_scan_and_count_and_nothing_else():
    assert MATRIX[Role.STAFF] == {Permission.INVENTORY_READ, Permission.SCAN_RESOLVE, Permission.COUNTS_RECORD}


@pytest.mark.parametrize("permission", [Permission.PRICES_CHANGE, Permission.COSTS_CHANGE, Permission.INVOICES_POST,
                                        Permission.ORDERS_PLACE, Permission.ENTRIES_REVERSE, Permission.SALES_IMPORT])
def test_money_and_stock_changing_actions_are_not_available_to_staff(permission):
    assert not can(Role.STAFF, permission) and can(Role.MANAGER, permission)


def test_require_and_parse_role():
    require(Role.OWNER, Permission.TEAM_MANAGE)
    require("manager", Permission.INVENTORY_READ)
    with pytest.raises(PermissionDenied, match="may not team:manage"):
        require("manager", Permission.TEAM_MANAGE)
    for bad in ("admin", "", None, "OWNER"):
        with pytest.raises(PermissionDenied, match="unknown role"):
            parse_role(bad)


def test_backdating_limits_follow_adr_0003():
    assert BACKDATING_DAYS == {Role.OWNER: None, Role.MANAGER: 30, Role.STAFF: 1}
    assert backdating_limit_days("manager") == 30


@pytest.mark.parametrize("role,days_back,allowed", [
    ("owner", 0, True), ("owner", 400, True),
    ("manager", 30, True), ("manager", 31, False),
    ("staff", 0, True), ("staff", 1, True), ("staff", 2, False)])
def test_how_far_back_each_role_may_record(role, days_back, allowed):
    when = TODAY - timedelta(days=days_back)
    if allowed:
        check_backdating(role, when, TODAY)
    else:
        with pytest.raises(PermissionDenied, match="older than"):
            check_backdating(role, when, TODAY)


def test_nobody_records_in_the_future():
    for role in ("owner", "manager", "staff"):
        with pytest.raises(PermissionDenied, match="in the future"):
            check_backdating(role, TODAY + timedelta(days=1), TODAY)
