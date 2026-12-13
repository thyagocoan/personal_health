"""The PostgreSQL PlanningStore against the SQLite one (NUT-05, NUTRITION_AND_CALENDAR.md 3).

Acceptance (12.2 NUT-05, with N-1, N-2, RA-1, L4 and L7): every contract method answers the same
payload as ``api.planning_store.PlanningStore`` for the same input and clock, compared as JSON
text so key order and int-versus-float count; ``needs_review`` and ``risk_acceptance`` included;
owner text is sealed under ``pg planning v1`` and a canary slot, meal and source label is absent
from ``pg_dump --data-only`` and from the encrypted backup (L7); database refusals leave through
``map_error``; a backup restores into a database the store reads unchanged.

Both stores get the same frozen clock and the same plan and proposal identifiers (``secrets.
token_hex`` is replaced by a counter for the pair). Tests marked ``postgres`` need
``pytest --postgres``; the dump and restore drill also need the harness's own container.
Synthetic data only.
"""

from __future__ import annotations

import inspect
import io
import json
import secrets
import subprocess
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from api import planning_store as sqlite_module
from api.localdb import maintenance, migrate
from api.localdb import planning_store as pg_module
from api.localdb.config import KEY_PURPOSES, PostgresSettings, derive_key
from api.localdb.contracts import PlanningStoreContract, RevisionConflict, StorageRejected
from api.localdb.identity import make_key_check
from api.localdb.planning_store import PlanningStore
from api.localdb.pool import LocalPool
from api.planning_store import ITEM_NUTRIENTS, InvalidPlanning, UnreadablePlanning
from api.planning_store import PlanningStore as SqlitePlanningStore

HERE = Path(__file__).resolve().parent
MIGRATIONS = HERE.parents[2] / "src" / "api" / "localdb" / "migrations"
STORE_KEY = bytes(range(11, 43))
BACKUP_KEY = bytes(range(60, 92))
CANARY = "synthetic_canary_n5q7"
WEEK = date(2026, 12, 14)  # a Monday
TODAY = date(2026, 12, 11)
SHA = "c" * 64
T0 = datetime(2026, 12, 11, 9, 0, 0, 250000, tzinfo=UTC)
postgres = pytest.mark.postgres


# --------------------------------------------------------------------------- inputs


def snapshot(**changes) -> dict:
    nutrients = {nutrient: {"amount": "1.5", "state": "known"} for nutrient in ITEM_NUTRIENTS}
    nutrients["energy_kcal"] = {"amount": "250", "state": "known"}
    nutrients["energy_kj"] = {"amount": "1046.0", "state": "known"}
    nutrients["sodium_mg"] = {"amount": None, "state": "missing"}
    nutrients["fat_g"] = {"amount": "0", "state": "below_reporting_limit"}
    nutrients["protein_g"] = {"amount": "0", "state": "known"}
    nutrients.update(changes)
    return nutrients


def item(ref="afcd:r3:F000001", name="Example food A", grams=120, **nutrients) -> dict:
    return {"food_ref": ref, "food_name": name, "grams": grams, "nutrients": snapshot(**nutrients)}


def meal(day=WEEK, slot="breakfast", time="07:30", label=None, items=None, basis="schedule"):
    return {
        "day": day.isoformat(),
        "slot": slot,
        "label": label,
        "start_local": time,
        "timing_basis": basis,
        "items": [item()] if items is None else items,
    }


def plan_fields(week=WEEK, meals=None, **extra) -> dict:
    return {
        "week_start": week.isoformat(),
        "target_version": 1,
        "food_build": "foods-2026-12-01",
        "created_by": "owner",
        "solver": {"residuals": {"energy_kcal": "-1.6", "protein_g": 2.5}, "factor": 1.0},
        "meals": meals
        if meals is not None
        else [
            meal(day=week + timedelta(days=1), slot="dinner", time="19:00", label="Late meal",
                 items=[item(grams=55.55), item(ref="usda:sr28:01001", name="Example food B",
                                                grams=600)]),
            meal(day=week, slot="lunch", time="12:30", basis="moved_for_training"),
            meal(day=week, slot="breakfast", time="07:30", label="Morning meal"),
        ],
        **extra,
    }


