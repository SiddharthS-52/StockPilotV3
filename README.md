# StockPilot V3

Cloud-hosted, multi-tenant inventory intelligence for independent grocery and convenience stores, with a web dashboard, an AI analyst and a WhatsApp interface.

**Principle:** the deterministic engine owns the numbers. AI explains and prepares. Business rules and human approvals decide what actually changes.

## Status

Planning and Phase 0. No V3 application code yet.

| Path | What it is |
|---|---|
| `V3_BUILD_PLAN.md` | Gap analysis (V2 vs V3) and the step-wise build plan |
| `docs/adr/` | Architecture decision records |
| `docs/PHASE0_STATUS.md` | Current phase progress |
| `legacy_v2/` | Unmodified copy of the StockPilot V2 prototype (Streamlit + SQLite). Source of the business logic to extract; kept runnable as an internal test tool |
| `.github/workflows/` | CI |

## Running the V2 baseline tests

```bash
cd legacy_v2
python -m pip install -r requirements-dev.txt
python -m pytest
```

## Planned layout

`backend/` (FastAPI), `frontend/` (React + TypeScript), `infra/`, `spikes/`. See section 7 of the plan.
