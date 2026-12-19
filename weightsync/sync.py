"""The sync job and the background scheduler that runs it."""
from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from .dreeve import DreeveClient, DreeveError
from .garmin import GarminAccount, GarminNotConnected, WeighIn
from .store import Store
from .zwift import ZwiftClient, ZwiftError

log = logging.getLogger(__name__)

DEFAULT_INTERVAL_HOURS = 4
HISTORY_LIMIT = 50
# When destinations disagree, the run is reported with the most important status.
STATUS_PRIORITY = ["error", "updated", "unchanged", "skipped"]


def now() -> datetime:
    return datetime.now(timezone.utc)


class Syncer:
    def __init__(
        self,
        store: Store,
        garmin: GarminAccount,
        zwift_factory: Callable[..., ZwiftClient] = ZwiftClient,
        dreeve_factory: Callable[..., DreeveClient] = DreeveClient,
    ):
        self.store = store
        self.garmin = garmin
        self.zwift_factory = zwift_factory
        self.dreeve_factory = dreeve_factory
        self._lock = threading.Lock()
        self._wake = threading.Event()

    # --- settings -----------------------------------------------------------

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

    def dreeve(self) -> DreeveClient | None:
        secrets = self.store.secrets.load()
        if not secrets.get("dreeve_url") or not secrets.get("dreeve_token"):
            return None
        return self.dreeve_factory(
            secrets["dreeve_url"], secrets["dreeve_token"], unit=secrets.get("dreeve_unit", "kg")
        )

    @property
    def has_destination(self) -> bool:
        secrets = self.store.secrets.load()
        return bool(secrets.get("zwift_password") or secrets.get("dreeve_token"))

    # --- sync ---------------------------------------------------------------

    def _record(self, status: str, message: str, grams: int | None = None) -> dict[str, Any]:
        event = {"time": now().isoformat(), "status": status, "message": message, "grams": grams}
        state = self.store.state.load()
        state["last_run"] = event
        state["history"] = [event, *state.get("history", [])][:HISTORY_LIMIT]
        self.store.state.save(state)
        log.info("sync %s: %s", status, message)
        return event

    def run(self, force: bool = False) -> dict[str, Any]:
        """Push the latest Garmin weigh-in to every connected destination.

        Scheduled runs only push weigh-ins that haven't been synced to that
        destination before, so a weight you change by hand in Zwift stays until
        your next weigh-in. ``force`` pushes the latest weigh-in regardless.
        """
        with self._lock:
            try:
                return self._run(force)
            except (GarminNotConnected, ZwiftError) as exc:
                return self._record("error", str(exc))
            except Exception as exc:  # keep the scheduler alive whatever happens
                log.exception("sync failed")
                return self._record("error", f"Unexpected error: {exc}")

    def _push(
        self,
        name: str,
        marker: str,
        weigh_in: WeighIn,
        force: bool,
        push: Callable[[], tuple[str, str]],
    ) -> tuple[str, str]:
        """Push to one destination. Never raises, so one failure can't block another."""
        if not force and self.store.state.load().get(marker) == weigh_in.sample_pk:
            return "skipped", f"{name}: already synced"
        try:
            status, message = push()
        except Exception as exc:
            if not isinstance(exc, (ZwiftError, DreeveError)):
                log.exception("%s sync failed", name)
            return "error", f"{name}: {exc}"
        # Only mark as synced on success, so failures are retried on the next run.
        self.store.state.update(**{marker: weigh_in.sample_pk})
        return status, f"{name}: {message}"

    def _run(self, force: bool) -> dict[str, Any]:
        zwift = self.zwift()
        dreeve = self.dreeve()
        if zwift is None and dreeve is None:
            return self._record("error", "Connect Zwift or Dreeve first")
        weigh_in = self.garmin.fetch_latest()
        if weigh_in is None:
            return self._record("skipped", "No weigh-ins in Garmin Connect in the last 30 days")
        self.store.state.update(latest_weigh_in=weigh_in.to_dict())
        when = weigh_in.timestamp.strftime("%Y-%m-%d %H:%M UTC")
        on = weigh_in.date or weigh_in.timestamp.date().isoformat()

        results: list[tuple[str, str]] = []

        if zwift is not None:

            def push_zwift() -> tuple[str, str]:
                if zwift.set_weight(weigh_in.grams):
                    return "updated", "weight updated"
                return "unchanged", "already had this weight"

            results.append(self._push("Zwift", "synced_sample_pk", weigh_in, force, push_zwift))

        if dreeve is not None:

            def push_dreeve() -> tuple[str, str]:
                created = dreeve.record_weight(weigh_in.grams, on)
                return "updated", f"{'recorded' if created else 'replaced'} weight for {on}"

            results.append(
                self._push("Dreeve", "dreeve_synced_sample_pk", weigh_in, force, push_dreeve)
            )

        status = min((s for s, _ in results), key=STATUS_PRIORITY.index)
        if status == "skipped":
            message = f"No new weigh-in since {when}"
        else:
            message = "; ".join(text for _, text in results) + f" (weigh-in at {when})"
        return self._record(status, message, weigh_in.grams)

    # --- scheduler ----------------------------------------------------------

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
            if self.garmin.connected and self.has_destination:
                self.run()

    def run_soon(self) -> None:
        """Make the scheduler run straight away, e.g. after an account is connected."""
        self.store.state.update(last_scheduled_run=None)
        self._wake.set()

    def start(self) -> None:
        threading.Thread(target=self._loop, name="scheduler", daemon=True).start()
