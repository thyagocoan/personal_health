"""``SyncStore.status_days`` answers every day exactly as ``status`` does (CONT-17-FIX).

Migration verification compares ``status`` for 400 days; asking the legacy SQLite store day by day
decrypted every record once per day. ``status_days`` scans once. These tests build synthetic
stores with the shapes that make a day's projection depend on its window: daylight-saving
changes, empty days, duplicate and overlapping readings, readings across midnight and across
several days, labelled daily totals revised later, sleep across midnight from one or two sources,
revised sleep summaries, readings dated after now, other providers and ECG originals, and a
zone that skipped a whole day (Pacific/Apia, 30 December 2011: a day of zero length, so the
bisection index is off and every day is visited). Each day's result must be byte-for-byte the
same JSON, key order included.
"""

from __future__ import annotations

import json
import random
from contextlib import closing
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from api import sync_store
from api.platform import legacy_verify
from api.sync_store import SyncStore

FIRST = date(2026, 9, 1)
# Clock changes inside the window: Sydney 4 October, London 25 October, New York 1 November;
# Samoa skipped 30 December 2011 (from UTC-10 to UTC+14).
CASES = (
    ("Australia/Sydney", FIRST),
    ("America/New_York", FIRST),
    ("Europe/London", FIRST),
    ("UTC", FIRST),
    ("Pacific/Apia", date(2011, 11, 15)),
)
OPTION_SETS = (
    {"require_interval_consistency": True, "include_metric_trend": True},
    {"require_interval_consistency": False, "include_metric_trend": False},
    {"require_interval_consistency": False, "include_metric_trend": True},
)
WATCH, PHONE = "Synthetic Watch", "Synthetic Phone"


def last_day(first: date) -> date:
    # After "now": the last days hold the readings dated in the future.
    return first + timedelta(days=64)


def now_for(first: date) -> datetime:
    return datetime.combine(first + timedelta(days=63), time(3), UTC)


NOW = now_for(FIRST)


def at(zone: ZoneInfo, day: date, hour: int, minute: int = 0) -> datetime:
    return datetime.combine(day, time(hour, minute), zone)


def metric(name, start: datetime, value, unit, end: datetime | None = None, source=WATCH):
    row = {"kind": "metric", "name": name, "start": start.isoformat(), "value": value}
    row["unit"] = unit
    if end is not None:
        row["end"] = end.isoformat()
    if source is not None:
        row["source"] = source
    return row


def segment(stage, start: datetime, end: datetime, source=WATCH):
    return {
        "kind": "sleep",
        "name": "sleep_analysis",
        "stage": stage,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "source": source,
    }


def workout(identifier, start: datetime, minutes=30, name="Synthetic walk"):
    return {
        "kind": "workout",
        "id": identifier,
        "name": name,
        "start": start.isoformat(),
        "end": (start + timedelta(minutes=minutes)).isoformat(),
        "duration_seconds": minutes * 60,
    }


