"""A real API (FastAPI test client) in front of a real, migrated PostgreSQL, with a local signing key
standing in for the identity provider."""
from __future__ import annotations

import json
import time
import uuid
from datetime import datetime, timezone

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from jwt.algorithms import RSAAlgorithm

from app.api.jwt_auth import StaticJwks, TokenVerifier
from app.api.main import create_app
from app.api.settings import Settings
from app.persistence import provision
from app.persistence.db import connect, tenant_tx
from app.persistence.storage import LocalDirectoryStorage
from tests.db.conftest import database, fresh_database, server_url  # noqa: F401  (fixtures)

ISSUER, AUDIENCE, KID = "https://idp.example.test/", "stockpilot-api", "key-1"


class Signer:
    """Plays the identity provider: signs tokens and publishes the matching public key."""

    def __init__(self, kid: str = KID):
        self.kid = kid
        self.private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.pem = self.private.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        self.public_pem = self.private.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)

    def jwk(self) -> dict:
        return {**json.loads(RSAAlgorithm.to_jwk(self.private.public_key())), "kid": self.kid, "use": "sig", "alg": "RS256"}

    def token(self, sub: str, *, email: str | None = None, verified: bool = True, name: str | None = None, issuer: str = ISSUER,
              audience: str = AUDIENCE, expires_in: int = 300, not_before: int = 0, algorithm: str = "RS256", extra: dict | None = None,
              headers: dict | None = None, drop: tuple = ()) -> str:
        now = int(time.time())
        claims = {"iss": issuer, "aud": audience, "sub": sub, "iat": now, "exp": now + expires_in}
        if not_before:
            claims["nbf"] = now + not_before
        if email is not None:
            claims["email"], claims["email_verified"] = email, verified
        if name:
            claims["name"] = name
        claims.update(extra or {})
        for key in drop:
            claims.pop(key, None)
        return jwt.encode(claims, self.pem, algorithm=algorithm, headers={"kid": self.kid, **(headers or {})})


@pytest.fixture(scope="session")
def signer() -> Signer:
    return Signer()


@pytest.fixture(scope="session")
def verifier(signer) -> TokenVerifier:
    return TokenVerifier(ISSUER, AUDIENCE, StaticJwks([signer.jwk()]))


STORE_NOW = lambda: datetime(2026, 10, 28, 15, 0, tzinfo=timezone.utc)      # 11:00 in Toronto: the store's date is 2026-10-28


@pytest.fixture(scope="session")
def client(database, verifier, tmp_path_factory):  # noqa: F811
    app = create_app(Settings(database[provision.APP], ISSUER, AUDIENCE), verifier,
                     storage=LocalDirectoryStorage(tmp_path_factory.mktemp("blobs")), now_fn=STORE_NOW)
    return TestClient(app, raise_server_exceptions=False)


class Org:
    """One tenant with an owner, a manager and a staff member, two products and some ledger history."""

    def __init__(self, database, signer, label: str):
        self.label, self.signer, self.database = label, signer, database
        self.subjects = {role: f"sub-{label}-{role}-{uuid.uuid4().hex[:6]}" for role in ("owner", "manager", "staff")}
        self.emails = {role: f"{role}.{label.lower()}@x.test" for role in self.subjects}
        with connect(database[provision.APP]) as c:
            self.users = {role: c.execute("SELECT app_provision_user(%s, %s, %s) AS id", (self.subjects[role], self.emails[role], f"{role} {label}")).fetchone()["id"]
                          for role in self.subjects}
            self.tenant = c.execute("SELECT app_create_tenant(%s, %s, %s, 'America/Toronto', 'CAD') AS id",
                                    (self.users["owner"], f"Org {label}", f"Store {label}")).fetchone()["id"]
            with tenant_tx(c, self.tenant, self.users["owner"]):
                self.store = c.execute("SELECT id FROM stores").fetchone()["id"]
                for role in ("manager", "staff"):
                    member = c.execute("INSERT INTO memberships (tenant_id, user_id, role) VALUES (%s,%s,%s) RETURNING id",
                                       (self.tenant, self.users[role], role)).fetchone()["id"]
                    c.execute("INSERT INTO membership_stores VALUES (%s,%s,%s)", (self.tenant, member, self.store))
                for sku, name, barcode in (("MILK", "Milk 2 L", "4006381333931"), ("EGGS", "Eggs 12", "036000291452"),
                                           ("KIT-003", "Ladle", "630001230012"), ("KIT-004", "Towels", "630001230012")):
                    c.execute("INSERT INTO products (tenant_id, store_id, sku, item_name, category, barcode, unit_price) VALUES (%s,%s,%s,%s,'Dairy',%s,5)",
                              (self.tenant, self.store, sku, name, barcode))
                c.execute("INSERT INTO ledger_entries (tenant_id, store_id, sku, occurred_on, kind, quantity_delta, source_type) "
                          "VALUES (%s,%s,'MILK','2026-10-22','opening',10,'opening')", (self.tenant, self.store))
                c.execute("INSERT INTO ledger_entries (tenant_id, store_id, sku, occurred_on, kind, quantity_delta, source_type, source_ref) "
                          "VALUES (%s,%s,'MILK','2026-10-23','receipt',6,'invoice','L1')", (self.tenant, self.store))
                sale = c.execute("INSERT INTO ledger_entries (tenant_id, store_id, sku, occurred_on, kind, quantity_delta, source_type) "
                                 "VALUES (%s,%s,'MILK','2026-10-23','sale',-3,'daily_import') RETURNING id", (self.tenant, self.store)).fetchone()["id"]
                c.execute("INSERT INTO ledger_entries (tenant_id, store_id, sku, occurred_on, kind, quantity_delta, source_type, reverses_entry_id) "
                          "VALUES (%s,%s,'MILK','2026-10-23','sale',3,'reversal',%s)", (self.tenant, self.store, sale))     # the sale was reversed

    def token(self, role: str, **kw) -> str:
        return self.signer.token(self.subjects[role], email=self.emails[role], name=f"{role} {self.label}", **kw)

    def headers(self, role: str, *, tenant: bool = False, store: bool = False, **kw) -> dict:
        h = {"Authorization": f"Bearer {self.token(role, **kw)}"}
        if tenant:
            h["X-Tenant-Id"] = str(self.tenant)
        if store:
            h["X-Store-Id"] = str(self.store)
        return h


@pytest.fixture(scope="session")
def org_a(database, signer):  # noqa: F811
    return Org(database, signer, "A")


@pytest.fixture(scope="session")
def org_b(database, signer):  # noqa: F811
    return Org(database, signer, "B")
