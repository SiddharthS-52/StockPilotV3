"""Object storage for original uploads (plan step 2.5): invoices, daily files, exports.

Domain and service code depend on the `ObjectStorage` protocol only. The local-directory implementation
is for development and tests; production adapters (Vercel Blob now, an S3-compatible store later, see
ADR 0002) implement the same three methods. Every key lives under the TENANT's prefix and can never
escape it.
"""
from __future__ import annotations

import os
import re
import tempfile
import uuid
from pathlib import Path
from typing import Protocol

SAFE_KEY = re.compile(r"^[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*$")


class StorageError(Exception):
    pass


class ObjectStorage(Protocol):
    def put(self, tenant_id, key: str, data: bytes) -> str: ...
    def get(self, tenant_id, key: str) -> bytes: ...
    def exists(self, tenant_id, key: str) -> bool: ...


def safe_filename(name: str | None, fallback: str = "upload.csv") -> str:
    """A file name that is safe inside a key: no path parts, no odd characters, bounded length."""
    base = os.path.basename((name or "").replace("\\", "/")).strip()
    base = re.sub(r"[^A-Za-z0-9._-]+", "_", base).strip("._-")
    return (base or fallback)[:80]


class LocalDirectoryStorage:
    def __init__(self, root):
        self.root = Path(root).resolve()

    def _path(self, tenant_id, key: str) -> Path:
        try:
            tenant = str(uuid.UUID(str(tenant_id)))
        except ValueError:
            raise StorageError("tenant id must be a UUID") from None
        if not SAFE_KEY.match(key) or ".." in key.split("/"):
            raise StorageError("unsafe storage key")
        base = (self.root / tenant).resolve()
        path = (base / key).resolve()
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