def profile_fields(**extra) -> dict:
    return {
        "allergens": ["sesame", "peanut"],
        "intolerances": ["lactose"],
        "pattern": "vegetarian",
        "excluded_food_refs": ["usda:sr28:01001", "afcd:r3:F000009"],
        "excluded_groups": ["Example group B", "example group a"],
        "meal_schedule": {
            "work": [{"slot": "lunch", "time": "12:30"}, {"slot": "breakfast", "time": "07:00"}],
            "free": [{"slot": "breakfast", "time": "08:30"}],
        },
        "meal_schedule_labels": {"lunch": "Midday", "breakfast": "Morning meal"},
        "training_gap_before_min": 90,
        "training_gap_after_min": 0,
        "clinician_flag": "yes",
        "goal": "maintain",
        **extra,
    }


def no_review(profile, plans):
    return []


# --------------------------------------------------------------------------- database


def give_to_migrator(server, name: str, roles) -> None:
    with server.connect(autocommit=True) as conn:
        conn.execute(
            psycopg.sql.SQL("ALTER DATABASE {} OWNER TO {}").format(
                psycopg.sql.Identifier(name), psycopg.sql.Identifier(roles.migrator)
            )
        )


def role_conninfo(conninfo: str, roles, role: str) -> str:
    return make_conninfo(conninfo, user=role, password=roles.passwords[role])


@pytest.fixture(scope="module")
def planning_template(postgres_server, postgres_roles) -> Iterator[str]:
    """Every migration applied by the runner, with a ``test`` identity for STORE_KEY."""

    def init(database) -> None:
        give_to_migrator(postgres_server, database.name, postgres_roles)
        target = role_conninfo(database.conninfo, postgres_roles, postgres_roles.migrator)
        with psycopg.connect(target, autocommit=True, connect_timeout=10) as conn:
            out = io.StringIO()
            code = migrate.apply(
                conn,
                MIGRATIONS,
                expect_class="test",
                initialize=migrate.InitializeIdentity(
                    "test", lambda instance: make_key_check(STORE_KEY, instance)
                ),
                out=out,
            )
        assert code == migrate.EXIT_OK, out.getvalue()

    name = postgres_server.create_template(init)
    yield name
    postgres_server.drop_database(name)


@dataclass
class Pg:
    pool: LocalPool
    database: object = field(repr=False)
    roles: object = field(repr=False)

    def admin(self) -> psycopg.Connection:
        return self.database.connect(autocommit=True)

    def migrator(self, **kwargs) -> psycopg.Connection:
        kwargs.setdefault("autocommit", True)
        return psycopg.connect(
            role_conninfo(self.database.conninfo, self.roles, self.roles.migrator),
            connect_timeout=10,
            **kwargs,
        )


def open_pool(server, roles, name: str) -> LocalPool:
    settings = PostgresSettings(
        host=server.host,
        port=server.port,
        database=name,
        role=roles.app,
        password=roles.passwords[roles.app],
    )
    return LocalPool(
        settings,
        root_key=STORE_KEY,
        expected_class="test",
        application_name="phi-test-planning",
        migrations_dir=MIGRATIONS,
        max_size=3,
        timeout=10.0,
    ).open()


@pytest.fixture
def pg(postgres_server, postgres_roles, planning_template) -> Iterator[Pg]:
    database = postgres_server.create_database(template=planning_template)
    give_to_migrator(postgres_server, database.name, postgres_roles)
    pool = open_pool(postgres_server, postgres_roles, database.name)
    try:
        yield Pg(pool, database, postgres_roles)
    finally:
        pool.close()
        postgres_server.drop_database(database.name)


class Clock:
    def __init__(self) -> None:
        self.current = T0

    def __call__(self) -> datetime:
        return self.current

    def advance(self, **delta) -> None:
        self.current += timedelta(**delta)


