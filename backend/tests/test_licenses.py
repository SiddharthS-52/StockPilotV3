"""Licence gate (step 1.10): no strong-copyleft dependency may enter the backend.

The AGPL matters because V3 is a network service: AGPL-3.0 section 13 requires offering our own
source code to every user of such a service unless a commercial licence is bought. LGPL, MPL,
BSD, MIT, Apache and similar are fine for how we use them.
"""
from __future__ import annotations

import re
import tomllib
from importlib import metadata
from pathlib import Path

import pytest
from packaging.requirements import Requirement

BACKEND = Path(__file__).resolve().parents[1]
STRONG_COPYLEFT = re.compile(
    r"(?<![A-Za-z])(AGPL|GNU\s+AFFERO|SSPL|Server\s+Side\s+Public)|"
    r"(?<![LA-Za-z])GPL(?!\s*(?:with|\+|-with))|GNU\s+GENERAL\s+PUBLIC(?!.*LESSER)|GNU\s+GPL", re.I)
# {distribution: reason} for packages whose metadata mentions a GPL family licence but is acceptable.
ACCEPTED: dict[str, str] = {}


def is_strong_copyleft(text: str) -> bool:
    cleaned = re.sub(r"(?i)LGPL|GNU\s+(Lesser|Library)\s+General\s+Public", "LESSER", text or "")
    # GPL with a runtime/linking exception (GCC, Classpath) does not infect programs that merely use it
    cleaned = re.sub(r"(?i)[\w.+-]*GPL[\w.+-]*[\s-]with[\s-](GCC|Classpath|Linking)[\w.-]*", "EXCEPTED", cleaned)
    return bool(STRONG_COPYLEFT.search(cleaned))


def declared_requirements() -> list[str]:
    names = set()
    project = tomllib.loads((BACKEND / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    for spec in project["dependencies"] + [s for group in project.get("optional-dependencies", {}).values() for s in group]:
        names.add(Requirement(spec).name.lower())
    for line in (BACKEND / "requirements-dev.txt").read_text(encoding="utf-8").splitlines():
        line = line.split("#")[0].strip()
        if line and not line.startswith("-"):
            names.add(Requirement(line).name.lower())
    return sorted(names)


def closure(roots: list[str]) -> dict[str, metadata.Distribution]:
    seen: dict[str, metadata.Distribution] = {}
    todo = list(roots)
    while todo:
        name = todo.pop().lower().replace("_", "-")
        if name in seen:
            continue
        try:
            dist = metadata.distribution(name)
        except metadata.PackageNotFoundError:
            continue                                   # platform-specific extras that are not installed here
        seen[name] = dist
        for text in dist.requires or []:
            req = Requirement(text)
            if req.marker is None or req.marker.evaluate({"extra": ""}):
                todo.append(req.name)
    return seen


def license_texts(dist: metadata.Distribution) -> list[str]:
    """What a package says about its licence: the SPDX expression, the classifiers, and the HEAD of the
    free-text field. The free-text field of some wheels (pandas on Linux) holds the whole licence file,
    including notices for bundled third-party code, so only its first lines are the package's own claim."""
    meta = dist.metadata
    return ([meta.get("License-Expression") or ""]
            + [c for c in (meta.get_all("Classifier") or []) if c.startswith("License")]
            + [(meta.get("License") or "")[:300]])


# ---------------------------------------------------------------- the checker itself

@pytest.mark.parametrize("text", [
    "Dual Licensed - GNU AFFERO GPL 3.0 or Artifex Commercial License", "AGPL-3.0-or-later", "GPL-3.0-only",
    "GNU General Public License v3 (GPLv3)", "License :: OSI Approved :: GNU General Public License (GPL)",
    "GPL-2.0", "SSPL-1.0"])
def test_the_checker_flags_strong_copyleft(text):
    assert is_strong_copyleft(text)


@pytest.mark.parametrize("text", [
    "BSD-3-Clause", "MIT", "Apache-2.0", "MIT-CMU", "BSD-3-Clause AND 0BSD AND MIT AND Zlib AND CC0-1.0",
    "LGPL-2.1-or-later", "GNU Lesser General Public License v2 or later (LGPLv2+)", "MPL-2.0", "",
    "GPL-3.0-with-GCC-exception"])
def test_the_checker_allows_permissive_and_weak_copyleft(text):
    assert not is_strong_copyleft(text)


# ---------------------------------------------------------------- the real dependencies

def test_pymupdf_is_not_a_declared_dependency():
    names = declared_requirements()
    assert not [n for n in names if n in ("pymupdf", "fitz", "pymupdf4llm")]
    assert "pypdf" in names


def test_no_installed_dependency_is_under_a_strong_copyleft_licence():
    offenders = {}
    for name, dist in closure(declared_requirements()).items():
        if name in ACCEPTED:
            continue
        bad = [t for t in license_texts(dist) if is_strong_copyleft(t)]
        if bad:
            offenders[name] = bad
    assert offenders == {}


def test_the_closure_actually_includes_the_libraries_we_expect():
    found = closure(declared_requirements())
    assert {"pandas", "numpy", "pypdf", "tzdata"} <= set(found)


def test_the_gate_would_catch_pymupdf_if_someone_added_it_back():
    pytest.importorskip("fitz")                                  # only meaningful where it is installed (local V2 setups)
    offenders = [n for n, d in closure(["pymupdf"]).items() if any(is_strong_copyleft(t) for t in license_texts(d))]
    assert "pymupdf" in offenders


class _FakeMeta(dict):
    def get_all(self, key):
        return self.get(key + "s")


class _FakeDist:
    def __init__(self, **fields):
        self.metadata = _FakeMeta(**fields)


def test_a_long_licence_file_that_mentions_bundled_gpl_code_deep_inside_is_not_the_packages_own_licence():
    body = "BSD 3-Clause License\n" + "Redistribution and use ... " * 300 + "\nlibgcc: GNU General Public License v3 with GCC exception"
    dist = _FakeDist(**{"License": body, "Classifiers": ["License :: OSI Approved :: BSD License"]})
    assert not any(is_strong_copyleft(t) for t in license_texts(dist))


def test_a_package_that_declares_agpl_up_front_is_flagged_however_it_says_so():
    for fields in ({"License": "Dual Licensed - GNU AFFERO GPL 3.0 or Artifex Commercial License"},
                   {"License-Expression": "AGPL-3.0-or-later"},
                   {"Classifiers": ["License :: OSI Approved :: GNU Affero General Public License v3"]}):
        assert any(is_strong_copyleft(t) for t in license_texts(_FakeDist(**fields)))
