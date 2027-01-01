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


# ---------------------------------------------------------------- S3-compatible storage (step 2.9)

import hashlib
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from datetime import datetime, timezone

from app.persistence.storage import S3Storage, sigv4_authorization, storage_from_config

AWS_KEY, AWS_SECRET = "AKIAIOSFODNN7EXAMPLE", "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"
EMPTY_SHA = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"


def test_the_signature_matches_the_example_in_the_aws_documentation():
    """GET Object, bytes 0-9 of test.txt from examplebucket (AWS 'Signature Calculations for the Authorization Header')."""
    header = sigv4_authorization(
        "GET", "https://examplebucket.s3.amazonaws.com/test.txt",
        {"Host": "examplebucket.s3.amazonaws.com", "Range": "bytes=0-9", "x-amz-content-sha256": EMPTY_SHA, "x-amz-date": "20130524T000000Z"},
        EMPTY_SHA, access_key=AWS_KEY, secret_key=AWS_SECRET, region="us-east-1", amz_date="20130524T000000Z")
    assert header == ("AWS4-HMAC-SHA256 Credential=AKIAIOSFODNN7EXAMPLE/20130524/us-east-1/s3/aws4_request, "
                      "SignedHeaders=host;range;x-amz-content-sha256;x-amz-date, "
                      "Signature=f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41")


def test_the_signature_covers_the_query_and_the_body_hash():
    args = dict(access_key=AWS_KEY, secret_key=AWS_SECRET, region="us-east-1", amz_date="20130524T000000Z")
    headers = {"host": "examplebucket.s3.amazonaws.com", "x-amz-date": "20130524T000000Z", "x-amz-content-sha256": EMPTY_SHA}
    base = sigv4_authorization("GET", "https://examplebucket.s3.amazonaws.com/?max-keys=2&prefix=J", headers, EMPTY_SHA, **args)
    assert base != sigv4_authorization("GET", "https://examplebucket.s3.amazonaws.com/?max-keys=3&prefix=J", headers, EMPTY_SHA, **args)
    assert base != sigv4_authorization("PUT", "https://examplebucket.s3.amazonaws.com/?max-keys=2&prefix=J", headers, EMPTY_SHA, **args)
    assert base != sigv4_authorization("GET", "https://examplebucket.s3.amazonaws.com/?max-keys=2&prefix=J", headers, "0" * 64, **args)
    assert base == sigv4_authorization("GET", "https://examplebucket.s3.amazonaws.com/?prefix=J&max-keys=2", headers, EMPTY_SHA, **args)     # query order does not matter


