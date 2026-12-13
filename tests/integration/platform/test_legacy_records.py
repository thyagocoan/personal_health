"""The profile, training preference, medicines, journal and nutrition planning stores' move from
SQLite to PostgreSQL (CONT-13c; CONTAINER_PLATFORM.md 9.1, 9.3).

Run with ``--postgres``. Each legacy store is a temporary directory filled through the SQLite
store's own API with synthetic records. ``export_all`` then ``import_all`` must carry every
STORAGE-14 item (the training preference, the weekly routine, the training plan with start
times, day goals with their 0 targets and metric order, the profile's key order and the plan
revisions) and every field, so every read the dashboard makes answers the same, byte for byte
once JSON-encoded. Synthetic data only.
"""

from __future__ import annotations

import json
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from api import goal_planning, medicines, personal_profile, training_preferences
from api.journal import JournalStore as SqliteJournalStore
from api.localdb import planning_store as pg_planning
from api.localdb import profile_store as pg_profile
from api.localdb.journal_store import JournalStore
from api.localdb.maintenance import RESET_SCOPES
from api.localdb.medicine_store import MedicineStore
from api.localdb.planning_store import PlanningStore
from api.localdb.profile_store import ProfileStore
from api.localdb.training_store import TrainingPreferenceStore
from api.medicines import MedicineStore as SqliteMedicineStore
from api.personal_profile import ProfileStore as SqliteProfileStore
from api.planning_store import ITEM_NUTRIENTS
from api.planning_store import PlanningStore as SqlitePlanningStore
from api.platform import legacy_import
from api.platform.legacy_import import Context, MigrationError
from api.training_preferences import TrainingPreferenceStore as SqlitePreferenceStore

UNIT_TESTS = Path(__file__).resolve().parents[2] / "unit"
if str(UNIT_TESTS) not in sys.path:
    sys.path.insert(0, str(UNIT_TESTS))

import localdb_support

STORE_KEY = localdb_support.STORE_KEY
# The PostgreSQL fixtures, bound by name so pytest finds them here.
local_store = localdb_support.local_store
local_store_template = localdb_support.local_store_template

pytestmark = pytest.mark.postgres

T0 = datetime(2025, 3, 1, 8, 0, 0, 125000, tzinfo=UTC)
TODAY = date(2025, 3, 1)
WEEK = date(2025, 3, 3)  # a Monday
CANARY = "synthetic_canary_l13c"
BACKUP_KEY = bytes(range(141, 173))
RECORD_STORES = ("profile", "medicines", "journal", "planning")
PROFILE_TABLES = (*pg_profile.IMPORT_TABLES, "workout_preference")
TABLES = {
    "profile": PROFILE_TABLES,
    "medicines": ("medicine", "medicine_dose"),
    "journal": ("journal_entry",),
    "planning": pg_planning._IMPORT_TABLES,
}


class Clock:
    def __init__(self) -> None:
        self.current = T0
        clock = self

        class Frozen(datetime):
            @classmethod
            def now(cls, tz=None):
                return clock.current.astimezone(tz) if tz is not None else clock.current

        self.datetime = Frozen

    def now(self) -> datetime:
        return self.current

    def advance(self, **delta) -> None:
        self.current += timedelta(**delta)


@pytest.fixture
def clock(monkeypatch) -> Clock:
    clock = Clock()
    for module in (personal_profile, training_preferences, medicines):
        monkeypatch.setattr(module, "datetime", clock.datetime)
    return clock


@pytest.fixture
def legacy_home(tmp_path) -> Path:
    home = tmp_path / "legacy-profile"
    home.mkdir()
    (home / "store-key").write_bytes(STORE_KEY)
    return home


@pytest.fixture
def pool(local_store):
    opened = local_store.pool().open()
    try:
        yield opened
    finally:
        opened.close()


def dumps(value) -> str:
    return json.dumps(value, ensure_ascii=False)


def counts(local_store, store: str) -> dict[str, int]:
    return {
        table: local_store.rows(f"SELECT count(*) FROM health.{table}")[0][0]  # noqa: S608, RUF100
        for table in TABLES[store]
    }


# --------------------------------------------------------------------------- legacy fills

