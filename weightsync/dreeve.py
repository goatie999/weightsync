"""Minimal client for Dreeve's HTTP API (https://docs.dreeve.app/api/).

Dreeve is a self-hosted fitness dashboard. Weight is recorded per calendar
date, in the unit set under Dreeve's Appearance settings (kg or lb).
"""
from __future__ import annotations

from typing import Any

import requests

TIMEOUT = 20
GRAMS_PER_UNIT = {"kg": 1000.0, "lb": 453.59237}
TOLERANCE = 0.06  # Dreeve may store fewer decimals than we send


class DreeveError(Exception):
    pass


class DreeveAuthError(DreeveError):
    """Dreeve rejected the API key."""


class DreeveClient:
    def __init__(
        self,
        base_url: str,
        token: str,
        unit: str = "kg",
        session: requests.Session | None = None,
    ):
        if unit not in GRAMS_PER_UNIT:
            raise DreeveError(f"Unknown unit {unit!r}, expected kg or lb")
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.unit = unit
        self.http = session or requests.Session()

    def _request(self, method: str, path: str, **kwargs: Any) -> requests.Response:
        try:
            response = self.http.request(
                method,
                self.base_url + path,
                headers={"Accept": "application/json", "Authorization": f"Bearer {self.token}"},
                timeout=TIMEOUT,
                **kwargs,
            )
        except requests.RequestException as exc:
            raise DreeveError(f"Could not reach Dreeve: {exc}") from exc
        if response.status_code == 401:
            raise DreeveAuthError("Dreeve rejected the API key")
        return response

    @staticmethod
    def _detail(response: requests.Response) -> str:
        try:
            message = response.json().get("message")
        except (ValueError, AttributeError):
            message = None
        return f": {message}" if message else ""

    def check(self) -> None:
        """Verify the URL and key. Raises DreeveError / DreeveAuthError."""
        response = self._request("GET", "/api/v1/status")
        if not response.ok:
            raise DreeveError(f"Dreeve status check failed (HTTP {response.status_code})")
        try:
            app = response.json().get("app")
        except (ValueError, AttributeError):
            app = None
        if app != "dreeve":
            raise DreeveError("That URL does not look like a Dreeve instance")

    def record_weight(self, grams: int, on: str) -> bool:
        """Record the weight for a YYYY-MM-DD date.

        Returns True if a new measurement was created, False if one already
        existed for that date and was replaced.
        """
        value = round(grams / GRAMS_PER_UNIT[self.unit], 2)
        response = self._request("POST", "/api/v1/athlete/weights", json={"weight": value, "on": on})
        if response.status_code not in (200, 201):
            raise DreeveError(
                f"Dreeve rejected the weight (HTTP {response.status_code}{self._detail(response)})"
            )
        try:
            body = response.json()
            stored = float(body["weight"])
            stored_on = body["on"]
        except (ValueError, KeyError, TypeError):
            raise DreeveError("Dreeve response did not contain the stored measurement") from None
        if stored_on != on or abs(stored - value) > TOLERANCE:
            raise DreeveError(
                f"Dreeve stored {stored:g} {self.unit} on {stored_on}, "
                f"expected {value:g} {self.unit} on {on}"
            )
        return response.status_code == 201
