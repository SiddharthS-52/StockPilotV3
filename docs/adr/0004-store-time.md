# ADR 0004 — Store time: explicit zone, business dates, no server clock

- **Status:** accepted (implements plan step 1.6 / audit fix #5). The assumptions in section 3 can be revisited.
- **Date:** 2026-12-28
- **Code:** `backend/app/domain/store_clock.py`; 38 tests in `backend/tests/test_store_clock.py`.

## 1. Problem

V2 read the server's local date with `date.today()` in `logic.py` (defaults at lines 20 and 76), `store.py:344` (demo seeding) and `store.py:677` (physical counts). Only `app.py` converted to the store's zone. On a cloud server running UTC, a Toronto store's evening is already "tomorrow":

- a physical count entered at 8:30 pm on Oct 23 was stamped Oct 24, a date in the future for the store (proven by a test against V2's real code);
- a UTC server would treat Oct 23 as finished at 8:30 pm and could mark a sales day complete while the store is still trading, feeding false silent-stockout alerts;
- supplier order cut-offs were compared with the wrong hour of the day.

## 2. Decision

1. Every store has an **explicit IANA time zone** (`America/Toronto`). A missing or unknown zone is an error, never a default.
2. Instants are **timezone-aware** datetimes. A naive datetime is rejected as ambiguous.
3. A **business date** is the date in the store's zone, optionally after a **rollover** (`day_starts_at`, before 12:00) for stores that trade past midnight.
4. The only source of "now" is a `StoreClock`. The domain functions take the store date and wall-clock time as arguments (`engine.analyze(store, as_of, now_hour, now_minute)`); `engine.analyze_now(store, clock)` is the convenience form. The `date.today()` defaults are removed.
5. A test scans all backend code for `date.today()`, `datetime.today()`, `datetime.now()` without a zone, `datetime.utcnow()` and `Timestamp.now()/today()`; any occurrence fails the build.
6. Dates stored and compared are plain calendar dates, and "N days later" is calendar arithmetic, so daylight-saving days of 23 or 25 hours cannot shift a date. Tested across both 2026 transitions.
7. Database timestamps are `timestamptz` (UTC); `occurred_on` (ADR 0003) is derived with the clock at the moment of recording, from the store's configuration.

## 3. Assumptions to confirm later

- **Supplier cut-offs** (`order_cutoff`, `HH:MM`) are in the **store's** time zone. A supplier in another zone would need its own zone setting.
- **Rollover** defaults to 00:00. Stores that close after midnight should set it when they are onboarded.
- Process-level `TZ` of the server must not matter. A test runs the same calculation in child processes with UTC, Pacific, Eastern and Japan zones and requires identical results.

## 4. Consequences

- The Phase 2 import service gets `store_today` from `StoreClock` and passes it to `sales_import`, `receipts_import` and the ledger.
- The V2 code in `legacy_v2/` keeps its `date.today()` calls; it is a frozen oracle, not shipped.
- `tzdata` is a backend dependency (Windows and slim containers have no system zone database).
