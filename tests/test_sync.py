from datetime import datetime, timedelta, timezone

from weightsync.dreeve import DreeveError
from weightsync.measurement import Measurement
from weightsync.sync import Syncer

T0 = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(days=1)


def reading(source, kg, minutes=0, ref="x", date=None):
    return Measurement(round(kg * 1000), T0 + timedelta(minutes=minutes), source, ref, date)


class FakeGarmin:
    """Both a source and a destination. With echo=True it behaves like the real thing:
    what we write comes back later as a slightly different Garmin weigh-in."""

    def __init__(self, readings=(), connected=True, echo=True):
        self.connected = connected
        self.readings = list(readings)
        self.writes = []
        self.echo = echo

    def fetch_recent(self):
        return list(self.readings)

    def add_weight(self, m):
        self.writes.append(m)
        if self.echo:  # Garmin rounds to 0.1 kg and shifts the time
            self.readings.append(Measurement(round(m.grams, -2), m.timestamp + timedelta(minutes=45), "garmin", "echo"))


class FakeEufy:
    readings = []
    fail = False

    def __init__(self, email, password, tokens=None, on_tokens=None):
        pass

    def fetch_recent(self, since):
        if FakeEufy.fail:
            raise RuntimeError("eufy down")
        return list(FakeEufy.readings)


class FakeZwift:
    writes = []

    def __init__(self, email, password, tokens=None, on_tokens=None):
        pass

    def set_weight(self, grams):
        FakeZwift.writes.append(grams)
        return True


class FakeDreeve:
    writes = []
    fail_next = 0

    def __init__(self, url, token, unit="kg"):
        pass

    def record_weight(self, grams, on):
        if FakeDreeve.fail_next:
            FakeDreeve.fail_next -= 1
            raise DreeveError("Dreeve is down")
        FakeDreeve.writes.append((grams, on))
        return True


def make(store, garmin, eufy=(), dreeve=True, zwift=True):
    FakeEufy.readings, FakeEufy.fail = list(eufy or []), False
    FakeZwift.writes, FakeDreeve.writes, FakeDreeve.fail_next = [], [], 0
    secrets = {}
    if eufy is not None:
        secrets.update(eufy_email="me@example.com", eufy_password="x")
    if zwift:
        secrets.update(zwift_email="rider@example.com", zwift_password="x")
    if dreeve:
        secrets.update(dreeve_url="https://dreeve.example.com", dreeve_token="t", dreeve_unit="kg")
    store.secrets.save(secrets)
    return Syncer(store, garmin, zwift_factory=FakeZwift, eufy_factory=FakeEufy, dreeve_factory=FakeDreeve)


def dreeve_weights():
    return [g for g, _ in FakeDreeve.writes]


def test_eufy_reading_reaches_every_other_service_once(store):
    garmin = FakeGarmin()
    syncer = make(store, garmin, eufy=[reading("eufy", 71.35)])
    event = syncer.run()
    assert event["status"] == "updated"
    assert FakeZwift.writes == [71350]
    assert dreeve_weights() == [71350]
    assert [m.grams for m in garmin.writes] == [71350]


def test_reading_written_to_garmin_is_not_bounced_back(store):
    garmin = FakeGarmin()
    syncer = make(store, garmin, eufy=[reading("eufy", 71.35)])
    syncer.run()
    assert len(garmin.readings) == 1  # Garmin now reports our own write back
    for _ in range(3):
        assert syncer.run()["status"] == "skipped"
    assert len(garmin.writes) == 1 and len(FakeDreeve.writes) == 1 and FakeZwift.writes == [71350]


def test_garmin_reading_goes_to_the_others_but_not_back_to_garmin(store):
    garmin = FakeGarmin([reading("garmin", 80.0, ref="g1")])
    syncer = make(store, garmin, eufy=None)
    assert syncer.run()["status"] == "updated"
    assert FakeZwift.writes == [80000]
    assert dreeve_weights() == [80000]
    assert garmin.writes == []


def test_garmin_calendar_date_is_used_for_dreeve(store):
    garmin = FakeGarmin([reading("garmin", 72.5, date="2026-01-02")])
    syncer = make(store, garmin, eufy=None)
    syncer.run()
    assert FakeDreeve.writes == [(72500, "2026-01-02")]


def test_same_weigh_in_reported_by_both_sources_is_sent_once(store):
    garmin = FakeGarmin([reading("garmin", 71.4, minutes=10)])
    syncer = make(store, garmin, eufy=[reading("eufy", 71.35)])
    syncer.run()
    assert len(FakeDreeve.writes) == 1 and FakeZwift.writes == [71350]
    assert garmin.writes == []  # Garmin already has it


