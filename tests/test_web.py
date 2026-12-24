import pytest

from weightsync.sync import Syncer
from weightsync.web import create_app


@pytest.fixture
def syncer(store, garmin):
    return Syncer(store, garmin)


@pytest.fixture
def app(store, garmin, syncer, monkeypatch):
    monkeypatch.setenv("UI_PASSWORD", "secret")
    return create_app(store, garmin, syncer)


AUTH = {"Authorization": "Basic YWRtaW46c2VjcmV0"}  # admin:secret


def test_requires_password(app):
    c = app.test_client()
    assert c.get("/").status_code == 401
    assert c.get("/", headers=AUTH).status_code == 200
    assert c.get("/healthz").status_code == 200


def test_page_renders_disconnected(app):
    html = app.test_client().get("/", headers=AUTH).get_data(as_text=True)
    assert "Not connected" in html and "Connect a weight source" in html


def test_cross_site_post_blocked(app):
    c = app.test_client()
    r = c.post("/settings", data={"interval_hours": "2"}, headers={**AUTH, "Origin": "https://evil.example"})
    assert r.status_code == 403
    r = c.post("/settings", data={"interval_hours": "2"}, headers={**AUTH, "Origin": "http://localhost"})
    assert r.status_code == 302


def test_settings_validation(app, store):
    c = app.test_client()
    c.post("/settings", data={"interval_hours": "999"}, headers=AUTH)
    assert "interval_hours" not in store.state.load()
    c.post("/settings", data={"interval_hours": "2"}, headers=AUTH)
    assert store.state.load()["interval_hours"] == 2.0


def test_secrets_file_is_private(store):
    store.secrets.save({"zwift_password": "x"})
    assert (store.secrets.path.stat().st_mode & 0o777) == 0o600


class FakeDreeve:
    def __init__(self, url, token, unit="kg"):
        pass

    def check(self):
        pass


def test_dreeve_connect_and_disconnect_keep_zwift_login(app, store, syncer):
    syncer.dreeve_factory = FakeDreeve
    store.secrets.save({"zwift_email": "rider@example.com", "zwift_password": "x"})
    c = app.test_client()

    r = c.post("/dreeve/login", data={"url": "https://dreeve.example.com/", "token": "t", "unit": "lb"}, headers=AUTH)
    assert r.status_code == 302
    saved = store.secrets.load()
    assert saved["dreeve_url"] == "https://dreeve.example.com"
    assert saved["dreeve_unit"] == "lb" and saved["zwift_email"] == "rider@example.com"

    c.post("/dreeve/disconnect", headers=AUTH)
    saved = store.secrets.load()
    assert "dreeve_token" not in saved and saved["zwift_email"] == "rider@example.com"

    c.post("/dreeve/login", data={"url": "https://dreeve.example.com", "token": "t"}, headers=AUTH)
    c.post("/zwift/disconnect", headers=AUTH)
    saved = store.secrets.load()
    assert "zwift_email" not in saved and saved["dreeve_token"] == "t"


def test_dreeve_rejects_bad_url(app, store):
    app.test_client().post("/dreeve/login", data={"url": "ftp://x", "token": "t"}, headers=AUTH)
    assert "dreeve_url" not in store.secrets.load()


def test_eufy_disconnect_keeps_the_other_logins(app, store):
    store.secrets.save({"zwift_email": "z", "zwift_password": "x", "eufy_email": "e", "eufy_password": "y", "eufy_tokens": {}})
    app.test_client().post("/eufy/disconnect", headers=AUTH)
    assert store.secrets.load() == {"zwift_email": "z", "zwift_password": "x"}
