"""Garmin Connect access via the garminconnect library.

Only Garmin's login tokens are saved (in the data directory). Your Garmin password is
used once to log in and is never stored.

Garmin is both a weight *source* (``fetch_recent``) and a *destination* (``add_weight``).
"""
from __future__ import annotations

import shutil
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from garminconnect import Garmin, GarminConnectAuthenticationError

from .measurement import Measurement

LOOKBACK_DAYS = 30
MFA_TIMEOUT = 600


class GarminNotConnected(Exception):
    pass


def weigh_ins(response: dict[str, Any]) -> list[Measurement]:
    """All weigh-ins in a /weight/range response, oldest first."""
    out = [
        Measurement(
            grams=round(m["weight"]),
            timestamp=datetime.fromtimestamp(m["timestampGMT"] / 1000, tz=timezone.utc),
            source="garmin",
            ref=str(m.get("samplePk", "")),
            date=m.get("calendarDate") or summary.get("summaryDate"),
        )
        for summary in response.get("dailyWeightSummaries") or []
        for m in summary.get("allWeightMetrics") or []
        if m.get("weight") and m.get("timestampGMT")
    ]
    return sorted(out, key=lambda m: m.timestamp)


class GarminAccount:
    def __init__(self, token_dir: Path):
        self.token_dir = token_dir
        self._pending: tuple[Garmin, Any, float] | None = None
        self._lock = threading.Lock()

    @property
    def connected(self) -> bool:
        return (self.token_dir / "garmin_tokens.json").exists()

    @property
    def mfa_pending(self) -> bool:
        return self._pending is not None and time.time() - self._pending[2] < MFA_TIMEOUT

    def _save(self, garmin: Garmin) -> None:
        self.token_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        garmin.client.dump(str(self.token_dir))

    def login(self, email: str, password: str) -> bool:
        """Log in with email/password. Returns True if an MFA code is needed."""
        garmin = Garmin(email, password, return_on_mfa=True)
        status, state = garmin.login()
        with self._lock:
            if status == "needs_mfa":
                self._pending = (garmin, state, time.time())
                return True
            self._pending = None
        self._save(garmin)
        return False

    def submit_mfa(self, code: str) -> None:
        with self._lock:
            if not self.mfa_pending:
                self._pending = None
                raise GarminConnectAuthenticationError("MFA login expired, please log in again")
            garmin, state, _ = self._pending
            self._pending = None
        garmin.resume_login(state, code)
        self._save(garmin)

    def disconnect(self) -> None:
        self._pending = None
        shutil.rmtree(self.token_dir, ignore_errors=True)

    def _client(self) -> Garmin:
        if not self.connected:
            raise GarminNotConnected("Garmin is not connected")
        garmin = Garmin()
        try:
            # Refreshed tokens are written back to token_dir by the library.
            garmin.login(tokenstore=str(self.token_dir))
        except GarminConnectAuthenticationError as exc:
            raise GarminNotConnected(f"Garmin login expired, please reconnect ({exc})") from exc
        return garmin

    def fetch_recent(self) -> list[Measurement]:
        garmin = self._client()
        today = datetime.now(timezone.utc).date()
        start = today - timedelta(days=LOOKBACK_DAYS)
        return weigh_ins(garmin.get_weigh_ins(start.isoformat(), today.isoformat()))

    def add_weight(self, m: Measurement) -> None:
        """Record a weigh-in in Garmin Connect (shows as a manual entry).

        VERIFY against garminconnect 0.3.x: ``add_weigh_in(weight, unitKey, timestamp)``.
        The timestamp is a naive local-time ISO string, so set TZ in the container or
        Garmin will show the wrong local time.
        """
        garmin = self._client()
        garmin.add_weigh_in(
            weight=round(m.kg, 2),
            unitKey="kg",
            timestamp=m.local.strftime("%Y-%m-%dT%H:%M:%S"),
        )
