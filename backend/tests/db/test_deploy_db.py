"""Step 2.9: the deploy's database steps (migrate, and check that the schema is the one the code expects)."""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from app.persistence import migrate, provision


def load_script(name):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).resolve().parents[2] / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_migration_script_reports_behind_and_current(fresh_database, monkeypatch, capsys):
    from app.persistence import provision
    script = load_script("migrate_db")
    owner = fresh_database[provision.OWNER]
    monkeypatch.delenv("DATABASE_OWNER_URL", raising=False)
    assert script.main(["--check"]) == 2
    monkeypatch.setenv("DATABASE_OWNER_URL", owner)
    assert script.main(["--check"]) == 1 and "empty" in capsys.readouterr().out
    assert script.main([]) == 0 and "migrated empty -> " + migrate.head_revision() in capsys.readouterr().out
    assert script.main([]) == 0 and "already at" in capsys.readouterr().out
    assert script.main(["--check"]) == 0
    migrate.downgrade(owner, "0004")
    assert script.main(["--check"]) == 1                                                        # behind
