"""Step 3.2 (no database): the state machine and the purchase-order policy checks."""
from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from app.domain.order_policy import BLOCKER, WARNING, Draft, Line, Policy, blockers, check_purchase_order
from app.domain.workflow import ALLOWED_PAIRS, FINAL, TRANSITIONS, InvalidTransition, State, next_state

TODAY = date(2026, 10, 23)


# ---------------------------------------------------------------- the state machine

def test_the_happy_path_and_the_documented_detours():
    assert next_state("draft", "submit") is State.PENDING
    assert next_state(State.PENDING, "approve") is State.APPROVED and next_state(State.APPROVED, "execute") is State.EXECUTED
    assert next_state(State.PENDING, "reject") is State.REJECTED and next_state(State.PENDING, "withdraw") is State.DRAFT
    assert next_state(State.APPROVED, "fail") is State.FAILED and next_state(State.FAILED, "retry") is State.APPROVED
    assert {next_state(s, "cancel") for s in (State.DRAFT, State.PENDING, State.FAILED)} == {State.CANCELLED}


def test_exactly_three_states_are_final():
    assert FINAL == {State.EXECUTED, State.REJECTED, State.CANCELLED}


@pytest.mark.parametrize("state", [State.EXECUTED, State.REJECTED, State.CANCELLED])
@pytest.mark.parametrize("action", sorted(TRANSITIONS))
def test_a_final_item_can_do_nothing(state, action):
    with pytest.raises(InvalidTransition, match="final"):
        next_state(state, action)


@pytest.mark.parametrize("state,action", [(State.DRAFT, "approve"), (State.DRAFT, "execute"), (State.DRAFT, "reject"), (State.PENDING, "submit"),
                                          (State.PENDING, "execute"), (State.APPROVED, "approve"), (State.APPROVED, "cancel"), (State.APPROVED, "reject"),
                                          (State.FAILED, "approve"), (State.DRAFT, "retry"), (State.PENDING, "retry")])
def test_moves_that_skip_a_step_are_refused_with_the_reason(state, action):
    with pytest.raises(InvalidTransition, match=f"cannot {action}"):
        next_state(state, action)


def test_an_unknown_action_or_state_is_refused():
    with pytest.raises(InvalidTransition, match="unknown action"):
        next_state("draft", "teleport")
    with pytest.raises(ValueError):
        next_state("nonsense", "submit")


def test_the_pairs_the_database_enforces_are_exactly_the_pairs_the_machine_allows():
    assert ALLOWED_PAIRS == sorted({("draft", "pending_approval"), ("pending_approval", "draft"), ("pending_approval", "approved"), ("pending_approval", "rejected"),
                                    ("approved", "executed"), ("approved", "failed"), ("failed", "approved"), ("draft", "cancelled"),
                                    ("pending_approval", "cancelled"), ("failed", "cancelled")})


# ---------------------------------------------------------------- the policy checks

def order(lines, supplier="S1", delivery=date(2026, 10, 25)):
    return Draft(supplier, delivery, tuple(Line(sku, Decimal(str(units)), pack, None if cost is None else Decimal(str(cost))) for sku, units, pack, cost in lines))


def check(draft, **kw):
    args = dict(supplier_minimum=Decimal("100"), supplier_exists=True, supplied={"MILK": 6, "EGGS": 12}, current_costs={"MILK": Decimal("4.00"), "EGGS": Decimal("5.00")},
                today=TODAY, week_spend=Decimal(0), policy=Policy())
    args.update(kw)
    return check_purchase_order(draft, **args)


def codes(findings, severity=None):
    return sorted(f.code for f in findings if severity is None or f.severity == severity)


def test_a_clean_order_has_no_findings():
    assert check(order([("MILK", 60, 6, "4.00"), ("EGGS", 24, 12, "5.00")])) == []


def test_unknown_supplier_is_the_only_finding_that_matters():
    assert codes(check(order([("MILK", 6, 6, 4)]), supplier_exists=False)) == ["UNKNOWN_SUPPLIER"]


