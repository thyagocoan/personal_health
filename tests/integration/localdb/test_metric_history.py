"""Apple vitals history, Units diagnostics and the vitals backfill on PostgreSQL (EXT-06).

Acceptance (HEALTH_RECORD_EXTENSIONS.md 4.4 and 4.5): ``metric_history`` returns the SQLite
store's bytes for every family across reporting zones and windows, ``metric_units`` likewise;
``backfill_derived_metrics`` gives the SQLite counts for a dry run, ``apply``, a second run,
progress, a record derived from two originals and a damaged original, writes each batch as an
``upload_batch`` with route ``backfill`` (which ``last_upload`` ignores) and is idempotent.

Both stores get the same records through ``test_sync_store``'s ``Pair``. Tests marked
``postgres`` need ``pytest --postgres``. ``test_query_plans_at_volume`` also needs
``PHI_EXPLAIN_VOLUME`` (a row count, for example ``3000000``) and prints the plans with ``-s``.
Synthetic data only.
"""

from __future__ import annotations

import inspect
import json
import os
import random
import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from api import apple_metric_rules as rules
from api import sync_store as sqlite_module
from api.apple_full_export import parse_full_export
from api.localdb import metric_history as history_module
from api.localdb.contracts import SyncStoreContract
from api.localdb.sync_store import _METRIC_ORIGINALS, _STORED_KEYS, SyncStore
from api.sync_store import SyncStore as SqliteSyncStore

from . import test_sync_store as sync_tests

schema_dir = sync_tests.schema_dir
sync_template = sync_tests.sync_template
pg = sync_tests.pg
pair = sync_tests.pair

FIXTURE = Path(__file__).resolve().parents[2] / "fixtures" / "apple" / "hae_v2_vitals.json"
MELBOURNE = ZoneInfo("Australia/Melbourne")
ZONES = [
    MELBOURNE,
    ZoneInfo("UTC"),
    ZoneInfo("Pacific/Kiritimati"),  # +14:00
    ZoneInfo("Etc/GMT+12"),  # -12:00
    ZoneInfo("America/Los_Angeles"),
    ZoneInfo("Asia/Kolkata"),  # +05:30
]
WINDOWS = [
    (date(2026, 3, 25), date(2026, 4, 8)),
    (date(2026, 3, 31), date(2026, 3, 31)),
    (date(2026, 4, 5), date(2026, 4, 5)),  # Melbourne leaves daylight saving
    (date(2026, 1, 1), date(2026, 1, 5)),  # the vitals fixture
    (date(2025, 1, 1), date(2025, 1, 3)),  # nothing recorded
]
WATCH, RING = "Synthetic Watch", "Synthetic Ring"
DERIVED = ("blood_pressure_", "sleep_stage_")
KEYS = [
    "scanned",
    "matched",
    "derived_records",
    "already_present",
    "unusable",
    "failed",
    "failed_kinds",
    "applied",
]
postgres = pytest.mark.postgres


# --------------------------------------------------------------------------- inputs


def metric(name, start, value, unit, source=WATCH, end=None) -> dict:
    record = {"kind": "metric", "name": name, "start": start, "value": value, "unit": unit}
    if end is not None:
        record["end"] = end
    if source is not None:
        record["source"] = source
    return record


def segment(stage, start, end, source=WATCH) -> dict:
    return {
        "kind": "sleep",
        "name": "sleep_analysis",
        "stage": stage,
        "start": start,
        "end": end,
        "source": source,
    }


def at(day: date, hour: int, minute: int = 0, offset: str = "+11:00") -> str:
    return f"{day.isoformat()}T{hour:02d}:{minute:02d}:00{offset}"


def offset_of(day: date) -> str:
    """Melbourne's offset that day (daylight saving ends on 5 April 2026)."""
    return "+11:00" if day < date(2026, 4, 5) else "+10:00"


