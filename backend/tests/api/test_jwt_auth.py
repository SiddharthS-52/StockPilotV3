"""Token verification, including the classic attacks. No database needed."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json

import httpx
import jwt
import pytest

from app.api.jwt_auth import (MAX_TOKEN_CHARS, AuthError, AuthUnavailable, HttpJwks, StaticJwks, TokenVerifier)
from tests.api.conftest import AUDIENCE, ISSUER, KID, Signer

signer = Signer()
other = Signer(kid="other-key")
verifier = TokenVerifier(ISSUER, AUDIENCE, StaticJwks([signer.jwk()]))


def rejected(token: str, expected: str | None = None, v: TokenVerifier = verifier):
    with pytest.raises(AuthError) as err:
        v.verify(token)
    if expected:
        assert expected in err.value.reason
    return err.value.reason


def test_a_valid_token_is_accepted_and_its_claims_normalised():
    claims = verifier.verify(signer.token("user-1", email="  Pat@Example.COM ", name="Pat"))
    assert (claims.subject, claims.email, claims.email_verified, claims.name) == ("user-1", "pat@example.com", True, "Pat")


@pytest.mark.parametrize("value,expected", [(True, True), (False, False), ("true", True), ("false", False), ("yes", False), (1, False)])
def test_email_verified_is_true_only_for_a_real_true(value, expected):
    token = signer.token("u", email="a@b.test", extra={"email_verified": value})
    assert verifier.verify(token).email_verified is expected


def test_a_token_without_an_email_is_still_a_valid_identity():
    claims = verifier.verify(signer.token("u"))
    assert claims.email is None and not claims.email_verified


# ---------------------------------------------------------------- bad tokens

@pytest.mark.parametrize("kwargs,why", [
    (dict(expires_in=-120), "expired"), (dict(issuer="https://evil.example/"), "InvalidIssuerError"),
    (dict(audience="someone-else"), "InvalidAudienceError"), (dict(not_before=600), "ImmatureSignatureError"),
    (dict(drop=("sub",)), "MissingRequiredClaimError"), (dict(drop=("exp",)), "MissingRequiredClaimError"),
    (dict(drop=("aud",)), "MissingRequiredClaimError"), (dict(drop=("iss",)), "MissingRequiredClaimError")])
def test_tokens_with_wrong_or_missing_claims_are_rejected(kwargs, why):
    rejected(signer.token("u", **kwargs), why)


def test_a_few_seconds_of_clock_skew_is_tolerated_but_not_more():
    assert verifier.verify(signer.token("u", expires_in=-10)).subject == "u"        # 30 s leeway
    rejected(signer.token("u", expires_in=-60), "expired")


@pytest.mark.parametrize("subject", ["", "   ", "x" * 300])
def test_unusable_subjects_are_rejected(subject):
    rejected(signer.token("placeholder", extra={"sub": subject}), "bad subject")


def test_a_token_signed_by_another_key_is_rejected_even_with_our_key_id():
    forged = Signer(kid=KID).token("admin", email="a@b.test")            # same kid, different private key
    rejected(forged, "InvalidSignatureError")


def test_a_token_with_an_unknown_key_id_is_rejected():
    rejected(other.token("u"), "unknown signing key")


def _b64(data: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps(data).encode()).rstrip(b"=").decode()


def test_a_tampered_payload_is_rejected():
    head, payload, tail = signer.token("user-1").split(".")
    claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    claims["sub"] = "admin"
    rejected(f"{head}.{_b64(claims)}.{tail}", "InvalidSignatureError")


def test_alg_none_is_rejected():
    token = f"{_b64({'alg': 'none', 'typ': 'JWT', 'kid': KID})}.{_b64({'iss': ISSUER, 'aud': AUDIENCE, 'sub': 'admin', 'exp': 4102444800})}."
    rejected(token, "not allowed")


def test_the_public_key_cannot_be_abused_as_a_shared_secret():
    """Algorithm confusion: an attacker signs with HS256 using the (public) RSA key text as the secret."""
    head = _b64({"alg": "HS256", "typ": "JWT", "kid": KID})
    body = _b64({"iss": ISSUER, "aud": AUDIENCE, "sub": "admin", "exp": 4102444800})
    signature = base64.urlsafe_b64encode(hmac.new(signer.public_pem, f"{head}.{body}".encode(), hashlib.sha256).digest()).rstrip(b"=").decode()
    rejected(f"{head}.{body}.{signature}", "not allowed")


@pytest.mark.parametrize("token", ["", "not.a.jwt", "a.b", "....", "x" * (MAX_TOKEN_CHARS + 1), "Bearer abc"])
def test_garbage_is_rejected(token):
    rejected(token)


def test_a_header_without_a_key_id_is_rejected():
    claims = {"iss": ISSUER, "aud": AUDIENCE, "sub": "u", "exp": 4102444800}
    token = jwt.encode(claims, signer.pem, algorithm="RS256")             # no kid
    rejected(token, "no key id")


def test_keys_embedded_in_a_token_header_are_never_trusted():
    claims = {"iss": ISSUER, "aud": AUDIENCE, "sub": "admin", "exp": 4102444800}
    token = jwt.encode(claims, other.pem, algorithm="RS256", headers={"kid": KID, "jwk": other.jwk(), "jku": "https://evil.example/keys"})
    rejected(token, "InvalidSignatureError")


# ---------------------------------------------------------------- fetching the provider's keys

class Provider:
    """A fake JWKS endpoint that counts requests and can rotate keys or fail."""

    def __init__(self, *keys):
        self.keys, self.calls, self.fail = list(keys), 0, False
        self.client = httpx.Client(transport=httpx.MockTransport(self.handler))

    def handler(self, request):
        self.calls += 1
        if self.fail == "http":
            return httpx.Response(500)
        if self.fail == "garbage":
            return httpx.Response(200, text="not json")
        if self.fail == "shape":
            return httpx.Response(200, json={"nope": []})
        return httpx.Response(200, json={"keys": [k.jwk() for k in self.keys]})


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def build(provider, clock=None, **kw):
    clock = clock or Clock()
    jwks = HttpJwks("https://idp.example.test/jwks", client=provider.client, clock=clock, **kw)
    return TokenVerifier(ISSUER, AUDIENCE, jwks), clock


def test_keys_are_fetched_once_and_cached():
    p = Provider(signer)
    v, _ = build(p)
    for _ in range(5):
        v.verify(signer.token("u"))
    assert p.calls == 1


def test_a_new_key_id_triggers_one_refresh_so_rotation_works_without_a_restart():
    p = Provider(signer)
    v, clock = build(p)
    v.verify(signer.token("u"))
    p.keys.append(other)
    clock.now += 60                                   # past the minimum refresh interval
    assert v.verify(other.token("u")).subject == "u"
    assert p.calls == 2


def test_garbage_key_ids_cannot_make_us_hammer_the_provider():
    p = Provider(signer)
    v, clock = build(p)
    v.verify(signer.token("u"))
    for n in range(20):
        rejected(Signer(kid=f"bogus-{n}").token("u"), "unknown signing key", v)
    assert p.calls == 1                               # all within the minimum refresh interval
    clock.now += 31
    rejected(Signer(kid="bogus-x").token("u"), "unknown signing key", v)
    assert p.calls == 2


def test_the_cache_expires_after_its_lifetime():
    p = Provider(signer)
    v, clock = build(p, ttl=100)
    v.verify(signer.token("u"))
    clock.now += 101
    v.verify(signer.token("u"))
    assert p.calls == 2


@pytest.mark.parametrize("failure", ["http", "garbage", "shape"])
def test_an_unreachable_or_broken_provider_is_a_temporary_failure_not_a_rejection(failure):
    p = Provider(signer)
    p.fail = failure
    v, _ = build(p)
    with pytest.raises(AuthUnavailable):
        v.verify(signer.token("u"))


def test_keys_marked_for_encryption_or_without_an_id_are_ignored():
    enc = {**signer.jwk(), "kid": "enc-key", "use": "enc"}
    anonymous = {k: v for k, v in signer.jwk().items() if k != "kid"}
    static = StaticJwks([enc, anonymous, signer.jwk()])
    assert static.get("enc-key") is None and static.get(KID) is not None