class Ids:
    """Deterministic ``secrets.token_hex`` for both stores of a pair."""

    def __init__(self) -> None:
        self.count = 0

    def __call__(self, nbytes: int = 32) -> str:
        self.count += 1
        return (f"{self.count:04x}" * 16)[: 2 * nbytes]


def as_json(value) -> str:
    return json.dumps(value, ensure_ascii=False)


@dataclass
class Pair:
    sqlite: SqlitePlanningStore
    postgres: PlanningStore
    clock: Clock
    ids: Ids

    def same(self, method: str, *args):
        """Call both stores; the results (or the exceptions) must be identical."""
        start = self.ids.count
        outcomes = []
        for store in (self.sqlite, self.postgres):
            self.ids.count = start
            try:
                outcomes.append(("ok", as_json(getattr(store, method)(*args))))
            except (InvalidPlanning, RevisionConflict, UnreadablePlanning) as error:
                outcomes.append(("error", type(error).__name__, str(error)))
        assert outcomes[0] == outcomes[1], method
        if outcomes[0][0] == "ok":
            return json.loads(outcomes[0][1])
        return outcomes[0]


@pytest.fixture
def pair(pg, tmp_path, monkeypatch) -> Pair:
    home = tmp_path / "home"
    home.mkdir()
    (home / "store-key").write_bytes(STORE_KEY)
    clock, ids = Clock(), Ids()
    monkeypatch.setattr(secrets, "token_hex", ids)
    return Pair(
        SqlitePlanningStore(home, now=clock),
        PlanningStore(pg.pool, STORE_KEY, now=clock),
        clock,
        ids,
    )


# --------------------------------------------------------------------------- contract


def test_the_store_satisfies_the_contract_and_matches_the_sqlite_signatures():
    store = PlanningStore.__new__(PlanningStore)
    assert isinstance(store, PlanningStoreContract)
    for name, member in vars(PlanningStoreContract).items():
        if name.startswith("_") or not callable(member):
            continue
        assert inspect.signature(getattr(PlanningStore, name)) == inspect.signature(
            getattr(SqlitePlanningStore, name)
        ), name


def test_key_purposes_are_registered_and_distinct():
    """L4: `pg planning v1` is backend-specific; `calendar uid v1` is the shared purpose and
    derives the same key the design gives (hmac.digest(store-key, b"calendar uid v1"))."""
    import hmac

    assert {"pg planning v1", "calendar uid v1"} <= KEY_PURPOSES
    assert pg_module.PURPOSE == "pg planning v1"
    assert derive_key(STORE_KEY, "calendar uid v1") == hmac.digest(
        STORE_KEY, b"calendar uid v1", "sha256"
    )
    assert len({derive_key(STORE_KEY, purpose) for purpose in KEY_PURPOSES}) == len(KEY_PURPOSES)
    # The SQLite store's purpose is different, so no key is shared for planning rows.
    assert derive_key(STORE_KEY, "pg planning v1") != hmac.digest(
        STORE_KEY, sqlite_module._KEY_PURPOSE, "sha256"
    )


# --------------------------------------------------------------------------- parity


