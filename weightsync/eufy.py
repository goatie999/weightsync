"""Minimal client for the (unofficial) EufyLife cloud API.

Request and response shapes follow https://github.com/m4ary/eufylife-api-hacs
(custom_components/eufylife_api: cloud.py, const.py, sensor.py):

    POST https://home-api.eufylife.com/v1/user/v2/email/login/     log in (res_code == 1 on success)
    GET  https://api.eufylife.com/v1/device/data?after=<unix ts>   scale readings after a timestamp

A reading looks like ``{"customer_id": ..., "update_time": <unix s>, "scale_data": {"weight": 742, ...}}``
where ``weight`` is in tenths of a kilogram (742 means 74.2 kg).

``python -m weightsync.probe_eufy`` prints the raw responses if the API ever changes.
"""
from __future__ import annotations

import logging
import os
import time
from datetime import datetime, timezone
from typing import Any, Callable

import requests

from .measurement import Measurement

log = logging.getLogger(__name__)

AUTH_BASE_URL = "https://home-api.eufylife.com/v1"
API_BASE_URL = "https://api.eufylife.com"
# The EufyLife app's own client identifiers, published in the reference integration's const.py.
CLIENT_ID = "eufy-app"
CLIENT_SECRET = "8FHf22gaTKu7MZXqz5zytw"
APP_VERSION = "3.3.12"
DEFAULT_COUNTRY = "US"  # the reference integration's default; set EUFY_COUNTRY to your account's country

TIMEOUT = 20
REFRESH_MARGIN = 3600
DEFAULT_TOKEN_LIFETIME = 2_592_000  # 30 days, as reported by the API
GRAMS_PER_RAW_UNIT = 100  # scale_data.weight is in tenths of a kilogram
MIN_GRAMS, MAX_GRAMS = 20_000, 400_000


class EufyError(Exception):
    pass


class EufyAuthError(EufyError):
    """Eufy rejected the email/password."""


def _epoch(value: Any) -> datetime | None:
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None
    if seconds > 1e11:  # tolerate milliseconds
        seconds /= 1000
    return datetime.fromtimestamp(seconds, tz=timezone.utc)


