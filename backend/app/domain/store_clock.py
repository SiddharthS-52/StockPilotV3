"""The store's own clock (audit fix #5, plan step 1.6, ADR 0004).

V2 used `date.today()` in several places (`logic.py:20,76`, `store.py:344,677`), which is the
SERVER's local date. On a cloud server running UTC, every Canadian evening already belongs to
"tomorrow": a physical count entered at 8:30 pm Toronto time was stamped with the next day, and
supplier order cut-offs were compared with the wrong hour.

Rules:
* A store has an explicit IANA time zone (`America/Toronto`), never an assumption.
* Instants are timezone-AWARE datetimes. A naive datetime is rejected because it is ambiguous.
* The BUSINESS DATE of an instant is its date in the store's time zone, after an optional
  rollover (a store that closes at 2 am can say its business day starts at 04:00).
* Nothing in the domain may call `date.today()` or `datetime.now()` without a time zone; the
  only source of "now" is a `StoreClock`. tests/test_store_clock.py scans the code for violations.
* Dates are plain calendar dates; "N days later" is calendar arithmetic, so daylight-saving
  changes (23- and 25-hour days) cannot shift a date.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from typing import Callable, Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


class ClockError(ValueError):
    pass


def load_zone(name) -> ZoneInfo:
    if not isinstance(name, str) or not name.strip():
        raise ClockError("a store time zone is required (for example 'America/Toronto')")
    try:
        return ZoneInfo(name.strip())
    except (ZoneInfoNotFoundError, ValueError, OSError):
        raise ClockError(f"unknown time zone {name!r}; use an IANA name such as 'America/Toronto'") from None


def _check_rollover(rollover: time) -> time:
    if rollover.tzinfo is not None or rollover.second or rollover.microsecond:
        raise ClockError("rollover must be a plain HH:MM time")
    if rollover >= time(12, 0):
        raise ClockError("rollover must be before 12:00")
    return rollover


def business_date(instant: datetime, zone: ZoneInfo, rollover: time = time(0, 0)) -> date:
    """The store's business date for an aware instant."""
    if instant.tzinfo is None or instant.utcoffset() is None:
        raise ClockError("a naive datetime is ambiguous; pass a timezone-aware instant")
    local = instant.astimezone(zone)
    return (local - timedelta(hours=rollover.hour, minutes=rollover.minute)).date()


@dataclass(frozen=True)
class StoreMoment:
    day: date            # business date
    hour: int            # wall-clock hour in the store (what supplier order cut-offs compare with)
    minute: int
    local: datetime


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class StoreClock:
    timezone_name: str
    rollover: time = time(0, 0)
    now_fn: Callable[[], datetime] = field(default=_utc_now, compare=False, repr=False)

    def __post_init__(self) -> None:
        load_zone(self.timezone_name)
        _check_rollover(self.rollover)

    @classmethod
    def from_config(cls, config: Mapping, now_fn: Callable[[], datetime] | None = None) -> "StoreClock":
        """Build from store configuration: {'timezone': 'America/Toronto', 'day_starts_at': '04:00'}."""
        text = str(config.get("day_starts_at") or "00:00")
        try:
            rollover = time.fromisoformat(text)
        except ValueError:
            raise ClockError(f"day_starts_at must be HH:MM, got {text!r}") from None
        return cls(config.get("timezone"), rollover, now_fn or _utc_now)

    @property
    def zone(self) -> ZoneInfo:
        return load_zone(self.timezone_name)

    def moment(self, instant: datetime | None = None) -> StoreMoment:
        instant = self.now_fn() if instant is None else instant
        day = business_date(instant, self.zone, self.rollover)
        local = instant.astimezone(self.zone)
        return StoreMoment(day, local.hour, local.minute, local)

    def today(self) -> date:
        return self.moment().day

    def business_date(self, instant: datetime) -> date:
        return business_date(instant, self.zone, self.rollover)
