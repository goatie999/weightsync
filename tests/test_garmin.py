from weightsync.garmin import weigh_ins

# Shape of Garmin's /weight-service/weight/range response (made-up values).
RESPONSE = {
    "dailyWeightSummaries": [
        {
            "summaryDate": "2026-01-02",
            "allWeightMetrics": [
                {"samplePk": 2, "weight": 80123.4, "timestampGMT": 1767340800000, "sourceType": "INDEX_SCALE"},
            ],
        },
        {
            "summaryDate": "2026-01-01",
            "allWeightMetrics": [
                {"samplePk": 1, "weight": 81000.0, "timestampGMT": 1767254400000, "sourceType": "MANUAL"},
                {"samplePk": 9, "weight": None, "timestampGMT": 1767254500000},
            ],
        },
    ]
}


def test_weigh_ins_are_oldest_first_and_skip_empty_entries():
    got = weigh_ins(RESPONSE)
    assert [(m.ref, m.grams, m.source) for m in got] == [("1", 81000, "garmin"), ("2", 80123, "garmin")]
    assert got[-1].timestamp.isoformat() == "2026-01-02T08:00:00+00:00"


def test_calendar_date_preferred_over_summary_date():
    response = {"dailyWeightSummaries": [{"summaryDate": "2026-01-02", "allWeightMetrics": [
        {"samplePk": 3, "weight": 70000, "timestampGMT": 1767340800000, "calendarDate": "2026-01-03"}]}]}
    assert weigh_ins(response)[0].on == "2026-01-03"
    assert weigh_ins(RESPONSE)[-1].on == "2026-01-02"  # falls back to summaryDate


def test_weigh_ins_empty():
    assert weigh_ins({}) == [] and weigh_ins({"dailyWeightSummaries": []}) == []