SINGLE = [
    # (received name, units to draw from, a typical value, the plotted maximum)
    ("resting_heart_rate", ["count/min", "bpm", "beats/min", "beats"], 58, 300),
    ("hrv", ["ms", "s", "furlongs"], 43.5, 400),
    ("heart_rate_variability_sdnn", ["ms"], 51.25, 400),
    ("vo2_max", ["ml/kg/min", "mL/(kg·min)", "ml/min"], 41.5, 100),
    ("respiratory_rate", ["count/min", "breaths/min", "count/s"], 15, 60),
    ("weight", ["kg", "lb", "g", "stone"], 72.4, 400),
    ("body_mass", ["kg"], 71.9, 400),
    ("body_fat_percentage", ["%"], 18.75, 75),
    ("body_fat", ["%", "fraction"], 0.1875, 75),
]


def as_parsed(value: float) -> int | float:
    """An integral value as an integer, as the upload parsers' ``_number`` gives it.

    PostgreSQL keeps a double, so ``48.0`` reads back as ``48`` (``projection.number``); only a
    record that bypassed the parsers could hold ``48.0`` on SQLite.
    """
    return int(value) if value.is_integer() else value


def vitals_records() -> list[tuple[str, list[dict]]]:
    """Uploads covering every family: units, zero, out of range, boundaries and two sources."""
    generator = random.Random(20261211)
    days = [date(2026, 3, 24) + timedelta(days=index) for index in range(17)]
    uploads: list[tuple[str, list[dict]]] = []
    for day in days:
        offset = offset_of(day)
        upload = []
        for name, units, typical, maximum in SINGLE:
            # Near both local midnights and the UTC midnight, so every zone moves some days.
            for hour, minute in ((0, 5), (generator.randrange(1, 23), 30), (23, 55)):
                if generator.random() < 0.25:
                    continue
                draw = generator.random()
                value = 0 if draw < 0.08 else (maximum * 2 if draw < 0.14 else typical)
                if isinstance(value, float):
                    value = as_parsed(round(value + generator.randrange(-40, 40) / 8, 3))
                source = generator.choice([WATCH, WATCH, RING, None])
                upload.append(
                    metric(name, at(day, hour, minute, offset), value, generator.choice(units),
                           source)
                )
        # Blood pressure: complete, reversed, lone and converted parts, one source each.
        for hour in (7, 19):
            start = at(day, hour, generator.choice((0, 15, 45)), offset)
            unit = generator.choice(["mmHg", "mmHg", "kPa", "cmH2O"])
            systolic, diastolic = (121, 79) if unit != "kPa" else (16, 10.5)
            if generator.random() < 0.15:
                systolic, diastolic = diastolic, systolic
            source = generator.choice([WATCH, "Synthetic Cuff"])
            upload.append(metric("blood_pressure_systolic", start, systolic, unit, source))
            if generator.random() < 0.85:
                upload.append(metric("blood_pressure_diastolic", start, diastolic, unit, source))
        # Sleep: a night ending on this day, sometimes from two sources, and its summary.
        night = day - timedelta(days=1)
        stages = ["core", "deep", "core", "rem", "awake", "core", "asleep"]
        begin = datetime.fromisoformat(at(night, 22, generator.choice((0, 30)), offset_of(night)))
        for stage in stages:
            end = begin + timedelta(minutes=generator.choice((20, 45, 70, 90)))
            upload.append(segment(stage, begin.isoformat(), end.isoformat()))
            begin = end
        upload.append(segment("in_bed", at(night, 21, 45, offset_of(night)), begin.isoformat()))
        if generator.random() < 0.3:
            upload.append(
                segment("core", at(night, 23, 10, offset_of(night)), at(day, 5, 0, offset), RING)
            )
        if generator.random() < 0.7:
            midnight = at(day, 0, 0, offset)
            upload.append(metric("sleep_total", midnight, as_parsed(round(generator.uniform(5, 8), 2)), "hr"))
            upload.append(metric("sleep_stage_core", midnight, 3.25, "hr"))
            upload.append(metric("sleep_stage_rem", midnight, 85, "min"))
            upload.append(metric("sleep_stage_deep", midnight, 0, "hr"))
            upload.append(metric("sleep_stage_in_bed", midnight, 8, generator.choice(["h", "s"])))
        uploads.append(("apple", upload))
        # Another provider's readings are never part of the history.
        uploads.append(("strava", [metric("vo2_max", at(day, 9, 0, offset), 44, "ml/kg/min")]))
    # A revised value with an equal start arrives later and wins; a step count is outside.
    revised = days[3]
    uploads.append(
        (
            "apple",
            [
                metric("vo2_max", at(revised, 12, 0), 39.5, "ml/kg/min"),
                metric("sleep_stage_core", at(revised, 0, 0), 3.75, "hr"),
                metric("step_count", at(revised, 12, 0), 4321, "count"),
            ],
        )
    )
    uploads.append(("apple", [metric("vo2_max", at(revised, 12, 0), 40.25, "ml/kg/min")]))
    return uploads


