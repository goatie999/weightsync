from datetime import datetime, timezone

from weightsync.garmin import WeighIn
from weightsync.sync import Syncer


class FakeGarmin:
    connected = True

    def __init__(self, weigh_in):
        self.weigh_in = weigh_in

    def fetch_latest(self):
        return self.weigh_in


class FakeZwift:
    instances = []

    def __init__(self, email, password, tokens=None, on_tokens=None):
        self.weight = 70000
        self.writes = []
        FakeZwift.instances.append(self)

    def set_weight(self, grams):
        self.writes.append(grams)
        changed = grams != self.weight
        self.weight = grams
        return changed


class FakeDreeve:
    instances = []

    def __init__(self, url, token, unit="kg"):
        self.calls = []
        FakeDreeve.instances.append(self)

    def record_weight(self, grams, on):
        self.calls.append((grams, on))
        return True


def make(store, weigh_in):
    store.secrets.save({"zwift_email": "rider@example.com", "zwift_password": "x"})
    FakeZwift.instances.clear()
    return Syncer(store, FakeGarmin(weigh_in), zwift_factory=FakeZwift)


def make_both(store, weigh_in):
    store.secrets.save(
        {
            "zwift_email": "rider@example.com",
            "zwift_password": "x",
            "dreeve_url": "https://dreeve.example.com",
            "dreeve_token": "t",
        }
    )
    FakeZwift.instances.clear()
    FakeDreeve.instances.clear()
    return Syncer(store, FakeGarmin(weigh_in), zwift_factory=FakeZwift, dreeve_factory=FakeDreeve)


WEIGH_IN = WeighIn(sample_pk=1, grams=72500, timestamp=datetime(2026, 1, 1, tzinfo=timezone.utc), source="INDEX_SCALE")


def test_new_weigh_in_is_pushed_once(store):
    syncer = make(store, WEIGH_IN)
    assert syncer.run()["status"] == "updated"
    assert syncer.run()["status"] == "skipped"
    assert [w for z in FakeZwift.instances for w in z.writes] == [72500]
    assert store.state.load()["synced_sample_pk"] == 1


def test_force_pushes_again(store):
    syncer = make(store, WEIGH_IN)
    syncer.run()
    syncer.run(force=True)
    assert [w for z in FakeZwift.instances for w in z.writes] == [72500, 72500]


def test_not_configured(store):
    syncer = Syncer(store, FakeGarmin(WEIGH_IN), zwift_factory=FakeZwift)
    assert syncer.run()["status"] == "error"


def test_no_weigh_ins(store):
    assert make(store, None).run()["status"] == "skipped"


def test_errors_are_recorded_not_raised(store):
    class Broken(FakeGarmin):
        def fetch_latest(self):
            raise RuntimeError("boom")

    syncer = Syncer(store, Broken(None), zwift_factory=FakeZwift)
    store.secrets.save({"zwift_email": "rider@example.com", "zwift_password": "x"})
    event = syncer.run()
    assert event["status"] == "error" and "boom" in event["message"]
    assert store.state.load()["history"][0] == event


def test_pushes_to_both_destinations(store):
    syncer = make_both(store, WEIGH_IN)
    assert syncer.run()["status"] == "updated"
    assert FakeZwift.instances[0].writes == [72500]
    assert FakeDreeve.instances[0].calls == [(72500, "2026-01-01")]
    assert syncer.run()["status"] == "skipped"


def test_dreeve_only(store):
    store.secrets.save({"dreeve_url": "https://dreeve.example.com", "dreeve_token": "t"})
    FakeDreeve.instances.clear()
    syncer = Syncer(store, FakeGarmin(WEIGH_IN), dreeve_factory=FakeDreeve)
    assert syncer.run()["status"] == "updated"
    assert FakeDreeve.instances[0].calls == [(72500, "2026-01-01")]


def test_garmin_calendar_date_is_used_for_dreeve(store):
    weigh_in = WeighIn(1, 72500, datetime(2026, 1, 1, 23, 30, tzinfo=timezone.utc), "INDEX_SCALE", date="2026-01-02")
    syncer = make_both(store, weigh_in)
    syncer.run()
    assert FakeDreeve.instances[0].calls == [(72500, "2026-01-02")]


def test_one_destination_failing_does_not_block_the_other(store):
    syncer = make_both(store, WEIGH_IN)

    class Down(FakeDreeve):
        def record_weight(self, grams, on):
            raise RuntimeError("down")

    syncer.dreeve_factory = Down
    event = syncer.run()
    assert event["status"] == "error" and "Dreeve: down" in event["message"]
    assert FakeZwift.instances[0].writes == [72500]
    state = store.state.load()
    assert state["synced_sample_pk"] == 1 and "dreeve_synced_sample_pk" not in state

    # Dreeve recovers: only Dreeve is retried, Zwift is not written again.
    syncer.dreeve_factory = FakeDreeve
    assert syncer.run()["status"] == "updated"
    assert [w for z in FakeZwift.instances for w in z.writes] == [72500]
    assert FakeDreeve.instances[-1].calls == [(72500, "2026-01-01")]
