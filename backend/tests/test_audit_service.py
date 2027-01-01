"""Step 3.3: what the audit service lets into the trail (no database)."""
from __future__ import annotations

import json
from datetime import date
from decimal import Decimal

import pytest

from app.persistence import audit
from app.persistence.audit import ACTION, MAX_JSON_CHARS, changed_keys, clean


@pytest.mark.parametrize("action", ["team.invited", "workflow.approve", "row.update", "import.file_downloaded", "migration.v2", "a.b.c"])
def test_action_names_have_the_domain_dot_verb_shape(action):
    assert ACTION.match(action)


@pytest.mark.parametrize("action", ["invited", "Team.Invited", "team.", ".invited", "team invited", "team-invited", "x", "", "1team.invited"])
def test_anything_else_is_refused_so_the_trail_stays_searchable(action):
    assert not ACTION.match(action)
    with pytest.raises(ValueError, match="domain.verb"):
        audit.record(None, tenant_id="t", action=action, entity_type="thing")


def test_an_event_needs_an_entity_type():
    with pytest.raises(ValueError, match="entity type"):
        audit.record(None, tenant_id="t", action="team.invited", entity_type="")


def test_secrets_are_removed_at_any_depth_whatever_the_case():
    cleaned = clean({"email": "a@b.test", "Password": "hunter22", "nested": {"api_key": "K", "items": [{"client_secret": "S", "sku": "A"}], "auth_token": "T"},
                     "Authorization": "Bearer x", "credential_id": 5})
    assert cleaned == {"email": "a@b.test", "Password": "[removed]", "nested": {"api_key": "[removed]", "items": [{"client_secret": "[removed]", "sku": "A"}], "auth_token": "[removed]"},
                       "Authorization": "[removed]", "credential_id": "[removed]"}
    assert "hunter22" not in json.dumps(cleaned)


def test_values_are_made_json_safe_and_none_stays_none():
    assert clean(None) is None
    out = clean({"n": float("nan"), "d": Decimal("1.5"), "when": date(2026, 10, 1).isoformat()})
    assert out["n"] is None and out["when"] == "2026-10-01"
    json.dumps(clean({"n": float("nan")}), allow_nan=False)


def test_a_state_bigger_than_the_limit_is_cut_and_says_so():
    big = {"lines": [{"sku": f"SKU-{n}", "note": "x" * 50} for n in range(2000)]}
    cut = clean(big)
    assert cut["truncated"] is True and cut["characters"] > MAX_JSON_CHARS and len(cut["preview"]) == 2000 and cut["preview"].startswith('{"lines"')
    assert clean({"lines": [{"sku": "A"}]}) == {"lines": [{"sku": "A"}]}                  # small states are kept whole
    assert len(json.dumps(cut)) < 3000


def test_which_fields_changed():
    assert changed_keys({"role": "staff", "name": "A"}, {"role": "manager", "name": "A"}) == ["role"]
    assert changed_keys(None, {"a": 1, "b": 2}) == ["a", "b"] and changed_keys({"a": 1}, None) == ["a"] and changed_keys(None, None) == []
    assert changed_keys({"a": 1}, {"a": 1}) == [] and changed_keys("x", {"a": 1}) == []
