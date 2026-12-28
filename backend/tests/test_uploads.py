"""Reading an uploaded CSV and keeping the original (plan step 2.5)."""
from __future__ import annotations

import uuid

import pytest

from app.domain import csv_upload
from app.domain.csv_upload import CsvError, parse_csv
from app.persistence.storage import LocalDirectoryStorage, StorageError, safe_filename

REQ = ("date", "sku", "units_sold")


def test_rows_come_back_with_normalised_headers_and_trimmed_values():
    rows = parse_csv(b" Date ,SKU,Units_Sold,extra\n2026-10-23, A1 ,3,x\n\n2026-10-24,B2,0\n", REQ)
    assert rows == [{"date": "2026-10-23", "sku": "A1", "units_sold": "3", "extra": "x"},
                    {"date": "2026-10-24", "sku": "B2", "units_sold": "0", "extra": ""}]


def test_a_byte_order_mark_and_windows_line_endings_are_accepted():
    assert parse_csv("\ufeffdate,sku,units_sold\r\n2026-10-23,A1,3\r\n".encode("utf-8"), REQ)[0]["sku"] == "A1"


def test_quoted_commas_and_newlines_survive():
    rows = parse_csv(b'date,sku,units_sold,note\n2026-10-23,A1,3,"a, b\nc"\n', REQ)
    assert rows[0]["note"] == "a, b\nc"


@pytest.mark.parametrize("data,message", [
    (b"", "empty"), (b"  \n \n", "empty"),
    (b"\xff\xfe\x00\x01", "UTF-8"), (b"date,sku,units_sold\n2026-10-23,A\x00,1\n", "binary"),
    (b"date,sku\n2026-10-23,A\n", "missing columns: units_sold"),
    (b"date,sku,units_sold,sku\n2026-10-23,A,1,A\n", "repeats"),
    (b"date,sku,units_sold\n", "no data rows"), (b"date,sku,units_sold\n,,\n \n", "no data rows"),
    (b"date,sku,units_sold\n2026-10-23,A,1,extra\n", "more values than the header"),
])
def test_unusable_files_are_refused_with_a_reason(data, message):
    with pytest.raises(CsvError, match=message):
        parse_csv(data, REQ)


def test_size_and_row_limits(monkeypatch):
    with pytest.raises(CsvError, match="more than 2 rows"):
        parse_csv(b"date,sku,units_sold\n" + b"2026-10-23,A,1\n" * 3, REQ, max_rows=2)
    assert len(parse_csv(b"date,sku,units_sold\n" + b"2026-10-23,A,1\n" * 2, REQ, max_rows=2)) == 2
    monkeypatch.setattr(csv_upload, "MAX_BYTES", 10)
    with pytest.raises(CsvError, match="larger than"):
        parse_csv(b"date,sku,units_sold\n2026-10-23,A,1\n", REQ)


# ---------------------------------------------------------------- storage

@pytest.fixture
def storage(tmp_path):
    return LocalDirectoryStorage(tmp_path / "blobs")


def test_a_stored_file_comes_back_unchanged_and_nothing_half_written_is_left(storage, tmp_path):
    tenant = uuid.uuid4()
    storage.put(tenant, "imports/b1/pos.csv", b"abc")
    storage.put(tenant, "imports/b1/pos.csv", b"abcd")                       # replacing is atomic
    assert storage.get(tenant, "imports/b1/pos.csv") == b"abcd" and storage.exists(tenant, "imports/b1/pos.csv")
    assert not storage.exists(tenant, "imports/b1/other.csv")
    assert [p.name for p in (tmp_path / "blobs" / str(tenant) / "imports" / "b1").iterdir()] == ["pos.csv"]
    with pytest.raises(StorageError, match="not found"):
        storage.get(tenant, "imports/b1/other.csv")


def test_each_tenant_has_its_own_prefix(storage):
    a, b = uuid.uuid4(), uuid.uuid4()
    storage.put(a, "imports/x/f.csv", b"A")
    assert not storage.exists(b, "imports/x/f.csv")
    with pytest.raises(StorageError):
        storage.get(b, "imports/x/f.csv")


@pytest.mark.parametrize("key", ["../x", "a/../../x", "/abs", "a//b", "a/b/", "", "a b", "a\\b", "..", "a/./b/..", "C:/x", "a/b\x00"])
def test_keys_cannot_leave_the_tenant_prefix(storage, key):
    with pytest.raises(StorageError):
        storage.put(uuid.uuid4(), key, b"x")


@pytest.mark.parametrize("tenant", ["not-a-uuid", "../other", "", None])
def test_the_tenant_must_be_a_uuid(storage, tenant):
    with pytest.raises(StorageError, match="UUID"):
        storage.put(tenant, "a/b.csv", b"x")


@pytest.mark.parametrize("name,expected", [("pos 23.csv", "pos_23.csv"), ("../../etc/passwd", "passwd"), ("C:\\Users\\me\\sales.csv", "sales.csv"),
                                           (None, "upload.csv"), ("", "upload.csv"), ("..", "upload.csv"), ("日本語.csv", "csv"), ("a" * 200 + ".csv", "a" * 80)])
def test_file_names_are_made_safe_for_keys(name, expected):
    assert safe_filename(name) == expected


def test_a_link_inside_the_tenant_prefix_cannot_lead_outside_it(storage, tmp_path):
    tenant = uuid.uuid4()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.csv").write_bytes(b"secret")
    base = tmp_path / "blobs" / str(tenant)
    base.mkdir(parents=True)
    try:
        (base / "link").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("this machine may not create symbolic links")
    with pytest.raises(StorageError):
        storage.get(tenant, "link/secret.csv")
    with pytest.raises(StorageError):
        storage.put(tenant, "link/new.csv", b"x")
    assert not (outside / "new.csv").exists()