@postgres
def test_profile_and_bounds_answer_alike(pair):
    pair.same("profile")
    pair.same("bounds")
    saved = pair.same("save_profile", profile_fields(), 0, no_review, TODAY)
    assert saved["profile"]["meal_schedule"]["work"][0] == {"slot": "breakfast", "time": "07:00"}
    pair.same("save_profile", profile_fields(), 0, no_review, TODAY)  # RevisionConflict
    pair.same("save_profile", {"pattern": "keto"}, 1, no_review, TODAY)  # InvalidPlanning
    pair.clock.advance(minutes=5)
    pair.same(
        "save_profile",
        profile_fields(meal_schedule_labels={}, meal_schedule={}, allergens=[], excluded_groups=[],
                       excluded_food_refs=[], training_gap_before_min=None,
                       sex_for_reference="female", calendar_privacy="detailed"),
        1, no_review, TODAY,
    )
    assert pair.same("profile")["meal_schedule"] == {"work": [], "free": []}

    pair.same("set_bound", "energy_kcal",
              {"low": 1800, "high": 2600.5, "source_label": "Clinic letter, synthetic",
               "note": "Line one\nline two"}, 0)
    pair.same("set_bound", "protein_pct", {"low": 15.0, "high": 25}, 0)
    pair.same("set_bound", "fibre_g", {"high": 1e-05}, 0)
    pair.same("set_bound", "energy_kcal", {"low": 1700}, 0)  # RevisionConflict
    pair.same("set_bound", "sodium_mg", {"low": 1}, 0)  # InvalidPlanning
    pair.clock.advance(seconds=1)
    pair.same("set_bound", "energy_kcal", {"low": 1700.25}, 1)
    bounds = pair.same("bounds")
    assert [bound["nutrient"] for bound in bounds] == ["energy_kcal", "protein_pct", "fibre_g"]
    assert bounds[0]["low"] == 1700.25 and bounds[0]["source_label"] is None
    pair.same("delete_bound", "sodium_mg", 1)
    pair.same("delete_bound", "fat_pct", 0)
    pair.same("delete_bound", "protein_pct", 7)  # RevisionConflict
    pair.same("delete_bound", "protein_pct", -1)  # InvalidPlanning
    pair.same("delete_bound", "protein_pct", 1)
    pair.same("bounds")


@postgres
def test_proposals_and_targets_answer_alike(pair):
    values = {"protein_g": {"value": 120, "reasons": ["Synthetic reason [1]."]},
              "energy_kcal": {"value": 2250.5}, "limits": ["sugary_drinks"]}
    open_one = pair.same("create_proposal", {
        "model": "synthetic/model-1", "prompt_version": "nutrition_targets_v1",
        "share_id": "share_1", "values": values, "citations": [{"item": 3}, "nrv:protein"],
        "state": "proposed",
    })
    pair.same("create_proposal", {"values": {}, "citations": [], "state": "invalid",
                                  "rejection_codes": ["outside_bounds", "no_citation"]})
    pair.same("create_proposal", {"values": {}, "citations": [], "state": "invalid"})
    pair.clock.advance(seconds=1)
    stale = pair.same("create_proposal", {"values": {"fibre_g": 30}, "citations": [],
                                          "state": "proposed"})
    pair.same("proposals", 10)
    pair.same("proposals", 0)
    pair.same("proposal", open_one["proposal_id"])
    pair.same("proposal", "not-an-id")
    pair.same("proposal", "f" * 32)

    pair.same("targets")
    pair.same("target_history")
    pair.same("add_targets", {"origin": "owner", "energy_kcal": 2200, "protein_g": 110.5,
                              "fibre_g": 30.0, "limits": ["sweets", "alcohol"],
                              "note": "Owner note"}, 0)
    pair.same("add_targets", {"origin": "owner", "energy_kcal": 2100}, 0)  # RevisionConflict
    pair.same("add_targets", {"origin": "proposal", "proposal_id": "e" * 32,
                              "energy_kcal": 2100}, 1)  # unknown proposal
    pair.clock.advance(minutes=1)
    accepted = pair.same("add_targets", {
        "origin": "proposal", "proposal_id": open_one["proposal_id"], "energy_kcal": 2250.5,
        "protein_g": 120, "carb_g": 0, "fat_g": 70, "clinician_confirmed": True,
    }, 1)
    assert accepted["version"] == 2
    assert pair.same("proposal", open_one["proposal_id"])["state"] == "accepted"
    pair.same("reject_proposal", open_one["proposal_id"])  # no longer open
    pair.same("targets")
    pair.same("target_history")

    pair.clock.advance(days=7)
    assert pair.same("proposal", stale["proposal_id"])["state"] == "expired"
    pair.same("reject_proposal", stale["proposal_id"])  # expired: refused
    pair.same("proposals", 100)
    pair.clock.current = T0 + timedelta(days=1)
    rejected = pair.same("reject_proposal", stale["proposal_id"])
    assert rejected["state"] == "rejected"
    pair.same("reject_proposal", "f" * 32)
    pair.same("proposals", 2)


