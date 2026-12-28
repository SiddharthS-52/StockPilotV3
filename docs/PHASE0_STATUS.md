# Phase 0 status

Last updated: 2026-12-28

| Step | Item | Status |
|---|---|---|
| 0.1 | Decisions recorded as ADRs | Done: `docs/adr/0001`, `0002` (D2 vendor and Postgres provider still open, pending the spike) |
| 0.2 | Repository, branch rules, CI skeleton | Repository linked and CI workflow added (`.github/workflows/legacy-v2-tests.yml`). Branch-protection rules must be set in GitHub settings by the repo owner |
| 0.3 | V2 copied into `legacy_v2/`, baseline tests run | Done on Python 3.14.3: **23 passed**. Also passes in CI on Python 3.12 and 3.14 (GitHub Actions, 2026-12-28) |
| 0.4 | Long-lead items (Meta/WhatsApp verification, cloud/Vercel account and billing alerts, OpenAI dev/prod projects, domain) | **Owner action needed**; none started |
| 0.5 | Collect real supplier invoices and a real store export | **Owner action needed**; keep out of git |
| 0.6 | Vercel feasibility spike | **Partly done.** Docs verified; isolation, job queue, storage adapter and engine tested locally (22 tests pass); engine scale measured. Live Vercel checks L1–L5 need your Vercel account. Findings: `spikes/vercel-fastapi/FINDINGS.md`, ADR 0002 |
| 0.7 | Auth vendor and Postgres provider chosen | Open. Evaluate Supabase (as plain Postgres) first because Neon has no Canadian region; auth vendor not yet compared |

## Baseline (step 0.3)

- Source: unmodified copy of V2 (`app.py`, `stockpilot/`, `tests/`, `docs/`, `sample_data/`, configs). The SQLite database and `__pycache__` were deliberately not copied.
- Environment: Python 3.14.3, pandas 2.3.3, numpy 2.5.5, PyMuPDF 1.28.2, reportlab 4.5.1, streamlit 1.69.0, pytest 9.2.0.
- Result: `23 passed`.

## Phase 0 exit check

Phase 0 is complete when 0.1–0.6 are done and the owner has confirmed the long-lead items are in progress. Phase 1 (engine fixes and extraction) starts after that.