ROUTINE = {
    day: {"day_type": "work" if day not in ("sat", "sun") else "free", "wake": "06:45",
          "bed": "22:30" if day != "sun" else None}
    for day in goal_planning.WEEKDAYS
}  # fmt: skip
PLAN = {
    "mon": {"type": "run", "minutes": 45, "intensity": "easy", "start_time": "06:30"},
    "tue": {"type": "rest"},
    "wed": {"type": "strength", "minutes": 60, "intensity": "hard", "start_time": "18:15"},
    "thu": {"type": "rest"},
    "fri": {"type": "cycle", "minutes": 90, "intensity": None},
    "sat": {"type": "swim", "minutes": 30, "intensity": "moderate", "start_time": "09:00"},
    "sun": {"type": "rest"},
}


def plan_update(field: str, value):
    validators = {
        "routine": goal_planning.validate_routine,
        "training_plan": goal_planning.validate_training_plan,
    }
    return lambda profile: {field: validators[field](value)}


def day_goals_update(changes: dict):
    def change(profile):
        checked = goal_planning.validate_day_goal_changes(changes, TODAY)
        return {"day_goals": goal_planning.merge_day_goals(profile["day_goals"], checked, TODAY)}

    return change


def details(**changes) -> dict:
    fields = {
        "goal_steps": 9000,
        "goal_sleep_hours": 7.5,
        "name": "Synthetic Owner",
        "dob": "1990-05-17",
        "location": "Synthetic City",
        "weight_kg": 72.5,
        "height_cm": 178,
        **changes,
    }
    return personal_profile._profile_fields(fields)


def fill_profile(home: Path, clock: Clock, *, saved: bool = True) -> None:
    """A profile a plan change created, then (when `saved`) saved through the profile form."""
    store = SqliteProfileStore(home)
    store.update(plan_update("routine", ROUTINE))
    clock.advance(minutes=1)
    store.update(plan_update("training_plan", PLAN))
    clock.advance(minutes=1)
    store.update(day_goals_update({"2025-03-02": {"sleep_hours": 8, "steps": 0},
                                   "2025-03-04": {"steps": 12000}}))  # fmt: skip
    store.update(day_goals_update({"2025-03-02": {"exercise_minutes": 0, "steps": 11000}}))
    clock.advance(minutes=1)
    store.update(plan_update("training_plan", None))
    clock.advance(minutes=1)
    store.update(plan_update("training_plan", {**PLAN, "tue": {"type": "walk", "minutes": 20}}))
    if saved:
        clock.advance(minutes=1)
        store.save(details())
        clock.advance(minutes=1)
        store.save(details(weight_kg=71.25, goal_exercise_minutes=30))
    preference = SqlitePreferenceStore(home)
    preference.save({"map_mode": "ask", "map_max_zoom": 14, "hr_zone_upper": [118, 139, 160],
                     "hr_zone_note": "Synthetic zone note, é"})  # fmt: skip


def entry(**changes) -> dict:
    return {
        "kind": "medicine",
        "name": "Synthetic medicine A",
        "form": "tablet",
        "amount_text": "1 unit",
        "schedule_text": "Synthetic schedule",
        "start_date": "2024-11-01",
        "stop_date": None,
        "notes": "Synthetic note\nsecond line",
        **changes,
    }


def fill_medicines(home: Path, clock: Clock) -> dict[str, str]:
    store = SqliteMedicineStore(home, today=lambda: TODAY)
    first = store.create(entry())
    clock.advance(minutes=1)
    second = store.create(entry(kind="supplement", name="Synthetic supplement B", form="powder",
                                start_date=None, notes=None))  # fmt: skip
    clock.advance(minutes=1)
    stopped = store.create(entry(name="Synthetic medicine C", stop_date="2025-01-31"))
    clock.advance(minutes=1)
    store.replace(first["id"], entry(amount_text="2 units"), 1)
    dose = store.add_dose(
        first["id"],
        {
            "taken_on": "2025-02-27",
            "time": "07:15",
            "amount_text": "1 unit",
            "note": "Synthetic dose note",
        },
    )
    clock.advance(minutes=1)
    store.add_dose(first["id"], {"taken_on": "2025-02-28"})
    store.add_dose(second["id"], {"taken_on": "2025-02-28", "time": "21:00"})
    store.replace_dose(first["id"], dose["id"], {"taken_on": "2025-02-26", "time": "07:20"})
    return {"first": first["id"], "second": second["id"], "stopped": stopped["id"]}


