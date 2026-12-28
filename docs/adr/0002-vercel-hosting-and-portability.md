# ADR 0002 — Vercel hosting and portability rules

- **Status:** accepted, conditional. The spike (`spikes/vercel-fastapi/FINDINGS.md`) found no blocker locally and in the docs, but the live deployment checks L1–L5 are still open. Phase 2 design waits on them.
- **Date:** 2026-12-28

## Context

The owner wants to build and pilot on Vercel and move to AWS/GCP/Azure after clients onboard. The blueprint assumed containers, Redis workers and system binaries. Vercel's current limits (function duration, bundle size, Python runtime, Postgres/storage/queue options, regions) have **not been verified** yet.

## Decision

1. Frontend (React + TypeScript) on Vercel.
2. Backend (FastAPI) on Vercel Python functions if the spike passes; otherwise a container on a non-AWS/GCP host (fallback).
3. PostgreSQL from a managed provider reachable through a pooler. Tenant context is set per transaction with `SET LOCAL`; the application connects as a restricted role so Row-Level Security applies.
4. Background work through a Postgres-backed job table drained by scheduled or queue-triggered functions in small chunks.
5. All platform access goes through adapters: `storage`, `queue`, `scheduler`, `secrets`. `domain/` and `services/` import none of them directly.
6. The backend must also run as a plain container; `docker compose up` is the local development environment.

## Spike acceptance (step 0.6)

- A function imports pandas and the V2 engine and returns a result within limits.
- A pooled Postgres connection works; an RLS policy isolates two test tenants using `SET LOCAL`.
- A scheduled or queued job runs and completes.
- A file is stored and read back through the `storage` adapter.
- Findings recorded: limits hit, regions, monthly cost, anything that failed. Outcome: **go** or **fallback**.

## Spike outcome (2026-12-28)

- Tenant isolation through transaction-local `set_config` and a Postgres job queue pass 13 tests, including 4 concurrent workers; a mutation check confirms the tests catch a broken RLS setup.
- The V2 engine fits in a function by size (171 MB deps vs 500 MB limit) but **not by speed**: `analyze` takes ~43 s at 1,000 SKUs and scales roughly n^2.5. It must be vectorised (plan step 1.9) and run as a job.
- Neon has no Canadian region; Supabase (plain Postgres only) is the first candidate to evaluate. Hobby plan is non-commercial, so Pro is needed before paying clients.
- Not yet verified: live deploy, real pooler, `yul1` on our plan, scheduled invocation, Blob adapter.

## Consequences

- Heavy analysis runs as a job and the API serves stored snapshots.
- No local OCR in functions; matches D6.
- Streamlit (`legacy_v2`) stays a local tool; the production admin console is part of the React app.
- Data residency is not promised until actual regions are confirmed.
