"""Optional owner profile in the local encrypted health store."""

import json
import secrets
import sqlite3
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, date, datetime
from hmac import digest
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import APIRouter, Depends, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from .owner_request import calendar_date, clean_text, owner_only, read_fields

# Daily goal per overview total: (smallest, largest, wording for validation errors).
GOAL_LIMITS = {
    "steps": (1, 200_000, "step goal"),
    "active_energy_kcal": (1, 20_000, "active energy goal"),
    "exercise_minutes": (1, 1440, "exercise goal in minutes"),
    "sleep_hours": (0.1, 24, "sleep goal in hours"),
    "distance_km": (0.1, 500, "distance goal in kilometres"),
    "basal_energy_kcal": (1, 20_000, "resting energy goal"),
}
MAX_GOALS = 4
_GOAL_PREFIX = "goal_"
_PROFILE_FIELDS = {"name", "dob", "location", "weight_kg", "height_cm"} | {
    _GOAL_PREFIX + metric for metric in GOAL_LIMITS
}
_MEASUREMENTS = {"weight_kg": "weight_at", "height_cm": "height_at"}
# Saved through their own routes. The profile form never sends them, so its save keeps them.
# day_goals is {date: {metric: value}}; a value of 0 means "no goal for this metric that date".
PLAN_FIELDS = ("routine", "training_plan", "day_goals")
_KEY_PURPOSE = b"personal health profile encryption v1"
_RECORD_PURPOSE = b"personal health owner profile v1"
# Training plan revisions (HEALTH_RECORD_EXTENSIONS.md 7.1, EXT-14): their own key; the
# associated data is this label and the row's sequence number (8 bytes, big-endian).
_REVISION_PURPOSE = b"training plan revision v1"
_REVISION_KEYS = frozenset({"saved_at", "plan", "seeded"})


class UnreadablePlanRevision(InvalidTag):
    """A sealed plan revision that cannot be read. Plan comparison fails closed (503)."""


def reference_age_band(dob: str | None, as_of: date) -> str | None:
    if not dob:
        return None
    try:
        birth = date.fromisoformat(dob)
    except (TypeError, ValueError):
        return None
    if birth > as_of:
        return None
    age = as_of.year - birth.year - ((as_of.month, as_of.day) < (birth.month, birth.day))
    if age < 18:
        return "under_18"
    return "older_adult" if age >= 65 else "adult"


def daily_goals(profile: dict | None) -> dict[str, float]:
    """Return the owner's saved daily goals keyed by overview metric."""
    goals = {}
    for metric in GOAL_LIMITS:
        value = (profile or {}).get(_GOAL_PREFIX + metric)
        if type(value) in {int, float} and value > 0:
            goals[metric] = value
    return goals


def _plan_defaults() -> dict:
    return {"routine": None, "training_plan": None, "day_goals": {}}


def _has_plan(profile: dict) -> bool:
    return any(profile.get(field) for field in PLAN_FIELDS)


def _has_details(profile: dict) -> bool:
    return any(profile.get(field) is not None for field in _PROFILE_FIELDS)