def fill_journal(home: Path, clock: Clock) -> None:
    store = SqliteJournalStore(home, today=lambda: TODAY, now=clock.now)
    first = store.create({"entry_date": "2025-02-27", "time": "08:00",
                          "text": "Synthetic note one", "tags": ["Sleep", "run"]})  # fmt: skip
    clock.advance(seconds=5)
    store.create({"entry_date": "2025-02-27", "text": "Synthetic note two", "tags": []})
    clock.advance(seconds=5)
    store.create({"entry_date": "2025-03-01", "time": "21:30", "text": "Synthetic note three",
                  "tags": ["sleep"]})  # fmt: skip
    clock.advance(seconds=5)
    store.replace(
        first["id"],
        {
            "entry_date": "2025-02-26",
            "time": "08:05",
            "text": "Synthetic note one, edited",
            "tags": ["Sleep"],
        },
        1,
    )


def snapshot(**changes) -> dict:
    nutrients = {nutrient: {"amount": "1.5", "state": "known"} for nutrient in ITEM_NUTRIENTS}
    nutrients["energy_kcal"] = {"amount": "250", "state": "known"}
    nutrients["sodium_mg"] = {"amount": None, "state": "missing"}
    nutrients["fat_g"] = {"amount": "0", "state": "below_reporting_limit"}
    nutrients.update(changes)
    return nutrients


def item(ref="afcd:r3:F000001", name="Example food A", grams=120) -> dict:
    return {"food_ref": ref, "food_name": name, "grams": grams, "nutrients": snapshot()}


def meal(day=WEEK, slot="breakfast", time="07:30", label=None, items=None, basis="schedule"):
    return {
        "day": day.isoformat(),
        "slot": slot,
        "label": label,
        "start_local": time,
        "timing_basis": basis,
        "items": [item()] if items is None else items,
    }


def plan_fields(week=WEEK, **extra) -> dict:
    return {
        "week_start": week.isoformat(),
        "target_version": 1,
        "food_build": "foods-2025-02-01",
        "created_by": "owner",
        "solver": {"residuals": {"energy_kcal": "-1.6", "protein_g": 2.5}, "factor": 1.0},
        "meals": [
            meal(day=week + timedelta(days=1), slot="dinner", time="19:00", label="Late meal",
                 items=[item(grams=55.5), item(ref="usda:sr28:01001", name="Example food B",
                                               grams=600)]),
            meal(day=week, slot="lunch", time="12:30", basis="moved_for_training"),
            meal(day=week, slot="breakfast", time="07:30", label="Morning meal"),
        ],
        **extra,
    }  # fmt: skip


def nutrition_profile() -> dict:
    return {
        "allergens": ["sesame", "peanut"],
        "intolerances": ["lactose"],
        "pattern": "vegetarian",
        "excluded_food_refs": ["usda:sr28:01001"],
        "excluded_groups": ["Example group B"],
        "meal_schedule": {
            "work": [{"slot": "lunch", "time": "12:30"}, {"slot": "breakfast", "time": "07:00"}],
            "free": [{"slot": "breakfast", "time": "08:30"}],
        },
        "meal_schedule_labels": {"lunch": "Midday"},
        "training_gap_before_min": 90,
        "training_gap_after_min": 0,
        "clinician_flag": "yes",
        "goal": "maintain",
    }


