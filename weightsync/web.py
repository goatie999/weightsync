"""The web front-end."""
from __future__ import annotations

import hmac
import logging
import os
import secrets
from datetime import datetime
from urllib.parse import urlsplit

from flask import Flask, Response, flash, redirect, render_template, request, url_for
from markupsafe import Markup

from .dreeve import GRAMS_PER_UNIT, DreeveAuthError, DreeveError
from .eufy import EufyAuthError, EufyError
from .garmin import GarminAccount
from .store import Store
from .sync import Syncer
from .zwift import ZwiftAuthError, ZwiftError

log = logging.getLogger(__name__)


def create_app(store: Store, garmin: GarminAccount, syncer: Syncer) -> Flask:
    app = Flask(__name__)
    app.secret_key = secrets.token_bytes(32)
    ui_user = os.environ.get("UI_USERNAME", "admin")
    ui_password = os.environ.get("UI_PASSWORD", "")

    @app.template_filter("weight")
    def weight(grams: int | None) -> str:
        if grams is None:
            return "–"
        return f"{grams / 1000:.1f} kg ({grams / 453.59237:.1f} lb)"

    @app.template_filter("when")
    def when(iso: str | None) -> Markup:
        if not iso:
            return Markup("")
        dt = datetime.fromisoformat(iso)
        return Markup('<time datetime="{}">{} UTC</time>').format(dt.isoformat(), f"{dt:%Y-%m-%d %H:%M}")

    @app.before_request
    def protect():
        if request.endpoint == "healthz":
            return None
        if ui_password:
            auth = request.authorization
            if not (
                auth
                and hmac.compare_digest(auth.username or "", ui_user)
                and hmac.compare_digest(auth.password or "", ui_password)
            ):
                return Response(
                    "Login required", 401, {"WWW-Authenticate": 'Basic realm="weightsync"'}
                )
        if request.method == "POST":
            # Reject form posts made by other websites.
            origin = request.headers.get("Origin")
            if request.headers.get("Sec-Fetch-Site") == "cross-site" or (
                origin and urlsplit(origin).netloc != request.host
            ):
                return Response("Cross-site request blocked", 403)
        return None

    @app.get("/")
    def index():
        state = store.state.load()
        saved = store.secrets.load()
        ready = syncer.ready()
        return render_template(
            "index.html",
            garmin_connected=garmin.connected,
            garmin_email=state.get("garmin_email"),
            mfa_pending=garmin.mfa_pending,
            zwift_email=saved.get("zwift_email"),
            eufy_email=saved.get("eufy_email"),
            dreeve_url=saved.get("dreeve_url"),
            dreeve_unit=saved.get("dreeve_unit", "kg"),
            latest=state.get("latest_weigh_in"),
            last_run=state.get("last_run"),
            history=state.get("history", []),
            interval_hours=syncer.interval_hours,
            ready=ready,
            next_run=syncer.next_run().isoformat() if ready else None,
        )

    @app.post("/garmin/login")
    def garmin_login():
        email = request.form.get("email", "").strip()
        password = request.form.get("password", "")
        try:
            needs_mfa = garmin.login(email, password)
        except Exception as exc:
            log.warning("Garmin login failed: %s", exc)
            flash(f"Garmin login failed: {exc}", "error")
            return redirect(url_for("index"))
        store.state.update(garmin_email=email)
        if needs_mfa:
            flash("Enter the code Garmin just sent you.", "info")
        else:
            flash("Garmin connected.", "ok")
            syncer.run_soon()
        return redirect(url_for("index"))

    @app.post("/garmin/mfa")
    def garmin_mfa():
        try:
            garmin.submit_mfa(request.form.get("code", "").strip())
        except Exception as exc:
            flash(f"Garmin code was not accepted: {exc}", "error")
            return redirect(url_for("index"))
        flash("Garmin connected.", "ok")
        syncer.run_soon()
        return redirect(url_for("index"))

    @app.post("/garmin/disconnect")
    def garmin_disconnect():
        garmin.disconnect()
        store.state.update(garmin_email=None)
        syncer.forget_sink("garmin")
        flash("Garmin disconnected and its saved login removed.", "ok")
        return redirect(url_for("index"))

    @app.post("/zwift/login")
    def zwift_login():
        email = request.form.get("email", "").strip()
        password = request.form.get("password", "")
        client = syncer.zwift_factory(email, password)
        try:
            client.login()
            client.get_profile()
        except ZwiftAuthError:
            flash("Zwift rejected that email or password.", "error")
            return redirect(url_for("index"))
        except (ZwiftError, OSError) as exc:
            flash(f"Could not connect to Zwift: {exc}", "error")
            return redirect(url_for("index"))
        # update(), not save(): don't wipe the Eufy and Dreeve settings stored in the same file.
        store.secrets.update(zwift_email=email, zwift_password=password, zwift_tokens=client.tokens)
        flash("Zwift connected.", "ok")
        syncer.run_soon()
        return redirect(url_for("index"))

    @app.post("/zwift/disconnect")
    def zwift_disconnect():
        store.secrets.remove("zwift_email", "zwift_password", "zwift_tokens")
        syncer.forget_sink("zwift")
        flash("Zwift disconnected and its saved login removed.", "ok")
        return redirect(url_for("index"))

    @app.post("/eufy/login")
    def eufy_login():
        email = request.form.get("email", "").strip()
        password = request.form.get("password", "")
        client = syncer.eufy_factory(email, password)
        try:
            client.login()
        except EufyAuthError:
            flash("Eufy rejected that email or password.", "error")
            return redirect(url_for("index"))
        except (EufyError, OSError) as exc:
            flash(f"Could not connect to Eufy: {exc}", "error")
            return redirect(url_for("index"))
        store.secrets.update(eufy_email=email, eufy_password=password, eufy_tokens=client.tokens)
        flash("Eufy connected.", "ok")
        syncer.run_soon()
        return redirect(url_for("index"))

    @app.post("/eufy/disconnect")
    def eufy_disconnect():
        store.secrets.remove("eufy_email", "eufy_password", "eufy_tokens")
        flash("Eufy disconnected and its saved login removed.", "ok")
        return redirect(url_for("index"))

    @app.post("/dreeve/login")
    def dreeve_login():
        url = request.form.get("url", "").strip().rstrip("/")
        token = request.form.get("token", "").strip()
        unit = request.form.get("unit", "kg")
        if unit not in GRAMS_PER_UNIT:
            unit = "kg"
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            flash("Dreeve URL must start with http:// or https://", "error")
            return redirect(url_for("index"))
        try:
            syncer.dreeve_factory(url, token, unit=unit).check()
        except DreeveAuthError:
            flash("Dreeve rejected that API key.", "error")
            return redirect(url_for("index"))
        except DreeveError as exc:
            flash(f"Could not connect to Dreeve: {exc}", "error")
            return redirect(url_for("index"))
        store.secrets.update(dreeve_url=url, dreeve_token=token, dreeve_unit=unit)
        flash("Dreeve connected.", "ok")
        syncer.run_soon()
        return redirect(url_for("index"))

    @app.post("/dreeve/disconnect")
    def dreeve_disconnect():
        store.secrets.remove("dreeve_url", "dreeve_token", "dreeve_unit")
        # Reconnecting later sends the latest weigh-in again.
        syncer.forget_sink("dreeve")
        flash("Dreeve disconnected and its saved key removed.", "ok")
        return redirect(url_for("index"))

    @app.post("/settings")
    def settings():
        try:
            hours = float(request.form.get("interval_hours", ""))
        except ValueError:
            hours = 0
        if not 0.25 <= hours <= 168:
            flash("Sync interval must be between 0.25 and 168 hours.", "error")
        else:
            syncer.set_interval_hours(hours)
            flash(f"Syncing every {hours:g} hours.", "ok")
        return redirect(url_for("index"))

    @app.post("/sync")
    def sync_now():
        event = syncer.run(force=True)
        flash(event["message"], "error" if event["status"] == "error" else "ok")
        return redirect(url_for("index"))

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    return app
