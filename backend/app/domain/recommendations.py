"""From an analysis report to a list of things a person could act on (plan step 3.1).

Pure: the engine's tables in, a flat, stable list out. Each recommendation has a KIND and a SUBJECT KEY that identify the same piece of
advice across runs (an order line for one supplier and product, one expiring lot, one product to count), so the approval workflow of step
3.2 can recognise "the same advice as yesterday". The full engine row travels along as the payload: nothing is summarised away.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

import pandas as pd

KINDS = ("reorder", "markdown", "price", "count", "silent_check", "data_issue")


@dataclass(frozen=True)
class Recommendation:
    kind: str
    subject_key: str
    title: str
    detail: str
    priority: float
    sku: str | None = None
    supplier_id: str | None = None
    payload: dict = field(default_factory=dict)


def _clean(value):
    """A plain JSON value: numpy numbers become Python numbers, NaN becomes None."""
    if hasattr(value, "item"):
        value = value.item()
    if isinstance(value, float) and math.isnan(value):
        return None
    return value


def _row(series: pd.Series) -> dict:
    return {key: _clean(value) for key, value in series.items()}


def _number(value, default: float = 0.0) -> float:
    value = _clean(value)
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else default


def _units(value) -> str:
    value = _number(value)
    return str(int(value)) if value == int(value) else f"{value:g}"


def recommendations_from_report(report: dict) -> list[Recommendation]:
    """Every actionable row of the report, most important first within its kind."""
    skus = report["skus"].set_index("sku") if len(report["skus"]) else pd.DataFrame()
    out: list[Recommendation] = []

    for r in report["order_lines"].itertuples(index=False) if len(report["order_lines"]) else []:
        sku = skus.loc[r.sku] if r.sku in skus.index else None
        critical, cover = (bool(sku["critical"]), _number(sku["days_cover"])) if sku is not None else (False, 0.0)
        out.append(Recommendation(
            "reorder", f"{r.supplier_id}:{r.sku}", f"Order {_units(r.order_units)} x {r.item_name} from {r.supplier_name}", r.reason,
            (1000.0 if critical else 0.0) + max(0.0, 200.0 - 10.0 * cover), r.sku, r.supplier_id,
            _row(pd.Series(r._asdict()))))

    for r in report["markdowns"].itertuples(index=False) if len(report["markdowns"]) else []:
        out.append(Recommendation(
            "markdown", r.lot_id, f"Mark down {r.item_name} (lot {r.lot_id}, {r.days_left} days left)", r.note or "",
            _number(r.estimated_at_risk_cost), r.sku, None, _row(pd.Series(r._asdict()))))

    for r in report["margins"].itertuples(index=False) if len(report["margins"]) else []:
        out.append(Recommendation(
            "price", r.sku, f"Review the price of {r.item_name}: {r.current_price} to {r.suggested_price}", r.note or "",
            _number(r.monthly_uplift_if_volume_same), r.sku, None, _row(pd.Series(r._asdict()))))

    for r in report["counts"].itertuples(index=False) if len(report["counts"]) else []:
        out.append(Recommendation(
            "count", r.sku, f"Count {r.item_name}", r.count_reason, _number(r.count_priority), r.sku, None, _row(pd.Series(r._asdict()))))

    for r in report["silent"].itertuples(index=False) if len(report["silent"]) else []:
        out.append(Recommendation(
            "silent_check", r.sku, f"Check the shelf for {r.item_name}", r.reason, _number(r.normally_per_day) * 10.0, r.sku, None,
            _row(pd.Series(r._asdict()))))

    for r in report["issues"].itertuples(index=False) if len(report["issues"]) else []:
        out.append(Recommendation(
            "data_issue", str(r.issue_id), str(r.description), str(r.action), _number(r.impact), _clean(r.sku) or None, None,
            _row(pd.Series(r._asdict()))))

    return sorted(out, key=lambda x: (KINDS.index(x.kind), -x.priority, x.subject_key))