def fill_planning(home: Path, clock: Clock) -> dict[str, str]:
    store = SqlitePlanningStore(home, now=clock.now)
    store.save_profile(nutrition_profile(), 0, lambda profile, plans: [], TODAY)
    clock.advance(seconds=1)
    store.save_profile({**nutrition_profile(), "goal": "performance"}, 1,
                       lambda profile, plans: [], TODAY)  # fmt: skip
    store.set_bound("protein_g", {"low": 50, "high": 150.5, "source_label": "Synthetic clinic",
                                  "note": "Synthetic bound note"}, 0)  # fmt: skip
    store.set_bound("energy_kcal", {"low": 1800.0}, 0)
    open_one = store.create_proposal({
        "model": "synthetic/model-1", "prompt_version": "nutrition_targets_v1",
        "share_id": "share_1", "values": {"protein_g": {"value": 120, "reasons": ["[1]"]}},
        "citations": [{"item": 3}], "state": "proposed",
    })  # fmt: skip
    store.create_proposal({"values": {}, "citations": [], "state": "invalid",
                           "rejection_codes": ["outside_bounds"]})  # fmt: skip
    clock.advance(seconds=1)
    rejected = store.create_proposal({"values": {"fibre_g": 30}, "citations": [],
                                      "state": "proposed"})  # fmt: skip
    store.reject_proposal(rejected["proposal_id"])
    clock.advance(seconds=1)
    store.create_proposal({"values": {"fibre_g": 25}, "citations": [], "state": "proposed"})
    store.add_targets(
        {
            "origin": "owner",
            "energy_kcal": 2200,
            "protein_g": 110.5,
            "limits": ["sweets", "alcohol"],
            "note": "Synthetic target note",
        },
        0,
    )
    clock.advance(minutes=1)
    store.add_targets(
        {
            "origin": "proposal",
            "proposal_id": open_one["proposal_id"],
            "energy_kcal": 2250.5,
            "carb_g": 0,
            "clinician_confirmed": True,
        },
        1,
    )
    first = store.create_plan(plan_fields())
    clock.advance(minutes=1)
    store.revise_plan(first["plan_id"], plan_fields(), 1)
    store.accept_plan(first["plan_id"], 2, True)
    clock.advance(minutes=1)
    store.create_plan(plan_fields(week=WEEK + timedelta(days=7), created_by="ai",
                                  model="synthetic/model-2", prompt_version="plan_v1",
                                  share_id="share_2"))  # fmt: skip
    rows = [
        {"uid": "meal-synthetic-1@phi", "kind": "meal", "state_sha256": "a" * 64},
        {"uid": "training-synthetic-2@phi", "kind": "training", "state_sha256": "b" * 64,
         "cancel_until": "2025-03-20"},
    ]  # fmt: skip
    store.stamp_calendar(rows)
    clock.advance(minutes=1)
    store.stamp_calendar([{**rows[0], "state_sha256": "c" * 64}, rows[1]])
    store.accept_risk("NUT-RA-1", "d" * 64)
    clock.advance(minutes=1)
    store.accept_risk("NUT-RA-1b", "e" * 64)
    store.accept_risk("NUT-RA-1", "f" * 64)
    clock.advance(days=8)  # the last open proposal reads expired on both stores
    return {"plan": first["plan_id"], "open": open_one["proposal_id"]}


# --------------------------------------------------------------------------- reads


def profile_views(profile, preference) -> dict:
    return {
        "get": dumps(profile.get()),
        "plan_revisions": dumps(profile.plan_revisions()),
        "preference": dumps(preference.get()),
    }


def medicine_views(store, ids) -> dict:
    return {
        "list": dumps(store.list(TODAY)),
        **{f"get {name}": dumps(store.get(identifier)) for name, identifier in ids.items()},
        **{
            f"doses {name}": dumps(store.doses(identifier, None, 200))
            for name, identifier in ids.items()
        },
        "lane": dumps(store.lane(date(2024, 10, 1), TODAY)),
        "terms": sorted(store.terms()),
        "listed": dumps(store.listed_summary(TODAY)),
    }


def journal_views(store) -> dict:
    return {
        "list": dumps(store.list(date(2025, 1, 1), TODAY, None, None, 100)),
        "tagged": dumps(store.list(date(2025, 1, 1), TODAY, "SLEEP", None, 100)),
        "tags": dumps(store.tags()),
        "summary": dumps(store.summary()),
    }


def planning_views(store, ids) -> dict:
    return {
        "profile": dumps(store.profile()),
        "bounds": dumps(store.bounds()),
        "proposals": dumps(store.proposals(100)),
        "proposal": dumps(store.proposal(ids["open"])),
        "targets": dumps(store.targets()),
        "target_history": dumps(store.target_history()),
        "plans": dumps(store.plans(WEEK - timedelta(days=7), WEEK + timedelta(days=13))),
        "plan_history": dumps(store.plan_history(ids["plan"])),
        "calendar": dumps(store.calendar_entries()),
        "risk": dumps(store.risk_acceptance("NUT-RA-1")),
        "risk b": dumps(store.risk_acceptance("NUT-RA-1b")),
        "accepted": store.acceptance_count("owner"),
    }


