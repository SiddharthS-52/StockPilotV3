"""The checks a purchase order must pass before it is submitted and again before it is approved (plan step 3.2). Pure.

A BLOCKER stops the order from moving on (the supplier does not sell that product, the quantity is not whole cases, the supplier minimum
is not met, the week's budget would be exceeded ...). A WARNING is shown to the approver but does not stop anything (the cost moved, another
order to the same supplier is waiting). Findings are plain data so they can be stored with the decision.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date
from decimal import Decimal
from typing import Mapping

BLOCKER, WARNING = "blocker", "warning"
COST_DRIFT_WARNING = Decimal("0.10")


@dataclass(frozen=True)
class Finding:
    code: str
    severity: str
    message: str
    sku: str | None = None

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class Line:
    sku: str
    units: Decimal
    case_pack: int
    unit_cost: Decimal | None


@dataclass(frozen=True)
class Draft:
    supplier_id: str
    delivery_on: date
    lines: tuple[Line, ...]

    @property
    def total(self) -> Decimal:
        return sum((l.units * l.unit_cost for l in self.lines if l.unit_cost), Decimal(0))


@dataclass(frozen=True)
class Policy:
    weekly_budget: Decimal | None = None          # most that may be committed to purchase orders in any rolling 7 days
    owner_approval_above: Decimal | None = None   # a larger order needs the owner, not a manager


def _money(value) -> str:
    return f"{Decimal(value):,.2f}"


def check_purchase_order(draft: Draft, *, supplier_minimum: Decimal | None, supplier_exists: bool, supplied: Mapping[str, int],
                         current_costs: Mapping[str, Decimal], today: date, week_spend: Decimal, policy: Policy,
                         other_open_orders: int = 0) -> list[Finding]:
    """All findings for `draft`. `supplied` maps the SKUs this supplier sells to their case packs; `week_spend` is what is already committed this week."""
    found: list[Finding] = []
    if not supplier_exists:
        return [Finding("UNKNOWN_SUPPLIER", BLOCKER, f"Supplier {draft.supplier_id} does not exist in this store.")]
    if not draft.lines:
        found.append(Finding("NO_LINES", BLOCKER, "The order has no lines."))
    seen = set()
    for line in draft.lines:
        if line.sku in seen:
            found.append(Finding("DUPLICATE_LINE", BLOCKER, f"{line.sku} appears on more than one line.", line.sku))
        seen.add(line.sku)
        if line.units <= 0:
            found.append(Finding("NONPOSITIVE_UNITS", BLOCKER, f"{line.sku}: the quantity must be more than zero.", line.sku))
        if line.sku not in supplied:
            found.append(Finding("NOT_SUPPLIED", BLOCKER, f"{line.sku} is not a product this supplier is set up to sell. Add the supplier mapping first.", line.sku))
            continue
        if line.case_pack != supplied[line.sku]:
            found.append(Finding("PACK_DIFFERS", BLOCKER, f"{line.sku}: the line says cases of {line.case_pack} but the supplier mapping says {supplied[line.sku]}.", line.sku))
        if line.case_pack < 1 or line.units % line.case_pack:
            found.append(Finding("NOT_WHOLE_CASES", BLOCKER, f"{line.sku}: {line.units:g} units is not a whole number of cases of {line.case_pack}.", line.sku))
        if line.unit_cost is None or line.unit_cost <= 0:
            found.append(Finding("MISSING_COST", BLOCKER, f"{line.sku}: a unit cost is needed to value the order.", line.sku))
        elif line.sku in current_costs and current_costs[line.sku] > 0:
            drift = (line.unit_cost - current_costs[line.sku]) / current_costs[line.sku]
            if abs(drift) > COST_DRIFT_WARNING:
                found.append(Finding("COST_DRIFT", WARNING, f"{line.sku}: the line cost {_money(line.unit_cost)} differs from the current product cost "
                                                         f"{_money(current_costs[line.sku])} by {abs(drift):.0%}.", line.sku))
    total = draft.total
    if supplier_minimum is not None and total < supplier_minimum:
        found.append(Finding("BELOW_MINIMUM", BLOCKER, f"The order is {_money(total)}; this supplier's minimum is {_money(supplier_minimum)}."))
    if draft.delivery_on < today:
        found.append(Finding("DELIVERY_IN_PAST", BLOCKER, f"The delivery date {draft.delivery_on} is before today ({today})."))
    if policy.weekly_budget is not None and week_spend + total > policy.weekly_budget:
        found.append(Finding("OVER_BUDGET", BLOCKER, f"Committed this week {_money(week_spend)} plus this order {_money(total)} exceeds the weekly purchase "
                                                    f"budget of {_money(policy.weekly_budget)}."))
    if policy.owner_approval_above is not None and total > policy.owner_approval_above:
        found.append(Finding("NEEDS_OWNER", WARNING, f"Orders above {_money(policy.owner_approval_above)} must be approved by the owner."))
    if other_open_orders:
        found.append(Finding("OTHER_OPEN_ORDER", WARNING, f"{other_open_orders} other order(s) to this supplier are waiting for a decision; check this is not a duplicate."))
    return found


def blockers(findings: list[Finding]) -> list[Finding]:
    return [f for f in findings if f.severity == BLOCKER]
