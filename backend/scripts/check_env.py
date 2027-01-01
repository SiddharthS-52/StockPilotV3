"""Check an environment against what the application requires, before deploying it.

    python scripts/check_env.py --env-file .vercel/.env.production.local     # after `vercel pull`
    python scripts/check_env.py                                              # the current process environment

Prints WHICH settings are wrong, never their values. Exit status 1 if anything would stop the application from starting.
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.api.settings import Settings   # noqa: E402


def read_env_file(path: str) -> dict[str, str]:
    values = {}
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key.strip().removeprefix("export ").strip()] = value
    return values


def check(environ: dict[str, str]) -> list[str]:
    """What would stop the application from starting with this environment (names only, never values)."""
    missing = [f"{k} is missing" for k in ("DATABASE_URL", "AUTH_ISSUER", "AUTH_AUDIENCE") if not environ.get(k)]
    if missing:
        return missing
    try:
        settings = Settings.from_env(environ)
    except RuntimeError as exc:
        return str(exc).removeprefix("configuration problems: ").split("; ")
    return [] if settings.auth_jwks_url else ["AUTH_JWKS_URL is required: the API cannot verify tokens without it"]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--env-file")
    args = ap.parse_args(argv)
    environ = read_env_file(args.env_file) if args.env_file else dict(os.environ)
    if environ.get("APP_ENV", "dev").lower() == "dev" and args.env_file:
        print("APP_ENV is not staging or production in this environment", file=sys.stderr)
        return 1
    problems = check(environ)
    for problem in problems:
        print(f"PROBLEM: {problem}", file=sys.stderr)
    if not problems:
        print(f"ok: the {environ.get('APP_ENV', 'dev')} environment has everything the application needs")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
