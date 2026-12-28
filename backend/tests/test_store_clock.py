"""Audit fix #5: every business date comes from the store's own clock, never the server's."""
from __future__ import annotations

import ast
import os
import subprocess
import sys
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from app.domain import engine
from app.domain.ledger import Ledger
from app.domain.sales_import import analyze_sales_file
from app.domain.store_clock import ClockError, StoreClock, business_date, load_zone
from tests.support.frames import frames_from_dataset
from app.domain.legacy_names import neutralize_store
from tests.support.legacy import legacy_logic, legacy_store, legacy_synth
from tests.support.scenarios import TODAY as V2_TODAY, fresh_store

BACKEND = Path(__file__).resolve().parents[1]
UTC = timezone.utc


def utc(*args) -> datetime:
    return datetime(*args, tzinfo=UTC)


# ---------------------------------------------------------------- the V2 bug, proven

def test_v2_stamps_a_count_with_the_servers_date_not_the_stores(tmp_path, monkeypatch):
    """A cloud server in UTC says Oct 24 while a Toronto store is still on Oct 23 (8:30 pm)."""
    db = tmp_path / "s.sqlite3"
    fresh_store(db)
    issue = legacy_store.load(db)["staged_issues"].query("issue_type == 'impossible_count'").iloc[0]

    class ServerDate(date):                      # what date.today() returns on a UTC server at that moment
        @classmethod
        def today(cls):
            return cls(2026, 10, 24)

    monkeypatch.setattr(legacy_store, "date", ServerDate)
    legacy_store.resolve_staged(issue.issue_id, action="count", verified_count=999, path=db)
    moves = legacy_store.load(db)["movements"]
    adjustment = moves[moves.source == "physical-count"].iloc[0]
    assert adjustment.date == "2026-10-24"        # the store's own date is Oct 23: the count is dated in the future


def test_v3_dates_the_same_count_with_the_stores_date():
    clock = StoreClock("America/Toronto", now_fn=lambda: utc(2026, 10, 24, 0, 30))     # 8:30 pm Oct 23 in Toronto
    ledger = Ledger()
    ledger.post_opening("A", date(2026, 10, 1), 5)
    count = ledger.record_count("A", clock.today(), 9)
    assert count.counted_on == date(2026, 10, 23)
    assert [e.occurred_on for e in ledger.entries if e.source_type == "count"] == [date(2026, 10, 23)]


# ---------------------------------------------------------------- business dates

@pytest.mark.parametrize("zone,instant,expected_day,expected_hm", [
    ("America/Toronto", utc(2026, 10, 24, 0, 30), date(2026, 10, 23), (20, 30)),     # UTC says tomorrow
    ("America/Vancouver", utc(2026, 10, 24, 0, 30), date(2026, 10, 23), (17, 30)),
    ("America/Toronto", utc(2026, 10, 24, 5, 30), date(2026, 10, 24), (1, 30)),      # Toronto past midnight...
    ("America/Vancouver", utc(2026, 10, 24, 5, 30), date(2026, 10, 23), (22, 30)),   # ...Vancouver still yesterday
    ("America/Halifax", utc(2026, 10, 24, 2, 59), date(2026, 10, 23), (23, 59)),
    ("America/Halifax", utc(2026, 10, 24, 3, 0), date(2026, 10, 24), (0, 0)),
    ("America/St_Johns", utc(2026, 10, 24, 2, 29), date(2026, 10, 23), (23, 59)),   # half-hour offset
    ("UTC", utc(2026, 10, 24, 0, 30), date(2026, 10, 24), (0, 30)),
])
def test_business_date_and_wall_clock_in_the_store_zone(zone, instant, expected_day, expected_hm):
    moment = StoreClock(zone).moment(instant)
    assert (moment.day, (moment.hour, moment.minute)) == (expected_day, expected_hm)


def test_the_same_instant_expressed_in_another_offset_gives_the_same_date():
    jst = timezone(timedelta(hours=9))
    instant = datetime(2026, 10, 24, 9, 30, tzinfo=jst)                  # = 00:30 UTC
    assert StoreClock("America/Toronto").business_date(instant) == date(2026, 10, 23)


