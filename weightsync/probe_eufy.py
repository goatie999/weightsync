"""Print the raw EufyLife response, to check what the API really returns.

Inside the container (uses the Eufy login saved in the web UI):

    docker compose exec weightsync python -m weightsync.probe_eufy

Or with explicit credentials (e.g. before connecting Eufy in the UI):

    docker compose exec -e EUFY_EMAIL=you@example.com -e EUFY_PASSWORD='...' weightsync \\
        python -m weightsync.probe_eufy

The output contains your weights and ids. Redact it before sharing or pasting into an issue.
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .eufy import EufyClient
from .store import Store


def main() -> int:
    email, password = os.environ.get("EUFY_EMAIL"), os.environ.get("EUFY_PASSWORD")
    if not (email and password):
        saved = Store(Path(os.environ.get("DATA_DIR", "/data"))).secrets.load()
        email, password = saved.get("eufy_email"), saved.get("eufy_password")
    if not (email and password):
        print("No Eufy login: connect Eufy in the web UI or set EUFY_EMAIL and EUFY_PASSWORD.", file=sys.stderr)
        return 1

    client = EufyClient(email, password)
    client.login()
    print(f"login ok (country {client.country.upper()}); customers on this account: "
          f"{client.tokens['customer_ids']}", file=sys.stderr)

    since = datetime.now(timezone.utc) - timedelta(days=30)
    with_after = client.get_raw(since)
    all_history = client.get_raw(None)  # what the reference integration asks for on its first call

    def summary(label, body):
        got = client.parse(body)
        newest = f"newest {got[-1].kg:.1f} kg at {got[-1].timestamp:%Y-%m-%d %H:%M} UTC" if got else "none"
        print(f"  {label}: {len(got)} usable reading(s), {newest}", file=sys.stderr)

    print("raw response (after = 30 days ago):")
    print(json.dumps(with_after, indent=2)[:6000])
    print("\nwhat weightsync understood (weight in the raw data is tenths of a kg):", file=sys.stderr)
    summary("with after=30 days ago", with_after)
    summary("with no after (all history)", all_history)
    print("If the two differ, 'after' is not behaving as assumed: tell the maintainer.\n"
          "If both are empty or old, Eufy has nothing new yet: open the Eufy Life app on your phone\n"
          "so it syncs the weigh-in to the cloud, then run this again.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