def pg_profile_stores(pool, clock):
    return (
        ProfileStore(pool, clock=clock.now),
        TrainingPreferenceStore(pool, root_key=STORE_KEY, clock=clock.now),
    )


def import_profile(pool, clock, export) -> dict:
    profile, preference = pg_profile_stores(pool, clock)
    with pool.transaction(write=True, lock="profile") as connection:
        found = profile.import_all(export, connection=connection)
        found.update(preference.import_all(export, connection=connection))
    return found


def profile_export(home) -> dict:
    return {**SqliteProfileStore(home).export_all(), **SqlitePreferenceStore(home).export_all()}


# --------------------------------------------------------------------------- tests


def test_import_tables_are_the_reset_scopes():
    assert set(PROFILE_TABLES) == set(RESET_SCOPES["profile"])
    assert set(pg_planning._IMPORT_TABLES) == set(RESET_SCOPES["planning"])
    assert TABLES["medicines"] == RESET_SCOPES["medicines"]
    assert TABLES["journal"] == RESET_SCOPES["journal"]


@pytest.mark.parametrize("saved", [True, False], ids=["saved", "plan-created"])
def test_profile_and_preference_answer_like_the_legacy_store(
    legacy_home, clock, pool, local_store, saved
):
    fill_profile(legacy_home, clock, saved=saved)
    legacy = SqliteProfileStore(legacy_home)
    expected = profile_views(legacy, SqlitePreferenceStore(legacy_home))
    export = profile_export(legacy_home)
    assert [row["record"]["plan"] is None for row in export["training_plan_revision"]] == [
        False, True, False,
    ]  # fmt: skip
    found = import_profile(pool, clock, export)
    assert found["refused"] == 0
    assert profile_views(*pg_profile_stores(pool, clock)) == expected
    plan_last = local_store.rows("SELECT plan_last FROM health.owner_profile")[0][0]
    assert plan_last is (not saved)
    # Each date keeps the order its goals were first set in, with the 0 ("no goal") targets.
    goals = local_store.rows(
        "SELECT goal_date::text, metric, target, metric_order FROM health.day_goal"
        " ORDER BY goal_date, metric_order"
    )
    assert goals == [
        ("2025-03-02", "sleep_hours", 8.0, 0), ("2025-03-02", "steps", 11000.0, 1),
        ("2025-03-02", "exercise_minutes", 0.0, 2), ("2025-03-04", "steps", 12000.0, 0),
    ]  # fmt: skip
    starts = local_store.rows(
        "SELECT weekday, start_time::text FROM health.training_plan_day WHERE start_time IS NOT NULL"
        " ORDER BY weekday"
    )
    assert starts == [("mon", "06:30:00"), ("sat", "09:00:00"), ("wed", "18:15:00")]
    assert counts(local_store, "profile") == {
        **{table: found[table] for table in pg_profile.IMPORT_TABLES},
        "workout_preference": 1,
    }
    assert found["training_plan_revision"] == 3 and found["training_plan_revision_day"] == 14
    assert found["weekly_routine"] == 7 and found["day_goal"] == 4
    assert found["body_measurement"] == (2 if saved else 0)


def test_medicines_answer_like_the_legacy_store(legacy_home, clock, pool, local_store):
    ids = fill_medicines(legacy_home, clock)
    legacy = SqliteMedicineStore(legacy_home, today=lambda: TODAY)
    expected = medicine_views(legacy, ids)
    target = MedicineStore(pool, root_key=STORE_KEY, today=lambda: TODAY, clock=clock.now)
    found = target.import_all(legacy.export_all())
    assert found == {"medicine": 3, "medicine_dose": 3, "refused": 0}
    assert medicine_views(target, ids) == expected
    rows = local_store.rows(
        "SELECT revision, created_at < updated_at FROM health.medicine ORDER BY created_at"
    )
    assert rows == [(2, True), (1, False), (1, False)]