@postgres
def test_plans_answer_alike_through_their_whole_life(pair):
    pair.same("plans", WEEK, WEEK + timedelta(days=6))
    first = pair.same("create_plan", plan_fields())
    plan_id = first["plan_id"]
    assert [meal["slot"] for meal in first["meals"]] == ["breakfast", "lunch", "dinner"]
    assert first["meals"][2]["items"][0]["grams"] == round(55.55, 1)
    pair.same("plan", plan_id, None)
    pair.same("plan", plan_id, 1)
    pair.same("plan", plan_id, 2)
    pair.same("plan", "0" * 31, None)
    pair.same("plan_history", plan_id)
    pair.same("plan_history", "f" * 32)
    pair.same("create_plan", plan_fields(week=WEEK + timedelta(days=1)))  # not a Monday
    pair.same("create_plan", plan_fields(meals=[meal(items=[item(fat_g={
        "amount": "0.0", "state": "below_reporting_limit"})])]))  # refused
    pair.clock.advance(minutes=1)
    pair.same("revise_plan", plan_id, plan_fields(created_by="ai", model="synthetic/model-2",
                                                  prompt_version="nutrition_plan_v1",
                                                  share_id="share_9", solver=None), 1)
    pair.same("revise_plan", plan_id, plan_fields(), 1)  # RevisionConflict
    pair.same("revise_plan", plan_id, plan_fields(week=WEEK + timedelta(days=7)), 2)  # keeps week
    pair.same("revise_plan", "f" * 32, plan_fields(), 1)
    pair.same("accept_plan", plan_id, 1, True)  # not the newest
    pair.same("accept_plan", plan_id, 2, "yes")  # InvalidPlanning
    pair.clock.advance(minutes=1)
    accepted = pair.same("accept_plan", plan_id, 2, False)
    assert accepted["state"] == "accepted" and accepted["clinician_confirmed"] is False
    pair.same("accept_plan", plan_id, 2, True)  # only a draft
    pair.same("acceptance_count", "ai")
    pair.same("acceptance_count", "owner")
    pair.same("acceptance_count", "robot")

    other = pair.same("create_plan", plan_fields(meals=[]))
    pair.clock.advance(minutes=1)
    pair.same("accept_plan", other["plan_id"], 1, True)
    history = pair.same("plan_history", plan_id)
    assert [plan["state"] for plan in history] == ["superseded", "superseded"]
    later = pair.same("create_plan", plan_fields(week=WEEK + timedelta(days=14)))
    window = pair.same("plans", WEEK + timedelta(days=6), WEEK + timedelta(days=13))
    assert {plan["plan_id"] for plan in window} == {plan_id, other["plan_id"]}
    pair.same("plans", WEEK, WEEK + timedelta(days=400))  # window too long
    pair.same("plans", WEEK, WEEK - timedelta(days=1))
    assert len(pair.same("plans", WEEK - timedelta(days=30), WEEK + timedelta(days=30))) == 4
    assert later["state"] == "draft"