def test_first_run_sends_only_the_latest_reading(store):
    older = [reading("eufy", 72.0, minutes=-3000), reading("eufy", 71.8, minutes=-2000)]
    garmin = FakeGarmin(echo=False)
    syncer = make(store, garmin, eufy=older + [reading("eufy", 71.2)])
    syncer.run()
    assert dreeve_weights() == [71200]
    assert [m.grams for m in garmin.writes] == [71200]
    assert syncer.run()["status"] == "skipped"  # older ones were remembered, not replayed


def test_new_readings_reach_history_services_in_order_but_zwift_only_gets_the_latest(store):
    garmin = FakeGarmin(echo=False)
    syncer = make(store, garmin, eufy=[reading("eufy", 71.0)])
    syncer.run()
    FakeZwift.writes.clear()
    FakeEufy.readings += [reading("eufy", 70.5, minutes=600), reading("eufy", 70.0, minutes=1200)]
    syncer.run()
    assert dreeve_weights() == [71000, 70500, 70000]  # oldest first: the last one wins per date
    assert FakeZwift.writes == [70000]


def test_a_failing_service_is_retried_without_resending_to_the_others(store):
    garmin = FakeGarmin(echo=False)
    syncer = make(store, garmin, eufy=[reading("eufy", 71.35)])
    FakeDreeve.fail_next = 1
    event = syncer.run()
    assert event["status"] == "error" and "Dreeve is down" in event["message"]
    assert FakeZwift.writes == [71350] and len(garmin.writes) == 1 and FakeDreeve.writes == []
    assert syncer.run()["status"] == "updated"
    assert dreeve_weights() == [71350]
    assert FakeZwift.writes == [71350] and len(garmin.writes) == 1  # nobody got it twice


def test_gives_up_on_a_reading_that_keeps_failing(store):
    syncer = make(store, FakeGarmin(connected=False), eufy=[reading("eufy", 71.35)])
    FakeDreeve.fail_next = 99
    for _ in range(6):
        syncer.run()
    assert store.state.load()["outbox"] == []


def test_one_source_being_down_does_not_block_the_other(store):
    garmin = FakeGarmin([reading("garmin", 80.0)])
    syncer = make(store, garmin, eufy=[])
    FakeEufy.fail = True
    event = syncer.run()
    assert event["status"] == "error" and "eufy: eufy down" in event["message"]
    assert FakeZwift.writes == [80000]


def test_force_resends_to_zwift_and_dreeve_but_never_to_garmin(store):
    garmin = FakeGarmin(echo=False)
    syncer = make(store, garmin, eufy=[reading("eufy", 71.35)])
    syncer.run()
    syncer.run(force=True)
    assert FakeZwift.writes == [71350, 71350]
    assert len(FakeDreeve.writes) == 2
    assert len(garmin.writes) == 1


def test_connecting_dreeve_later_sends_it_the_latest_reading_only(store):
    garmin = FakeGarmin(echo=False)
    syncer = make(store, garmin, eufy=[reading("eufy", 71.35)], dreeve=False)
    syncer.run()
    assert FakeDreeve.writes == [] and FakeZwift.writes == [71350]
    store.secrets.update(dreeve_url="https://dreeve.example.com", dreeve_token="t", dreeve_unit="kg")
    assert syncer.run()["status"] == "updated"
    assert dreeve_weights() == [71350]
    assert FakeZwift.writes == [71350] and len(garmin.writes) == 1  # the others were not re-sent
    assert syncer.run()["status"] == "skipped"


def test_reconnecting_a_destination_after_disconnect_resends_the_latest_reading(store):
    syncer = make(store, FakeGarmin(echo=False), eufy=[reading("eufy", 71.35)])
    syncer.run()
    store.secrets.remove("dreeve_url", "dreeve_token", "dreeve_unit")
    syncer.forget_sink("dreeve")
    store.secrets.update(dreeve_url="https://dreeve.example.com", dreeve_token="t", dreeve_unit="kg")
    syncer.run()
    assert dreeve_weights() == [71350, 71350]


def test_needs_a_source_and_a_destination(store):
    syncer = make(store, FakeGarmin(connected=False), eufy=None, dreeve=False)
    assert syncer.run()["status"] == "error"
    assert not syncer.ready()
    syncer = make(store, FakeGarmin(connected=False), eufy=[reading("eufy", 70.0)], dreeve=False)
    assert syncer.ready()  # Eufy -> Zwift


def test_nothing_new_message_says_what_each_source_reported(store):
    syncer = make(store, FakeGarmin(echo=False), eufy=[reading("eufy", 74.2)])
    syncer.run()
    message = syncer.run()["message"]
    assert message.startswith("No new weigh-ins")
    assert "Eufy: 1 reading in the last 30 days, latest 74.2 kg" in message
    assert "Eufy Life app on your phone has synced it" in message


def test_nothing_new_message_distinguishes_nothing_found(store):
    syncer = make(store, FakeGarmin(echo=False), eufy=[])
    message = syncer.run()["message"]
    assert "Eufy: no readings in the last 30 days" in message