def save_all(pair) -> None:
    pair.save("apple", parse_full_export(FIXTURE.read_bytes()))
    for provider, records in vitals_records():
        pair.save(provider, records)


def encoded(payload) -> str:
    return json.dumps(payload, sort_keys=False, ensure_ascii=False)


def is_derived(record: dict) -> bool:
    return record["kind"] == "metric" and record["name"].startswith(DERIVED)


def parsed() -> list[dict]:
    return parse_full_export(FIXTURE.read_bytes())


EXPECTED_DERIVED = sum(is_derived(record) for record in parsed())


def backfills(pg) -> list[int]:
    """``samples_new`` of each ``backfill`` batch, oldest first."""
    query = "SELECT samples_new FROM health.upload_batch WHERE route = 'backfill' ORDER BY batch_id"
    return [row[0] for row in pg.all(query)]


@pytest.fixture
def legacy(pair):
    """Both stores as a store written before the parser emitted the derived records."""
    pair.save("apple", [record for record in parsed() if not is_derived(record)])
    return pair


def both(pair, **options) -> dict:
    left = pair.sqlite.backfill_derived_metrics(**options)
    right = pair.postgres.backfill_derived_metrics(**options)
    assert right == left
    assert list(right) == list(left) == KEYS
    return right


# --------------------------------------------------------------------------- without a database


def test_store_satisfies_the_contract_and_keeps_the_sqlite_signatures():
    assert isinstance(SyncStore.__new__(SyncStore), SyncStoreContract)
    for name in ("metric_history", "metric_units", "backfill_derived_metrics"):
        wanted = inspect.signature(getattr(SqliteSyncStore, name)).parameters
        actual = inspect.signature(getattr(SyncStore, name)).parameters
        assert [(p.name, p.kind, p.default) for p in actual.values()] == [
            (p.name, p.kind, p.default) for p in wanted.values()
        ], name


@pytest.mark.parametrize(
    ("family", "zone", "first", "last"),
    [
        ("heart_rate", MELBOURNE, date(2026, 1, 1), date(2026, 1, 2)),
        (None, MELBOURNE, date(2026, 1, 1), date(2026, 1, 2)),
        ("body_mass", "Australia/Melbourne", date(2026, 1, 1), date(2026, 1, 2)),
        ("body_mass", MELBOURNE, date(2026, 1, 2), date(2026, 1, 1)),
        ("body_mass", MELBOURNE, date(2025, 1, 1), date(2026, 1, 2)),
        ("body_mass", MELBOURNE, date(1, 1, 1), date(1, 1, 2)),
        ("body_mass", MELBOURNE, date(9999, 12, 30), date(9999, 12, 31)),
    ],
)
def test_a_bad_request_is_refused_before_any_query(family, zone, first, last):
    class NoPool:
        def transaction(self, **options):
            raise AssertionError("queried")

    with pytest.raises(ValueError) as refused:
        history_module.metric_history(NoPool(), family, zone, first, last)
    with pytest.raises(ValueError) as expected:
        SqliteSyncStore.__new__(SqliteSyncStore).metric_history(family, zone, first, last)
    assert str(refused.value) == str(expected.value)


# --------------------------------------------------------------------------- history and units