@postgres
def test_the_n2_recheck_answers_alike(pair):
    plan = pair.same("create_plan", plan_fields())
    accepted = pair.same("create_plan", plan_fields(week=WEEK + timedelta(days=7)))
    pair.same("accept_plan", accepted["plan_id"], 1, True)
    old = pair.same("create_plan", plan_fields(week=WEEK - timedelta(days=14)))
    seen = []

    def review(profile, plans):
        seen.append(as_json([profile, plans]))
        return [{"plan_id": p["plan_id"], "version": p["version"],
                 "review_codes": ["pattern", "allergen", "allergen"]}
                for p in plans if p["week_start"] == WEEK.isoformat()]

    moved = pair.same("save_profile", profile_fields(), 0, review, TODAY)["needs_review"]
    assert moved == [{"plan_id": plan["plan_id"], "version": 1,
                      "review_codes": ["allergen", "pattern"]}]
    assert seen[0] == seen[1]  # the same profile and plans were offered
    assert old["plan_id"] not in seen[0]
    pair.same("accept_plan", plan["plan_id"], 1, True)  # needs_review: edit first
    pair.same("plan_history", plan["plan_id"])

    def bad(profile, plans):
        return [{"plan_id": accepted["plan_id"], "version": 1, "review_codes": ["mould"]}]

    pair.same("recheck_plans", bad, TODAY)  # unknown code: nothing changes
    pair.same("save_profile", profile_fields(goal="gain"), 1, bad, TODAY)
    pair.same("profile")

    def twice(profile, plans):
        return [{"plan_id": accepted["plan_id"], "version": 1, "review_codes": ["intolerance"]}] * 2

    pair.same("recheck_plans", twice, TODAY)
    pair.same("recheck_plans", no_review, "2026-12-11")
    pair.same("recheck_plans", lambda profile, plans: {}, TODAY)

    def one(profile, plans):
        return [{"plan_id": accepted["plan_id"], "version": 1, "review_codes": ["supplement"]}]

    pair.same("recheck_plans", one, TODAY)
    pair.clock.advance(minutes=1)
    revised = pair.same("revise_plan", plan["plan_id"], plan_fields(), 1)
    pair.same("accept_plan", plan["plan_id"], revised["version"], True)
    pair.same("plans", WEEK - timedelta(days=14), WEEK + timedelta(days=14))


@postgres
def test_calendar_states_answer_alike(pair):
    uid = "ph-meal-" + "a" * 32 + "@personal-health"
    test_uid = "ph-test-" + "b" * 32 + "@personal-health"
    pair.same("calendar_entries")
    pair.same("stamp_calendar", [
        {"uid": uid, "kind": "meal", "state_sha256": SHA},
        {"uid": test_uid, "kind": "test", "state_sha256": "d" * 64, "cancel_until": None},
        {"uid": "PH-training-1@personal-health", "kind": "training", "state_sha256": SHA},
    ])
    pair.clock.advance(hours=1)
    stamped = pair.same("stamp_calendar", [
        {"uid": test_uid, "kind": "test", "state_sha256": "d" * 64},
        {"uid": uid, "kind": "meal", "state_sha256": "e" * 64},
        {"uid": "ph-workout-x@personal-health", "kind": "workout", "state_sha256": SHA,
         "cancel_until": "2026-12-20"},
    ])
    assert [entry["sequence"] for entry in stamped] == [0, 1, 0]
    pair.same("stamp_calendar", [{"uid": uid, "kind": "test", "state_sha256": SHA}])
    pair.same("stamp_calendar", [{"uid": uid, "kind": "meal", "state_sha256": SHA}] * 2)
    pair.same("stamp_calendar", "not a list")
    pair.same("stamp_calendar", [])
    pair.clock.advance(hours=1)
    pair.same("stamp_calendar", [{"uid": uid, "kind": "meal", "state_sha256": "e" * 64,
                                  "cancel_until": "2026-12-12"}])
    pair.same("calendar_entries")
    pair.same("prune_calendar", date(2026, 12, 12))
    pair.same("prune_calendar", date(2026, 12, 13))
    pair.same("prune_calendar", "2026-12-13")
    pair.same("calendar_entries")


@postgres
def test_risk_acceptance_answers_alike(pair):
    pair.same("risk_acceptance", "NUT-RA-1b")
    pair.same("accept_risk", "NUT-RA-1b", SHA)
    pair.clock.advance(days=1)
    pair.same("accept_risk", "NUT-RA-1b", "f" * 64)
    pair.same("accept_risk", "NUT-RA-2", SHA)
    pair.same("accept_risk", "RA-1b", SHA)
    pair.same("accept_risk", "NUT-RA-1b", "F" * 64)
    pair.same("accept_risk", None, SHA)
    newest = pair.same("risk_acceptance", "NUT-RA-1b")
    assert newest["text_sha256"] == "f" * 64
    pair.same("risk_acceptance", "NUT-RA-3")
    pair.same("risk_acceptance", "bogus")


