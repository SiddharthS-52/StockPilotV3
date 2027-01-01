"""Run the whole product on this computer: database, demo organisations, sign-in server, API (and print how to start the dashboard).

    set DEV_DB_ADMIN_URL=postgresql://postgres:postgres@localhost:5432/postgres
    python scripts/dev_stack.py                 # then, in another terminal:  cd web; npm run dev

It creates (once) two demo organisations and five sign-in users listed by the development identity provider:
  * Maple Corner Market: one store with the V2 "worked store" history already analysed (owner, manager, staff, and Dana as manager);
  * Harbour Foods: two stores without any data, owned by Dana: shows store selection and the empty states;
  * Nia, who belongs to nothing: shows the "no organisation yet" screen.
The demo data ends on 2026-10-25, so the API's clock is pinned to that day (11:00 in Toronto) unless you pass --real-clock.
This is development tooling: it reads the V2 test scenario builders and must never run against a shared database.
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import psycopg

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))
from app.domain.permissions import Role                                   # noqa: E402
from app.persistence import provision                                     # noqa: E402
from app.persistence.analysis_store import AnalysisContext, run_analysis  # noqa: E402
from app.persistence.db import connect, tenant_tx, user_tx                # noqa: E402
from app.persistence.v2_migration import MigrationContext, migrate_v2      # noqa: E402
from scripts import dev_db                                                # noqa: E402
from scripts.dev_idp import DEFAULT_USERS                                 # noqa: E402

DEMO_NOW = datetime(2026, 10, 25, 15, 0, tzinfo=timezone.utc)             # 11:00 in Toronto on the last day of the worked store's data
MAPLE, HARBOUR = "Maple Corner Market", "Harbour Foods"


def _user_ids(conn) -> dict[str, str]:
    return {u.sub: str(conn.execute("SELECT app_provision_user(%s, %s, %s) AS id", (u.sub, u.email, u.name)).fetchone()["id"]) for u in DEFAULT_USERS}


def already_seeded(conn, ids: dict[str, str]) -> bool:
    with user_tx(conn, ids["dev-owner"]):
        return conn.execute("SELECT 1 FROM memberships LIMIT 1").fetchone() is not None


def _add_member(conn, tenant: str, actor: str, user: str, role: str, stores: list[str]) -> None:
    with tenant_tx(conn, tenant, actor):
        member = conn.execute("INSERT INTO memberships (tenant_id, user_id, role) VALUES (%s,%s,%s) RETURNING id", (tenant, user, role)).fetchone()["id"]
        for store in stores:
            conn.execute("INSERT INTO membership_stores (tenant_id, membership_id, store_id) VALUES (%s,%s,%s)", (tenant, member, store))


def seed_demo(app_url: str, owner_url: str, now_fn=lambda: DEMO_NOW) -> dict:
    """Idempotent: does nothing when the owner already belongs to an organisation. Returns what it created.
    `owner_url` (the migration role) is used only to add a second store: the application role may not create stores, by design."""
    from tests.support.scenarios import worked_store                   # a test helper that builds a V2 store; development only

    with connect(app_url) as conn:
        ids = _user_ids(conn)
        if already_seeded(conn, ids):
            return {"created": False}
        maple = str(conn.execute("SELECT app_create_tenant(%s, %s, %s, 'America/Toronto', 'CAD') AS id",
                                 (ids["dev-owner"], MAPLE, "Maple Corner - Main St")).fetchone()["id"])
        with tenant_tx(conn, maple, ids["dev-owner"]):
            store = str(conn.execute("SELECT id FROM stores").fetchone()["id"])
        _add_member(conn, maple, ids["dev-owner"], ids["dev-manager"], "manager", [store])
        _add_member(conn, maple, ids["dev-owner"], ids["dev-staff"], "staff", [store])
        _add_member(conn, maple, ids["dev-owner"], ids["dev-multi"], "manager", [store])
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "v2.sqlite3"
            worked_store(path, seed=1)
            migrate_v2(conn, MigrationContext(maple, store, ids["dev-owner"], Role.OWNER), path)
        run_analysis(conn, AnalysisContext(maple, store, ids["dev-owner"]), now_fn=now_fn)

        harbour = str(conn.execute("SELECT app_create_tenant(%s, %s, %s, 'America/Vancouver', 'CAD') AS id",
                                   (ids["dev-multi"], HARBOUR, "Harbour Foods - Downtown")).fetchone()["id"])
        with tenant_tx(conn, harbour, ids["dev-multi"]):
            first = str(conn.execute("SELECT id FROM stores").fetchone()["id"])
        with connect(owner_url) as admin, tenant_tx(admin, harbour, ids["dev-multi"]):
            second = str(admin.execute("INSERT INTO stores (tenant_id, name, timezone, currency) VALUES (%s, %s, 'America/Vancouver', 'CAD') RETURNING id",
                                       (harbour, "Harbour Foods - Dockside")).fetchone()["id"])
        with tenant_tx(conn, harbour, ids["dev-multi"]):
            owner_membership = conn.execute("SELECT id FROM memberships WHERE user_id = %s AND tenant_id = %s", (ids["dev-multi"], harbour)).fetchone()["id"]
            conn.execute("INSERT INTO membership_stores (tenant_id, membership_id, store_id) VALUES (%s,%s,%s)", (harbour, owner_membership, second))
    return {"created": True, "maple": maple, "harbour": harbour, "maple_store": store, "harbour_stores": [first, second]}


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description="Run the local development stack")
    p.add_argument("--api-port", type=int, default=8000)
    p.add_argument("--idp-port", type=int, default=8081)
    p.add_argument("--web-origin", default="http://localhost:5173")
    p.add_argument("--real-clock", action="store_true", help="use today's date instead of the demo data's last day")
    args = p.parse_args(argv)
    admin = os.environ.get("DEV_DB_ADMIN_URL")
    if not admin:
        raise SystemExit("set DEV_DB_ADMIN_URL to a PostgreSQL superuser URL, e.g. postgresql://postgres:postgres@localhost:5432/postgres")
    urls = dev_db.setup(admin)
    now_fn = None if args.real_clock else (lambda: DEMO_NOW)
    result = seed_demo(urls[provision.APP], urls[provision.OWNER], now_fn or (lambda: datetime.now(timezone.utc)))
    print("Demo organisations created." if result["created"] else "Demo organisations already exist.")

    import uvicorn
    from app.api.jwt_auth import HttpJwks, TokenVerifier
    from app.api.main import create_app
    from app.api.settings import Settings
    from app.persistence.storage import LocalDirectoryStorage

    issuer = f"http://localhost:{args.idp_port}/"
    idp = subprocess.Popen([sys.executable, str(BACKEND / "scripts" / "dev_idp.py"), "--port", str(args.idp_port), "--web-origin", args.web_origin])
    try:
        storage_dir = BACKEND / ".dev" / "files"
        storage_dir.mkdir(parents=True, exist_ok=True)
        settings = Settings(urls[provision.APP], issuer, "stockpilot-api", auth_jwks_url=issuer + "jwks.json", worker_database_url=urls[provision.WORKER],
                            storage_dir=str(storage_dir), cors_allowed_origins=(args.web_origin,))
        app = create_app(settings, TokenVerifier(issuer, "stockpilot-api", HttpJwks(issuer + "jwks.json")), storage=LocalDirectoryStorage(storage_dir), now_fn=now_fn)
        print(f"\nAPI http://localhost:{args.api_port}   sign-in server {issuer}\nDashboard: cd web; npm run dev   ->   {args.web_origin}\n"
              + ("" if args.real_clock else "Clock pinned to 2026-10-25 (the demo data's last day).\n"))
        uvicorn.run(app, host="127.0.0.1", port=args.api_port, log_level="warning")
    finally:
        idp.terminate()


if __name__ == "__main__":
    main()
