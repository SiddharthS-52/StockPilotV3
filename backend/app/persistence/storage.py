"""Object storage for original uploads (plan steps 2.5 and 2.9): invoices, daily files, exports.

Domain and service code depend on the `ObjectStorage` protocol only. `LocalDirectoryStorage` is for development
and tests (a serverless function's disk does not persist, so it must not be used there); `S3Storage` speaks the
S3 protocol, which Cloudflare R2, Supabase Storage, MinIO, Backblaze B2 and AWS S3 all implement, so the provider
can change without code changes (decision D1). Every key lives under the TENANT's prefix and can never escape it.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import re
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Mapping, Protocol
from urllib.parse import quote, urlsplit
import urllib.error
import urllib.request

SAFE_KEY = re.compile(r"^[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*$")


class StorageError(Exception):
    pass


class ObjectStorage(Protocol):
    def put(self, tenant_id, key: str, data: bytes) -> str: ...
    def get(self, tenant_id, key: str) -> bytes: ...
    def exists(self, tenant_id, key: str) -> bool: ...


def object_key(tenant_id, key: str) -> str:
    """`<tenant uuid>/<key>`, after checking that the tenant is a UUID and the key is a plain relative path."""
    try:
        tenant = str(uuid.UUID(str(tenant_id)))
    except ValueError:
        raise StorageError("tenant id must be a UUID") from None
    if not SAFE_KEY.match(key) or ".." in key.split("/") or "." in key.split("/"):
        raise StorageError("unsafe storage key")
    return f"{tenant}/{key}"


def safe_filename(name: str | None, fallback: str = "upload.csv") -> str:
    """A file name that is safe inside a key: no path parts, no odd characters, bounded length."""
    base = os.path.basename((name or "").replace("\\", "/")).strip()
    base = re.sub(r"[^A-Za-z0-9._-]+", "_", base).strip("._-")
    return (base or fallback)[:80]


class LocalDirectoryStorage:
    def __init__(self, root):
        self.root = Path(root).resolve()

    def _path(self, tenant_id, key: str) -> Path:
        tenant, _, rest = object_key(tenant_id, key).partition("/")
        base = (self.root / tenant).resolve()
        path = (base / rest).resolve()
        if base not in path.parents:
            raise StorageError("key escapes the tenant prefix")
        return path

    def put(self, tenant_id, key: str, data: bytes) -> str:
        path = self._path(tenant_id, key)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent)          # write fully, then rename: never a half-written file
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            os.replace(tmp, path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        return key

    def get(self, tenant_id, key: str) -> bytes:
        path = self._path(tenant_id, key)
        if not path.is_file():
            raise StorageError("not found")
        return path.read_bytes()

    def exists(self, tenant_id, key: str) -> bool:
        return self._path(tenant_id, key).is_file()


# ---------------------------------------------------------------- S3-compatible storage

def sigv4_authorization(method: str, url: str, headers: Mapping[str, str], payload_sha256: str, *, access_key: str, secret_key: str,
                        region: str, amz_date: str, service: str = "s3") -> str:
    """The `Authorization` header value (AWS Signature Version 4, header-based). `headers` are ALL the headers to sign
    (host, x-amz-date, x-amz-content-sha256, ...). Verified against the AWS documentation's published examples."""
    parts = urlsplit(url)
    canonical_uri = quote(parts.path or "/", safe="/-_.~")
    query = sorted((quote(k, safe="-_.~"), quote(v, safe="-_.~")) for k, _, v in (pair.partition("=") for pair in parts.query.split("&") if pair))
    canonical_query = "&".join(f"{k}={v}" for k, v in query)
    signed = sorted((name.lower(), " ".join(str(value).split())) for name, value in headers.items())
    canonical_headers = "".join(f"{name}:{value}\n" for name, value in signed)
    signed_names = ";".join(name for name, _ in signed)
    canonical_request = "\n".join([method, canonical_uri, canonical_query, canonical_headers, signed_names, payload_sha256])
    day = amz_date[:8]
    scope = f"{day}/{region}/{service}/aws4_request"
    to_sign = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(canonical_request.encode()).hexdigest()])
    key = f"AWS4{secret_key}".encode()
    for part in (day, region, service, "aws4_request"):
        key = hmac.new(key, part.encode(), hashlib.sha256).digest()
    signature = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
    return f"AWS4-HMAC-SHA256 Credential={access_key}/{scope}, SignedHeaders={signed_names}, Signature={signature}"


