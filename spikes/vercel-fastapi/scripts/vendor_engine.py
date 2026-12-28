"""Copy the V2 engine next to the app so a Vercel deploy from this folder can import it.

Usage: python scripts/vendor_engine.py   (the copy is git-ignored)
"""
import shutil
from pathlib import Path

here = Path(__file__).resolve().parents[1]
src = here.parents[1] / "legacy_v2" / "stockpilot"
dst = here / "stockpilot"
if dst.exists():
    shutil.rmtree(dst)
shutil.copytree(src, dst, ignore=shutil.ignore_patterns("__pycache__"))
print(f"vendored {src} -> {dst}")