def fill(store: SyncStore, zone: ZoneInfo, first: date = FIRST, seed: int = 17) -> None:
    """Two months of synthetic readings, in several uploads (arrival order matters)."""
    rng = random.Random(seed)
    day = first + timedelta(days=3)
    while day <= last_day(first) - timedelta(days=3):
        index = (day - first).days
        if index % 9 == 4:  # an empty day
            day += timedelta(days=1)
            continue
        rows = []
        for hour in range(8, 20, 2):
            start = at(zone, day, hour)
            rows.append(
                metric(
                    "step_count", start, rng.randint(50, 900), "count", start + timedelta(hours=1)
                )
            )
            rows.append(metric("heart_rate", start, rng.randint(55, 120), "count/min"))
        if index % 5 == 0:  # a second source overlapping the first: no total for the day
            start = at(zone, day, 9, 30)
            rows.append(
                metric("step_count", start, 300, "count", start + timedelta(hours=1), PHONE)
            )
        if index % 4 == 1:  # across midnight: the day is incomplete for that total
            start = at(zone, day, 23, 30)
            rows.append(
                metric("walking_running_distance", start, 1.2, "km", start + timedelta(hours=1))
            )
        else:
            start = at(zone, day, 17)
            rows.append(
                metric("walking_running_distance", start, 2.5, "km", start + timedelta(minutes=40))
            )
        if index % 6 == 2:  # a zero-length reading among others
            start = at(zone, day, 12)
            rows.append(metric("apple_exercise_time", start, 5, "min", start))
            rows.append(
                metric("apple_exercise_time", at(zone, day, 13), 7, "min", at(zone, day, 13, 7))
            )
        else:
            rows.append(
                metric("apple_exercise_time", at(zone, day, 7), 21, "min", at(zone, day, 7, 21))
            )
        rows.append(
            metric("resting_heart_rate", at(zone, day, 6), rng.randint(48, 60), "count/min")
        )
        rows.append(metric("respiratory_rate", at(zone, day, 3), 14.5, "count/min"))
        rows.append(metric("respiratory_rate", at(zone, day, 4), 15.0, "count/min"))
        if index % 3 == 0:
            rows.append(metric("weight_body_mass", at(zone, day, 7, 5), 70 + index / 10, "kg"))
            rows.append(workout(f"walk-{index}", at(zone, day, 18)))
        # The night that ends this morning: across midnight (and across a clock change).
        evening = at(zone, day - timedelta(days=1), 22, 40)
        stages = ("core", "deep", "awake", "rem", "core")
        for number, stage in enumerate(stages):
            start = evening + timedelta(minutes=95 * number)
            rows.append(segment(stage, start, start + timedelta(minutes=95)))
        if index % 7 == 3:  # a second source that night: only the summary can name the hours
            rows.append(segment("asleep", evening, evening + timedelta(hours=6), PHONE))
        store.save("apple", rows)
        if index % 2 == 0:  # the same upload again: every record is a duplicate
            store.save("apple", rows[:5])
        if index % 4 == 0:  # labelled daily totals, one revised by a later upload
            midnight = at(zone, day, 0)
            following = datetime.combine(day + timedelta(days=1), time.min, zone)
            store.save(
                "apple",
                [metric("active_energy_burned", midnight, 400 + index, "kcal", following)],
                daily_totals=True,
            )
            store.save(
                "apple",
                [metric("active_energy_burned", midnight, 410 + index, "kcal", following)],
                daily_totals=True,
            )
        if index % 7 == 3:  # sleep summaries naming the day, then a revision
            midnight = datetime.combine(day, time.min, zone)
            store.save("apple", [metric("sleep_total", midnight, 6.5, "hr")])
            store.save(
                "apple", [metric("sleep_total", midnight + timedelta(minutes=1), 7.25, "hr")]
            )
        day += timedelta(days=1)
    # Six days of short naps less than three hours apart: one session across many days, which a
    # window cuts at its own sleep margin (so the hours depend on the reporting day).
    nap = at(zone, first + timedelta(days=20), 12)
    store.save(
        "apple",
        [
            segment(
                "asleep", nap + timedelta(hours=2 * number), nap + timedelta(hours=2 * number + 1)
            )
            for number in range(70)
        ],
    )
    # A reading over several days, one far beyond now, a height, other providers, an ECG.
    long_start = at(zone, first + timedelta(days=20), 12)
    store.save(
        "apple",
        [
            metric("basal_energy_burned", long_start, 4000, "kcal", long_start + timedelta(days=3)),
            metric("heart_rate", now_for(first) + timedelta(days=3), 70, "count/min"),
            metric("height", at(zone, first + timedelta(days=5), 9), 175, "cm"),
            metric("vo2_max", at(zone, first + timedelta(days=30), 9), 41.5, "mL/min/kg"),
            {
                "kind": "apple_detail",
                "section": "ecg",
                "name": "Synthetic ECG",
                "detail": {"id": "ecg-1"},
                "start": at(zone, first + timedelta(days=40), 16).isoformat(),
            },
        ],
    )
    store.save("strava", [workout("ride-1", at(zone, first + timedelta(days=10), 7), 60, "Ride")])


@pytest.fixture
def store(tmp_path):
    store = SyncStore(tmp_path, root_key=bytes(32))
    store.initialize()
    return store


def text(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=repr)


def all_days(first: date = FIRST) -> list[date]:
    return [first - timedelta(days=12) + timedelta(days=offset) for offset in range(84)]


@pytest.mark.parametrize(("zone_name", "first"), CASES)
def test_status_days_equals_status_for_every_day(store, zone_name, first):
    zone = ZoneInfo(zone_name)
    fill(store, zone, first)
    days, now = all_days(first), now_for(first)
    for options in OPTION_SETS:
        together = store.status_days(zone, days, now=now, **options)
        assert list(together) == days
        for day in days:
            alone = store.status(zone, day, now=now, **options)
            assert text(together[day]) == text(alone), (zone_name, day, options)
    # A zone that skipped a day has a day of zero length: the index is off, the exact loop runs.
    covering = sync_store._RangeOverview(
        days[0], days[-1], zone, window=7, require_interval_consistency=True, now=now
    )
    assert covering._indexed is (zone_name != "Pacific/Apia")
    # The comparison is not vacuous: totals, sleep, snapshots, trends and body are present.
    sample = store.status(zone, first + timedelta(days=20), now=now, **OPTION_SETS[0])
    trend = sample["trend"]
    assert any(row["steps"] for row in trend) and any(row["sleep_hours"] for row in trend)
    assert any(row["active_energy_kcal"] for row in trend)
    assert any(row["steps"] is None for row in trend)
    assert sample["body"]["weight_kg"] and sample["body"]["height_m"]
    assert sample["metric_trend"] and sample["recent_workouts"]