@postgres
def test_every_family_matches_sqlite_across_zones_and_windows(pair):
    save_all(pair)
    compared = 0
    for family in rules.FAMILIES:
        for zone in ZONES:
            for first, last in WINDOWS:
                left = pair.sqlite.metric_history(family, zone, first, last)
                right = pair.postgres.metric_history(family, zone, first, last)
                assert encoded(right) == encoded(left), (family, str(zone), first)
                compared += 1
    assert compared == len(rules.FAMILIES) * len(ZONES) * len(WINDOWS)
    # The inputs reach every state, conversion and both sleep bases somewhere.
    text = "".join(
        encoded(pair.postgres.metric_history(family, MELBOURNE, *WINDOWS[0]))
        for family in rules.FAMILIES
    )
    for state in rules.STATES:
        assert f'"{state}"' in text, state
    for name in ("lb_to_kg", "g_to_kg", "s_to_ms", "kpa_to_mmhg"):  # sleep names none
        assert name in text, name
    assert '"basis": "segments"' in text and '"basis": "summary"' in text


@postgres
def test_a_year_long_window_matches_sqlite(pair):
    save_all(pair)
    first, last = date(2025, 4, 9), date(2026, 4, 9)
    for family in rules.FAMILIES:
        left = pair.sqlite.metric_history(family, MELBOURNE, first, last)
        right = pair.postgres.metric_history(family, MELBOURNE, first, last)
        assert encoded(right) == encoded(left), family
        assert len(right["days"]) == 366


@postgres
def test_units_diagnostics_match_sqlite_and_hold_no_values(pair):
    save_all(pair)
    left, right = pair.sqlite.metric_units(), pair.postgres.metric_units()
    assert encoded(right) == encoded(left)
    assert set(right["names_outside_families"]) == {"sleep_total", "step_count"}
    for value in ("43.125", "4321", "Synthetic", "2026-"):
        assert value not in encoded(right)


@postgres
def test_history_reads_only_the_family_and_the_window(pair, pg):
    save_all(pair)
    zone, first, last = MELBOURNE, date(2026, 3, 31), date(2026, 4, 1)
    with pg.pool.transaction(snapshot=True) as connection:
        weight = history_module.family_rows(connection, "body_mass", zone, first, last)
        sleep = history_module.family_rows(connection, "sleep_stage", zone, first, last)
    assert {record["name"] for _, record in weight} <= {"weight", "body_mass"}
    low, high = datetime(2026, 3, 29, tzinfo=UTC), datetime(2026, 4, 3, tzinfo=UTC)
    assert all(low <= datetime.fromisoformat(r["start"]) < high for _, r in weight)
    assert {r["kind"] for _, r in sleep} == {"metric", "sleep"}
    assert all(
        r["name"] == "sleep_total" or r["name"].startswith("sleep_stage_")
        for _, r in sleep
        if r["kind"] == "metric"
    )
    assert all(r["provider"] == "apple" for _, r in weight + sleep)


@postgres
def test_cache_is_reused_copied_and_follows_any_writer(pair, pg, monkeypatch):
    save_all(pair)
    calls = []
    rows = history_module.family_rows
    monkeypatch.setattr(
        history_module, "family_rows", lambda *args: calls.append(1) or rows(*args)
    )
    window = ("vo2_max", MELBOURNE, date(2026, 3, 25), date(2026, 3, 27))
    first = pair.postgres.metric_history(*window)
    first["days"][0]["point"] = "changed"
    again = pair.postgres.metric_history(*window)
    assert len(calls) == 1 and again["days"][0]["point"] != "changed"
    units = pair.postgres.metric_units()
    units["families"].clear()
    assert pair.postgres.metric_units()["families"]
    # Another store on the same database (another process) writes: the change token moves.
    other = SyncStore(pg.pool, root_key=sync_tests.STORE_KEY)
    other.save("apple", [metric("vo2_max", "2026-03-26T23:59:00+11:00", 47.5, "ml/kg/min")])
    changed = pair.postgres.metric_history(*window)
    assert len(calls) == 2
    assert changed["days"][1]["point"]["value"] == 47.5
    assert pair.postgres.metric_units()["families"][2]["received_names"]["vo2_max"] > 0


# --------------------------------------------------------------------------- backfill