def test_journal_answers_like_the_legacy_store(legacy_home, clock, pool, local_store):
    fill_journal(legacy_home, clock)
    legacy = SqliteJournalStore(legacy_home, today=lambda: TODAY, now=clock.now)
    expected = journal_views(legacy)
    target = JournalStore(pool, root_key=STORE_KEY, today=lambda: TODAY, clock=clock.now)
    assert target.import_all(legacy.export_all()) == {"journal_entry": 3, "refused": 0}
    assert journal_views(target) == expected
    assert local_store.rows("SELECT max(revision) FROM health.journal_entry") == [(2,)]


def test_planning_answers_like_the_legacy_store(legacy_home, clock, pool, local_store):
    ids = fill_planning(legacy_home, clock)
    legacy = SqlitePlanningStore(legacy_home, now=clock.now)
    expected = planning_views(legacy, ids)
    assert json.loads(expected["proposals"])[0]["state"] == "expired"
    target = PlanningStore(pool, STORE_KEY, now=clock.now)
    found = target.import_all(legacy.export_all())
    assert found["refused"] == 0
    assert planning_views(target, ids) == expected
    assert counts(local_store, "planning") == {
        table: found[table] for table in pg_planning._IMPORT_TABLES
    }
    assert found["meal_plan"] == 3 and found["risk_acceptance"] == 3
    # The SQLite stamps are kept: a later stamp of an unchanged entry keeps its sequence.
    assert [entry["sequence"] for entry in json.loads(expected["calendar"])] == [1, 0]


def test_export_reads_and_never_changes_the_legacy_files(legacy_home, clock):
    fill_profile(legacy_home, clock)
    fill_medicines(legacy_home, clock)
    fill_journal(legacy_home, clock)
    fill_planning(legacy_home, clock)
    before = {path.name: path.read_bytes() for path in legacy_home.glob("*.sqlite3")}
    profile_export(legacy_home)
    SqliteMedicineStore(legacy_home).export_all()
    SqliteJournalStore(legacy_home).export_all()
    SqlitePlanningStore(legacy_home).export_all()
    after = {path.name: path.read_bytes() for path in legacy_home.glob("*.sqlite3")}
    assert after == before


def test_a_non_empty_target_is_refused_and_left_alone(legacy_home, clock, pool, local_store):
    fill_profile(legacy_home, clock)
    fill_medicines(legacy_home, clock)
    fill_journal(legacy_home, clock)
    fill_planning(legacy_home, clock)
    imports = {
        "medicines": (
            MedicineStore(pool, root_key=STORE_KEY, today=lambda: TODAY, clock=clock.now),
            SqliteMedicineStore(legacy_home).export_all(),
        ),
        "journal": (
            JournalStore(pool, root_key=STORE_KEY, today=lambda: TODAY, clock=clock.now),
            SqliteJournalStore(legacy_home).export_all(),
        ),
        "planning": (
            PlanningStore(pool, STORE_KEY, now=clock.now),
            SqlitePlanningStore(legacy_home, now=clock.now).export_all(),
        ),
    }
    import_profile(pool, clock, profile_export(legacy_home))
    for target, export in imports.values():
        target.import_all(export)
    before = {store: counts(local_store, store) for store in RECORD_STORES}
    with pytest.raises(ValueError, match="^target_not_empty$"):
        import_profile(pool, clock, profile_export(legacy_home))
    for target, export in imports.values():
        with pytest.raises(ValueError, match="^target_not_empty$"):
            target.import_all(export)
    assert {store: counts(local_store, store) for store in RECORD_STORES} == before


def test_a_preference_alone_is_refused_when_one_is_stored(legacy_home, clock, pool):
    fill_profile(legacy_home, clock)
    _, preference = pg_profile_stores(pool, clock)
    preference.save({"map_mode": "off", "map_max_zoom": 12, "hr_zone_upper": None,
                     "hr_zone_note": None})  # fmt: skip
    with pytest.raises(ValueError, match="^target_not_empty$"):
        import_profile(pool, clock, profile_export(legacy_home))
    assert ProfileStore(pool).get() is None