class ProfileStore:
    def __init__(self, home: Path):
        self._path = home / "profile.sqlite3"
        root = (home / "store-key").read_bytes()
        self._cipher = AESGCM(digest(root, _KEY_PURPOSE, "sha256"))
        self._revision_cipher = AESGCM(digest(root, _REVISION_PURPOSE, "sha256"))
        self._path.touch(mode=0o600, exist_ok=True)
        with closing(self._connect()) as connection, connection:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS profile ("
                "slot INTEGER PRIMARY KEY CHECK (slot = 1), data BLOB NOT NULL)"
            )
            connection.execute(
                "CREATE TABLE IF NOT EXISTS training_plan_revision ("
                "seq INTEGER PRIMARY KEY CHECK (seq >= 1), data BLOB NOT NULL)"
            )

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self._path, timeout=5)

    def _read(self, connection: sqlite3.Connection) -> dict | None:
        row = connection.execute("SELECT data FROM profile WHERE slot = 1").fetchone()
        if row is None:
            return None
        data = row[0]
        profile = json.loads(self._cipher.decrypt(data[:12], data[12:], _RECORD_PURPOSE))
        # Profiles saved before the weekly plan existed read as having none.
        return {**_plan_defaults(), **profile}

    def _write(self, connection: sqlite3.Connection, profile: dict, previous: dict) -> None:
        if profile == previous:
            return
        nonce = secrets.token_bytes(12)
        plaintext = json.dumps(profile, ensure_ascii=False, separators=(",", ":")).encode()
        sealed = nonce + self._cipher.encrypt(nonce, plaintext, _RECORD_PURPOSE)
        connection.execute(
            "INSERT INTO profile VALUES (1, ?) ON CONFLICT(slot) DO UPDATE "
            "SET data = excluded.data",
            (sealed,),
        )

    def get(self) -> dict | None:
        with closing(self._connect()) as connection:
            return self._read(connection)

    # ----- training plan revisions (HEALTH_RECORD_EXTENSIONS.md 7.1, OD4)

    @staticmethod
    def _delete(connection: sqlite3.Connection) -> None:
        # Revisions go with the profile row, as PostgreSQL's ON DELETE CASCADE removes them.
        connection.execute("DELETE FROM profile WHERE slot = 1")
        connection.execute("DELETE FROM training_plan_revision")

    def _append_revision(
        self, connection: sqlite3.Connection, plan: dict | None, saved_at: str, *, seeded: bool
    ) -> None:
        (seq,) = connection.execute(
            "SELECT coalesce(max(seq), 0) + 1 FROM training_plan_revision"
        ).fetchone()
        if plan is not None:
            # A revision records the session without its start time (NUT-07), as PostgreSQL's
            # training_plan_revision_day has no start_time column.
            plan = {
                day: {key: value for key, value in session.items() if key != "start_time"}
                for day, session in plan.items()
            }
        record = {"saved_at": saved_at, "plan": plan, "seeded": seeded}
        nonce = secrets.token_bytes(12)
        plaintext = json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode()
        associated = _REVISION_PURPOSE + seq.to_bytes(8, "big")
        sealed = nonce + self._revision_cipher.encrypt(nonce, plaintext, associated)
        connection.execute("INSERT INTO training_plan_revision VALUES (?, ?)", (seq, sealed))

    def _revisions(self, connection: sqlite3.Connection) -> list[dict]:
        revisions = []
        for seq, data in connection.execute(
            "SELECT seq, data FROM training_plan_revision ORDER BY seq"
        ):
            associated = _REVISION_PURPOSE + seq.to_bytes(8, "big")
            try:
                record = json.loads(
                    self._revision_cipher.decrypt(data[:12], data[12:], associated)
                )
            except (InvalidTag, TypeError, ValueError, RecursionError):
                raise UnreadablePlanRevision from None
            if not isinstance(record, dict) or set(record) != _REVISION_KEYS:
                raise UnreadablePlanRevision
            revisions.append(
                {"saved_at": record["saved_at"], "plan": record["plan"], "seeded": record["seeded"]}
            )
        return revisions

    def _record_plan_change(
        self, connection: sqlite3.Connection, previous_plan: dict | None, plan: dict | None
    ) -> None:
        """Append the saved or cleared plan, in the transaction that changes it (7.1).

        A plan saved before revisions existed is seeded first, so weeks before this change
        still compare with it.
        """
        now = datetime.now(UTC).isoformat()
        has_revision = connection.execute(
            "SELECT EXISTS (SELECT 1 FROM training_plan_revision)"
        ).fetchone()[0]
        if not has_revision and previous_plan:
            self._append_revision(connection, previous_plan, now, seeded=True)
        self._append_revision(connection, plan, now, seeded=False)

    def plan_revisions(self) -> list[dict]:
        """Every plan revision, oldest first: [{"saved_at", "plan", "seeded"}].

        `plan` is None for a clearing. On the first read with no revision and a saved plan, a
        `seeded` revision of that plan is stored, dated now. Raises UnreadablePlanRevision.
        """
        with closing(self._connect()) as connection:
            revisions = self._revisions(connection)
            if revisions:
                return revisions
            profile = self._read(connection)
        if not (profile and profile.get("training_plan")):
            return []
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            if not self._revisions(connection):
                profile = self._read(connection)
                if not (profile and profile.get("training_plan")):
                    return []
                now = datetime.now(UTC).isoformat()
                self._append_revision(connection, profile["training_plan"], now, seeded=True)
            return self._revisions(connection)

    def save(self, fields: dict) -> dict | None:
        """Replace the profile details and goals. The routine, plan and day goals are kept."""
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            previous = self._read(connection) or {}
            plan = {field: previous.get(field, default) for field, default in _plan_defaults().items()}
            profile = {**plan, **fields}
            if not any(value is not None for value in fields.values()) and not _has_plan(profile):
                self._delete(connection)
                return None

            now = datetime.now(UTC).isoformat()
            for field, timestamp in _MEASUREMENTS.items():
                if profile[field] is None:
                    profile[timestamp] = None
                elif profile[field] == previous.get(field):
                    profile[timestamp] = previous.get(timestamp)
                else:
                    profile[timestamp] = now
            self._write(connection, profile, previous)
            return profile

    def update(self, change: Callable[[dict], dict]) -> dict | None:
        """Replace only the plan fields `change` returns, in one transaction.

        `change` receives the current profile and may raise to abandon the update.
        """
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            previous = self._read(connection)
            profile = dict(previous) if previous else {
                **{field: None for field in sorted(_PROFILE_FIELDS)},
                **{timestamp: None for timestamp in _MEASUREMENTS.values()},
                **_plan_defaults(),
            }
            updates = change(profile)
            if updates.keys() - set(PLAN_FIELDS):
                raise ValueError("Only plan fields can be updated")
            profile.update(updates)
            if not _has_details(profile) and not _has_plan(profile):
                self._delete(connection)
                return None
            previous_plan = (previous or {}).get("training_plan")
            if "training_plan" in updates and updates["training_plan"] != previous_plan:
                self._record_plan_change(connection, previous_plan, updates["training_plan"])
            self._write(connection, profile, previous or {})
            return profile

    def export_all(self) -> dict[str, list]:
        """Every stored row, for the one-off move to PostgreSQL (CONTAINER_PLATFORM.md 9.1).

        ``profile``: none or one ``{"fields"}``, the record exactly as stored (its keys in the
        stored order, without the plan defaults a read adds). ``training_plan_revision``:
        ``{"seq", "record"}`` oldest first. Read-only: unlike ``plan_revisions`` it never seeds a
        revision. Raises InvalidTag (or UnreadablePlanRevision) for a row that does not open and
        ValueError for one that does not parse.
        """
        with closing(self._connect()) as connection:
            connection.execute("BEGIN")
            row = connection.execute("SELECT data FROM profile WHERE slot = 1").fetchone()
            seqs = [
                seq
                for (seq,) in connection.execute(
                    "SELECT seq FROM training_plan_revision ORDER BY seq"
                )
            ]
            revisions = self._revisions(connection)
        profile = []
        if row is not None:
            data = row[0]
            fields = json.loads(self._cipher.decrypt(data[:12], data[12:], _RECORD_PURPOSE))
            if not isinstance(fields, dict):
                raise ValueError("Stored profile is off contract")
            profile.append({"fields": fields})
        return {
            "profile": profile,
            "training_plan_revision": [
                {"seq": seq, "record": record} for seq, record in zip(seqs, revisions, strict=True)
            ],
        }


