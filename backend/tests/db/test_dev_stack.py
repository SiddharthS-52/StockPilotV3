"""The local demo data (scripts/dev_stack.py) gives the dashboard something real to show, and can be run twice."""
from __future__ import annotations

import pytest

from app.persistence import migrate, provision
from app.persistence.db import connect, tenant_tx, user_tx
from scripts import dev_stack
from tests.db.conftest import fresh_database, server_url  # noqa: F401  (fixtures)


@pytest.fixture()
def demo(fresh_database):  # noqa: F811
    migrate.upgrade(fresh_database[provision.OWNER])
    return fresh_database, dev_stack.seed_demo(fresh_database[provision.APP], fresh_database[provision.OWNER])


def user_id(urls, sub):
    with connect(urls[provision.OWNER]) as c:                          # the application role sees only itself in `users`
        return c.execute("SELECT id FROM users WHERE external_subject = %s", (sub,)).fetchone()["id"]


def memberships(urls, sub):
    with connect(urls[provision.APP]) as c:
        user = user_id(urls, sub)
        with user_tx(c, user):
            rows = c.execute("SELECT tenant_id, role FROM memberships").fetchall()
        out = {}
        for r in rows:
            with tenant_tx(c, r["tenant_id"], user):
                out[c.execute("SELECT name FROM tenants").fetchone()["name"]] = (r["role"], sorted(s["name"] for s in c.execute(
                    "SELECT s.name FROM stores s JOIN membership_stores ms ON ms.store_id = s.id JOIN memberships m ON m.id = ms.membership_id WHERE m.user_id = %s",
                    (user,)).fetchall()))
        return out


def test_the_demo_has_the_people_organisations_and_stores_the_dashboard_needs(demo):
    urls, result = demo
    assert result["created"]
    assert memberships(urls, "dev-owner") == {"Maple Corner Market": ("owner", ["Maple Corner - Main St"])}
    assert memberships(urls, "dev-staff") == {"Maple Corner Market": ("staff", ["Maple Corner - Main St"])}
    assert memberships(urls, "dev-multi") == {"Maple Corner Market": ("manager", ["Maple Corner - Main St"]),
                                             "Harbour Foods": ("owner", ["Harbour Foods - Dockside", "Harbour Foods - Downtown"])}
    assert memberships(urls, "dev-nobody") == {}


def test_the_demo_store_has_been_analysed_and_the_empty_ones_have_not(demo):
    urls, result = demo
    with connect(urls[provision.APP]) as c:
        with tenant_tx(c, result["maple"], user_id(urls, "dev-owner")):
            assert c.execute("SELECT count(*) AS n FROM analysis_runs").fetchone()["n"] == 1
            assert c.execute("SELECT count(*) AS n FROM products").fetchone()["n"] > 20
        with tenant_tx(c, result["harbour"], user_id(urls, "dev-multi")):
            assert c.execute("SELECT count(*) AS n FROM products").fetchone()["n"] == 0


def test_running_it_again_changes_nothing(demo):
    urls, _ = demo
    assert dev_stack.seed_demo(urls[provision.APP], urls[provision.OWNER]) == {"created": False}