@postgres
def test_dry_run_counts_as_sqlite_and_writes_nothing(legacy, pg):
    tables = ("health.health_sample", "health.upload_batch", "health.sample_stat")
    before = [pg.one(f"SELECT count(*) FROM {table}") for table in tables]
    result = both(legacy)
    assert result == {
        "scanned": 10,
        "matched": 6,
        "derived_records": EXPECTED_DERIVED,
        "already_present": 0,
        "unusable": 1,
        "failed": 0,
        "failed_kinds": {},
        "applied": False,
    }
    assert [pg.one(f"SELECT count(*) FROM {table}") for table in tables] == before
    window = (MELBOURNE, date(2026, 1, 1), date(2026, 1, 5))
    assert legacy.postgres.metric_history("blood_pressure", *window)["readings"] == []


@postgres
def test_apply_matches_sqlite_and_an_upload_of_today(legacy, pg):
    status = legacy.postgres.status(sync_tests.ZONE, sync_tests.DAY, now=sync_tests.NOW)
    legacy.clock.current += timedelta(minutes=5)
    result = both(legacy, apply=True)
    assert result["derived_records"] == EXPECTED_DERIVED and result["applied"] is True
    window = (MELBOURNE, date(2026, 1, 1), date(2026, 1, 5))
    for family in ("blood_pressure", "sleep_stage"):
        left = legacy.sqlite.metric_history(family, *window)
        right = legacy.postgres.metric_history(family, *window)
        assert encoded(right) == encoded(left)
        assert right["latest"] is not None
    assert encoded(legacy.postgres.metric_units()) == encoded(legacy.sqlite.metric_units())
    # One batch with route backfill; the counters follow; the last upload does not move.
    assert backfills(pg) == [EXPECTED_DERIVED]
    row = pg.one(
        "SELECT received, stored, projected, unprojected, spooled, received_at"
        " FROM health.upload_batch WHERE route = 'backfill'"
    )
    assert row[:5] == (EXPECTED_DERIVED, EXPECTED_DERIVED, EXPECTED_DERIVED, 0, False)
    assert row[5] == legacy.clock.current
    assert pg.one(
        "SELECT count(*) FROM health.sample_stat st WHERE st.sample_count <> (SELECT count(*)"
        " FROM health.health_sample s"
        " WHERE s.provider_id = st.provider_id AND s.metric_id = st.metric_id)"
    ) == (0,)
    after = legacy.postgres.status(sync_tests.ZONE, sync_tests.DAY, now=sync_tests.NOW)
    assert after["last_upload"] == status["last_upload"]
    assert after["last_upload_result"] == status["last_upload_result"]


@postgres
def test_a_second_apply_and_a_current_store_derive_nothing(legacy, pg):
    both(legacy, apply=True)
    samples = pg.one("SELECT count(*) FROM health.health_sample")
    for _ in range(2):
        again = both(legacy, apply=True)
        assert again["derived_records"] == 0
        assert again["already_present"] == EXPECTED_DERIVED
        assert both(legacy)["derived_records"] == 0
    assert pg.one("SELECT count(*) FROM health.health_sample") == samples
    assert backfills(pg) == [EXPECTED_DERIVED]  # no empty batch is written


@postgres
def test_a_store_written_today_has_nothing_to_derive(pair, pg):
    pair.save("apple", parsed())
    result = both(pair, apply=True)
    assert result["derived_records"] == 0 and result["already_present"] == EXPECTED_DERIVED
    assert backfills(pg) == []


@postgres
def test_batches_and_progress_match_sqlite(legacy, pg, monkeypatch):
    monkeypatch.setattr(sqlite_module, "VITALS_BACKFILL_BATCH", 1)
    monkeypatch.setattr(sqlite_module, "VITALS_PROGRESS_EVERY", 4)
    seen_left, seen_right = [], []
    left = legacy.sqlite.backfill_derived_metrics(apply=True, progress=seen_left.append)
    right = legacy.postgres.backfill_derived_metrics(apply=True, progress=seen_right.append)
    assert right == left and seen_right == seen_left
    assert [report["scanned"] for report in seen_right] == [4, 8]
    # One short transaction per original that yields new records.
    assert sum(backfills(pg)) == EXPECTED_DERIVED and len(backfills(pg)) == 5


