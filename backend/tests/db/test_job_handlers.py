"""The import job: a stored upload is processed by the worker, as the user who queued it, with that user's current role."""
from __future__ import annotations

import hashlib

import pytest

from app.persistence import provision
from app.persistence.db import connect
from app.persistence.job_handlers import DEFAULT_HANDLERS, IMPORT_FILE
from app.persistence.jobs import enqueue, run_batch
from tests.db.test_import_pipeline import STOCK, World   # noqa: F401  (fixtures and helpers)
from tests.db.test_import_pipeline import world   # noqa: F401

SALES_CSV = b"date,sku,units_sold,unit_price\n2026-10-23,DRY1,4,5.00\n2026-10-23,MILK,6,5.49\n"


class Jobs:
    def __init__(self, world):
        self.w = world
        self.worker = connect(world.urls[provision.WORKER])

    def queue(self, data: bytes | None = SALES_CSV, **payload):
        key = f"uploads/{payload.pop('name', 'u1')}/file.csv"
        if data is not None:
            self.w.storage.put(self.w.tenant, key, data)
        body = {"kind": "sales", "file_key": key, "filename": "pos.csv", **payload}
        return enqueue(self.w.conn, self.w.tenant, IMPORT_FILE, body, user_id=self.w.user, store_id=self.w.store).job_id

    def run(self, **kw):
        return run_batch(self.worker, DEFAULT_HANDLERS, services={"storage": self.w.storage}, backoff_base_seconds=0, backoff_cap_seconds=0, **kw)

    def job(self, job_id):
        return self.w.sql("SELECT * FROM jobs WHERE id = %s", job_id)[0]


@pytest.fixture
def jobs(world):
    j = Jobs(world)
    yield j
    j.worker.close()


def test_a_queued_upload_is_imported_by_the_worker(jobs):
    w = jobs.w
    job = jobs.queue(sha256=hashlib.sha256(SALES_CSV).hexdigest())
    assert jobs.run().done == 1
    row = jobs.job(job)
    assert row["status"] == "done" and row["result"]["status"] == "posted" and row["result"]["summary"]["created"] == 2
    assert w.balance("DRY1") == STOCK - 4 and w.balance("MILK") == STOCK - 6
    assert [b["idempotency_key"] for b in w.batches()] == [f"job:{job}"]
    assert w.sql("SELECT count(*) AS n FROM audit_events WHERE tenant_id = %s AND action = 'import.posted'", w.tenant)[0]["n"] == 1


def test_running_the_same_job_again_after_a_lost_result_imports_nothing_twice(jobs):
    w = jobs.w
    job = jobs.queue()
    jobs.run()
    entries = w.entries()
    w.sql("UPDATE jobs SET status = 'queued', attempts = 0, lease = NULL, finished_at = NULL WHERE id = %s", job)       # as if the first result never got recorded
    jobs.run()
    assert jobs.job(job)["result"]["replayed"] is True and w.entries() == entries and len(w.batches()) == 1


def test_a_file_the_rules_reject_is_a_normal_result_not_a_failed_job(jobs):
    w = jobs.w
    job = jobs.queue(b"date,sku,units_sold,unit_price\n2026-10-23,DRY1,999,5.00\n")
    jobs.run()
    row = jobs.job(job)
    assert row["status"] == "done" and row["result"]["status"] == "failed" and row["result"]["summary"]["errors"]
    assert w.entries() == 3 and [b["status"] for b in w.batches()] == ["failed"]


@pytest.mark.parametrize("setup,message", [
    (lambda j: j.queue(None), "not available"),
    (lambda j: j.queue(sha256="0" * 64), "checksum"),
    (lambda j: j.queue(kind="inventory"), "kind and file_key"),
    (lambda j: enqueue(j.w.conn, j.w.tenant, IMPORT_FILE, {"kind": "sales", "file_key": "x"}, user_id=j.w.user).job_id, "needs a store"),
])
def test_work_that_can_never_succeed_goes_straight_to_the_dead_letter_list(jobs, setup, message):
    job = setup(jobs)
    stats = jobs.run()
    row = jobs.job(job)
    assert (stats.dead, stats.retried) == (1, 0) and row["status"] == "dead" and row["attempts"] == 1 and message in row["last_error"]
    assert jobs.w.entries() == 3


def test_the_job_runs_with_the_queuers_current_role_not_the_role_they_had(jobs):
    w = jobs.w
    job = jobs.queue()
    w.sql("UPDATE memberships SET role = 'staff' WHERE tenant_id = %s", w.tenant)
    jobs.run()
    row = jobs.job(job)
    assert row["status"] == "dead" and "may not" in row["last_error"] and w.entries() == 3


def test_a_user_who_left_the_organisation_cannot_get_an_import_through(jobs):
    w = jobs.w
    job = jobs.queue()
    w.sql("DELETE FROM membership_stores WHERE tenant_id = %s", w.tenant)
    w.sql("DELETE FROM memberships WHERE tenant_id = %s", w.tenant)
    jobs.run()
    assert jobs.job(job)["status"] == "dead" and "no longer belongs" in jobs.job(job)["last_error"] and w.entries() == 3


def test_a_worker_without_storage_cannot_run_import_jobs(jobs):
    job = jobs.queue()
    run_batch(jobs.worker, DEFAULT_HANDLERS, services={}, backoff_base_seconds=0, backoff_cap_seconds=0)
    assert jobs.job(job)["status"] == "dead" and "no file storage" in jobs.job(job)["last_error"]


def test_the_worker_command_drains_ready_jobs_and_exits(jobs, database, monkeypatch, capsys, tmp_path):
    import importlib.util, pathlib
    spec = importlib.util.spec_from_file_location("worker_script", pathlib.Path(__file__).resolve().parents[2] / "scripts" / "worker.py")
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    job = jobs.queue()
    monkeypatch.setenv("WORKER_DATABASE_URL", database[provision.WORKER])
    monkeypatch.setenv("STORAGE_DIR", str(jobs.w.storage.root))
    assert script.main(["--once"]) == 0
    assert "done=" in capsys.readouterr().out and jobs.job(job)["status"] == "done"


def test_a_demoted_user_cannot_import_even_a_recent_file(jobs):
    """Backdating limits are not what stops them: staff may not import at all."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    w = jobs.w
    today = datetime.now(ZoneInfo("America/Toronto")).date().isoformat()
    job = jobs.queue(f"date,sku,units_sold,unit_price\n{today},DRY1,1,5.00\n".encode())
    w.sql("UPDATE memberships SET role = 'staff' WHERE tenant_id = %s", w.tenant)
    jobs.run()
    row = jobs.job(job)
    assert row["status"] == "dead" and "sales:import" in row["last_error"] and w.entries() == 3
