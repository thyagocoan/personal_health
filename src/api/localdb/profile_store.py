"""The owner profile over PostgreSQL (ADR-015, LOCAL_STORAGE.md 2.5, 4.2 and 9, STORAGE-08).

Same public behaviour as :class:`api.personal_profile.ProfileStore`, the SQLite store:

* :meth:`ProfileStore.get` returns ``None`` when there is no profile, otherwise the same
  dictionary: the plan fields (``routine``, ``training_plan``, ``day_goals``), the six
  ``goal_<metric>`` fields, ``name``, ``dob``, ``location``, ``weight_kg``, ``height_cm``,
  ``weight_at`` and ``height_at``.
* :meth:`ProfileStore.save` replaces the details and goals and keeps the plan. A weight or height
  that differs from the current one appends a ``body_measurement`` row stamped now; an unchanged
  value keeps its timestamp; clearing a value appends a NULL row and its timestamp reads None.
  A save with every field empty and no plan deletes the ``owner_profile`` row, and the foreign
  keys cascade that to goals, plan, day goals and the measurement history.
* :meth:`ProfileStore.update` replaces only the plan fields ``change`` returns, as the goal
  planning routes need.
* Key order (0008, STORAGE-10b): a profile created by ``update`` and not saved since lists the
  details alphabetically, then ``weight_at``, ``height_at`` and the plan fields
  (``owner_profile.plan_last``); otherwise the save order above. Within a date, day-goal metrics
  keep the order in which they were first set (``day_goal.metric_order``). Both as SQLite.
* Plan revisions (0009, HEALTH_RECORD_EXTENSIONS.md 7.1, EXT-15): ``update`` appends a
  ``training_plan_revision`` (and its seven days, or none for a clearing) in the same transaction
  whenever the training plan changes; :meth:`ProfileStore.plan_revisions` lists them oldest
  first and seeds one from a plan saved before revisions existed. As SQLite (EXT-14).
* Session start time (0011, NUT-07): each ``training_plan`` day reads ``start_time`` as ``"HH:MM"``
  or None from ``training_plan_day.start_time``. Revisions have no such column, so a revision's
  days carry ``type``, ``minutes`` and ``intensity`` only.

Count limits (at most ``MAX_GOALS`` everyday goals, at most ``MAX_GOALS`` non-zero goals per date,
0 meaning "no goal that date") and the day-goal date window stay in Python, in
``personal_profile._profile_fields`` and ``goal_planning.merge_day_goals``, exactly as with
SQLite. This store writes what it is given; the database CHECKs reject a value outside the
per-row limits as :class:`~api.localdb.contracts.StorageRejected`.

The training preference (``training_preference`` in SQLite, ``workout_preference`` in a later
migration) is not part of the profile. This module never reads, writes or clears it.

Every public method is one transaction: reads use one snapshot, writes take the ``profile``
advisory lock first. ``psycopg`` errors leave through the pool as storage errors carrying the
SQLSTATE and constraint name only (9.1 M1).
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, date, datetime, time

import psycopg

from ..goal_planning import SESSION_KEYS, WEEKDAYS
from ..personal_profile import GOAL_LIMITS, PLAN_FIELDS
from .import_refusals import Refused, refuse, step
from .pool import LocalPool

_GOAL_PREFIX = "goal_"
_GOAL_FIELDS = tuple(_GOAL_PREFIX + metric for metric in GOAL_LIMITS)
# Detail fields in the order the profile route builds them (personal_profile._profile_fields).
DETAIL_FIELDS = (*_GOAL_FIELDS, "name", "dob", "location", "weight_kg", "height_cm")
# Measurement field -> its timestamp field. The keys are body_measurement.kind values.
_MEASUREMENTS = {"weight_kg": "weight_at", "height_cm": "height_at"}
_TEXT_COLUMNS = {"name": "display_name", "location": "location"}
# A plan revision day: training_plan_revision_day has no start_time column (0011 added it to
# training_plan_day only), so a revision records the session without its start time (NUT-07).
_SESSION_KEYS = ("type", "minutes", "intensity")
# Plan revisions (0009, HEALTH_RECORD_EXTENSIONS.md 7.1): insert-only; they go only with the
# owner_profile row (ON DELETE CASCADE).
_REVISIONS = """
SELECT r.revision_id, r.saved_at, r.cleared, r.seeded, d.weekday, d.session_type, d.minutes,
       d.intensity