@postgres
def test_the_same_record_from_two_originals_is_stored_once(legacy):
    payload = json.loads(FIXTURE.read_bytes())
    payload["data"]["metrics"][0]["note"] = "synthetic descriptor field"
    second = parse_full_export(json.dumps(payload).encode())
    legacy.save("apple", [record for record in second if not is_derived(record)])
    result = both(legacy)
    assert result["derived_records"] == EXPECTED_DERIVED and result["already_present"] == 4
    assert both(legacy, apply=True)["derived_records"] == EXPECTED_DERIVED


@postgres
def test_a_bad_original_is_counted_by_class_and_the_run_continues(legacy, pg):
    legacy.sqlite.initialize(verify_key=True)
    with closing(sqlite3.connect(legacy.sqlite.path)) as connection, connection:
        (archive_id,) = connection.execute(
            "SELECT id FROM apple_archive ORDER BY rowid LIMIT 1"
        ).fetchone()
        connection.execute(
            "UPDATE apple_archive SET data = ? WHERE id = ?", (b"\0" * 40, archive_id)
        )
    with pg.admin() as connection:
        connection.execute(
            "UPDATE health.apple_archive_record SET payload_enc = %s WHERE archive_id ="
            " (SELECT min(archive_id) FROM health.apple_archive_record WHERE section = 'metrics')",
            (b"\0" * 40,),
        )
    result = both(legacy, apply=True)
    assert result["failed"] == 1 and result["failed_kinds"] == {"InvalidTag": 1}
    assert result["scanned"] == 10 and result["derived_records"] == EXPECTED_DERIVED - 2


@postgres
def test_records_an_upload_stores_meanwhile_count_as_already_present(legacy, pg, monkeypatch):
    store = legacy.postgres
    write = store._write_vitals

    def racing(pending):
        store.save("apple", [record for record in parsed() if is_derived(record)])
        return write(pending)

    monkeypatch.setattr(store, "_write_vitals", racing)
    result = store.backfill_derived_metrics(apply=True)
    assert result["derived_records"] == 0
    assert result["already_present"] == EXPECTED_DERIVED
    assert backfills(pg) == [0]


@postgres
def test_output_is_counts_only(legacy):
    result = both(legacy, apply=True)
    text = json.dumps(result)
    for value in ("blood_pressure", "sleep", "Synthetic", "2026", "mmHg", "121"):
        assert value not in text
    assert all(isinstance(result[key], int) for key in KEYS[:6])


# --------------------------------------------------------------------------- plans at volume

VOLUME = os.environ.get("PHI_EXPLAIN_VOLUME", "")

FILL = """
INSERT INTO health.health_sample
    (start_at, end_at, value, batch_id, metric_id, unit_id, provider_id, start_offset_min,
     end_offset_min, dedupe_key)
SELECT timestamptz '2021-01-01 00:00+00' + make_interval(secs => g * %(step)s), NULL,
       60 + g %% 40, %(batch)s,
       CASE WHEN g %% 1000 < 3 THEN %(vitals)s[1 + g %% array_length(%(vitals)s, 1)]
            ELSE %(busy)s[1 + g %% array_length(%(busy)s, 1)] END,
       %(unit)s, 1, 600, NULL, sha256(int8send(g))
FROM generate_series(1, %(rows)s) AS g
"""