@pytest.mark.parametrize("instant,expected_day", [
    (utc(2026, 11, 1, 3, 59), date(2026, 10, 31)),     # 23:59 EDT, the night clocks go back
    (utc(2026, 11, 1, 4, 0), date(2026, 11, 1)),       # 00:00 EDT
    (utc(2026, 11, 1, 5, 30), date(2026, 11, 1)),      # 01:30 EDT (first)
    (utc(2026, 11, 1, 6, 30), date(2026, 11, 1)),      # 01:30 EST (second, the repeated hour)
    (utc(2026, 11, 2, 4, 59), date(2026, 11, 1)),      # 23:59 EST: this day lasted 25 hours
    (utc(2026, 11, 2, 5, 0), date(2026, 11, 2)),
    (utc(2026, 3, 8, 4, 59), date(2026, 3, 7)),        # spring forward: 23:59 EST
    (utc(2026, 3, 8, 5, 0), date(2026, 3, 8)),
    (utc(2026, 3, 9, 3, 59), date(2026, 3, 8)),        # 23:59 EDT: this day lasted 23 hours
    (utc(2026, 3, 9, 4, 0), date(2026, 3, 9)),
])
def test_daylight_saving_never_shifts_a_business_date(instant, expected_day):
    assert StoreClock("America/Toronto").business_date(instant) == expected_day


def test_calendar_arithmetic_is_unaffected_by_daylight_saving():
    assert date(2026, 11, 1) + timedelta(days=1) == date(2026, 11, 2)
    clock = StoreClock("America/Toronto")
    assert clock.business_date(utc(2026, 11, 2, 5, 0)) - clock.business_date(utc(2026, 11, 1, 4, 0)) == timedelta(days=1)


def test_a_store_that_trades_past_midnight_can_start_its_day_later():
    clock = StoreClock("America/Toronto", rollover=time(4, 0))
    assert clock.moment(utc(2026, 10, 24, 6, 15)).day == date(2026, 10, 23)              # 02:15 Oct 24 still Oct 23's trading
    late = clock.moment(utc(2026, 10, 24, 6, 15))
    assert (late.hour, late.minute) == (2, 15)                                          # wall clock is the real time
    assert clock.moment(utc(2026, 10, 24, 8, 0)).day == date(2026, 10, 24)              # 04:00 starts Oct 24


# ---------------------------------------------------------------- explicit configuration

@pytest.mark.parametrize("bad", [None, "", "  ", "Toronto", "Mars/Olympus", 5])
def test_a_missing_or_unknown_time_zone_is_an_error(bad):
    with pytest.raises(ClockError):
        StoreClock(bad)
    with pytest.raises(ClockError):
        StoreClock.from_config({"timezone": bad})


def test_a_naive_datetime_is_rejected_everywhere():
    with pytest.raises(ClockError, match="naive"):
        business_date(datetime(2026, 10, 24, 0, 30), ZoneInfo("America/Toronto"))
    with pytest.raises(ClockError, match="naive"):
        StoreClock("America/Toronto", now_fn=lambda: datetime(2026, 10, 24, 0, 30)).today()


def test_config_and_rollover_validation():
    clock = StoreClock.from_config({"timezone": "America/Vancouver", "day_starts_at": "03:30"})
    assert clock.rollover == time(3, 30) and clock.zone == load_zone("America/Vancouver")
    assert StoreClock.from_config({"timezone": "UTC"}).rollover == time(0, 0)
    for bad in ({"timezone": "UTC", "day_starts_at": "25:00"}, {"timezone": "UTC", "day_starts_at": "12:00"},
                {"timezone": "UTC", "day_starts_at": "soon"}):
        with pytest.raises(ClockError):
            StoreClock.from_config(bad)


def test_the_default_clock_reads_real_time_in_the_store_zone():
    moment = StoreClock("America/Toronto").moment()
    assert moment.local.tzinfo is not None and abs(moment.local - datetime.now(UTC)) < timedelta(seconds=5)


# ---------------------------------------------------------------- the process time zone is irrelevant