class S3Storage:
    """Any S3-compatible service, path-style (`<endpoint>/<bucket>/<tenant>/<key>`). Objects are private; nothing is ever made public.

    Uses only the standard library, so the function bundle stays small and the HTTP stack is not a second dependency.
    """

    def __init__(self, endpoint: str, bucket: str, region: str, access_key: str, secret_key: str, *,
                 now_fn: Callable[[], datetime] | None = None, retries: int = 2, timeout: float = 30):
        if not endpoint.startswith(("https://", "http://")) or not bucket or not access_key or not secret_key:
            raise StorageError("S3 storage needs an endpoint URL, a bucket and credentials")
        self.endpoint, self.bucket, self.region = endpoint.rstrip("/"), bucket, region or "auto"
        self._access, self._secret, self._retries, self._timeout = access_key, secret_key, retries, timeout
        self._now = now_fn or (lambda: datetime.now(timezone.utc))

    def _request(self, method: str, tenant_id, key: str, data: bytes = b"") -> tuple[int, bytes]:
        url = f"{self.endpoint}/{self.bucket}/{object_key(tenant_id, key)}"
        payload = hashlib.sha256(data).hexdigest()
        last = "no answer"
        for _ in range(self._retries + 1):
            amz_date = self._now().astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            signed = {"host": urlsplit(url).netloc, "x-amz-content-sha256": payload, "x-amz-date": amz_date}
            authorization = sigv4_authorization(method, url, signed, payload, access_key=self._access, secret_key=self._secret,
                                                region=self.region, amz_date=amz_date)
            request = urllib.request.Request(url, data=data if method == "PUT" else None, method=method,
                                             headers={"x-amz-content-sha256": payload, "x-amz-date": amz_date, "Authorization": authorization})
            try:
                with urllib.request.urlopen(request, timeout=self._timeout) as response:
                    return response.status, response.read()
            except urllib.error.HTTPError as exc:
                if exc.code < 500:
                    return exc.code, exc.read()
                last = f"storage answered {exc.code}"
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last = str(getattr(exc, "reason", exc))
        raise StorageError(f"storage is unavailable: {last}")

    def put(self, tenant_id, key: str, data: bytes) -> str:
        status, _ = self._request("PUT", tenant_id, key, data)
        if status not in (200, 201, 204):
            raise StorageError(f"storing {key} failed ({status})")
        return key

    def get(self, tenant_id, key: str) -> bytes:
        status, body = self._request("GET", tenant_id, key)
        if status == 404:
            raise StorageError("not found")
        if status != 200:
            raise StorageError(f"reading {key} failed ({status})")
        return body

    def exists(self, tenant_id, key: str) -> bool:
        status, _ = self._request("HEAD", tenant_id, key)
        if status in (200, 204):
            return True
        if status == 404:
            return False
        raise StorageError(f"checking {key} failed ({status})")


def storage_from_config(config: Mapping[str, str | None]) -> ObjectStorage | None:
    """Build the configured storage. Keys: backend ('local'|'s3'), dir, endpoint, bucket, region, access_key, secret_key."""
    backend = (config.get("backend") or ("local" if config.get("dir") else "")).lower()
    if backend == "local":
        return LocalDirectoryStorage(config["dir"]) if config.get("dir") else None
    if backend == "s3":
        return S3Storage(config.get("endpoint") or "", config.get("bucket") or "", config.get("region") or "auto", config.get("access_key") or "",
                         config.get("secret_key") or "")
    if backend:
        raise StorageError(f"unknown storage backend {backend!r} (use 'local' or 's3')")
    return None