# --------------------------------------------------------------------------- storage


@postgres
def test_owner_text_is_sealed_and_bound_to_its_row(pg):
    store = PlanningStore(pg.pool, STORE_KEY)
    store.save_profile(profile_fields(meal_schedule_labels={"lunch": CANARY + " slot"}), 0,
                       no_review, TODAY)
    store.set_bound("energy_kcal", {"low": 1800, "source_label": CANARY + " source",
                                    "note": CANARY + " note"}, 0)
    store.set_bound("fibre_g", {"low": 25, "source_label": "Other source"}, 0)
    store.add_targets({"origin": "owner", "energy_kcal": 2200, "note": CANARY + " target"}, 0)
    store.create_proposal({"values": {"why": CANARY + " reason"}, "citations": [],
                           "state": "proposed"})
    store.create_plan(plan_fields(meals=[meal(label=CANARY + " meal")]))
    with pg.admin() as conn:
        for table in ("nutrition_profile", "safety_bound", "target_set", "target_proposal",
                      "meal_plan_meal", "meal_plan_item", "meal_plan"):
            text = conn.execute(
                psycopg.sql.SQL("SELECT coalesce(string_agg(t::text, ' '), '') FROM {} t").format(
                    psycopg.sql.Identifier("health", table))
            ).fetchone()[0]
            assert CANARY not in text, table
        # Swap the sealed source labels between two rows: neither opens.
        conn.execute(
            "UPDATE health.safety_bound SET source_label_enc = (SELECT source_label_enc FROM"
            " health.safety_bound WHERE nutrient = 'energy_kcal') WHERE nutrient = 'fibre_g'"
        )
    with pytest.raises(UnreadablePlanning):
        store.bounds()
    # Another store key cannot read the profile labels (the pool checks only identity).
    other = PlanningStore(pg.pool, bytes(32))
    with pytest.raises(UnreadablePlanning):
        other.profile()
    assert store.profile()["meal_schedule_labels"] == {"lunch": CANARY + " slot"}


@postgres
def test_database_refusals_leave_through_map_error(pg, monkeypatch):
    store = PlanningStore(pg.pool, STORE_KEY)

    def too_much(fields):
        return {**sqlite_module.validate_targets(fields), "fibre_g": 301}

    monkeypatch.setattr(pg_module, "validate_targets", too_much)
    with pytest.raises(StorageRejected) as caught:
        store.add_targets({"origin": "owner", "energy_kcal": 2000}, 0)
    assert (caught.value.sqlstate, caught.value.constraint) == ("23514", "target_set_values_check")
    assert caught.value.__cause__ is None
    assert store.target_history() == []