class EufyClient:
    def __init__(
        self,
        email: str,
        password: str,
        tokens: dict[str, Any] | None = None,
        on_tokens: Callable[[dict[str, Any]], None] | None = None,
        session: requests.Session | None = None,
        customer_id: str | None = None,
        country: str | None = None,
        client_id: str | None = None,
        client_secret: str | None = None,
        auth_base_url: str | None = None,
        api_base_url: str | None = None,
    ):
        env = os.environ
        self.email = email
        self.password = password
        self.tokens = tokens or None
        self.on_tokens = on_tokens
        self.http = session or requests.Session()
        self.customer_id = customer_id if customer_id is not None else env.get("EUFY_CUSTOMER_ID")
        self.country = (country or env.get("EUFY_COUNTRY") or DEFAULT_COUNTRY).strip()
        self.client_id = client_id or env.get("EUFY_CLIENT_ID") or CLIENT_ID
        self.client_secret = client_secret or env.get("EUFY_CLIENT_SECRET") or CLIENT_SECRET
        self.auth_base_url = (auth_base_url or env.get("EUFY_AUTH_BASE") or AUTH_BASE_URL).rstrip("/")
        self.api_base_url = (api_base_url or env.get("EUFY_API_BASE") or API_BASE_URL).rstrip("/")

    # --- auth ---------------------------------------------------------------

    def login(self) -> None:
        response = self.http.post(
            f"{self.auth_base_url}/user/v2/email/login/",
            timeout=TIMEOUT,
            headers={
                "Accept": "*/*",
                "User-Agent": f"EufyLife-Android-{APP_VERSION}",
                "Category": "Health",
                "Language": "en",
                "Timezone": "UTC",
                "Country": self.country.upper(),
                "Content-Type": "application/json",
            },
            json={
                "client_id": self.client_id,
                "client_Secret": self.client_secret,  # sic: capital S, as the API expects
                "email": self.email,
                "password": self.password,
                "ab": self.country.lower(),
                "un_subscribe_flag": True,
            },
        )
        if response.status_code in (400, 401, 403):
            raise EufyAuthError("Eufy rejected the email or password")
        if not response.ok:
            raise EufyError(f"Eufy login failed (HTTP {response.status_code})")
        body = response.json()
        if not isinstance(body, dict) or body.get("res_code") != 1:
            code = body.get("res_code") if isinstance(body, dict) else "invalid response"
            raise EufyAuthError(
                f"Eufy login was rejected (res_code {code}). Check the email, password and EUFY_COUNTRY "
                f"(currently {self.country.upper()}: the country your Eufy account was created in)"
            )
        token, user_id = body.get("access_token"), body.get("user_id")
        if not isinstance(token, str) or not isinstance(user_id, str):
            raise EufyError("Eufy login response is missing the access token or user id")
        self.tokens = {
            "access_token": token,
            "user_id": user_id,
            "expires_at": time.time() + int(body.get("expires_in") or DEFAULT_TOKEN_LIFETIME),
            "customer_ids": [c["id"] for c in body.get("customers") or [] if isinstance(c, dict) and c.get("id")],
        }
        if self.on_tokens:
            self.on_tokens(self.tokens)

    def _request(self, method: str, path: str, **kwargs: Any) -> requests.Response:
        if not self.tokens or time.time() >= self.tokens["expires_at"] - REFRESH_MARGIN:
            self.login()
        for attempt in range(2):
            response = self.http.request(
                method,
                self.api_base_url + path,
                headers={
                    "Accept": "*/*",
                    "Uid": self.tokens["user_id"],
                    "Token": self.tokens["access_token"],
                    "User-Agent": f"Eufylife-iOS-{APP_VERSION}-281",
                    "Accept-Language": "en-US,en;q=0.9",
                },
                timeout=TIMEOUT,
                **kwargs,
            )
            if response.status_code != 401 or attempt:
                return response
            self.login()
        return response

    # --- data ---------------------------------------------------------------

    def get_raw(self, since: datetime | None) -> Any:
        """The raw /v1/device/data response body for readings after ``since`` (all history if None)."""
        params = {"after": int(since.timestamp())} if since is not None else None
        response = self._request("GET", "/v1/device/data", params=params)
        if not response.ok:
            raise EufyError(f"Could not read Eufy weigh-ins (HTTP {response.status_code})")
        body = response.json()
        if isinstance(body, dict) and body.get("res_code") not in (None, 1):
            raise EufyError(f"Eufy returned res_code {body.get('res_code')}: {body.get('message') or 'no message'}")
        return body

    def fetch_recent(self, since: datetime) -> list[Measurement]:
        out = self.parse(self.get_raw(since))
        log.info("Eufy returned %d usable weigh-in(s)%s", len(out), f", newest {out[-1].kg:.1f} kg at {out[-1].timestamp:%Y-%m-%d %H:%M} UTC" if out else "")
        return out

    def parse(self, body: Any) -> list[Measurement]:
        records = body.get("data") if isinstance(body, dict) else body
        if records is None:
            return []
        if not isinstance(records, list):
            raise EufyError("Unexpected response from Eufy (no data list)")
        records = [r for r in records if isinstance(r, dict)]

        wanted = self.customer_id
        if not wanted:
            known = (self.tokens or {}).get("customer_ids") or []
            wanted = known[0] if len(known) == 1 else None
        if wanted:
            records = [r for r in records if str(r.get("customer_id")) == str(wanted)]
        else:
            ids = sorted({str(r["customer_id"]) for r in records if r.get("customer_id")})
            if len(ids) > 1:
                raise EufyError(
                    f"Several people weigh on this scale (customer ids {', '.join(ids)}). Set EUFY_CUSTOMER_ID to yours."
                )

        out, unusable = [], 0
        for r in records:
            scale = r.get("scale_data") if isinstance(r.get("scale_data"), dict) else {}
            raw = scale.get("weight")
            when = _epoch(r.get("update_time") or r.get("create_time"))
            if not isinstance(raw, (int, float)) or not raw or when is None:
                unusable += 1
                continue
            grams = round(raw * GRAMS_PER_RAW_UNIT)
            if not MIN_GRAMS <= grams <= MAX_GRAMS:
                log.warning("Ignoring Eufy weight %r (%.1f kg): outside 20-400 kg", raw, grams / 1000)
                unusable += 1
                continue
            out.append(Measurement(grams, when, "eufy", str(r.get("device_id") or "")))
        if records and not out:
            raise EufyError(
                f"Eufy returned {len(records)} record(s) but none had a usable weight "
                f"(first record has keys {sorted(records[0])}). Run python -m weightsync.probe_eufy"
            )
        return sorted(out, key=lambda m: m.timestamp)
