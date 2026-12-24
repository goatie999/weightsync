# weightsync

A lightweight Docker container with a simple web front-end that keeps your weight in step across the services you use. A new weigh-in from **any source** is sent to **every other connected service**:

| Service | Reads weigh-ins (source) | Receives weigh-ins (destination) |
|---|---|---|
| Eufy Life | yes | no (read-only) |
| Garmin Connect | yes | yes (as a manual weigh-in) |
| Zwift | no | yes (profile weight) |
| [Dreeve](https://dreeve.app) | no | yes (one measurement per calendar date) |

## How it works

- Every few hours (4 by default, configurable in the web UI) it asks each connected source for its recent weigh-ins.
- Any reading it hasn't handled before is sent to every destination except the one that reported it.
- A reading it wrote into Garmin is recognised when Garmin reports it back (same weight within 150 g, within 3 hours), so readings never loop between services.
- Zwift only holds a current weight, so it gets the newest reading and then reads its profile back to confirm the change. Dreeve and Garmin keep history, so they get every new reading in order. Dreeve's response is checked against what was sent.
- Each destination is independent: if one is down, the others still update, and only the failed one is retried on the next run (up to 5 tries).
- On first run only the latest reading is sent; older ones are remembered but not replayed. A destination you connect later is sent the latest reading.
- A weight you change by hand in Zwift is left alone until your next weigh-in. **Sync now** re-sends the latest reading to Zwift and Dreeve (never to Garmin, where it would create a duplicate).

## Running it

The image is published to GitHub Container Registry for `linux/amd64` and `linux/arm64` (e.g. Raspberry Pi, most NAS boxes).

```sh
curl -O https://raw.githubusercontent.com/goatie999/weightsync/main/docker-compose.yml
curl -o .env https://raw.githubusercontent.com/goatie999/weightsync/main/.env.example
# edit .env and set UI_PASSWORD and TZ
docker compose up -d
```

Then open `http://<host>:8080` and connect your accounts: at least one weight source (Eufy or Garmin) and at least one other service to send to.

Or with plain Docker:

```sh
docker run -d --name weightsync --restart unless-stopped \
  -p 8080:8080 -e UI_PASSWORD=change-me -e TZ=Europe/London \
  -v weightsync-data:/data ghcr.io/goatie999/weightsync:latest
```

### Building the image yourself

If you'd rather not pull a published image (for example on an on-prem Docker host), build it from a clone of this repo:

```sh
git clone https://github.com/goatie999/weightsync.git && cd weightsync
cp .env.example .env              # then edit .env and set UI_PASSWORD and TZ
docker compose up -d --build
```

To update later: `git pull && docker compose up -d --build`. Your settings and logins live in the `weightsync-data` volume and survive rebuilds.

### Connecting accounts

- **Eufy Life**: use the same email and password you use in the Eufy Life app. Accounts created with Google or Apple sign-in may need a Eufy password set first. Set `EUFY_COUNTRY` in `.env` to the country your account was created in. If your account has several people on it, set `EUFY_CUSTOMER_ID` to yours (the app tells you when it needs this). Eufy stores weight in tenths of a kilogram; weightsync converts it.
- **Garmin Connect**: email and password, plus an MFA code if you use one. The password is not saved.
- **Zwift**: email and password.
- **Dreeve**: your Dreeve URL (for example `https://dreeve.example.com`) and an API key (see the [Dreeve API docs](https://docs.dreeve.app/api/)). Choose the same unit as Dreeve's **Appearance** setting: kg for Metric, lb for Imperial. Dreeve stores weight in that unit, so a mismatch records the wrong value. The container must be able to reach Dreeve over the network, with a TLS certificate it trusts if you use `https`.

### Configuration

| Variable | Default | Purpose |
|---|---|---|
| `UI_PASSWORD` | *(none)* | Password for the web UI (HTTP basic auth). Strongly recommended. |
| `UI_USERNAME` | `admin` | Username for the web UI. |
| `TZ` | `UTC` | Your time zone. Weigh-ins are sent to Garmin and Dreeve in local time, and Eufy readings are dated by local day. |
| `PORT` | `8080` | Port the web UI listens on. |
| `LOG_LEVEL` | `INFO` | Python log level. |
| `EUFY_COUNTRY` | `US` | The country your Eufy Life account was created in (e.g. `GB`). Eufy uses it to pick the regional server. |
| `EUFY_CUSTOMER_ID` | *(none)* | Which person on the account is you, if it has several. |
| `EUFY_AUTH_BASE`, `EUFY_API_BASE`, `EUFY_CLIENT_ID`, `EUFY_CLIENT_SECRET` | built-in | Advanced overrides for the Eufy hosts and the Eufy Life app's client identifiers. |

Don't expose the web UI to the internet. Keep it on your home network or behind a VPN or a reverse proxy with its own authentication.

## What's stored, and where

Everything lives in the `/data` volume, readable only by the container user:

- `garmin/garmin_tokens.json`: Garmin login tokens. Your Garmin password is used once to log in (including MFA if enabled) and is **not** saved. If the tokens ever expire, reconnect Garmin in the UI.
- `secrets.json`: your Zwift and Eufy emails, passwords and tokens, and your Dreeve URL, API key and unit. The Zwift and Eufy passwords are kept so the app can log back in by itself, since their sessions expire.
- `state.json`: settings, a ledger of recent weigh-ins, the retry outbox, the latest weigh-in and sync history.

**Disconnect** in the UI deletes the saved login for that account.

## Caveats

- Eufy, Zwift and Garmin access all use unofficial, undocumented endpoints that can change at any time. Zwift updates and Dreeve writes are read back to confirm; other failures show up as errors in the history.
- Zwift doesn't allow weight changes while you're in an event or group ride. The update fails and is retried on the next scheduled run.
- Garmin readings written by this app appear as manual weigh-ins, with weight only (no body composition).
- Garmin access uses the unofficial [`garminconnect`](https://github.com/cyberjunky/python-garminconnect) library.

### Troubleshooting Eufy

**Eufy only has a weigh-in once the Eufy Life app on your phone has synced it** (the scale talks to your phone over Bluetooth and the phone uploads to Eufy's cloud). If you weigh yourself and weightsync sees nothing new, open the Eufy Life app first, then press **Sync now**.

The Eufy details come from the community [eufylife-api-hacs](https://github.com/m4ary/eufylife-api-hacs) integration. A sync that finds nothing says what Eufy returned, for example "Eufy: 3 readings in the last 30 days, latest 74.2 kg at ...", in the History. If it says "no readings", or login fails, check `EUFY_COUNTRY`, then run the probe inside the container (it uses the Eufy login saved in the web UI):

```sh
docker compose exec weightsync python -m weightsync.probe_eufy
```

It prints the raw API response and what weightsync made of it. The raw output contains your weights and ids, so redact it before sharing. You can also run it before connecting Eufy in the UI by adding `-e EUFY_EMAIL=... -e EUFY_PASSWORD=...`.

## Development

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest
DATA_DIR=./data PORT=8080 .venv/bin/python -m weightsync
```

CI runs a secret scan (gitleaks) and the tests on every push, then builds the multi-arch image and pushes it to `ghcr.io/goatie999/weightsync` from `main`.

## Security

This repository is public and must never contain private data or credentials.

- Credentials, login tokens and personal data (weights, profile info) are supplied at runtime only, via environment variables or a mounted data volume, and are never committed.
- `.env`, `secrets/` and `data/` are git-ignored. Commit an `.env.example` with placeholder values instead of a real `.env`.
- Test fixtures must use made-up data.

## License

[MIT](LICENSE)
