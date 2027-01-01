"""Step 3.4: the dashboard runs on its own address, so the browser asks the API whether that address may call it (CORS).

The answer must be "yes" for the configured dashboard origin(s) only, never a wildcard, and never for a site that merely looks similar.
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.api.jwt_auth import StaticJwks, TokenVerifier
from app.api.main import create_app
from app.api.settings import Settings
from app.persistence import provision
from tests.db.conftest import database  # noqa: F401  (fixture)

DASHBOARD = "https://app.stockpilot.example"
VERIFIER = TokenVerifier("https://idp.example.test/", "stockpilot-api", StaticJwks([]))


def api(*origins: str) -> TestClient:
    settings = Settings("postgresql://nobody@localhost/none", "https://idp.example.test/", "stockpilot-api", cors_allowed_origins=tuple(origins))
    return TestClient(create_app(settings, VERIFIER), raise_server_exceptions=False)


def preflight(client, origin, method="GET", headers="authorization,x-tenant-id,x-store-id"):
    return client.options("/me", headers={"Origin": origin, "Access-Control-Request-Method": method, "Access-Control-Request-Headers": headers})


def test_the_configured_dashboard_may_call_with_its_sign_in_and_choice_headers():
    r = preflight(api(DASHBOARD), DASHBOARD)
    assert r.status_code == 200
    assert r.headers["access-control-allow-origin"] == DASHBOARD
    allowed = {h.strip().lower() for h in r.headers["access-control-allow-headers"].split(",")}
    assert {"authorization", "x-tenant-id", "x-store-id", "content-type", "idempotency-key"} <= allowed
    assert "access-control-allow-credentials" not in r.headers          # the token travels in a header, never in a cookie


@pytest.mark.parametrize("origin", ["https://evil.example", "https://app.stockpilot.example.evil.test", "http://app.stockpilot.example",
                                    "https://app.stockpilot.example:8443", "null"])
def test_any_other_origin_is_refused(origin):
    r = preflight(api(DASHBOARD), origin)
    assert r.status_code == 400
    assert "access-control-allow-origin" not in r.headers


def test_unlisted_headers_and_methods_are_refused_even_for_the_dashboard():
    client = api(DASHBOARD)
    assert preflight(client, DASHBOARD, headers="x-anything-else").status_code == 400
    assert preflight(client, DASHBOARD, method="TRACE").status_code == 400


def test_answers_and_errors_to_the_dashboard_carry_the_header_and_reveal_the_request_id(database):  # noqa: F811
    settings = Settings(database[provision.APP], "https://idp.example.test/", "stockpilot-api", cors_allowed_origins=(DASHBOARD,))
    client = TestClient(create_app(settings, VERIFIER), raise_server_exceptions=False)
    ok = client.get("/health", headers={"Origin": DASHBOARD})
    assert ok.headers["access-control-allow-origin"] == DASHBOARD
    refused = client.get("/me", headers={"Origin": DASHBOARD})                 # no token: 401, and the page can still read it
    assert refused.status_code == 401 and refused.headers["access-control-allow-origin"] == DASHBOARD
    assert refused.headers["x-request-id"]
    assert "x-request-id" in refused.headers["access-control-expose-headers"].lower()       # without this the page cannot read it to quote to support


def test_even_an_internal_error_reaches_the_dashboard_with_its_request_id():
    client = api(DASHBOARD)                                                     # the database is unreachable here: the API answers 500, safely
    r = client.get("/me", headers={"Origin": DASHBOARD})
    assert r.status_code == 500 and r.json()["request_id"] == r.headers["x-request-id"]
    assert r.headers["access-control-allow-origin"] == DASHBOARD


def test_without_configuration_no_cross_origin_access_is_granted_at_all():
    client = api()
    assert "access-control-allow-origin" not in client.get("/health", headers={"Origin": DASHBOARD}).headers
    assert "access-control-allow-origin" not in preflight(client, DASHBOARD).headers


@pytest.mark.parametrize("bad", ["*", "https://*.example.com", "https://app.example.com/", "https://app.example.com/path", "app.example.com",
                                 "ftp://app.example.com", "https://user:pw@app.example.com", "https://app.example.com:notaport", "http://app.example.com"])
def test_malformed_or_widening_origins_are_rejected_at_start_up(bad):
    settings = Settings("postgresql://x@h/d", "i", "a", app_env="staging", cors_allowed_origins=(bad,))
    assert any("CORS_ALLOWED_ORIGINS" in p for p in settings.problems())


def test_plain_http_is_acceptable_only_for_local_development():
    for origin in ("http://localhost:5173", "http://127.0.0.1:5173"):
        assert not [p for p in Settings("postgresql://x@h/d", "i", "a", app_env="staging", cors_allowed_origins=(origin,)).problems() if "CORS" in p]
    assert [p for p in Settings("postgresql://x@h/d", "i", "a", app_env="staging", cors_allowed_origins=("http://app.example.com",)).problems() if "CORS" in p]
    assert not Settings("postgresql://x@h/d", "i", "a", cors_allowed_origins=(DASHBOARD, "http://localhost:5173")).problems()


def test_the_origin_list_is_read_from_the_environment_and_trimmed():
    env = {"DATABASE_URL": "postgresql://x@h/d", "AUTH_ISSUER": "i", "AUTH_AUDIENCE": "a", "CORS_ALLOWED_ORIGINS": f" {DASHBOARD} , http://localhost:5173 ,"}
    assert Settings.from_env(env).cors_allowed_origins == (DASHBOARD, "http://localhost:5173")
    assert Settings.from_env({k: v for k, v in env.items() if k != "CORS_ALLOWED_ORIGINS"}).cors_allowed_origins == ()
