"""Storage adapter (plan section 6A). Domain/service code depends on this interface only.

Production candidates: Vercel Blob (not S3-compatible, so it needs its own adapter) now,
an S3-compatible adapter after migrating off Vercel. Only the local adapter is implemented
and tested in this spike; a Vercel Blob adapter is NOT written yet.
"""
from __future__ import annotations

import uuid
from pathlib import Path
from typing import Protocol


class StorageError(Exception):
    pass


class Storage(Protocol):
    def put(self, tenant_id: str, key: str, data: bytes) -> str: ...
    def get(self, tenant_id: str, key: str) -> bytes: ...


class LocalStorage:
    """Tenant-prefixed files on disk (use /tmp on Vercel; it is ephemeral, so for tests only)."""

    def __init__(self, root: Path):
        self.root = Path(root).resolve()

    def _path(self, tenant_id: str, key: str) -> Path:
        tenant = str(uuid.UUID(str(tenant_id)))
        base = (self.root / tenant).resolve()
        path = (base / key).resolve()
        if base != path and base not in path.parents:
            raise StorageError("key escapes the tenant prefix")
        return path

    def put(self, tenant_id: str, key: str, data: bytes) -> str:
        path = self._path(tenant_id, key)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return f"{uuid.UUID(str(tenant_id))}/{key}"

    def get(self, tenant_id: str, key: str) -> bytes:
        path = self._path(tenant_id, key)
        if not path.is_file():
            raise StorageError("not found")
        return path.read_bytes()