def test_a_dry_run_rehearses_every_write_and_leaves_nothing(legacy_home, clock, pool, local_store):
    fill_profile(legacy_home, clock)
    ids = fill_medicines(legacy_home, clock)
    fill_journal(legacy_home, clock)
    fill_planning(legacy_home, clock)
    profile, preference = pg_profile_stores(pool, clock)
    export = profile_export(legacy_home)
    assert profile.import_all(export, dry_run=True)["refused"] == 0
    assert preference.import_all(export, dry_run=True) == {"workout_preference": 1, "refused": 0}
    medicines_found = MedicineStore(pool, root_key=STORE_KEY, today=lambda: TODAY).import_all(
        SqliteMedicineStore(legacy_home).export_all(), dry_run=True
    )
    assert medicines_found == {"medicine": 3, "medicine_dose": 3, "refused": 0}
    journal_found = JournalStore(pool, root_key=STORE_KEY, today=lambda: TODAY).import_all(
        SqliteJournalStore(legacy_home).export_all(), dry_run=True
    )
    assert journal_found == {"journal_entry": 3, "refused": 0}
    planning_found = PlanningStore(pool, STORE_KEY, now=clock.now).import_all(
        SqlitePlanningStore(legacy_home, now=clock.now).export_all(), dry_run=True
    )
    assert planning_found["refused"] == 0 and planning_found["meal_plan_item"] > 0
    for store in RECORD_STORES:
        assert set(counts(local_store, store).values()) == {0}, store
    assert ids


def test_a_record_outside_the_rules_is_refused_before_any_write(
    legacy_home, clock, pool, local_store
):
    ids = fill_medicines(legacy_home, clock)
    legacy = SqliteMedicineStore(legacy_home, today=lambda: TODAY)
    export = legacy.export_all()
    export["medicine"][1]["record"]["name"] = CANARY * 20  # longer than any name may be
    export["medicine_dose"].append(
        {"id": "f" * 32, "medicine_id": "e" * 32, "record": export["medicine_dose"][0]["record"]}
    )
    target = MedicineStore(pool, root_key=STORE_KEY, today=lambda: TODAY, clock=clock.now)
    found = target.import_all(export, dry_run=True)
    assert found["refused"] == 3  # the long name, a dose of that entry and the orphan dose
    # CUTOVER-FIX-1: each refusal also counts the check that refused it.
    assert {k: v for k, v in found.items() if k.startswith("refused_")} == {
        "refused_medicine_entry_invalid": 1,
        "refused_dose_medicine_refused": 2,
    }
    with pytest.raises(ValueError, match="^records_refused$") as caught:
        target.import_all(export)
    assert CANARY not in str(caught.value)
    assert set(counts(local_store, "medicines").values()) == {0}
    assert ids


def test_a_profile_postgresql_cannot_read_back_alike_is_refused(
    legacy_home, clock, pool, local_store
):
    fill_profile(legacy_home, clock)
    export = profile_export(legacy_home)
    # A date with an empty goal set has no rows here, so it would not read back.
    export["profile"][0]["fields"]["day_goals"]["2025-03-09"] = {}
    profile, _ = pg_profile_stores(pool, clock)
    found = profile.import_all(export, dry_run=True)
    assert found["refused"] == 1
    assert found["refused_profile_rehearsal_readback_mismatch"] == 1
    with pytest.raises(ValueError, match="^records_refused$"):
        import_profile(pool, clock, export)
    assert set(counts(local_store, "profile").values()) == {0}


def test_a_measurement_without_its_time_is_stamped_and_counted(legacy_home, clock, pool):
    legacy = SqliteProfileStore(legacy_home)
    record = {**details(), "weight_at": None, "height_at": "2025-02-01T07:00:00+00:00"}
    with legacy._connect() as connection:
        legacy._write(connection, record, {})
    clock.advance(hours=1)
    found = import_profile(pool, clock, profile_export(legacy_home))
    assert found["measurement_time_missing"] == 1 and found["body_measurement"] == 2
    read = ProfileStore(pool).get()
    assert read["weight_at"] == clock.now().isoformat()
    assert read["height_at"] == "2025-02-01T07:00:00+00:00"
    stored = legacy.get()
    assert stored["weight_at"] is None
    assert {key: read[key] for key in stored if key != "weight_at"} == {
        key: value for key, value in stored.items() if key != "weight_at"
    }


