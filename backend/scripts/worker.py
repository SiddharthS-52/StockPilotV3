"""Run background jobs. For hosts with a long-running process; on Vercel the scheduler calls /internal/jobs/drain instead.

    python scripts/worker.py            # keep polling
    python scripts/worker.py --once     # drain what is ready, then exit (cron, CI)

Needs WORKER_DATABASE_URL (the stockpilot_worker role). STORAGE_DIR is optional (needed by the import job).
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.persistence.db import connect   # noqa: E402
from app.persistence.job_handlers import DEFAULT_HANDLERS   # noqa: E402
from app.persistence.jobs import drain   # noqa: E402
from app.persistence.storage import LocalDirectoryStorage   # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--poll-seconds", type=float, default=5)
    args = ap.parse_args(argv)
    storage = LocalDirectoryStorage(os.environ["STORAGE_DIR"]) if os.environ.get("STORAGE_DIR") else None
    with connect(os.environ["WORKER_DATABASE_URL"]) as conn:
        while True:
            stats = drain(conn, DEFAULT_HANDLERS, services={"storage": storage})
            print(f"claimed={stats.claimed} done={stats.done} retried={stats.retried} dead={stats.dead} lost={stats.lost}", flush=True)
            if args.once:
                return 0
            if stats.claimed == 0:
                time.sleep(args.poll_seconds)


if __name__ == "__main__":
    sys.exit(main())