@postgres
def test_concurrent_writers_are_serialised(pg):
    """Two target saves from the same version: one wins, the other gets a conflict."""
    store = PlanningStore(pg.pool, STORE_KEY)
    barrier, outcomes = threading.Barrier(2), []

    def save(energy):
        barrier.wait()
        try:
            outcomes.append(store.add_targets({"origin": "owner", "energy_kcal": energy}, 0))
        except RevisionConflict:
            outcomes.append("conflict")

    threads = [threading.Thread(target=save, args=(energy,)) for energy in (2000, 2100)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert sorted(outcome == "conflict" for outcome in outcomes) == [False, True]
    assert [entry["version"] for entry in store.target_history()] == [1]


def need_container(server) -> None:
    if server.container_id is None:
        pytest.skip("pg_dump and pg_restore run inside the harness's own container")


def docker_prefix(server) -> tuple[str, ...]:
    return (server.docker_cli or "docker", "exec", "-i", server.container_id)


def fill(store: PlanningStore, clock: Clock) -> None:
    store.save_profile(profile_fields(meal_schedule_labels={"breakfast": CANARY + " slot"}), 0,
                       no_review, TODAY)
    store.set_bound("protein_g", {"low": 90, "source_label": CANARY + " source"}, 0)
    store.add_targets({"origin": "owner", "protein_g": 100.5}, 0)
    plan = store.create_plan(plan_fields(meals=[meal(label=CANARY + " meal")]))
    clock.advance(minutes=1)
    store.accept_plan(plan["plan_id"], 1, True)
    store.stamp_calendar([{"uid": "ph-meal-1@personal-health", "kind": "meal",
                           "state_sha256": SHA}])
    store.accept_risk("NUT-RA-1b", SHA)


def everything(store: PlanningStore) -> str:
    return as_json({
        "profile": store.profile(),
        "bounds": store.bounds(),
        "targets": store.target_history(),
        "proposals": store.proposals(100),
        "plans": store.plans(WEEK - timedelta(days=30), WEEK + timedelta(days=30)),
        "calendar": store.calendar_entries(),
        "risk": store.risk_acceptance("NUT-RA-1b"),
        "counts": [store.acceptance_count("owner"), store.acceptance_count("ai")],
    })


@postgres
def test_canary_labels_are_absent_from_pg_dump(pg, postgres_server):
    """L7 (NUT-05 acceptance): slot, meal and source labels never reach a data dump."""
    need_container(postgres_server)
    clock = Clock()
    fill(PlanningStore(pg.pool, STORE_KEY, now=clock), clock)
    result = subprocess.run(
        [*docker_prefix(postgres_server), "pg_dump", "--username", "postgres", "--data-only",
         "--schema", "health", "--dbname", pg.database.name],
        capture_output=True, timeout=300, check=False,
    )
    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")[-400:]
    dump = result.stdout
    assert b"nutrition_profile" in dump and b"meal_plan_meal" in dump
    assert CANARY.encode() not in dump
    assert b"Morning meal" not in dump and b"Midday" not in dump
    # Closed sets are plaintext by design (NT16); the dump shows them.
    assert b"vegetarian" in dump and b"sesame" in dump


@postgres
def test_backup_restore_drill_keeps_every_planning_payload(
    pg, postgres_server, postgres_roles, tmp_path
):
    """The encrypted backup holds no label; the restored database reads back identically."""
    need_container(postgres_server)
    clock = Clock()
    store = PlanningStore(pg.pool, STORE_KEY, now=clock)
    fill(store, clock)
    before = everything(store)
    source = maintenance.DumpSource(
        "health", pg.database.name, lambda: pg.migrator(autocommit=False),
        docker_prefix(postgres_server),
    )
    result = maintenance.backup_database(source, backup_key=BACKUP_KEY, root=tmp_path,
                                         kind="manual", stamp=T0)
    assert result.manifest["tables"]["health.meal_plan_item"] == 1
    assert result.manifest["tables"]["health.risk_acceptance"] == 1
    assert CANARY.encode() not in result.path.read_bytes()

    target = postgres_server.create_database()
    try:
        give_to_migrator(postgres_server, target.name, postgres_roles)
        maintenance.restore_backup(result.path, BACKUP_KEY,
                                   exec_prefix=docker_prefix(postgres_server),
                                   database=target.name)
        target_conninfo = role_conninfo(target.conninfo, postgres_roles, postgres_roles.migrator)
        with psycopg.connect(target_conninfo, autocommit=True, connect_timeout=10) as conn:
            lines = maintenance.check_restored(conn, result.manifest, root_key=STORE_KEY,
                                               migrations_dir=MIGRATIONS)
        assert "key check: passed" in lines
        pool = open_pool(postgres_server, postgres_roles, target.name)
        try:
            restored = PlanningStore(pool, STORE_KEY, now=clock)
            assert everything(restored) == before
            # Identity sequences and the insert-only grants survive the restore.
            restored.accept_risk("NUT-RA-1b", "f" * 64)
            assert restored.risk_acceptance("NUT-RA-1b")["text_sha256"] == "f" * 64
            with pool.connection() as conn, pytest.raises(psycopg.Error) as caught:
                conn.execute("DELETE FROM health.target_set")
            assert caught.value.sqlstate == "42501"
        finally:
            pool.close()
    finally:
        postgres_server.drop_database(target.name)
