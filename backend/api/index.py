"""The Vercel function: the whole API behind one ASGI entry point (vercel.json rewrites every path here).

Configuration comes from environment variables (see infra/staging/env.manifest.json). In staging and production a missing or
unsafe setting stops the function at start-up with the reason in the logs, instead of serving a half-configured system.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.api.main import create_app_from_env  # noqa: E402

app = create_app_from_env()
