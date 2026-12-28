"""Access to the unmodified V2 code (legacy_v2/) used as the oracle in equivalence tests."""
from __future__ import annotations

import sys
from pathlib import Path

LEGACY_ROOT = Path(__file__).resolve().parents[3] / "legacy_v2"
if str(LEGACY_ROOT) not in sys.path:
    sys.path.insert(0, str(LEGACY_ROOT))

from stockpilot import logic as legacy_logic      # noqa: E402,F401
from stockpilot import store as legacy_store      # noqa: E402,F401
from stockpilot import synthetic as legacy_synth  # noqa: E402,F401
