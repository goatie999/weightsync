"""One scale reading, and the rule for recognising the same reading arriving twice.

Every service in the app speaks this type, so Eufy, Garmin, Zwift and Dreeve never
need to know about each other.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

# Two readings count as "the same weigh-in" when they are this close. The tolerances are
# deliberately loose: when we write a reading to Garmin, Garmin may round the weight to
# 0.1 kg or shift the timestamp (time-zone handling), and we must still recognise it as
# our own reading when it comes back, otherwise it would bounce between services forever.
SAME_GRAMS = 150
SAME_WINDOW = timedelta(hours=3)


@dataclass(frozen=True)
class Measurement:
    grams: int
    timestamp: datetime  # timezone-aware
    source: str  # "eufy" or "garmin": where the reading was first seen
    ref: str = ""  # source-specific id, for logs only
    date: str | None = None  # the source's own calendar date (YYYY-MM-DD), if it gives one

    @property
    def kg(self) -> float:
        return self.grams / 1000

    @property
    def on(self) -> str:
        """The calendar date this weigh-in belongs to (what Dreeve stores it under)."""
        return self.date or self.local.date().isoformat()

    @property
    def local(self) -> datetime:
        """The reading in the container's local time zone (set TZ in the environment)."""
        return self.timestamp.astimezone()

    def to_dict(self) -> dict[str, Any]:
        return {
            "grams": self.grams,
            "timestamp": self.timestamp.isoformat(),
            "source": self.source,
            "ref": self.ref,
            "date": self.date,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Measurement":
        ts = datetime.fromisoformat(d["timestamp"])
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        return cls(int(d["grams"]), ts, d.get("source", ""), d.get("ref", ""), d.get("date"))


def same_reading(a: Measurement, b: Measurement) -> bool:
    return abs(a.grams - b.grams) <= SAME_GRAMS and abs(a.timestamp - b.timestamp) <= SAME_WINDOW
