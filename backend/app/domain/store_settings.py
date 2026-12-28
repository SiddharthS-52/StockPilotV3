"""Per-store configuration that must be explicit: time zone and currency (decisions D9, ADR 0004)."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Mapping

from .currency import format_money, validate_currency
from .store_clock import StoreClock


@dataclass(frozen=True)
class StoreSettings:
    timezone: str
    currency: str
    day_starts_at: str = "00:00"

    def __post_init__(self) -> None:
        validate_currency(self.currency)
        StoreClock.from_config({"timezone": self.timezone, "day_starts_at": self.day_starts_at})   # validates both

    @classmethod
    def from_config(cls, config: Mapping) -> "StoreSettings":
        return cls(config.get("timezone"), config.get("currency"), str(config.get("day_starts_at") or "00:00"))

    def clock(self, now_fn: Callable[[], datetime] | None = None) -> StoreClock:
        return StoreClock.from_config({"timezone": self.timezone, "day_starts_at": self.day_starts_at}, now_fn)

    def money(self, value) -> str:
        return format_money(value, self.currency)