class FakeS3:
    """A tiny S3: stores objects, refuses requests whose signature or body hash is wrong, and can be told to fail."""

    def __init__(self, bucket="b"):
        self.objects, self.seen, self.fail_next, self.bucket = {}, [], 0, bucket
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _handle(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                outer.seen.append((self.command, self.path, dict(self.headers)))
                if outer.fail_next:
                    outer.fail_next -= 1
                    return self._reply(503)
                signed = {"host": self.headers["Host"], "x-amz-content-sha256": self.headers["x-amz-content-sha256"], "x-amz-date": self.headers["x-amz-date"]}
                expected = sigv4_authorization(self.command, f"http://{self.headers['Host']}{self.path}", signed, hashlib.sha256(body).hexdigest(),
                                               access_key=AWS_KEY, secret_key=AWS_SECRET, region="auto", amz_date=self.headers["x-amz-date"])
                if self.headers["Authorization"] != expected or self.headers["x-amz-content-sha256"] != hashlib.sha256(body).hexdigest():
                    return self._reply(403)
                name = self.path.removeprefix(f"/{outer.bucket}/")
                if self.command == "PUT":
                    outer.objects[name] = body
                    return self._reply(200)
                if name not in outer.objects:
                    return self._reply(404)
                self._reply(200, outer.objects[name] if self.command == "GET" else b"", length=len(outer.objects[name]))

            do_GET = do_PUT = do_HEAD = _handle

            def _reply(self, status, body=b"", length=None):
                self.send_response(status)
                self.send_header("Content-Length", str(len(body) if length is None else length))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def s3():
    fake = FakeS3()
    yield fake
    fake.close()


def store_for(fake, **kw):
    return S3Storage(fake.url, fake.bucket, "auto", AWS_KEY, AWS_SECRET, **kw)


def test_s3_storage_round_trips_under_the_tenants_prefix_with_a_valid_signature(s3):
    storage, tenant = store_for(s3), uuid.uuid4()
    assert storage.put(tenant, "imports/b1/pos.csv", b"a,b\n1,2\n") == "imports/b1/pos.csv"
    assert storage.get(tenant, "imports/b1/pos.csv") == b"a,b\n1,2\n" and storage.exists(tenant, "imports/b1/pos.csv")
    assert not storage.exists(tenant, "imports/b1/other.csv") and not storage.exists(uuid.uuid4(), "imports/b1/pos.csv")
    assert list(s3.objects) == [f"{tenant}/imports/b1/pos.csv"]
    with pytest.raises(StorageError, match="not found"):
        storage.get(tenant, "imports/b1/other.csv")


def test_s3_storage_sends_no_secret_and_the_server_checks_the_body_hash(s3):
    store_for(s3).put(uuid.uuid4(), "a/b.csv", b"payload")
    sent = " ".join(str(v) for _, _, h in s3.seen for v in h.values())
    assert AWS_SECRET not in sent and "Credential=" + AWS_KEY in sent


def test_s3_storage_refuses_bad_credentials_and_unsafe_keys(s3):
    wrong = S3Storage(s3.url, s3.bucket, "auto", AWS_KEY, "not-the-secret")
    with pytest.raises(StorageError, match="failed \\(403\\)"):
        wrong.put(uuid.uuid4(), "a/b.csv", b"x")
    with pytest.raises(StorageError, match="checking .* failed \\(403\\)"):
        wrong.exists(uuid.uuid4(), "a/b.csv")                                             # "I may not look" is not "it is not there"
    with pytest.raises(StorageError, match="reading .* failed \\(403\\)"):
        wrong.get(uuid.uuid4(), "a/b.csv")
    good = store_for(s3)
    for bad in ("../x", "/abs", "a//b", "a/./b", ""):
        with pytest.raises(StorageError):
            good.put(uuid.uuid4(), bad, b"x")
    with pytest.raises(StorageError, match="UUID"):
        good.put("not-a-uuid", "a/b.csv", b"x")
    assert s3.objects == {}


def test_s3_storage_retries_server_errors_then_gives_up_clearly(s3):
    tenant = uuid.uuid4()
    s3.fail_next = 2
    assert store_for(s3, retries=2).put(tenant, "a/b.csv", b"x") == "a/b.csv" and len(s3.seen) == 3
    s3.fail_next = 5
    with pytest.raises(StorageError, match="storage is unavailable"):
        store_for(s3, retries=1).get(tenant, "a/b.csv")


def test_s3_storage_reports_an_unreachable_endpoint(tmp_path):
    dead = FakeS3()
    url = dead.url
    dead.close()
    with pytest.raises(StorageError, match="storage is unavailable"):
        S3Storage(url, "b", "auto", AWS_KEY, AWS_SECRET, retries=0, timeout=2).get(uuid.uuid4(), "a/b.csv")


def test_the_request_time_comes_from_the_injected_clock(s3):
    store_for(s3, now_fn=lambda: datetime(2027, 1, 2, 3, 4, 5, tzinfo=timezone.utc)).put(uuid.uuid4(), "a/b.csv", b"x")
    assert {k.lower(): v for k, v in s3.seen[0][2].items()}["x-amz-date"] == "20270102T030405Z"


@pytest.mark.parametrize("config,kind", [({"backend": "local", "dir": "x"}, LocalDirectoryStorage), ({"dir": "x"}, LocalDirectoryStorage),
                                         ({"backend": "s3", "endpoint": "https://s3.example", "bucket": "b", "access_key": "a", "secret_key": "s"}, S3Storage),
                                         ({}, type(None)), ({"backend": "local"}, type(None))])
def test_the_storage_is_built_from_configuration(config, kind):
    assert isinstance(storage_from_config(config), kind)


@pytest.mark.parametrize("config", [{"backend": "ftp"}, {"backend": "s3"}, {"backend": "s3", "endpoint": "ftp://x", "bucket": "b", "access_key": "a", "secret_key": "s"}])
def test_a_wrong_storage_configuration_is_an_error_not_a_silent_fallback(config):
    with pytest.raises(StorageError):
        storage_from_config(config)