def _measurement(value: object, minimum: float, maximum: float, name: str) -> float | None:
    if value is None:
        return None
    if type(value) not in {int, float} or not minimum <= value <= maximum:
        raise HTTPException(422, f"Enter a valid {name}")
    return float(value)


def _profile_fields(fields: dict) -> dict:
    supplied_dob = fields.get("dob")
    # The shared validator rejects dates before 1900; the future check keeps its own wording.
    dob = calendar_date(supplied_dob, allow_future=True) if supplied_dob not in (None, "") else None
    if dob is not None and date.fromisoformat(dob) > date.today():
        raise HTTPException(422, "Use a date of birth that is today or earlier")
    goals = {
        _GOAL_PREFIX + metric: _measurement(fields.get(_GOAL_PREFIX + metric), low, high, name)
        for metric, (low, high, name) in GOAL_LIMITS.items()
    }
    if sum(value is not None for value in goals.values()) > MAX_GOALS:
        raise HTTPException(422, f"Choose up to {MAX_GOALS} daily goals")
    return {
        **goals,
        "name": clean_text(fields.get("name"), 160, optional=True) or None,
        "dob": dob,
        "location": clean_text(fields.get("location"), 160, optional=True) or None,
        "weight_kg": _measurement(fields.get("weight_kg"), 0.1, 1000, "weight in kilograms"),
        "height_cm": _measurement(fields.get("height_cm"), 20, 300, "height in centimetres"),
    }


def create_profile_router(home: Path, *, store=None) -> APIRouter:
    """`store` is the profile store to serve; by default the SQLite store in `home`."""
    if store is None:
        store = ProfileStore(home)
    router = APIRouter(prefix="/v1/profile", dependencies=[Depends(owner_only)])

    @router.get("")
    async def get_profile():
        return {"profile": await run_in_threadpool(store.get)}

    @router.put("")
    async def save_profile(request: Request):
        fields = _profile_fields(await read_fields(request, _PROFILE_FIELDS))
        return {"profile": await run_in_threadpool(store.save, fields)}

    return router
