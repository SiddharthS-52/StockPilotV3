"""What the background worker knows how to do. Each handler runs inside its job's tenant transaction."""
from __future__ import annotations

import hashlib

from ..domain.permissions import Permission, PermissionDenied, Role, require
from ..domain.sales_import import LISTED_ONLY
from .import_pipeline import RECEIPTS, SALES, IdempotencyConflict, ImportContext, run_import
from .jobs import Handler, JobContext, PermanentError
from .storage import StorageError

IMPORT_FILE = "import.file"


def import_file(conn, ctx: JobContext) -> dict:
    """Import a daily file that was uploaded and stored earlier (large files are processed outside the request).

    payload: kind ('sales'|'receipts'), file_key, filename, optional sha256, mode, idempotency_key.
    The job runs as the user who queued it, with that user's CURRENT role, so a demoted or removed user cannot
    get something imported through a job they queued earlier. A file the pipeline rejects is a normal result
    (status 'failed' with the reasons), not a job failure.
    """
    payload, storage = ctx.payload, ctx.services.get("storage")
    if storage is None:
        raise PermanentError("this worker has no file storage")
    if ctx.store_id is None or ctx.created_by is None:
        raise PermanentError("an import job needs a store and the user who queued it")
    if payload.get("kind") not in (SALES, RECEIPTS) or not payload.get("file_key"):
        raise PermanentError("the job payload needs kind and file_key")
    member = conn.execute("SELECT role FROM memberships WHERE user_id = %s", (ctx.created_by,)).fetchone()
    if member is None:
        raise PermanentError("the user who queued this import no longer belongs to the organisation")
    try:
        data = storage.get(ctx.tenant_id, payload["file_key"])
    except StorageError as exc:
        raise PermanentError(f"the uploaded file is not available: {exc}") from None
    if payload.get("sha256") and hashlib.sha256(data).hexdigest() != payload["sha256"]:
        raise PermanentError("the stored file does not match the checksum recorded when it was queued")
    role = Role(member["role"])
    try:
        require(role, Permission.SALES_IMPORT if payload["kind"] == SALES else Permission.RECEIPTS_IMPORT)
    except PermissionDenied as exc:
        raise PermanentError(str(exc)) from None
    context = ImportContext(ctx.tenant_id, ctx.store_id, ctx.created_by, role)
    try:
        outcome = run_import(conn, context, storage, kind=payload["kind"], filename=payload.get("filename"), data=data,
                             idempotency_key=payload.get("idempotency_key") or f"job:{ctx.job_id}", mode=payload.get("mode", LISTED_ONLY))
    except (PermissionDenied, IdempotencyConflict) as exc:
        raise PermanentError(str(exc)) from None
    return {"batch_id": outcome.batch_id, "status": outcome.status, "replayed": outcome.replayed, "summary": outcome.summary}


DEFAULT_HANDLERS: dict[str, Handler] = {IMPORT_FILE: import_file}