def test_results_do_not_depend_on_the_servers_time_zone():
    """Run the same calculation in child processes whose TZ is UTC, Pacific, Eastern and Japan."""
    code = ("import sys; sys.path.insert(0, sys.argv[1])\n"
            "import time\n"
            "from datetime import datetime, timezone\n"
            "from app.domain.store_clock import StoreClock\n"
            "i = datetime(2026, 10, 24, 5, 30, tzinfo=timezone.utc)\n"
            "print(StoreClock('America/Toronto').business_date(i), StoreClock('America/Vancouver').business_date(i), time.timezone)\n")
    seen, server_offsets = set(), set()
    for tz in ("UTC0", "PST8PDT", "EST5EDT", "JST-9"):
        out = subprocess.run([sys.executable, "-c", code, str(BACKEND)], capture_output=True, text=True,
                             env={**os.environ, "TZ": tz, "PYTHONDONTWRITEBYTECODE": "1"}, check=True).stdout.split()
        seen.add(tuple(out[:2]))
        server_offsets.add(out[2])
    assert seen == {("2026-10-24", "2026-10-23")}
    if len(server_offsets) < 2:
        pytest.skip("this platform ignored the TZ variable, so the check above did not vary the server zone")


# ---------------------------------------------------------------- consequences for the engine and imports

def _store():
    return neutralize_store(frames_from_dataset(legacy_synth.dataset(V2_TODAY), V2_TODAY))


def test_the_engine_requires_the_store_date_and_time():
    with pytest.raises(TypeError):
        engine.analyze(_store())
    with pytest.raises(TypeError):
        engine.analyze(_store(), V2_TODAY)                  # no wall-clock hour either
    with pytest.raises(TypeError):
        engine.daily_stock(_store())


def test_analyze_now_uses_the_stores_date_and_wall_clock_not_the_servers():
    store = _store()
    clock = StoreClock("America/Toronto", now_fn=lambda: utc(2026, 10, 24, 0, 30))        # Oct 23, 20:30 in Toronto
    right = engine.analyze_now(store, clock)
    explicit = engine.analyze(store, date(2026, 10, 23), 20, 30)
    wrong = engine.analyze(store, date(2026, 10, 24), 0, 30)                              # a UTC server's view
    assert right["order_lines"].equals(explicit["order_lines"])
    cols = ["supplier_id", "sku", "order_day", "delivery_day"]
    assert not right["order_lines"][cols].equals(wrong["order_lines"][cols])             # the wrong date gives other order and delivery days


def test_a_day_is_not_complete_while_the_store_is_still_in_it():
    """At 8:30 pm in Toronto a UTC server already thinks Oct 23 is over, so it would call the day complete."""
    catalog = ["A", "B"]
    rows = [{"date": "2026-10-23", "sku": s, "units_sold": 1, "unit_price_cad": "2"} for s in catalog]
    clock = StoreClock("America/Toronto", now_fn=lambda: utc(2026, 10, 24, 0, 30))
    right = analyze_sales_file(rows, catalog, opening_date=date(2026, 10, 22), store_today=clock.today())
    wrong = analyze_sales_file(rows, catalog, opening_date=date(2026, 10, 22), store_today=date(2026, 10, 24))
    assert right.days[date(2026, 10, 23)].status == "in_progress"
    assert wrong.days[date(2026, 10, 23)].status == "complete"


# ---------------------------------------------------------------- no bare "today" anywhere in the domain

def bare_clock_calls(source: str) -> list[str]:
    """Calls that read the server's local date or time without a zone."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
            continue
        owner = node.func.value
        owner_name = owner.id if isinstance(owner, ast.Name) else owner.attr if isinstance(owner, ast.Attribute) else ""
        attr = node.func.attr
        no_args = not node.args and not node.keywords
        if (owner_name in ("date", "datetime") and attr == "today") \
                or (owner_name == "datetime" and attr == "now" and no_args) \
                or (owner_name == "datetime" and attr == "utcnow") \
                or (owner_name == "Timestamp" and attr in ("now", "today") and no_args):
            found.append(f"line {node.lineno}: {owner_name}.{attr}()")
    return found


def test_the_scanner_itself_catches_bare_clock_calls():
    bad = "from datetime import date, datetime\nx = date.today()\ny = datetime.now()\nz = datetime.utcnow()\n"
    assert len(bare_clock_calls(bad)) == 3
    good = "from datetime import datetime, timezone\nx = datetime.now(timezone.utc)\n"
    assert bare_clock_calls(good) == []


def test_no_domain_code_reads_the_server_clock():
    offenders = {}
    for path in sorted((BACKEND / "app").rglob("*.py")):
        hits = bare_clock_calls(path.read_text(encoding="utf-8"))
        if hits:
            offenders[str(path.relative_to(BACKEND))] = hits
    assert offenders == {}