def test_status_days_answers_scattered_unordered_and_repeated_days(store):
    zone = ZoneInfo("Australia/Sydney")
    fill(store, zone)
    days = [date(2026, 10, 5), date(2026, 9, 2), date(2026, 10, 5), date(2025, 1, 1)]
    options = OPTION_SETS[0]
    together = store.status_days(zone, days, now=NOW, **options)
    assert list(together) == sorted(set(days))
    for day in set(days):
        assert text(together[day]) == text(store.status(zone, day, now=NOW, **options))
    assert store.status_days(zone, [], now=NOW) == {}


def test_status_days_on_an_empty_store(store):
    zone = ZoneInfo("Europe/London")
    days = all_days()[:10]
    together = store.status_days(zone, days, now=NOW, **OPTION_SETS[0])
    for day in days:
        assert text(together[day]) == text(store.status(zone, day, now=NOW, **OPTION_SETS[0]))


def test_status_days_decrypts_each_record_once(store, monkeypatch):
    zone = ZoneInfo("Australia/Sydney")
    fill(store, zone)
    calls = []
    decrypt = store.decrypt

    def counted(value, associated):
        calls.append(associated)
        return decrypt(value, associated)

    monkeypatch.setattr(store, "decrypt", counted)
    store.status_days(zone, all_days(), now=NOW, **OPTION_SETS[0])
    with closing(store.connect()) as connection:
        (records,) = connection.execute("SELECT count(*) FROM records").fetchone()
        (ecgs,) = connection.execute("SELECT count(*) FROM apple_archive").fetchone()
    # Every record once, the ECG originals once, the status metadata once: not once per day.
    assert len(calls) <= records + ecgs + 4


def test_status_results_are_not_shared_between_days(store):
    zone = ZoneInfo("Australia/Sydney")
    fill(store, zone)
    days = [date(2026, 9, 20), date(2026, 9, 21)]
    together = store.status_days(zone, days, now=NOW, **OPTION_SETS[0])
    expected = text(together[days[1]])
    together[days[0]]["latest"].clear()
    together[days[0]]["body"]["history"].clear()
    assert text(together[days[1]]) == expected


def test_days_far_apart_are_separate_runs_of_one_scan_each(store, monkeypatch):
    zone = ZoneInfo("Australia/Sydney")
    fill(store, zone)
    calls = []
    decrypt = store.decrypt

    def counted(value, associated):
        calls.append(associated)
        return decrypt(value, associated)

    monkeypatch.setattr(store, "decrypt", counted)
    # Two runs (the windows of 2 and 9 September touch; 2025 is far away), so two scans.
    days = [date(2026, 9, 2), date(2026, 9, 9), date(2025, 1, 1)]
    store.status_days(zone, days, now=NOW, **OPTION_SETS[0])
    with closing(store.connect()) as connection:
        (records,) = connection.execute("SELECT count(*) FROM records").fetchone()
    assert 2 * records <= len(calls) <= 2 * records + 8


class _Tally:
    status_fallback = 0


def test_verify_reads_status_in_chunks_and_falls_back_per_chunk(store, monkeypatch):
    zone = ZoneInfo("UTC")
    fill(store, zone)
    days = all_days()[20:27]
    options = {"now": NOW, **OPTION_SETS[0]}
    scans = []
    status_days = store.status_days

    def chunked(zone_, chunk, **kwargs):
        scans.append(list(chunk))
        if days[3] in chunk:
            raise KeyError("start")
        return status_days(zone_, chunk, **kwargs)

    monkeypatch.setattr(legacy_verify, "STATUS_CHUNK_DAYS", 2)
    monkeypatch.setattr(store, "status_days", chunked)
    tally = _Tally()
    reads = legacy_verify._legacy_status_reads(store, zone, days, options, tally)
    assert scans == [days[0:2], days[2:4], days[4:6], days[6:7]]
    assert tally.status_fallback == 2  # only the chunk whose scan raised
    assert list(reads) == days
    for day in days:
        assert text(reads[day]()) == text(store.status(zone, day, **options))
