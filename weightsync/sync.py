"""The sync engine: read new weigh-ins from every source, send them to every other service.

Sources (where a reading can come from):  Eufy, Garmin
Destinations (where it is sent):          Zwift, Dreeve, Garmin

A reading is never sent back to the service that reported it, and a *ledger* of every
reading already handled stops a reading we wrote (e.g. into Garmin) from being mistaken
for a new weigh-in when it is read back. Each reading has an *outbox* entry listing the
destinations still owed it, so a failure in one service is retried on the next run
without re-sending to the others.
"""
from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from .dreeve import DreeveClient, DreeveError
from .eufy import EufyClient, EufyError
from .garmin import GarminAccount, GarminNotConnected
from .measurement import Measurement, same_reading
from .store import Store
from .zwift import ZwiftClient, ZwiftError

log = logging.getLogger(__name__)

DEFAULT_INTERVAL_HOURS = 4
HISTORY_LIMIT = 50
LEDGER_LIMIT = 200
LOOKBACK = timedelta(days=30)
MAX_TRIES = 5
OUTBOX_MAX_AGE = timedelta(days=14)
SOURCE_ORDER = {"eufy": 0, "garmin": 1}
# Safe to repeat for the same reading. Garmin is not: a second write adds a second entry.
IDEMPOTENT_SINKS = {"zwift", "dreeve"}
EXPECTED_ERRORS = (GarminNotConnected, EufyError, ZwiftError, DreeveError)


def now() -> datetime:
    return datetime.now(timezone.utc)


# --- sources and destinations -------------------------------------------------


class _GarminSource:
    name = "garmin"

    def __init__(self, account: GarminAccount):
        self.account = account

    def fetch(self) -> list[Measurement]:
        return self.account.fetch_recent()


class _EufySource:
    name = "eufy"

    def __init__(self, client: EufyClient):
        self.client = client

    def fetch(self) -> list[Measurement]:
        return self.client.fetch_recent(now() - LOOKBACK)


class _ZwiftSink:
    name = "zwift"
    latest_only = True  # Zwift only holds the current weight, not a history

    def __init__(self, client: ZwiftClient):
        self.client = client

    def push(self, m: Measurement) -> None:
        self.client.set_weight(m.grams)


class _GarminSink:
    name = "garmin"
    latest_only = False

    def __init__(self, account: GarminAccount):
        self.account = account

    def push(self, m: Measurement) -> None:
        self.account.add_weight(m)


class _DreeveSink:
    name = "dreeve"
    latest_only = False  # Dreeve keeps one weight per date; send in order so the last one wins

    def __init__(self, client: DreeveClient):
        self.client = client

    def push(self, m: Measurement) -> None:
        self.client.record_weight(m.grams, m.on)


@dataclass
class Entry:
    """A reading and the destinations that still owe it."""

    m: Measurement
    seen_in: set[str]
    pending: list[str] = field(default_factory=list)
    tries: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {"m": self.m.to_dict(), "seen_in": sorted(self.seen_in), "pending": self.pending, "tries": self.tries}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Entry":
        return cls(Measurement.from_dict(d["m"]), set(d.get("seen_in", [])), list(d.get("pending", [])), d.get("tries", 0))


