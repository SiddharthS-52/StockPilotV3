"""The development identity provider (scripts/dev_idp.py) must follow the same rules a real provider does: the dashboard's sign-in is
built and tested against it, and a token it issues must pass the API's verifier unchanged."""
from __future__ import annotations

import base64
import hashlib
import secrets
from urllib.parse import parse_qs, urlencode, urlsplit

import jwt
import pytest
from fastapi.testclient import TestClient

from app.api.jwt_auth import AuthError, StaticJwks, TokenVerifier
from scripts import dev_idp
from scripts.dev_idp import IdpConfig, create_idp, s256

ISSUER, AUDIENCE, CLIENT = "http://localhost:8081/", "stockpilot-api", "stockpilot-web"
REDIRECT = "http://localhost:5173/auth/callback"


@pytest.fixture()
def idp():
    return TestClient(create_idp(IdpConfig(ISSUER, AUDIENCE, CLIENT, redirect_uris=(REDIRECT,), post_logout_uris=("http://localhost:5173/",))), follow_redirects=False)


def verifier_of(client) -> TokenVerifier:
    return TokenVerifier(ISSUER, AUDIENCE, StaticJwks(client.get("/jwks.json").json()["keys"]))


def pkce():
    verifier = secrets.token_urlsafe(48)
    return verifier, s256(verifier)


def authorize_params(challenge, **over):
    p = {"client_id": CLIENT, "redirect_uri": REDIRECT, "response_type": "code", "code_challenge": challenge, "code_challenge_method": "S256",
         "state": "abc123", "scope": "openid email profile"}
    p.update(over)
    return p


def sign_in(client, sub="dev-owner", challenge=None, **over):
    challenge = challenge or pkce()[1]
    r = client.post("/authorize", content=urlencode({**authorize_params(challenge, **over), "sub": sub}), headers={"Content-Type": "application/x-www-form-urlencoded"})
    return r


def code_from(response) -> str:
    assert response.status_code == 303, response.text
    query = parse_qs(urlsplit(response.headers["location"]).query)
    assert query["state"] == ["abc123"]
    return query["code"][0]


def exchange(client, **fields):
    return client.post("/token", content=urlencode({"client_id": CLIENT, **fields}), headers={"Content-Type": "application/x-www-form-urlencoded"})


def test_s256_matches_the_rfc_7636_example():
    assert s256("dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk") == "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"


def test_a_full_sign_in_yields_a_token_the_api_accepts():
    client = TestClient(create_idp(IdpConfig(ISSUER, AUDIENCE, CLIENT, redirect_uris=(REDIRECT,))), follow_redirects=False)
    verifier, challenge = pkce()
    code = code_from(sign_in(client, "dev-manager", challenge))
    r = exchange(client, grant_type="authorization_code", code=code, redirect_uri=REDIRECT, code_verifier=verifier)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    body = r.json()
    claims = verifier_of(client).verify(body["access_token"])
    assert (claims.subject, claims.email, claims.email_verified, claims.name) == ("dev-manager", "manager@maple.test", True, "Marco Manager")
    assert body["token_type"] == "Bearer" and body["expires_in"] == 3600 and body["refresh_token"]


def test_the_authorization_page_lists_every_dev_user_and_escapes_what_it_echoes(idp):
    page = idp.get("/authorize", params=authorize_params(pkce()[1], state='"><script>alert(1)</script>'))
    assert page.status_code == 200 and "<script>alert(1)" not in page.text
    for user in dev_idp.DEFAULT_USERS:
        assert user.email in page.text


@pytest.mark.parametrize("over", [{"client_id": "other"}, {"redirect_uri": "http://localhost:5173/auth/callback/"}, {"redirect_uri": "http://evil.test/auth/callback"},
                                  {"response_type": "token"}, {"code_challenge_method": "plain"}, {"state": ""}, {"code_challenge": "short"}])
def test_a_bad_authorization_request_is_shown_an_error_and_never_redirected(idp, over):
    assert idp.get("/authorize", params=authorize_params(pkce()[1], **over)).status_code == 400
    r = sign_in(idp, **over)
    assert r.status_code == 400 and "location" not in r.headers


def test_an_unknown_user_cannot_be_chosen(idp):
    assert sign_in(idp, "someone-else").status_code == 400


def test_the_wrong_verifier_is_refused_and_burns_the_code(idp):
    verifier, challenge = pkce()
    code = code_from(sign_in(idp, challenge=challenge))
    assert exchange(idp, grant_type="authorization_code", code=code, redirect_uri=REDIRECT, code_verifier=secrets.token_urlsafe(48)).json()["error"] == "invalid_grant"
    assert exchange(idp, grant_type="authorization_code", code=code, redirect_uri=REDIRECT, code_verifier=verifier).status_code == 400    # even the right one now


def test_a_code_works_once(idp):
    verifier, challenge = pkce()
    code = code_from(sign_in(idp, challenge=challenge))
    fields = dict(grant_type="authorization_code", code=code, redirect_uri=REDIRECT, code_verifier=verifier)
    assert exchange(idp, **fields).status_code == 200
    assert exchange(idp, **fields).status_code == 400


