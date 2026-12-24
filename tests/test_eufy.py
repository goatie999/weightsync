import time
from datetime import datetime, timezone

import pytest

from weightsync.eufy import EufyAuthError, EufyClient, EufyError

SINCE = datetime(2026, 1, 1, tzinfo=timezone.utc)

# Shapes follow the reference integration (eufylife-api-hacs): login returns res_code 1, an access token,
# a user id and the account's customers; device data holds scale_data.weight in tenths of a kilogram.
LOGIN_BODY = {"res_code": 1, "access_token": "tok", "user_id": "u9", "expires_in": 2592000, "customers": [{"id": "c1"}]}
DATA = {
    "res_code": 1,
    "message": "",
    "data": [
        {"customer_id": "c1", "device_id": "d1", "product_code": "T9150", "update_time": 1_767_340_800,
         "scale_data": {"weight": 742, "body_fat": 181}},
        {"customer_id": "c1", "device_id": "d1", "create_time": 1_767_254_400, "scale_data": {"weight": 745}},
        {"customer_id": "c1", "update_time": 1_767_168_000, "scale_data": {"weight": 0}},  # empty weigh-in: skipped
    ],
}


class Resp:
    def __init__(self, status=200, body=None):
        self.status_code, self._body = status, body if body is not None else {}
        self.ok = status < 400

    def json(self):
        return self._body


class Session:
    def __init__(self, *responses):
        self.responses, self.calls = list(responses), []

    def post(self, url, **kw):
        self.calls.append(("POST", url, kw))
        return self.responses.pop(0)

    def request(self, method, url, **kw):
        self.calls.append((method, url, kw))
        return self.responses.pop(0)


def client(session, **kw):
    kw.setdefault("country", "GB")
    return EufyClient("me@example.com", "pw", session=session, **kw)


LOGIN = Resp(200, LOGIN_BODY)


def test_weight_is_in_tenths_of_a_kilogram():
    got = client(Session(LOGIN, Resp(200, DATA))).fetch_recent(SINCE)
    assert [(m.grams, m.source) for m in got] == [(74500, "eufy"), (74200, "eufy")]  # 742 -> 74.2 kg
    assert got[0].timestamp < got[1].timestamp  # sorted oldest first; create_time used when no update_time


def test_login_request_matches_the_reference_client():
    s = Session(LOGIN, Resp(200, DATA))
    client(s).fetch_recent(SINCE)
    method, url, kw = s.calls[0]
    assert url == "https://home-api.eufylife.com/v1/user/v2/email/login/"
    assert kw["headers"]["Category"] == "Health" and kw["headers"]["Country"] == "GB"
    body = kw["json"]
    assert body["client_id"] == "eufy-app" and "client_Secret" in body and "client_secret" not in body
    assert body["ab"] == "gb" and body["email"] == "me@example.com" and body["un_subscribe_flag"] is True


def test_data_request_matches_the_reference_client():
    s = Session(LOGIN, Resp(200, DATA))
    client(s).fetch_recent(SINCE)
    method, url, kw = s.calls[1]
    assert (method, url) == ("GET", "https://api.eufylife.com/v1/device/data")
    assert kw["params"] == {"after": 1767225600}
    assert kw["headers"]["Token"] == "tok" and kw["headers"]["Uid"] == "u9"


def test_country_comes_from_the_environment(monkeypatch):
    monkeypatch.setenv("EUFY_COUNTRY", "de")
    s = Session(LOGIN)
    EufyClient("a", "b", session=s).login()
    assert s.calls[0][2]["headers"]["Country"] == "DE" and s.calls[0][2]["json"]["ab"] == "de"


def test_bad_password_and_rejected_login():
    with pytest.raises(EufyAuthError):
        client(Session(Resp(401))).login()
    with pytest.raises(EufyAuthError, match="EUFY_COUNTRY"):
        client(Session(Resp(200, {"res_code": 0}))).login()


def test_login_without_a_token_is_an_error():
    with pytest.raises(EufyError, match="missing"):
        client(Session(Resp(200, {"res_code": 1}))).login()


def test_expired_session_logs_in_again():
    tokens = {"access_token": "old", "user_id": "u9", "expires_at": time.time() + 100_000, "customer_ids": ["c1"]}
    s = Session(Resp(401), LOGIN, Resp(200, DATA))
    assert client(s, tokens=tokens).fetch_recent(SINCE)
    assert s.calls[2][2]["headers"]["Token"] == "tok"


def test_api_error_code_is_reported():
    with pytest.raises(EufyError, match="res_code 5: nope"):
        client(Session(LOGIN, Resp(200, {"res_code": 5, "message": "nope"}))).fetch_recent(SINCE)


def test_no_readings_is_not_an_error():
    assert client(Session(LOGIN, Resp(200, {"res_code": 1, "data": []}))).fetch_recent(SINCE) == []


def test_readings_that_cannot_be_understood_are_an_error_not_silence():
    body = {"res_code": 1, "data": [{"customer_id": "c1", "update_time": 1_767_340_800, "scale_data": {"weight": "??"}}]}
    with pytest.raises(EufyError, match="none had a usable weight"):
        client(Session(LOGIN, Resp(200, body))).fetch_recent(SINCE)


def test_absurd_weights_are_ignored():
    body = {"res_code": 1, "data": [
        {"customer_id": "c1", "update_time": 1_767_340_800, "scale_data": {"weight": 742}},
        {"customer_id": "c1", "update_time": 1_767_340_900, "scale_data": {"weight": 9}},  # 0.9 kg
    ]}
    assert [m.grams for m in client(Session(LOGIN, Resp(200, body))).fetch_recent(SINCE)] == [74200]


def test_family_scale_uses_your_customer_id():
    body = {"res_code": 1, "data": [
        {"customer_id": "c1", "update_time": 1_767_340_800, "scale_data": {"weight": 700}},
        {"customer_id": "c2", "update_time": 1_767_340_800, "scale_data": {"weight": 500}},
    ]}
    # the account has one customer: its id is used automatically
    assert [m.grams for m in client(Session(LOGIN, Resp(200, body))).fetch_recent(SINCE)] == [70000]
    # several customers on the account and no choice made: say so
    many = Resp(200, {**LOGIN_BODY, "customers": [{"id": "c1"}, {"id": "c2"}]})
    with pytest.raises(EufyError, match="EUFY_CUSTOMER_ID"):
        client(Session(many, Resp(200, body))).fetch_recent(SINCE)
    assert [m.grams for m in client(Session(many, Resp(200, body)), customer_id="c2").fetch_recent(SINCE)] == [50000]


def test_all_history_can_be_requested_without_after():
    s = Session(LOGIN, Resp(200, DATA))
    assert client(s).get_raw(None)["res_code"] == 1
    assert s.calls[1][2]["params"] is None
