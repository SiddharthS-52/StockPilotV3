"""Step 3.1: which product the inventory view lists first."""
from app.api.routes import inventory_urgency


def item(sku, critical, cover):
    return {"sku": sku, "critical": critical, "days_cover": cover}


def test_critical_first_then_least_cover_then_unknown_cover_then_sku():
    items = [item("E", False, None), item("D", False, 1.0), item("C", True, 9.0), item("B", True, 2.0), item("A", False, 1.0), item("F", True, None), item("G", True, 2.0)]
    assert [i["sku"] for i in sorted(items, key=inventory_urgency)] == ["B", "G", "C", "F", "A", "D", "E"]