def test_a_code_is_bound_to_its_redirect_uri_and_its_client(idp):
    verifier, challenge = pkce()
    code = code_from(sign_in(idp, challenge=challenge))
    assert exchange(idp, grant_type="authorization_code", code=code, redirect_uri="http://localhost:5173/other", code_verifier=verifier).status_code == 400
    code = code_from(sign_in(idp, challenge=challenge))
    r = idp.post("/token", content=urlencode({"client_id": "other", "grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT, "code_verifier": verifier}),
                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    assert r.status_code == 401


def test_an_expired_code_is_refused():
    now = [1_000_000.0]
    client = TestClient(create_idp(IdpConfig(ISSUER, AUDIENCE, CLIENT, redirect_uris=(REDIRECT,), clock=lambda: now[0])), follow_redirects=False)
    verifier, challenge = pkce()
    code = code_from(sign_in(client, challenge=challenge))
    now[0] += dev_idp.CODE_TTL_SECONDS + 1
    assert exchange(client, grant_type="authorization_code", code=code, redirect_uri=REDIRECT, code_verifier=verifier).json()["error"] == "invalid_grant"


def test_an_expired_refresh_token_is_refused():
    now = [1_000_000.0]
    client = TestClient(create_idp(IdpConfig(ISSUER, AUDIENCE, CLIENT, redirect_uris=(REDIRECT,), clock=lambda: now[0])), follow_redirects=False)
    verifier, challenge = pkce()
    first = exchange(client, grant_type="authorization_code", code=code_from(sign_in(client, challenge=challenge)), redirect_uri=REDIRECT, code_verifier=verifier).json()
    now[0] += dev_idp.REFRESH_TTL_SECONDS + 1
    assert exchange(client, grant_type="refresh_token", refresh_token=first["refresh_token"]).status_code == 400


def test_refresh_tokens_rotate_and_the_old_one_dies(idp):
    verifier, challenge = pkce()
    first = exchange(idp, grant_type="authorization_code", code=code_from(sign_in(idp, challenge=challenge)), redirect_uri=REDIRECT, code_verifier=verifier).json()
    second = exchange(idp, grant_type="refresh_token", refresh_token=first["refresh_token"])
    assert second.status_code == 200 and second.json()["refresh_token"] != first["refresh_token"]
    assert verifier_of(idp).verify(second.json()["access_token"]).subject == "dev-owner"
    assert exchange(idp, grant_type="refresh_token", refresh_token=first["refresh_token"]).status_code == 400
    assert exchange(idp, grant_type="refresh_token", refresh_token="nonsense").status_code == 400
    assert exchange(idp, grant_type="password", username="x", password="y").json()["error"] == "unsupported_grant_type"


def test_an_expired_access_token_is_refused_by_the_api_verifier():
    client = TestClient(create_idp(IdpConfig(ISSUER, AUDIENCE, CLIENT, redirect_uris=(REDIRECT,), access_ttl=-120)), follow_redirects=False)
    verifier, challenge = pkce()
    body = exchange(client, grant_type="authorization_code", code=code_from(sign_in(client, challenge=challenge)), redirect_uri=REDIRECT, code_verifier=verifier).json()
    with pytest.raises(AuthError):
        verifier_of(client).verify(body["access_token"])


def test_discovery_describes_the_endpoints_and_requires_pkce(idp):
    d = idp.get("/.well-known/openid-configuration").json()
    assert d["issuer"] == ISSUER and d["authorization_endpoint"] == ISSUER + "authorize" and d["token_endpoint"] == ISSUER + "token"
    assert d["code_challenge_methods_supported"] == ["S256"] and d["jwks_uri"] == ISSUER + "jwks.json"


def test_only_the_dashboard_origin_may_call_it_from_a_browser(idp):
    allowed = idp.options("/token", headers={"Origin": "http://localhost:5173", "Access-Control-Request-Method": "POST"})
    assert allowed.headers["access-control-allow-origin"] == "http://localhost:5173"
    refused = idp.options("/token", headers={"Origin": "http://evil.test", "Access-Control-Request-Method": "POST"})
    assert "access-control-allow-origin" not in refused.headers


def test_logout_only_returns_to_a_registered_address(idp):
    assert idp.get("/logout", params={"post_logout_redirect_uri": "http://localhost:5173/"}).headers["location"] == "http://localhost:5173/"
    assert "location" not in idp.get("/logout", params={"post_logout_redirect_uri": "http://evil.test/"}).headers


def test_the_signing_key_is_kept_between_runs(tmp_path):
    path = tmp_path / "k.pem"
    first = TestClient(create_idp(IdpConfig(ISSUER, AUDIENCE, key_path=path))).get("/jwks.json").json()
    second = TestClient(create_idp(IdpConfig(ISSUER, AUDIENCE, key_path=path))).get("/jwks.json").json()
    assert first == second


def test_it_refuses_to_listen_beyond_the_loopback_address():
    with pytest.raises(SystemExit, match="loopback"):
        dev_idp.main(["--host", "0.0.0.0"])
