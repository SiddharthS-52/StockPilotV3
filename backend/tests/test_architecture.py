"""Layering rules (ADR 0006): the domain is pure; services use the domain; nothing touches a database, web framework or AI here."""
from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

APP = Path(__file__).resolve().parents[1] / "app"
THIRD_PARTY_ALLOWED = {"pandas", "numpy", "pypdf", "reportlab"}      # data and document libraries only
STDLIB = set(sys.stdlib_module_names)


def imports(path: Path) -> list[tuple[str, int, int]]:
    """(top-level module, relative level, line) for every import in a file."""
    found = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found += [(a.name.split(".")[0], 0, node.lineno) for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            found.append(((node.module or "").split(".")[0], node.level, node.lineno))
    return found


def offenders(folder: str, forbidden_relative=(), allowed_absolute=None) -> list[str]:
    bad = []
    for path in sorted((APP / folder).rglob("*.py")):
        for module, level, line in imports(path):
            if level:                                           # relative import: check the package it climbs into
                if module in forbidden_relative:
                    bad.append(f"{path.relative_to(APP)}:{line} imports {module}")
                continue
            if module in STDLIB or module in ("app", "__future__"):
                continue
            if module not in allowed_absolute:
                bad.append(f"{path.relative_to(APP)}:{line} imports {module}")
    return bad


def test_the_domain_depends_only_on_the_standard_library_and_data_libraries_and_never_on_services():
    assert offenders("domain", forbidden_relative=("services", "persistence"), allowed_absolute=THIRD_PARTY_ALLOWED) == []


def test_services_use_the_domain_and_the_same_libraries_only():
    assert offenders("services", forbidden_relative=("persistence",), allowed_absolute=THIRD_PARTY_ALLOWED) == []


def test_the_synthetic_data_generator_is_standalone():
    assert offenders("synthetic", forbidden_relative=("services", "domain"), allowed_absolute=THIRD_PARTY_ALLOWED) == []


@pytest.mark.parametrize("module", ["sqlite3", "streamlit", "openai", "requests", "fitz", "pymupdf"])
def test_no_backend_code_imports_a_web_ai_or_network_library_or_sqlite(module):
    users = [str(p.relative_to(APP)).replace("\\", "/") for p in APP.rglob("*.py") if any(m == module for m, _, _ in imports(p))]
    assert users == (["persistence/v2_migration.py"] if module == "sqlite3" else [])      # the one reader of V2's SQLite files (step 2.6)


@pytest.mark.parametrize("module", ["fastapi", "starlette", "jwt", "httpx", "pydantic"])
def test_only_the_api_package_may_import_the_web_stack(module):
    users = [str(p.relative_to(APP)) for p in APP.rglob("*.py")
             if "api" not in p.relative_to(APP).parts and any(m == module for m, _, _ in imports(p))]
    assert users == []


def test_domain_and_services_never_import_the_api_or_persistence_layers_and_persistence_never_the_api():
    assert offenders("domain", forbidden_relative=("api",), allowed_absolute=THIRD_PARTY_ALLOWED) == []
    assert offenders("services", forbidden_relative=("api",), allowed_absolute=THIRD_PARTY_ALLOWED) == []
    assert offenders("persistence", forbidden_relative=("api",), allowed_absolute=THIRD_PARTY_ALLOWED | {"psycopg", "sqlalchemy", "alembic"}) == []


@pytest.mark.parametrize("module", ["psycopg", "sqlalchemy", "alembic"])
def test_only_the_persistence_package_may_import_a_database_driver_or_migration_tool(module):
    users = [str(p.relative_to(APP)) for p in APP.rglob("*.py")
             if not {"persistence", "api"} & set(p.relative_to(APP).parts) and any(m == module for m, _, _ in imports(p))]
    assert users == []
