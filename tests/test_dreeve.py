import json

import pytest
import responses

from weightsync.dreeve import DreeveAuthError, DreeveClient, DreeveError

BASE = "https://dreeve.example.com"
WEIGHTS = BASE + "/api/v1/athlete/weights"


def client(unit="kg"):
    return DreeveClient(BASE + "/", "not-a-real-token", unit=unit)


@responses.activate
def test_new_measurement_metric():
    responses.post(WEIGHTS, status=201, json={"on": "2026-01-02", "weight": 72.5})
    assert client().record_weight(72500, "2026-01-02") is True
    req = responses.calls[0].request
    assert json.loads(req.body) == {"weight": 72.5, "on": "2026-01-02"}
    assert req.headers["Authorization"] == "Bearer not-a-real-token"


@responses.activate
def test_replace_existing_imperial():
    lb = round(72500 / 453.59237, 2)
    responses.post(WEIGHTS, status=200, json={"on": "2026-01-02", "weight": lb})
    assert client("lb").record_weight(72500, "2026-01-02") is False
    assert json.loads(responses.calls[0].request.body)["weight"] == lb


@responses.activate
def test_bad_key():
    responses.post(WEIGHTS, status=401, json={"error": "invalid_token"})
    with pytest.raises(DreeveAuthError):
        client().record_weight(72500, "2026-01-02")


@responses.activate
def test_rejected_and_mismatched_responses():
    responses.post(WEIGHTS, status=400, json={"error": "bad_request", "message": "bad date"})
    with pytest.raises(DreeveError, match="bad date"):
        client().record_weight(72500, "nope")
    responses.replace(responses.POST, WEIGHTS, status=200, json={"on": "2026-01-02", "weight": 10})
    with pytest.raises(DreeveError, match="stored"):
        client().record_weight(72500, "2026-01-02")


@responses.activate
def test_unreachable_is_dreeve_error():
    with pytest.raises(DreeveError, match="Could not reach"):
        client().record_weight(72500, "2026-01-02")


@responses.activate
def test_check():
    responses.get(BASE + "/api/v1/status", json={"app": "dreeve", "version": "v1", "canUpload": True})
    client().check()
    responses.replace(responses.GET, BASE + "/api/v1/status", json={"app": "other"})
    with pytest.raises(DreeveError):
        client().check()


def test_unknown_unit():
    with pytest.raises(DreeveError):
        client("stone")