@postgres
@pytest.mark.skipif(not VOLUME.isdigit(), reason="set PHI_EXPLAIN_VOLUME to a row count")
def test_query_plans_at_volume(pair, pg):
    """EXPLAIN (ANALYZE, BUFFERS) of the EXT-06 queries on ``PHI_EXPLAIN_VOLUME`` samples.

    Five years of synthetic Apple samples, 0.3 % of them vitals; sleep segments and metrics
    originals at a few a day. Prints the plans; asserts the index each query is meant to use.
    """
    save_all(pair)
    rows = int(VOLUME)
    step = max(1, int(5 * 365 * 86400 / rows))
    with pg.admin() as connection:
        names = dict(connection.execute("SELECT name, metric_id FROM health.metric").fetchall())
        busy = []
        for name in ("heart_rate", "active_energy", "step_count", "basal_energy_burned"):
            busy.append(
                connection.execute(
                    "INSERT INTO health.metric (name) VALUES (%s) ON CONFLICT (name) DO UPDATE"
                    " SET name = excluded.name RETURNING metric_id",
                    (name,),
                ).fetchone()[0]
            )
        vitals = [
            metric_id for name, metric_id in names.items() if rules.family_for_name(name)
        ]
        unit = connection.execute("SELECT min(unit_id) FROM health.unit").fetchone()[0]
        batch = connection.execute("SELECT min(batch_id) FROM health.upload_batch").fetchone()[0]
        connection.execute("SET session_replication_role = replica")
        connection.execute(
            FILL,
            {"rows": rows, "step": step, "batch": batch, "busy": busy, "vitals": vitals,
             "unit": unit},
        )
        connection.execute(
            "INSERT INTO health.sleep_segment (start_at, end_at, batch_id, provider_id, stage,"
            " start_offset_min, end_offset_min, dedupe_key)"
            " SELECT timestamptz '2021-01-01 12:00+00' + make_interval(mins => g * 90),"
            "        timestamptz '2021-01-01 12:30+00' + make_interval(mins => g * 90),"
            "        %s, 1, 'core', 600, 600, sha256(int8send(-g))"
            " FROM generate_series(1, 5 * 365 * 16) AS g",
            (batch,),
        )
        connection.execute(
            "INSERT INTO health.apple_archive_record (start_at, batch_id, start_offset_min,"
            " section, content_key, payload_enc)"
            " SELECT timestamptz '2021-01-01 00:00+00' + make_interval(hours => g), %s, 600,"
            "        CASE WHEN g %% 5 = 0 THEN 'metrics' ELSE 'workouts' END,"
            "        sha256(int8send(g + 1000000000)), sha256(int8send(g))"
            " FROM generate_series(1, 5 * 365 * 24) AS g",
            (batch,),
        )
        connection.execute("SET session_replication_role = DEFAULT")
        connection.execute("VACUUM (ANALYZE) health.health_sample")
        connection.execute("ANALYZE health.sleep_segment")
        connection.execute("ANALYZE health.apple_archive_record")
        keys = [
            bytes(key)
            for (key,) in connection.execute(
                "SELECT dedupe_key FROM health.health_sample ORDER BY sample_id DESC LIMIT 20"
            )
        ]
        family = [names["weight"], names["body_mass"]] if "weight" in names else vitals[:2]
        low = datetime(2026, 3, 30, 13, tzinfo=UTC)
        queries = {
            "FAMILY_SAMPLES": (
                history_module.FAMILY_SAMPLES,
                {"metric_ids": family, "low": low, "high": low + timedelta(days=3)},
                "health_sample_series",
            ),
            "FAMILY_SAMPLES (366 days)": (
                history_module.FAMILY_SAMPLES,
                {"metric_ids": family, "low": low - timedelta(days=365),
                 "high": low + timedelta(days=2)},
                "health_sample_series",
            ),
            "ALL_FAMILY_SAMPLES": (
                history_module.ALL_FAMILY_SAMPLES,
                {"metric_ids": sorted(vitals)},
                "health_sample_series",
            ),
            "SEGMENTS": (
                history_module.SEGMENTS,
                {"low": low, "high": low + timedelta(days=3)},
                "sleep_segment_time",
            ),
            # Either index: with metrics originals common, the planner walks the key and
            # filters; with them rare, it takes apple_archive_section. Both stop at the limit.
            "_METRIC_ORIGINALS": (
                _METRIC_ORIGINALS, (0, 500), ("apple_archive_section", "apple_archive_record_pkey")
            ),
            "_STORED_KEYS": (_STORED_KEYS, (keys,), "health_sample_dedupe"),
        }
        for label, (query, params, index) in queries.items():
            plan = "\n".join(
                line
                for (line,) in connection.execute(
                    "EXPLAIN (ANALYZE, BUFFERS, COSTS OFF) " + query, params
                )
            )
            print(f"\n--- {label} ({rows} samples)\n{plan}")
            indexes = (index,) if isinstance(index, str) else index
            assert any(name in plan for name in indexes), label
            assert "Seq Scan on health_sample" not in plan, label