class Syncer:
    def __init__(
        self,
        store: Store,
        garmin: GarminAccount,
        zwift_factory: Callable[..., ZwiftClient] = ZwiftClient,
        eufy_factory: Callable[..., EufyClient] = EufyClient,
        dreeve_factory: Callable[..., DreeveClient] = DreeveClient,
    ):
        self.store = store
        self.garmin = garmin
        self.zwift_factory = zwift_factory
        self.eufy_factory = eufy_factory
        self.dreeve_factory = dreeve_factory
        self._lock = threading.Lock()
        self._wake = threading.Event()

    # --- settings and connections -------------------------------------------

    @property
    def interval_hours(self) -> float:
        return float(self.store.state.load().get("interval_hours", DEFAULT_INTERVAL_HOURS))

    def set_interval_hours(self, hours: float) -> None:
        self.store.state.update(interval_hours=hours)
        self._wake.set()

    def zwift(self) -> ZwiftClient | None:
        secrets = self.store.secrets.load()
        if not secrets.get("zwift_email") or not secrets.get("zwift_password"):
            return None
        return self.zwift_factory(
            secrets["zwift_email"],
            secrets["zwift_password"],
            tokens=secrets.get("zwift_tokens"),
            on_tokens=lambda tokens: self.store.secrets.update(zwift_tokens=tokens),
        )

    def eufy(self) -> EufyClient | None:
        secrets = self.store.secrets.load()
        if not secrets.get("eufy_email") or not secrets.get("eufy_password"):
            return None
        return self.eufy_factory(
            secrets["eufy_email"],
            secrets["eufy_password"],
            tokens=secrets.get("eufy_tokens"),
            on_tokens=lambda tokens: self.store.secrets.update(eufy_tokens=tokens),
        )

    def dreeve(self) -> DreeveClient | None:
        secrets = self.store.secrets.load()
        if not secrets.get("dreeve_url") or not secrets.get("dreeve_token"):
            return None
        return self.dreeve_factory(
            secrets["dreeve_url"], secrets["dreeve_token"], unit=secrets.get("dreeve_unit", "kg")
        )

    def forget_sink(self, name: str) -> None:
        """Call when a destination is disconnected, so reconnecting it later sends it the latest reading."""
        state = self.store.state.load()
        known = [n for n in state.get("known_sinks", []) if n != name]
        self.store.state.update(known_sinks=known)

    def _sources(self) -> list:
        sources: list = []
        if self.garmin.connected:
            sources.append(_GarminSource(self.garmin))
        eufy = self.eufy()
        if eufy:
            sources.append(_EufySource(eufy))
        return sources

    def _sinks(self) -> list:
        sinks: list = []
        zwift = self.zwift()
        if zwift:
            sinks.append(_ZwiftSink(zwift))
        dreeve = self.dreeve()
        if dreeve:
            sinks.append(_DreeveSink(dreeve))
        if self.garmin.connected:
            sinks.append(_GarminSink(self.garmin))
        return sinks

    def ready(self) -> bool:
        """True when there is at least one source and one destination other than itself."""
        sources = {s.name for s in self._sources()}
        sinks = {s.name for s in self._sinks()}
        return any(sinks - {src} for src in sources)

    # --- sync -----------------------------------------------------------------

    def _record(self, status: str, message: str, grams: int | None = None) -> dict[str, Any]:
        event = {"time": now().isoformat(), "status": status, "message": message, "grams": grams}
        state = self.store.state.load()
        state["last_run"] = event
        state["history"] = [event, *state.get("history", [])][:HISTORY_LIMIT]
        self.store.state.save(state)
        log.info("sync %s: %s", status, message)
        return event

    def run(self, force: bool = False) -> dict[str, Any]:
        """Collect new weigh-ins from every source and send them on.

        ``force`` (the "Sync now" button) also re-sends the latest reading to Zwift and
        Dreeve even if it was handled before. It never re-writes to Garmin.
        """
        with self._lock:
            try:
                return self._run(force)
            except Exception as exc:  # keep the scheduler alive whatever happens
                log.exception("sync failed")
                return self._record("error", f"Unexpected error: {exc}")

    def _fresh(self, fetched: list[Measurement], ledger: list[Measurement]) -> list[Entry]:
        """Readings not seen before, merging the same weigh-in reported by two sources."""
        entries: list[Entry] = []
        for m in fetched:
            twin = next((e for e in entries if same_reading(e.m, m)), None)
            if twin:
                twin.seen_in.add(m.source)
            elif not any(same_reading(known, m) for known in ledger):
                entries.append(Entry(m, {m.source}))
        return entries

    def _run(self, force: bool) -> dict[str, Any]:
        sources, sinks = self._sources(), self._sinks()
        if not sources:
            return self._record("error", "Connect Eufy or Garmin so there is a weight source")
        if not sinks:
            return self._record("error", "Connect Zwift, Dreeve or Garmin so there is somewhere to send weights")
        sink_names = {s.name for s in sinks}

        state = self.store.state.load()
        ledger = [Measurement.from_dict(d) for d in state.get("ledger", [])]
        outbox = [Entry.from_dict(d) for d in state.get("outbox", [])]

        errors: list[str] = []
        fetched: list[Measurement] = []
        seen: dict[str, list[Measurement]] = {}
        for src in sources:
            try:
                seen[src.name] = src.fetch()
                fetched.extend(seen[src.name])
            except Exception as exc:
                if not isinstance(exc, EXPECTED_ERRORS):
                    log.exception("fetching from %s failed", src.name)
                errors.append(f"{src.name}: {exc}")
        fetched.sort(key=lambda m: (m.timestamp, SOURCE_ORDER.get(m.source, 9)))
        if fetched:
            self.store.state.update(latest_weigh_in=fetched[-1].to_dict())

        entries = self._fresh(fetched, ledger)
        if not ledger and not outbox and len(entries) > 1:
            # First run: don't replay a month of history into every service. Remember the
            # older readings so they are never treated as new, and send only the latest.
            ledger.extend(e.m for e in entries[:-1])
            entries = entries[-1:]
        for e in entries:
            e.pending = [n for n in sink_names if n not in e.seen_in]
            ledger.append(e.m)
        outbox.extend(entries)

        known = state.get("known_sinks")
        newly = (sink_names & IDEMPOTENT_SINKS) - set(known) if known is not None else set()
        if newly and fetched:
            # A destination was connected since the last run: give it the latest reading,
            # but don't touch the ones that already have it.
            newest = fetched[-1]
            twin = next((e for e in outbox if same_reading(e.m, newest)), None)
            if twin:
                twin.pending = sorted(set(twin.pending) | (newly - twin.seen_in))
            else:
                outbox.append(Entry(newest, {newest.source}, sorted(newly - {newest.source})))
        if force and fetched and not entries:
            newest = fetched[-1]
            if not any(same_reading(e.m, newest) for e in outbox):
                outbox.append(Entry(newest, {newest.source}, sorted(sink_names & IDEMPOTENT_SINKS - {newest.source})))

        cutoff = now() - OUTBOX_MAX_AGE
        for e in outbox:
            e.pending = [n for n in e.pending if n in sink_names]
        outbox = [e for e in outbox if e.pending and e.m.timestamp >= cutoff]
        outbox.sort(key=lambda e: e.m.timestamp)

        delivered: list[tuple[str, Measurement]] = []
        for sink in sinks:
            owed = [e for e in outbox if sink.name in e.pending]
            if sink.latest_only and owed:
                for older in owed[:-1]:
                    older.pending.remove(sink.name)  # superseded by a newer reading
                owed = owed[-1:]
            for e in owed:
                try:
                    sink.push(e.m)
                except Exception as exc:
                    if not isinstance(exc, EXPECTED_ERRORS):
                        log.exception("sending to %s failed", sink.name)
                    e.tries += 1
                    errors.append(f"{sink.name}: {exc}")
                    if e.tries >= MAX_TRIES:
                        e.pending.clear()
                        errors.append(f"giving up on the {e.m.kg:.1f} kg reading after {MAX_TRIES} tries")
                    break  # keep this destination's readings in order
                e.pending.remove(sink.name)
                delivered.append((sink.name, e.m))

        outbox = [e for e in outbox if e.pending]
        self.store.state.update(
            ledger=[m.to_dict() for m in ledger[-LEDGER_LIMIT:]],
            outbox=[e.to_dict() for e in outbox],
            known_sinks=sorted(sink_names),
        )
        return self._summarise(delivered, errors, seen)

    @staticmethod
    def _describe(seen: dict[str, list[Measurement]]) -> str:
        """What each source reported, so "nothing new" can be told apart from "nothing found"."""
        parts = []
        for name, got in seen.items():
            if got:
                last = got[-1]
                parts.append(
                    f"{name.title()}: {len(got)} reading{'s' if len(got) != 1 else ''} in the last "
                    f"{LOOKBACK.days} days, latest {last.kg:.1f} kg at {last.timestamp:%Y-%m-%d %H:%M} UTC"
                )
            else:
                parts.append(f"{name.title()}: no readings in the last {LOOKBACK.days} days")
        return "; ".join(parts)

    def _summarise(
        self,
        delivered: list[tuple[str, Measurement]],
        errors: list[str],
        seen: dict[str, list[Measurement]] | None = None,
    ) -> dict[str, Any]:
        by_reading: dict[Measurement, list[str]] = {}
        for name, m in delivered:
            by_reading.setdefault(m, []).append(name)
        parts = [
            f"{m.kg:.1f} kg from {m.source.title()} sent to {', '.join(n.title() for n in names)}"
            for m, names in by_reading.items()
        ]
        grams = list(by_reading)[-1].grams if by_reading else None
        if errors:
            return self._record("error", "; ".join(parts + errors), grams)
        if parts:
            return self._record("updated", "; ".join(parts), grams)
        detail = f" ({self._describe(seen)})" if seen else ""
        if "eufy" in seen:
            detail += " Eufy only has a weigh-in once the Eufy Life app on your phone has synced it."
        return self._record("skipped", f"No new weigh-ins{detail}")

    # --- scheduler (unchanged) ---------------------------------------------

    def next_run(self) -> datetime:
        last = self.store.state.load().get("last_scheduled_run")
        if not last:
            return now()
        return datetime.fromisoformat(last) + timedelta(hours=self.interval_hours)

    def _loop(self) -> None:
        while True:
            wait = (self.next_run() - now()).total_seconds()
            if wait > 0:
                self._wake.wait(timeout=min(wait, 3600))
                self._wake.clear()
                continue
            self.store.state.update(last_scheduled_run=now().isoformat())
            if self.ready():
                self.run()

    def run_soon(self) -> None:
        """Make the scheduler run straight away, e.g. after an account is connected."""
        self.store.state.update(last_scheduled_run=None)
        self._wake.set()

    def start(self) -> None:
        threading.Thread(target=self._loop, name="scheduler", daemon=True).start()