def test_a_seeded_plan_revision_keeps_its_flag_and_time(legacy_home, clock, pool):
    legacy = SqliteProfileStore(legacy_home)
    plan = goal_planning.validate_training_plan(PLAN)
    record = {"routine": None, "training_plan": plan, "day_goals": {}, **details()}
    with legacy._connect() as connection:
        stamp = "2025-02-01T07:00:00+00:00"
        legacy._write(connection, {**record, "weight_at": stamp, "height_at": stamp}, {})
    legacy.plan_revisions()  # seeds the plan saved before revisions existed, dated now
    clock.advance(minutes=5)
    legacy.update(plan_update("training_plan", {**PLAN, "sun": {"type": "yoga", "minutes": 15}}))
    export = profile_export(legacy_home)
    assert [row["record"]["seeded"] for row in export["training_plan_revision"]] == [True, False]
    import_profile(pool, clock, export)
    profile, _ = pg_profile_stores(pool, clock)
    assert dumps(profile.plan_revisions()) == dumps(legacy.plan_revisions())
    assert dumps(profile.get()) == dumps(legacy.get())


def test_a_wrong_store_key_reports_decrypt_failures(legacy_home, clock, tmp_path):
    fill_medicines(legacy_home, clock)
    fill_journal(legacy_home, clock)
    fill_planning(legacy_home, clock)
    fill_profile(legacy_home, clock)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    for store in RECORD_STORES:
        name = legacy_import.LEGACY_FILES[store][0]
        (scratch / name).write_bytes((legacy_home / name).read_bytes())
        with pytest.raises(MigrationError) as caught:
            legacy_import.importers()[store].scan(scratch, bytes(32), None)
        assert caught.value.code == "decrypt_failures", store
        assert not (scratch / "store-key").exists()


def test_dry_run_and_apply_through_the_migration_job(legacy_home, clock, pool, tmp_path):
    fill_profile(legacy_home, clock)
    ids = fill_medicines(legacy_home, clock)
    fill_journal(legacy_home, clock)
    planning_ids = fill_planning(legacy_home, clock)
    scratch, backups = tmp_path / "scratch", tmp_path / "backups-root"
    scratch.mkdir()
    backups.mkdir()
    legacy_import.legacy_backup(legacy_home, backups, BACKUP_KEY, now=lambda: T0)
    context = Context(
        legacy_profile=legacy_home,
        scratch=scratch,
        backup_root=backups,
        backup_key=BACKUP_KEY,
        root_key=STORE_KEY,
        pool=pool,
        now=clock.now,
        stores=RECORD_STORES,
    )
    report = legacy_import.dry_run(context)
    assert report.exit_code == 0, report.error_codes
    assert report.stores["profile"]["owner_profile"] == 1
    assert report.stores["profile"]["workout_preference"] == 1
    assert report.stores["medicines"]["medicine_dose"] == 3
    assert report.stores["journal"]["journal_entry"] == 3
    assert report.stores["planning"]["risk_acceptance"] == 3
    assert all(report.stores[store]["refused"] == 0 for store in RECORD_STORES)
    assert not (scratch / "store-key").exists()
    legacy_import.clean_scratch(scratch)
    report = legacy_import.apply(context)
    assert report.exit_code == 0, report.error_codes
    assert all(context.steps.state(store, "d") == "done" for store in RECORD_STORES)
    assert not (scratch / "store-key").exists()
    assert CANARY not in json.dumps(report.document("sqlite_import"))
    legacy_profile = SqliteProfileStore(legacy_home)
    assert dumps(ProfileStore(pool).get()) == dumps(legacy_profile.get())
    legacy_medicines = SqliteMedicineStore(legacy_home, today=lambda: TODAY)
    target = MedicineStore(pool, root_key=STORE_KEY, today=lambda: TODAY)
    assert medicine_views(target, ids) == medicine_views(legacy_medicines, ids)
    planning = PlanningStore(pool, STORE_KEY, now=clock.now)
    assert planning_views(planning, planning_ids) == planning_views(
        SqlitePlanningStore(legacy_home, now=clock.now), planning_ids
    )
    legacy_import.clean_scratch(scratch)
    context.steps = legacy_import.MemoryStepLog()
    again = legacy_import.apply(context)
    assert sorted(again.error_codes) == sorted(
        f"{store}:target_not_empty" for store in RECORD_STORES
    )
