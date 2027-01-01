"""Step 2.9: /ready is what the deploy pipeline's smoke test asks: database answering, schema current, storage configured."""
from __future__ import annotations

from fastapi.testclient import TestClient

from app.api import routes
from app.api.main import create_app
from app.api.settings import Settings
from app.persistence import provision
from tests.api.conftest import AUDIENCE, ISSUER


def test_a_healthy_deployment_is_ready(client):
    response = client.get("/ready")
    assert response.status_code == 200 and response.json() == {"database": True, "schema_current": True, "storage": True}


def test_it_needs_no_sign_in_and_reveals_no_versions_or_addresses(client, database):
    body = client.get("/ready").text
    assert "0008" not in body and "postgres" not in body.lower() and database[provision.APP].split("password=")[-1] not in body


def test_a_schema_that_is_not_the_one_the_code_expects_is_not_ready(client, monkeypatch):
    monkeypatch.setattr(routes, "head_revision", lambda: "9999")
    response = client.get("/ready")
    assert response.status_code == 503 and response.json() == {"database": True, "schema_current": False, "storage": True}


def test_missing_storage_is_not_ready(database, verifier):
    bare = TestClient(create_app(Settings(database[provision.APP], ISSUER, AUDIENCE), verifier), raise_server_exceptions=False)
    response = bare.get("/ready")
    assert response.status_code == 503 and response.json() == {"database": True, "schema_current": True, "storage": False}


def test_an_unreachable_database_is_not_ready_and_the_probe_does_not_crash(verifier):
    unreachable = Settings("postgresql://nobody:nothing@127.0.0.1:1/none?connect_timeout=2", ISSUER, AUDIENCE)
    response = TestClient(create_app(unreachable, verifier), raise_server_exceptions=False).get("/ready")
    assert response.status_code == 503 and response.json()["database"] is False and response.json()["schema_current"] is False


def test_a_role_that_cannot_read_the_schema_version_is_not_ready(database, verifier):
    """Readiness depends on migration 0006's grant: without it the app role cannot tell which schema it has."""
    import psycopg
    with psycopg.connect(database["admin"], autocommit=True) as admin:
        admin.execute("REVOKE SELECT ON alembic_version FROM stockpilot_app")
        try:
            app = TestClient(create_app(Settings(database[provision.APP], ISSUER, AUDIENCE), verifier), raise_server_exceptions=False)
            assert app.get("/ready").status_code == 503
        finally:
            admin.execute("GRANT SELECT ON alembic_version TO stockpilot_app")
