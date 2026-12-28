from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient

from spike.storage import LocalStorage, StorageError


# ---------- storage adapter ----------

def test_storage_roundtrip_and_tenant_separation(tmp_path):
    s = LocalStorage(tmp_path)
    a, b = str(uuid.uuid4()), str(uuid.uuid4())
    s.put(a, "invoices/inv-1.csv", b"sku,qty\nMILK,2\n")
    assert s.get(a, "invoices/inv-1.csv").startswith(b"sku")
    with pytest.raises(StorageError):
        s.get(b, "invoices/inv-1.csv")           # other tenant cannot read it


@pytest.mark.parametrize("key", ["../other/secret.txt", "a/../../x", "/etc/passwd"])
def test_storage_rejects_path_traversal(tmp_path, key):
    s = LocalStorage(tmp_path)
    with pytest.raises(StorageError):
        s.put(str(uuid.uuid4()), key, b"x")


# ---------- V2 engine inside the function ----------

def test_v2_engine_runs_in_a_function_context():
    from spike.engine_probe import run_engine_probe
    result = run_engine_probe()
    print("ENGINE PROBE:", result)
    assert result["skus"] == 50
    assert result["seconds"]["total"] < 30


# ---------- API ----------

@pytest.fixture
def client(db, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", db["app"])
    monkeypatch.setenv("WORKER_DATABASE_URL", db["worker"])
    monkeypatch.setenv("CRON_SECRET", "s3cret")
    import main
    return TestClient(main.app)


def test_health(client):
    assert client.get("/health").json() == {"ok": True}


def test_api_isolates_tenants_and_uses_decimal_quantities(client, tenants):
    client.post("/items", json={"sku": "APPLES", "qty": "2.250"}, headers={"X-Tenant-Id": tenants["A"]})
    a = client.get("/items", headers={"X-Tenant-Id": tenants["A"]}).json()
    b = client.get("/items", headers={"X-Tenant-Id": tenants["B"]}).json()
    assert {"sku": "APPLES", "qty": "2.250"} in a
    assert all(row["sku"] != "APPLES" for row in b)


def test_api_requires_a_tenant_and_a_valid_uuid(client):
    assert client.get("/items").status_code == 401
    with pytest.raises(ValueError):
        client.get("/items", headers={"X-Tenant-Id": "nope"})


def test_drain_endpoint_requires_the_cron_secret(client, tenants):
    assert client.get("/jobs/drain").status_code == 401
    assert client.get("/jobs/drain", headers={"Authorization": "Bearer wrong"}).status_code == 401
    job = client.post("/jobs/enqueue", headers={"X-Tenant-Id": tenants["A"]}).json()["job_id"]
    out = client.get("/jobs/drain", headers={"Authorization": "Bearer s3cret"}).json()
    assert out["done"] >= 1 and job