FROM health.training_plan_revision r
LEFT JOIN health.training_plan_revision_day d ON d.revision_id = r.revision_id
ORDER BY r.revision_id
"""
_HAS_REVISION = "SELECT EXISTS (SELECT 1 FROM health.training_plan_revision)"
_HAS_PLAN = "SELECT EXISTS (SELECT 1 FROM health.training_plan_day)"
# The move from SQLite (import_all): the profile tables of maintenance.RESET_SCOPES["profile"]
# except the training settings table, which its own store imports.
IMPORT_TABLES = (
    "owner_profile",
    "body_measurement",
    "daily_goal",
    "weekly_routine",
    "training_plan_day",
    "day_goal",
    "training_plan_revision",
    "training_plan_revision_day",
)
_IMPORT_TARGET_ROWS = (
    "SELECT EXISTS (SELECT 1 FROM health.owner_profile)"
    " OR EXISTS (SELECT 1 FROM health.body_measurement)"
    " OR EXISTS (SELECT 1 FROM health.daily_goal)"
    " OR EXISTS (SELECT 1 FROM health.weekly_routine)"
    " OR EXISTS (SELECT 1 FROM health.training_plan_day)"
    " OR EXISTS (SELECT 1 FROM health.day_goal)"
    " OR EXISTS (SELECT 1 FROM health.training_plan_revision)"
    " OR EXISTS (SELECT 1 FROM health.training_plan_revision_day)"
)
_IMPORT_REFUSALS = (ValueError, TypeError, KeyError, AttributeError)
_IMPORT_KEYS = frozenset({*DETAIL_FIELDS, *_MEASUREMENTS.values(), *PLAN_FIELDS})
_REVISION_RECORD = frozenset({"saved_at", "plan", "seeded"})


def _imported_moment(value: object) -> datetime:
    """A stored ``datetime.now(UTC).isoformat()`` text, refused unless it reads back the same."""
    if type(value) is not str:
        raise ValueError("off contract")
    moment = datetime.fromisoformat(value)
    if moment.tzinfo is None or _instant(moment) != value:
        raise ValueError("off contract")
    return moment


def _same_profile(expected: dict, actual: dict | None) -> bool:
    """The PostgreSQL read equals the SQLite read: keys in order, values, and each date's goal
    order. A detail key an older SQLite record lacks may read here, as None (STORAGE-08)."""
    if actual is None:
        return False
    if any(actual[key] is not None for key in actual.keys() - expected.keys()):
        return False
    if [(key, actual[key]) for key in actual if key in expected] != list(expected.items()):
        return False
    goals = actual["day_goals"]
    return all(
        list(goals.get(day, {})) == list(metrics) for day, metrics in expected["day_goals"].items()
    )


def _plan_defaults() -> dict:
    return {"routine": None, "training_plan": None, "day_goals": {}}


def _empty_profile() -> dict:
    return {
        **_plan_defaults(),
        **dict.fromkeys(DETAIL_FIELDS),
        **dict.fromkeys(_MEASUREMENTS.values()),
    }


# A profile that a plan change created (personal_profile.ProfileStore.update) and the profile
# form has not saved since: SQLite writes its details alphabetically, then the measurement
# times, then the plan. The creating update answers in that order; every later read puts the
# plan defaults first (personal_profile.ProfileStore._read) and keeps the rest in stored order.
_CREATED_DETAILS = (*sorted(DETAIL_FIELDS), *_MEASUREMENTS.values())
_CREATED_ORDER = (*_CREATED_DETAILS, *PLAN_FIELDS)
_CREATED_READ_ORDER = (*PLAN_FIELDS, *_CREATED_DETAILS)


def _in_order(profile: dict, order: tuple[str, ...] | None) -> dict:
    return profile if order is None else {field: profile[field] for field in order}


def _has_plan(profile: dict) -> bool:
    return any(profile.get(field) for field in PLAN_FIELDS)


def _has_details(profile: dict) -> bool:
    return any(profile.get(field) is not None for field in DETAIL_FIELDS)


def _clock(value: time | None) -> str | None:
    return None if value is None else value.strftime("%H:%M")


def _instant(value: datetime | None) -> str | None:
    # Sessions run with timezone=UTC; normalise anyway so the string matches the SQLite
    # store's datetime.now(UTC).isoformat().
    return None if value is None else value.astimezone(UTC).isoformat()


class ProfileStore:
    """``ProfileStore`` with the SQLite store's ``get``, ``save`` and ``update``."""

    def __init__(self, pool: LocalPool, *, clock: Callable[[], datetime] | None = None):
        self._pool = pool
        self._now = clock or (lambda: datetime.now(UTC))

    # ----------------------------------------------------------------- reads

    def _read(self, connection: psycopg.Connection) -> dict | None:
        row = connection.execute(
            "SELECT display_name, date_of_birth, location, plan_last FROM health.owner_profile"
        ).fetchone()
        if row is None:
            return None
        profile = _empty_profile()
        name, dob, location, plan_last = row
        profile["name"], profile["location"] = name, location
        profile["dob"] = dob.isoformat() if dob is not None else None

        for metric, target in connection.execute("SELECT metric, target FROM health.daily_goal"):
            profile[_GOAL_PREFIX + metric] = target

        for kind, value, recorded_at in connection.execute(
            "SELECT DISTINCT ON (kind) kind, value, recorded_at FROM health.body_measurement "
            "ORDER BY kind, recorded_at DESC, measurement_id DESC"
        ):
            profile[kind] = value
            profile[_MEASUREMENTS[kind]] = _instant(recorded_at) if value is not None else None

        routine = {
            weekday: {"day_type": day_type, "wake": _clock(wake), "bed": _clock(bed)}
            for weekday, day_type, wake, bed in connection.execute(
                "SELECT weekday, day_type, wake_time, bed_time FROM health.weekly_routine"
            )
        }
        if routine:
            profile["routine"] = {day: routine[day] for day in WEEKDAYS}

        plan = {
            weekday: dict(zip(SESSION_KEYS, (*session, _clock(start_time)), strict=True))
            for weekday, *session, start_time in connection.execute(
                "SELECT weekday, session_type, minutes, intensity, start_time "
                "FROM health.training_plan_day"
            )
        }
        if plan:
            profile["training_plan"] = {day: plan[day] for day in WEEKDAYS}

        order = {metric: index for index, metric in enumerate(GOAL_LIMITS)}
        day_goals: dict[str, dict] = {}
        rows = connection.execute(
            "SELECT goal_date, metric, target, metric_order FROM health.day_goal"
        )
        # The order each metric was first set; rows from before 0008 follow, in GOAL_LIMITS order.
        for goal_date, metric, target, _ in sorted(
            rows,
            key=lambda r: (r[0], r[3] is None, r[3] if r[3] is not None else 0, order[r[1]]),
        ):
            day_goals.setdefault(goal_date.isoformat(), {})[metric] = target
        profile["day_goals"] = day_goals
        return _in_order(profile, _CREATED_READ_ORDER if plan_last else None)

    def get(self) -> dict | None:
        with self._pool.transaction(snapshot=True) as connection:
            return self._read(connection)

    # ----------------------------------------------------------------- plan revisions (0009)

    @staticmethod
    def _revisions(connection: psycopg.Connection) -> list[dict]:
        revisions: dict[int, dict] = {}
        for revision_id, saved_at, cleared, seeded, weekday, *session in connection.execute(
            _REVISIONS
        ):
            revision = revisions.setdefault(
                revision_id,
                {"saved_at": _instant(saved_at), "plan": None if cleared else {}, "seeded": seeded},
            )
            if weekday is not None:
                revision["plan"][weekday] = dict(zip(_SESSION_KEYS, session, strict=True))
        for revision in revisions.values():
            if revision["plan"] is not None:
                revision["plan"] = {day: revision["plan"][day] for day in WEEKDAYS}
        return list(revisions.values())

    @staticmethod
    def _append_revision(
        connection: psycopg.Connection, plan: dict | None, saved_at: datetime, *, seeded: bool
    ) -> None:
        (revision_id,) = connection.execute(
            "INSERT INTO health.training_plan_revision (saved_at, cleared, seeded) "
            "VALUES (%s, %s, %s) RETURNING revision_id",
            (saved_at, plan is None, seeded),
        ).fetchone()
        if plan is None:
            return
        with connection.cursor() as cursor:
            cursor.executemany(
                "INSERT INTO health.training_plan_revision_day "
                "(revision_id, weekday, session_type, minutes, intensity) "
                "VALUES (%s, %s, %s, %s, %s)",
                [
                    (revision_id, weekday, day["type"], day.get("minutes"), day.get("intensity"))
                    for weekday, day in plan.items()
                ],
            )

    def _record_plan_change(
        self, connection: psycopg.Connection, previous_plan: dict | None, plan: dict | None
    ) -> None:
        """Append the saved or cleared plan in the transaction that changes it (7.1), seeding a
        plan saved before revisions existed first, as the SQLite store does."""
        now = self._now()
        (has_revision,) = connection.execute(_HAS_REVISION).fetchone()
        if not has_revision and previous_plan:
            self._append_revision(connection, previous_plan, now, seeded=True)
        self._append_revision(connection, plan, now, seeded=False)

    def plan_revisions(self) -> list[dict]:
        """Every plan revision, oldest first: [{"saved_at", "plan", "seeded"}] (7.1).

        ``plan`` is None for a clearing. On the first read with no revision and a saved plan, a
        ``seeded`` revision of that plan is inserted, dated now, under the ``profile`` lock.
        """
        with self._pool.transaction(snapshot=True) as connection:
            revisions = self._revisions(connection)
            if revisions:
                return revisions
            (has_plan,) = connection.execute(_HAS_PLAN).fetchone()
        if not has_plan:
            return []
        with self._pool.transaction(write=True, lock="profile") as connection:
            if not self._revisions(connection):
                profile = self._read(connection)
                if not (profile and profile.get("training_plan")):
                    return []
                self._append_revision(
                    connection, profile["training_plan"], self._now(), seeded=True
                )
            return self._revisions(connection)

    # ----------------------------------------------------------------- writes

    @staticmethod
    def _delete(connection: psycopg.Connection) -> None:
        # ON DELETE CASCADE removes goals, plan, day goals and measurement history with it.
        connection.execute("DELETE FROM health.owner_profile")

    def save(self, fields: dict) -> dict | None:
        """Replace the profile details and goals. The routine, plan and day goals are kept."""
        unknown = fields.keys() - set(DETAIL_FIELDS)
        if unknown:
            raise ValueError("Only profile details and goals can be saved")
        with self._pool.transaction(write=True, lock="profile") as connection:
            previous = self._read(connection) or {}
            plan = {
                field: previous.get(field, default) for field, default in _plan_defaults().items()
            }
            details = {field: fields.get(field) for field in DETAIL_FIELDS}
            if all(value is None for value in details.values()) and not _has_plan(plan):
                self._delete(connection)
                return None

            now = self._now()
            profile = {**plan, **details}
            for field, timestamp in _MEASUREMENTS.items():
                if profile[field] is None:
                    profile[timestamp] = None
                elif profile[field] == previous.get(field):
                    profile[timestamp] = previous.get(timestamp)
                else:
                    profile[timestamp] = now.isoformat()

            self._write_details(connection, details, previous, now)
            # A profile-form save lists the plan first from now on, as SQLite rewrites it.
            connection.execute(
                "UPDATE health.owner_profile SET plan_last = false WHERE plan_last"
            )
            return profile

    def _write_details(
        self, connection: psycopg.Connection, details: dict, previous: dict, now: datetime
    ) -> None:
        dob = details["dob"]
        connection.execute(
            "INSERT INTO health.owner_profile AS p (display_name, date_of_birth, location) "
            "VALUES (%s, %s, %s) ON CONFLICT (slot) DO UPDATE SET "
            "display_name = excluded.display_name, date_of_birth = excluded.date_of_birth, "
            "location = excluded.location, updated_at = now() "
            "WHERE (p.display_name, p.date_of_birth, p.location) IS DISTINCT FROM "
            "(excluded.display_name, excluded.date_of_birth, excluded.location)",
            (
                details["name"],
                date.fromisoformat(dob) if dob is not None else None,
                details["location"],
            ),
        )

        goals = {
            metric: details[_GOAL_PREFIX + metric]
            for metric in GOAL_LIMITS
            if details[_GOAL_PREFIX + metric] is not None
        }
        connection.execute(
            "DELETE FROM health.daily_goal WHERE NOT (metric = ANY(%s))", (list(goals),)
        )
        for metric, target in goals.items():
            connection.execute(
                "INSERT INTO health.daily_goal AS g (metric, target) VALUES (%s, %s) "
                "ON CONFLICT (metric) DO UPDATE SET target = excluded.target, updated_at = now() "
                "WHERE g.target IS DISTINCT FROM excluded.target",
                (metric, target),
            )

        # History: one row per change. Clearing a value records NULL; a value equal to the
        # current one (including None with no history) appends nothing.
        for kind in _MEASUREMENTS:
            if details[kind] != previous.get(kind):
                connection.execute(
                    "INSERT INTO health.body_measurement (kind, value, recorded_at) "
                    "VALUES (%s, %s, %s)",
                    (kind, details[kind], now),
                )

    def update(self, change: Callable[[dict], dict]) -> dict | None:
        """Replace only the plan fields `change` returns, in one transaction.

        `change` receives the current profile and may raise to abandon the update.
        """
        with self._pool.transaction(write=True, lock="profile") as connection:
            previous = self._read(connection)
            profile = dict(previous) if previous else _empty_profile()
            updates = change(profile)
            if updates.keys() - set(PLAN_FIELDS):
                raise ValueError("Only plan fields can be updated")
            profile.update(updates)
            if not _has_details(profile) and not _has_plan(profile):
                self._delete(connection)
                return None
            if previous is None:
                # Created by a plan change: SQLite lists the plan fields last (0008).
                connection.execute(
                    "INSERT INTO health.owner_profile (plan_last) VALUES (true) "
                    "ON CONFLICT DO NOTHING"
                )
            current = previous or _plan_defaults()
            for field in PLAN_FIELDS:
                if field in updates and updates[field] != current.get(field):
                    getattr(self, f"_write_{field}")(connection, updates[field])
            if "training_plan" in updates and updates["training_plan"] != current.get(
                "training_plan"
            ):
                self._record_plan_change(
                    connection, current.get("training_plan"), updates["training_plan"]
                )
            return _in_order(profile, _CREATED_ORDER if previous is None else None)

    @staticmethod
    def _write_routine(connection: psycopg.Connection, routine: dict | None) -> None:
        # The full-week triggers are deferred to commit, so the week is replaced row by row.
        connection.execute("DELETE FROM health.weekly_routine")
        for weekday, day in (routine or {}).items():
            connection.execute(
                "INSERT INTO health.weekly_routine (weekday, day_type, wake_time, bed_time) "
                "VALUES (%s, %s, %s, %s)",
                (
                    weekday,
                    day["day_type"],
                    time.fromisoformat(day["wake"]) if day.get("wake") is not None else None,
                    time.fromisoformat(day["bed"]) if day.get("bed") is not None else None,
                ),
            )

    @staticmethod
    def _write_training_plan(connection: psycopg.Connection, plan: dict | None) -> None:
        connection.execute("DELETE FROM health.training_plan_day")
        for weekday, day in (plan or {}).items():
            start = day.get("start_time")
            connection.execute(
                "INSERT INTO health.training_plan_day "
                "(weekday, session_type, minutes, intensity, start_time) "
                "VALUES (%s, %s, %s, %s, %s)",
                (
                    weekday,
                    day["type"],
                    day.get("minutes"),
                    day.get("intensity"),
                    time.fromisoformat(start) if start is not None else None,
                ),
            )

    @staticmethod
    def _write_day_goals(connection: psycopg.Connection, day_goals: dict | None) -> None:
        connection.execute("DELETE FROM health.day_goal")
        rows = [
            (date.fromisoformat(day), metric, target, position)
            for day, goals in (day_goals or {}).items()
            for position, (metric, target) in enumerate(goals.items())
        ]
        if rows:
            with connection.cursor() as cursor:
                cursor.executemany(
                    "INSERT INTO health.day_goal (goal_date, metric, target, metric_order) "
                    "VALUES (%s, %s, %s, %s)",
                    rows,
                )

    # ----------------------------------------------------------------- the move from SQLite

    def import_all(
        self,
        export: dict,
        *,
        dry_run: bool = False,
        connection: psycopg.Connection | None = None,
    ) -> dict[str, int]:
        """Write the SQLite store's ``export_all()`` into an empty profile (CONTAINER_PLATFORM 9.1).

        Carried: the details and everyday goals, the current weight and height at their stored
        times (SQLite keeps no older values; a value with no time is stamped with this store's
        clock and counted as ``measurement_time_missing``), the weekly routine, the training
        plan with its start times, the day goals with each date's metric order and its 0 ("no
        goal") targets, the key order of a profile a plan change created (``plan_last``) and
        every plan revision, oldest first, with its time and ``seeded`` flag.

        Each part is checked with the stored rules, then written and read back in the same
        transaction: the read must equal the SQLite store's read, key order included, or the
        row is refused. With ``dry_run`` that happens in a transaction that is rolled back,
        and only the counts are returned. Otherwise raises ``ValueError("records_refused")`` or
        ``ValueError("target_not_empty")``. ``connection`` runs the write inside the caller's
        transaction (the training settings import in the same one). Counts only; no
        exception text holds a value.
        """
        prepared, counts = self._import_rows(export)
        if dry_run:
            if not counts["refused"]:
                with self._pool.transaction(write=True, lock="profile") as own:
                    (busy,) = own.execute(_IMPORT_TARGET_ROWS).fetchone()
                    if not busy:
                        try:
                            with own.transaction(force_rollback=True):
                                accepted = self._write_import(own, prepared)
                        except (psycopg.Error, *_IMPORT_REFUSALS):
                            refuse(counts, "profile_rehearsal", "write_failed")
                        else:
                            if not accepted:
                                refuse(counts, "profile_rehearsal", "readback_mismatch")
            return counts
        if counts["refused"]:
            raise ValueError("records_refused")
        if connection is not None:
            self._apply_import(connection, prepared)
        else:
            with self._pool.transaction(write=True, lock="profile") as own:
                self._apply_import(own, prepared)
        return counts

    def _apply_import(self, connection: psycopg.Connection, prepared: dict) -> None:
        (busy,) = connection.execute(_IMPORT_TARGET_ROWS).fetchone()
        if busy:
            raise ValueError("target_not_empty")
        try:
            accepted = self._write_import(connection, prepared)
        except (TypeError, KeyError, AttributeError):
            accepted = False
        if not accepted:
            raise ValueError("records_refused")

    def _import_rows(self, export: dict) -> tuple[dict, dict[str, int]]:
        rows, revisions = export.get("profile"), export.get("training_plan_revision")
        if not isinstance(rows, list) or len(rows) > 1 or not isinstance(revisions, list):
            raise ValueError("export_invalid")
        counts = dict.fromkeys(IMPORT_TABLES, 0)
        counts.update(refused=0, measurement_time_missing=0)
        prepared: dict = {"profile": None, "revisions": []}
        if rows:
            try:
                prepared["profile"] = self._imported_profile(rows[0], counts)
            except Refused as refused:
                refuse(counts, "profile", refused.reason)
            except _IMPORT_REFUSALS:
                refuse(counts, "profile", "row_invalid")
        for row in revisions:
            try:
                with step("record_invalid", _IMPORT_REFUSALS):
                    record = row["record"]
                    if not isinstance(record, dict) or set(record) != _REVISION_RECORD:
                        raise ValueError("off contract")
                with step("plan_invalid", _IMPORT_REFUSALS):
                    plan, seeded = record["plan"], record["seeded"]
                    if type(seeded) is not bool or not (plan is None or isinstance(plan, dict)):
                        raise ValueError("off contract")
                with step("time_invalid", _IMPORT_REFUSALS):
                    moment = _imported_moment(record["saved_at"])
            except Refused as refused:
                refuse(counts, "revision", refused.reason)
                continue
            except _IMPORT_REFUSALS:
                refuse(counts, "revision", "row_invalid")
                continue
            prepared["revisions"].append({"record": record, "moment": moment})
            counts["training_plan_revision"] += 1
            counts["training_plan_revision_day"] += 0 if plan is None else len(plan)
        if revisions and prepared["profile"] is None and not counts["refused"]:
            # Revisions go with the profile (ON DELETE CASCADE): SQLite never keeps them alone.
            refuse(counts, "revision", "profile_missing")
        return prepared, counts

    def _imported_profile(self, row: object, counts: dict[str, int]) -> dict:
        with step("fields_invalid", _IMPORT_REFUSALS):
            fields = row["fields"]
            if not isinstance(fields, dict) or fields.keys() - _IMPORT_KEYS:
                raise ValueError("off contract")
        expected = {**_plan_defaults(), **fields}
        # Created by a plan change and not saved since: the details are in the order the
        # creating update wrote them (alphabetical, then the measurement times), which later
        # plan changes keep; a profile-form save writes them in the save order (0008).
        details = [key for key in fields if key not in PLAN_FIELDS]
        save_order = (*DETAIL_FIELDS, *_MEASUREMENTS.values())
        plan_last = details == [key for key in _CREATED_DETAILS if key in fields] and (
            details != [key for key in save_order if key in fields]
        )
        dob = fields.get("dob")
        if dob is not None:
            with step("dob_invalid", _IMPORT_REFUSALS):
                date.fromisoformat(dob)
        goals = {
            metric: fields[_GOAL_PREFIX + metric]
            for metric in GOAL_LIMITS
            if fields.get(_GOAL_PREFIX + metric) is not None
        }
        measurements, missing = [], 0
        for kind, stamp_field in _MEASUREMENTS.items():
            value = fields.get(kind)
            if value is None:
                continue
            stamp = fields.get(stamp_field)
            if stamp is None:
                moment = self._now()
                expected[stamp_field] = _instant(moment)
                missing += 1
            else:
                with step("measurement_time_invalid", _IMPORT_REFUSALS):
                    moment = _imported_moment(stamp)
            measurements.append((kind, value, moment))
        with step("plan_invalid", _IMPORT_REFUSALS):
            routine, plan = expected["routine"], expected["training_plan"]
            day_goals = expected["day_goals"] or {}
            routine_days = 0 if routine is None else len(routine)
            plan_days = 0 if plan is None else len(plan)
            day_goal_rows = sum(len(metrics) for metrics in day_goals.values())
        counts.update(
            owner_profile=1,
            body_measurement=len(measurements),
            daily_goal=len(goals),
            weekly_routine=routine_days,
            training_plan_day=plan_days,
            day_goal=day_goal_rows,
            measurement_time_missing=missing,
        )
        return {
            "expected": expected,
            "plan_last": plan_last,
            "dob": None if dob is None else date.fromisoformat(dob),
            "goals": goals,
            "measurements": measurements,
        }

    def _write_import(self, connection: psycopg.Connection, prepared: dict) -> bool:
        """Write the prepared rows and say whether they read back as SQLite read them."""
        profile = prepared["profile"]
        if profile is None:
            return not prepared["revisions"]
        expected = profile["expected"]
        connection.execute(
            "INSERT INTO health.owner_profile (display_name, date_of_birth, location, plan_last) "
            "VALUES (%s, %s, %s, %s)",
            (expected.get("name"), profile["dob"], expected.get("location"), profile["plan_last"]),
        )
        with connection.cursor() as cursor:
            if profile["goals"]:
                cursor.executemany(
                    "INSERT INTO health.daily_goal (metric, target) VALUES (%s, %s)",
                    list(profile["goals"].items()),
                )
            if profile["measurements"]:
                cursor.executemany(
                    "INSERT INTO health.body_measurement (kind, value, recorded_at) "
                    "VALUES (%s, %s, %s)",
                    profile["measurements"],
                )
        if expected["routine"] is not None:
            self._write_routine(connection, expected["routine"])
        if expected["training_plan"] is not None:
            self._write_training_plan(connection, expected["training_plan"])
        self._write_day_goals(connection, expected["day_goals"])
        for revision in prepared["revisions"]:
            record = revision["record"]
            self._append_revision(
                connection, record["plan"], revision["moment"], seeded=record["seeded"]
            )
        # The full-week and revision checks are deferred to commit; run them now.
        connection.execute("SET CONSTRAINTS ALL IMMEDIATE")
        stored = [revision["record"] for revision in prepared["revisions"]]
        return _same_profile(expected, self._read(connection)) and (
            self._revisions(connection) == stored
        )
