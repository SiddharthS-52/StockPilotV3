# ADR 0002 — Vercel hosting and portability rules

- **Status:** proposed (confirmed or replaced by the outcome of the Phase 0 Vercel spike, plan step 0.6)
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

## Consequences

- Heavy analysis runs as a job and the API serves stored snapshots.
- No local OCR in functions; matches D6.
- Streamlit (`legacy_v2`) stays a local tool; the production admin console is part of the React app.
- Data residency is not promised until actual regions are confirmed.