@pytest.mark.parametrize("lines,expected", [
    ([], ["BELOW_MINIMUM", "NO_LINES"]),
    ([("MILK", 0, 6, "4.00")], ["BELOW_MINIMUM", "NONPOSITIVE_UNITS"]),
    ([("MILK", 60, 6, "4.00"), ("MILK", 6, 6, "4.00")], ["DUPLICATE_LINE"]),
    ([("BREAD", 60, 6, "4.00")], ["NOT_SUPPLIED"]),
    ([("MILK", 60, 12, "4.00")], ["PACK_DIFFERS"]),
    ([("MILK", 65, 6, "4.00")], ["NOT_WHOLE_CASES"]),
    ([("MILK", 60, 6, None)], ["BELOW_MINIMUM", "MISSING_COST"]),
    ([("MILK", 60, 6, "0")], ["BELOW_MINIMUM", "MISSING_COST"]),
    ([("MILK", 6, 6, "4.00")], ["BELOW_MINIMUM"]),
])
def test_each_rule_blocks_for_its_own_reason(lines, expected):
    findings = check(order(lines))
    assert codes(findings, BLOCKER) == expected and codes(findings, WARNING) == []


def test_the_minimum_message_names_both_numbers():
    [finding] = [f for f in check(order([("MILK", 6, 6, "4.00")])) if f.code == "BELOW_MINIMUM"]
    assert "24.00" in finding.message and "100.00" in finding.message


def test_a_delivery_date_in_the_past_blocks_but_today_is_fine():
    assert codes(check(order([("MILK", 60, 6, "4.00")], delivery=date(2026, 10, 22))), BLOCKER) == ["DELIVERY_IN_PAST"]
    assert check(order([("MILK", 60, 6, "4.00")], delivery=TODAY)) == []


def test_the_weekly_budget_counts_what_is_already_committed():
    draft = order([("MILK", 60, 6, "4.00")])                                                  # 240.00
    assert check(draft, policy=Policy(weekly_budget=Decimal("500")), week_spend=Decimal("250")) == []
    assert codes(check(draft, policy=Policy(weekly_budget=Decimal("500")), week_spend=Decimal("261")), BLOCKER) == ["OVER_BUDGET"]
    assert check(draft, policy=Policy(weekly_budget=Decimal("240")), week_spend=Decimal(0)) == []            # exactly the budget is allowed
    assert check(draft, policy=Policy(), week_spend=Decimal("1000000")) == []                               # no budget set: no limit


def test_an_order_above_the_threshold_is_flagged_for_the_owner_but_not_blocked():
    findings = check(order([("MILK", 60, 6, "4.00")]), policy=Policy(owner_approval_above=Decimal("200")))
    assert codes(findings, WARNING) == ["NEEDS_OWNER"] and codes(findings, BLOCKER) == []
    assert check(order([("MILK", 60, 6, "4.00")]), policy=Policy(owner_approval_above=Decimal("240"))) == []


def test_a_cost_far_from_the_current_cost_is_a_warning_not_a_blocker():
    findings = check(order([("MILK", 60, 6, "4.50")]))                                           # +12.5%
    assert codes(findings, WARNING) == ["COST_DRIFT"] and blockers(findings) == []
    assert check(order([("MILK", 60, 6, "4.40")])) == []                                        # exactly 10% is tolerated
    assert codes(check(order([("MILK", 60, 6, "3.00")])), WARNING) == ["COST_DRIFT"]            # cheaper matters too


def test_another_order_waiting_for_the_same_supplier_is_a_warning():
    findings = check(order([("MILK", 60, 6, "4.00")]), other_open_orders=2)
    assert codes(findings, WARNING) == ["OTHER_OPEN_ORDER"] and "2 other" in findings[0].message


def test_findings_are_plain_data():
    [finding] = check(order([("MILK", 65, 6, "4.00")]))
    assert finding.as_dict() == {"code": "NOT_WHOLE_CASES", "severity": "blocker", "message": finding.message, "sku": "MILK"}
