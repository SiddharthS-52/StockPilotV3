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
    assert offenders("domain", forbidden_relative=("services",), allowed_absolute=THIRD_PARTY_ALLOWED) == []


def test_services_use_the_domain_and_the_same_libraries_only():
    assert offenders("services", allowed_absolute=THIRD_PARTY_ALLOWED) == []


def test_the_synthetic_data_generator_is_standalone():
    assert offenders("synthetic", forbidden_relative=("services", "domain"), allowed_absolute=THIRD_PARTY_ALLOWED) == []


@pytest.mark.parametrize("module", ["sqlite3", "psycopg", "streamlit", "fastapi", "openai", "requests", "httpx", "fitz", "pymupdf"])
def test_no_backend_code_imports_a_database_web_ai_or_network_library(module):
    users = [str(p.relative_to(APP)) for p in APP.rglob("*.py") if any(m == module for m, _, _ in imports(p))]
    assert users == []
