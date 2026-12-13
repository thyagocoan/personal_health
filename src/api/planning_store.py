"""Nutrition planning records in ``planning.sqlite3`` (NUTRITION_AND_CALENDAR.md 3, NUT-04).

The SQLite twin of ``localdb.planning_store`` (NUT-05). It implements
``localdb.contracts.PlanningStoreContract``: the nutrition profile, the owner's clinician
bounds, AI target proposals, the append-only target history, meal plans with their item
snapshots, the calendar entry states and the insert-only NUT-RA-1b acceptance record.

Every record is one row sealed with AES-256-GCM under the key purpose ``planning v1``, with
associated data naming the table and the row. Only row keys are readable in the file: closed-set
nutrient names, random plan and proposal identifiers, version numbers and calendar UIDs (which
are HMACs). Owner-typed text (slot labels, meal labels, bound source labels, notes) is therefore
never in the clear (L7). The store records; it does not judge. Bounds, the energy floor, solver
residuals, the N-2 food filters and the clinician confirmation rules are applied by
``nutrition_plan`` (NUT-06) and the routes (NUT-08).
"""

from __future__ import annotations

import copy
import json
import math
import re
import secrets
import sqlite3
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from hmac import digest
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .goal_planning import DAY_TYPES
from .localdb.contracts import RevisionConflict
from .medicines import clean_text

FILE_NAME = "planning.sqlite3"

# ----- closed sets (section 3; the PostgreSQL migration checks the same values, NUT-03)

#: FSANZ declarable allergens, with tree nuts grouped and barley, oats and rye grouped as
#: gluten_cereals (2.1, N-3 a).
ALLERGENS = (
    "peanut",
    "tree_nuts",
    "milk",
    "egg",
    "sesame",
    "fish",
    "crustacea",
    "molluscs",
    "soy",
    "wheat",
    "gluten_cereals",
    "lupin",
    "sulphites",
)
INTOLERANCES = ("lactose", "gluten")
PATTERNS = ("omnivore", "pescatarian", "vegetarian", "vegan")
#: Closed meal slot keys (M9): the only slot names that may ever reach a model.
SLOT_KEYS = ("breakfast", "snack_1", "lunch", "snack_2", "dinner", "snack_3")
CLINICIAN_FLAGS = ("no", "yes", "not_said")
SEXES = ("female", "male", "not_said")
GOALS = ("maintain", "lose", "gain", "performance", "not_set")
CALENDAR_PRIVACY = ("minimal", "standard", "detailed")
#: Bound nutrients, in display order (3 `safety_bound`).
BOUND_NUTRIENTS = ("energy_kcal", "protein_pct", "fat_pct", "carb_pct", "protein_g", "fibre_g")
BOUND_SOURCES = ("clinician", "reference")
PROPOSAL_STATES = ("proposed", "accepted", "rejected", "invalid", "expired")
TARGET_ORIGINS = ("owner", "proposal")
TARGET_NUTRIENTS = ("energy_kcal", "protein_g", "carb_g", "fat_g", "fibre_g")
PLAN_STATES = ("draft", "accepted", "needs_review", "superseded")
#: Why a plan moved to `needs_review` (N-2); one code per failing filter.
REVIEW_CODES = (
    "allergen",
    "allergen_uncertain",
    "intolerance",
    "pattern",
    "excluded_food",
    "excluded_group",
    "supplement",
    "unknown_food",
)
CREATED_BY = ("owner", "ai")
TIMING_BASES = ("schedule", "moved_for_training", "owner")
#: Per-item snapshot nutrients (2.1); every key is present, a missing value is None.
ITEM_NUTRIENTS = (
    "energy_kj",
    "energy_kcal",
    "protein_g",
    "fat_g",
    "saturated_fat_g",
    "carb_g",
    "sugars_g",
    "fibre_g",
    "sodium_mg",
)
CALENDAR_KINDS = ("test", "appointment", "meal", "training", "workout")

# ----- limits

MAX_SLOTS_PER_DAY_TYPE = len(SLOT_KEYS)
MAX_LABEL = 40
MAX_SOURCE_LABEL = 120
MAX_NOTE = 1000
MAX_GAP_MINUTES = 240
MAX_EXCLUDED_FOODS = 500
MAX_EXCLUDED_GROUPS = 100
MAX_GROUP = 120
MAX_LIMITS = 20
MAX_MEALS_PER_DAY = len(SLOT_KEYS)
MAX_ITEMS_PER_MEAL = 12
MAX_FOOD_NAME = 200
GRAMS = (5, 600)
MAX_PLAN_WINDOW_DAYS = 400
PROPOSAL_PAGE = (1, 100)
PROPOSAL_DAYS = 7
MAX_JSON_BYTES = 32 * 1024
MAX_CALENDAR_ENTRIES = 5000
BOUND_RANGES = {
    "energy_kcal": (0, 20_000),
    "protein_pct": (0, 100),
    "fat_pct": (0, 100),
    "carb_pct": (0, 100),
    "protein_g": (0, 1_000),
    "fibre_g": (0, 300),
}
TARGET_RANGES = {
    "energy_kcal": (1, 20_000),
    "protein_g": (0, 2_000),
    "carb_g": (0, 2_000),
    "fat_g": (0, 2_000),
    "fibre_g": (0, 300),
}

PROFILE_FIELDS = (
    "allergens",
    "intolerances",
    "pattern",
    "excluded_food_refs",
    "excluded_groups",
    "meal_schedule",
    "meal_schedule_labels",
    "training_gap_before_min",
    "training_gap_after_min",
    "clinician_flag",
    "sex_for_reference",
    "goal",
    "calendar_privacy",
)
BOUND_FIELDS = ("low", "high", "source_label", "note")
PROPOSAL_FIELDS = (
    "model",
    "prompt_version",
    "share_id",
    "values",
    "citations",
    "state",
    "rejection_codes",
)
TARGET_FIELDS = (
    "origin",
    "proposal_id",
    *TARGET_NUTRIENTS,
    "limits",
    "clinician_confirmed",
    "note",
)
PLAN_FIELDS = (
    "week_start",
    "target_version",
    "food_build",
    "created_by",
    "model",
    "prompt_version",
    "share_id",
    "solver",
    "meals",
)
MEAL_FIELDS = ("day", "slot", "label", "start_local", "timing_basis", "items")
ITEM_FIELDS = ("food_ref", "food_name", "grams", "nutrients")

_KEY_PURPOSE = b"planning v1"
_NONCE_BYTES = 12
_TAG_BYTES = 16
_MAX_SEALED_BYTES = 4 * 1024 * 1024
_ID = re.compile(r"[0-9a-f]{32}")
_TIME = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")
_FOOD_REF = re.compile(r"[A-Za-z0-9_.-]{1,40}:[A-Za-z0-9_.-]{1,40}:[A-Za-z0-9_.-]{1,40}")
_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,119}")
_SHARE_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_CODE = re.compile(r"[a-z][a-z0-9_]{0,39}")
_DECIMAL = re.compile(r"(?:0|[1-9][0-9]{0,6})(?:\.[0-9]{1,4})?")
_UID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@-]{0,199}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_TEXT_VERSION = re.compile(r"NUT-RA-[0-9A-Za-z]{1,8}")

_SCHEMA = (
    (
        "CREATE TABLE IF NOT EXISTS nutrition_profile ("
        "slot INTEGER PRIMARY KEY CHECK (slot = 1), data BLOB NOT NULL)"
    ),
    "CREATE TABLE IF NOT EXISTS safety_bound (nutrient TEXT PRIMARY KEY, data BLOB NOT NULL)",
    (
        "CREATE TABLE IF NOT EXISTS target_proposal ("
        "id TEXT PRIMARY KEY CHECK (length(id) = 32), data BLOB NOT NULL)"
    ),
    (
        "CREATE TABLE IF NOT EXISTS target_set ("
        "version INTEGER PRIMARY KEY CHECK (version >= 1), data BLOB NOT NULL)"
    ),
    (
        "CREATE TABLE IF NOT EXISTS meal_plan ("
        "plan_id TEXT NOT NULL CHECK (length(plan_id) = 32), "
        "version INTEGER NOT NULL CHECK (version >= 1), data BLOB NOT NULL, "
        "PRIMARY KEY (plan_id, version))"
    ),
    "CREATE TABLE IF NOT EXISTS calendar_entry (uid TEXT PRIMARY KEY, data BLOB NOT NULL)",
    (
        "CREATE TABLE IF NOT EXISTS risk_acceptance ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, data BLOB NOT NULL)"
    ),
    # Append-only history (3) and insert-only acceptance (RA-1), enforced by the file itself.
    *(
        f"CREATE TRIGGER IF NOT EXISTS {table}_no_{action} BEFORE {action.upper()} ON {table} "
        f"BEGIN SELECT RAISE(ABORT, '{table} is insert-only'); END"
        for table in ("target_set", "risk_acceptance")
        for action in ("update", "delete")
    ),
)


class InvalidPlanning(ValueError):
    """Fields that break the rules (422). The message is fixed and never echoes input."""


class UnreadablePlanning(InvalidTag):
    """A sealed row that cannot be read. Reads fail closed (503)."""


# --------------------------------------------------------------------------- validation


def _fields(fields: object, allowed: tuple[str, ...], message: str) -> dict:
    if not isinstance(fields, dict) or not set(fields) <= set(allowed):
        raise InvalidPlanning(message)
    return fields


def _choice(value: object, allowed: tuple[str, ...], message: str) -> str:
    if type(value) is not str or value not in allowed:
        raise InvalidPlanning(message)
    return value


def _closed_list(value: object, allowed: tuple[str, ...], message: str) -> list[str]:
    """A list of distinct closed keys, returned in the order of `allowed`."""
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > len(allowed):
        raise InvalidPlanning(message)
    for item in value:
        _choice(item, allowed, message)
    if len(set(value)) != len(value):
        raise InvalidPlanning(message)
    return [item for item in allowed if item in value]


def _number(value: object, low: float, high: float, message: str) -> float | int:
    if type(value) not in {int, float} or not math.isfinite(value) or not low <= value <= high:
        raise InvalidPlanning(message)
    return value


def _optional_number(value: object, low: float, high: float, message: str) -> float | int | None:
    return None if value is None else _number(value, low, high, message)


def _text(value: object, maximum: int, message: str, *, multiline: bool = False) -> str | None:
    """Owner text, cleaned as the medicines list does; empty reads as None."""
    return clean_text(value, maximum, message, multiline=multiline, error=InvalidPlanning) or None


def _token(value: object, pattern: re.Pattern, message: str) -> str | None:
    if value is None:
        return None
    if type(value) is not str or not pattern.fullmatch(value):
        raise InvalidPlanning(message)
    return value


def _json(value: object, kind: type, message: str) -> object:
    if not isinstance(value, kind):
        raise InvalidPlanning(message)
    try:
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    except (TypeError, ValueError, RecursionError):
        raise InvalidPlanning(message) from None
    if len(encoded.encode()) > MAX_JSON_BYTES:
        raise InvalidPlanning(message)
    return json.loads(encoded)


def _date(value: object, message: str) -> date:
    if type(value) is not str or len(value) != 10:
        raise InvalidPlanning(message)
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        raise InvalidPlanning(message) from None
    if parsed.year < 2000:
        raise InvalidPlanning(message)
    return parsed


def _revision(value: object) -> int:
    if type(value) is not int or value < 0:
        raise InvalidPlanning("Send the revision you last read")
    return value


def validate_profile(fields: object) -> dict:
    """Check a full nutrition profile and return it normalised (3 `nutrition_profile`)."""
    fields = _fields(fields, PROFILE_FIELDS, "Send only the fields of the nutrition profile")
    schedule = fields.get("meal_schedule") or {}
    message = (
        f"Set up to {MAX_SLOTS_PER_DAY_TYPE} meals per day type, each with a slot from the list "
        "and a different time"
    )
    if not isinstance(schedule, dict) or not set(schedule) <= set(DAY_TYPES):
        raise InvalidPlanning(message)
    meal_schedule = {}
    for day_type in DAY_TYPES:
        slots = schedule.get(day_type) or []
        if not isinstance(slots, list) or len(slots) > MAX_SLOTS_PER_DAY_TYPE:
            raise InvalidPlanning(message)
        cleaned = []
        for slot in slots:
            if not isinstance(slot, dict) or set(slot) != {"slot", "time"}:
                raise InvalidPlanning(message)
            time = slot["time"]
            if type(time) is not str or not _TIME.fullmatch(time):
                raise InvalidPlanning(message)
            cleaned.append({"slot": _choice(slot["slot"], SLOT_KEYS, message), "time": time})
        if len({slot["slot"] for slot in cleaned}) != len(cleaned) or len(
            {slot["time"] for slot in cleaned}
        ) != len(cleaned):
            raise InvalidPlanning(message)
        meal_schedule[day_type] = sorted(cleaned, key=lambda slot: slot["time"])
    labels = fields.get("meal_schedule_labels") or {}
    label_message = f"Name each meal slot in up to {MAX_LABEL} characters of plain text"
    if not isinstance(labels, dict) or not set(labels) <= set(SLOT_KEYS):
        raise InvalidPlanning(label_message)
    slot_labels = {}
    for slot in SLOT_KEYS:
        label = _text(labels.get(slot), MAX_LABEL, label_message)
        if label is not None:
            slot_labels[slot] = label
    gap = f"Use a spacing from 0 to {MAX_GAP_MINUTES} minutes, or leave it empty"
    gaps = {}
    for name in ("training_gap_before_min", "training_gap_after_min"):
        value = fields.get(name)
        if value is not None and (type(value) is not int or not 0 <= value <= MAX_GAP_MINUTES):
            raise InvalidPlanning(gap)
        gaps[name] = value
    food_message = (
        f"Exclude up to {MAX_EXCLUDED_FOODS} foods from the food library, each listed once"
    )
    refs = fields.get("excluded_food_refs") or []
    if not isinstance(refs, list) or len(refs) > MAX_EXCLUDED_FOODS or len(set(map(str, refs))) != (
        len(refs)
    ):
        raise InvalidPlanning(food_message)
    excluded_refs = sorted(_token(ref, _FOOD_REF, food_message) or "" for ref in refs)
    if "" in excluded_refs:
        raise InvalidPlanning(food_message)
    group_message = (
        f"Exclude up to {MAX_EXCLUDED_GROUPS} food groups of up to {MAX_GROUP} characters each"
    )
    groups = fields.get("excluded_groups") or []
    if not isinstance(groups, list) or len(groups) > MAX_EXCLUDED_GROUPS:
        raise InvalidPlanning(group_message)
    excluded_groups = []
    for group in groups:
        cleaned_group = _text(group, MAX_GROUP, group_message)
        if cleaned_group is None or cleaned_group in excluded_groups:
            raise InvalidPlanning(group_message)
        excluded_groups.append(cleaned_group)
    excluded_groups.sort(key=lambda group: (group.casefold(), group))
    return {
        "allergens": _closed_list(
            fields.get("allergens"), ALLERGENS, "Choose allergens from the list, each once"
        ),
        "intolerances": _closed_list(
            fields.get("intolerances"), INTOLERANCES, "Choose intolerances from the list, each once"
        ),
        "pattern": _choice(
            fields.get("pattern"),
            PATTERNS,
            "Choose an eating pattern: omnivore, pescatarian, vegetarian or vegan",
        ),
        "excluded_food_refs": excluded_refs,
        "excluded_groups": excluded_groups,
        "meal_schedule": meal_schedule,
        "meal_schedule_labels": slot_labels,
        **gaps,
        "clinician_flag": _choice(
            fields.get("clinician_flag", "not_said"),
            CLINICIAN_FLAGS,
            "Choose yes, no or not said for the clinician question",
        ),
        "sex_for_reference": _choice(
            fields.get("sex_for_reference", "not_said"),
            SEXES,
            "Choose female, male or not said, or leave it empty",
        ),
        "goal": _choice(
            fields.get("goal", "not_set"), GOALS, "Choose a goal from the list, or not set"
        ),
        "calendar_privacy": _choice(
            fields.get("calendar_privacy", "minimal"),
            CALENDAR_PRIVACY,
            "Choose a calendar detail level: minimal, standard or detailed",
        ),
    }


def validate_bound(nutrient: object, fields: object) -> dict:
    """Check one clinician bound the owner entered (4.1, N-1). The source is always
    `clinician`: `reference` bounds ship with the code and are not stored by the owner."""
    nutrient = _choice(nutrient, BOUND_NUTRIENTS, "Choose a nutrient from the list")
    fields = _fields(fields, BOUND_FIELDS, "Send only the fields of a bound")
    low_limit, high_limit = BOUND_RANGES[nutrient]
    message = (
        f"Enter a lower limit, an upper limit or both, from {low_limit:,} to {high_limit:,}, "
        "with the lower limit not above the upper"
    )
    low = _optional_number(fields.get("low"), low_limit, high_limit, message)
    high = _optional_number(fields.get("high"), low_limit, high_limit, message)
    if (low is None and high is None) or (low is not None and high is not None and low > high):
        raise InvalidPlanning(message)
    return {
        "nutrient": nutrient,
        "low": low,
        "high": high,
        "source": "clinician",
        "source_label": _text(
            fields.get("source_label"),
            MAX_SOURCE_LABEL,
            f"Keep the source to {MAX_SOURCE_LABEL} characters of plain text",
        ),
        "note": _text(
            fields.get("note"),
            MAX_NOTE,
            f"Keep the note to {MAX_NOTE:,} characters of plain text",
            multiline=True,
        ),
    }


def _codes(value: object, allowed: tuple[str, ...] | None, message: str) -> list[str]:
    if not isinstance(value, list) or len(value) > 40:
        raise InvalidPlanning(message)
    for code in value:
        if type(code) is not str or not (
            code in allowed if allowed is not None else _CODE.fullmatch(code)
        ):
            raise InvalidPlanning(message)
    return sorted(set(value))


def validate_proposal(fields: object) -> dict:
    """Check an AI target proposal record (3 `target_proposal`, N2)."""
    fields = _fields(fields, PROPOSAL_FIELDS, "Send only the fields of a proposal")
    state = _choice(
        fields.get("state"), ("proposed", "invalid"), "A new proposal is proposed or invalid"
    )
    codes = _codes(
        fields.get("rejection_codes") or [], None, "Use rejection codes from the validators"
    )
    if (state == "invalid") != bool(codes):
        raise InvalidPlanning("An invalid proposal needs its rejection codes, and only then")
    return {
        "model": _token(fields.get("model"), _TOKEN, "Name the model that wrote the proposal"),
        "prompt_version": _token(
            fields.get("prompt_version"), _TOKEN, "Name the prompt version of the proposal"
        ),
        "share_id": _token(fields.get("share_id"), _SHARE_ID, "Use the share log identifier"),
        "values": _json(fields.get("values"), dict, "Send the proposed values as an object"),
        "citations": _json(fields.get("citations"), list, "Send the citations as a list"),
        "state": state,
        "rejection_codes": codes,
    }


def validate_targets(fields: object) -> dict:
    """Check one accepted target set (3 `target_set`). Bounds and the energy floor are
    checked before this by the routes (4.1); the store only records."""
    fields = _fields(fields, TARGET_FIELDS, "Send only the fields of a target set")
    origin = _choice(fields.get("origin"), TARGET_ORIGINS, "Choose an origin: owner or proposal")
    proposal_id = fields.get("proposal_id")
    if proposal_id is not None and (type(proposal_id) is not str or not _ID.fullmatch(proposal_id)):
        raise InvalidPlanning("Use the identifier of the proposal")
    if origin == "proposal" and proposal_id is None:
        raise InvalidPlanning("Use the identifier of the proposal")
    values = {}
    for nutrient in TARGET_NUTRIENTS:
        low, high = TARGET_RANGES[nutrient]
        values[nutrient] = _optional_number(
            fields.get(nutrient), low, high, f"Enter each target from {low:,} to {high:,}"
        )
    if all(value is None for value in values.values()):
        raise InvalidPlanning("Enter at least one target")
    limits = fields.get("limits") or []
    message = f"List up to {MAX_LIMITS} food groups to limit, each once"
    if not isinstance(limits, list) or len(limits) > MAX_LIMITS or len(set(map(str, limits))) != (
        len(limits)
    ):
        raise InvalidPlanning(message)
    for limit in limits:
        if type(limit) is not str or not _CODE.fullmatch(limit):
            raise InvalidPlanning(message)
    confirmed = fields.get("clinician_confirmed", False)
    if type(confirmed) is not bool:
        raise InvalidPlanning("Send the clinician confirmation as true or false")
    return {
        "origin": origin,
        "proposal_id": proposal_id,
        **values,
        "limits": sorted(limits),
        "clinician_confirmed": confirmed,
        "note": _text(
            fields.get("note"),
            MAX_NOTE,
            f"Keep the note to {MAX_NOTE:,} characters of plain text",
            multiline=True,
        ),
    }


def _item(value: object) -> dict:
    message = (
        f"Give each food a library reference, a name of up to {MAX_FOOD_NAME} characters, "
        f"{GRAMS[0]} to {GRAMS[1]} g and its nutrient snapshot"
    )
    item = _fields(value, ITEM_FIELDS, message)
    if set(item) != set(ITEM_FIELDS):
        raise InvalidPlanning(message)
    food_ref = _token(item["food_ref"], _FOOD_REF, message)
    name = clean_text(
        item["food_name"], MAX_FOOD_NAME, message, required=True, error=InvalidPlanning
    )
    grams = round(float(_number(item["grams"], GRAMS[0], GRAMS[1], message)), 1)
    nutrients = item["nutrients"]
    if not isinstance(nutrients, dict) or set(nutrients) != set(ITEM_NUTRIENTS):
        raise InvalidPlanning(message)
    snapshot = {}
    for nutrient in ITEM_NUTRIENTS:
        entry = nutrients[nutrient]
        if not isinstance(entry, dict) or set(entry) != {"amount", "state"}:
            raise InvalidPlanning(message)
        amount, state = entry["amount"], entry["state"]
        if state == "missing" and amount is None:
            snapshot[nutrient] = {"amount": None, "state": "missing"}
        elif state == "known" and type(amount) is str and _DECIMAL.fullmatch(amount):
            snapshot[nutrient] = {"amount": amount, "state": "known"}
        elif state == "below_reporting_limit" and type(amount) is str and amount == "0":
            # The source reported 0 for a result under its limit of reporting; kept apart from
            # a real 0 so the plan never shows it as one.
            snapshot[nutrient] = {"amount": "0", "state": "below_reporting_limit"}
        else:
            raise InvalidPlanning(message)
    return {"food_ref": food_ref, "food_name": name, "grams": grams, "nutrients": snapshot}


def validate_plan(fields: object, week_start: date | None = None) -> dict:
    """Check a plan version (3 `meal_plan`, `meal_plan_meal`, `meal_plan_item`).

    `week_start` is the lineage's week on a revision; the fields must not change it.
    """
    fields = _fields(fields, PLAN_FIELDS, "Send only the fields of a meal plan")
    week_message = "Start the plan week on a Monday"
    if week_start is None:
        week = _date(fields.get("week_start"), week_message)
    else:
        week = week_start
        if "week_start" in fields and fields["week_start"] != week.isoformat():
            raise InvalidPlanning("A revised plan keeps its week")
    if week.weekday() != 0:
        raise InvalidPlanning(week_message)
    target_version = fields.get("target_version")
    if target_version is not None and (type(target_version) is not int or target_version < 1):
        raise InvalidPlanning("Use the version of the targets the plan was made for")
    created_by = _choice(
        fields.get("created_by"), CREATED_BY, "Say whether the owner or the AI made the plan"
    )
    solver = fields.get("solver")
    meals_value = fields.get("meals")
    days = {week + timedelta(days=offset) for offset in range(7)}
    meal_message = (
        f"Plan up to {MAX_MEALS_PER_DAY} meals a day inside the plan week, each with a slot from "
        f"the list, a time, how it was placed and 1 to {MAX_ITEMS_PER_MEAL} foods"
    )
    if not isinstance(meals_value, list) or len(meals_value) > 7 * MAX_MEALS_PER_DAY:
        raise InvalidPlanning(meal_message)
    meals = []
    for value in meals_value:
        meal = _fields(value, MEAL_FIELDS, meal_message)
        if not set(MEAL_FIELDS) - {"label"} <= set(meal):
            raise InvalidPlanning(meal_message)
        day = _date(meal["day"], meal_message)
        start = meal["start_local"]
        items = meal["items"]
        if (
            day not in days
            or type(start) is not str
            or not _TIME.fullmatch(start)
            or not isinstance(items, list)
            or not 1 <= len(items) <= MAX_ITEMS_PER_MEAL
        ):
            raise InvalidPlanning(meal_message)
        meals.append(
            {
                "day": day.isoformat(),
                "slot": _choice(meal["slot"], SLOT_KEYS, meal_message),
                "label": _text(
                    meal.get("label"),
                    MAX_LABEL,
                    f"Name each meal in up to {MAX_LABEL} characters of plain text",
                ),
                "start_local": start,
                "timing_basis": _choice(meal["timing_basis"], TIMING_BASES, meal_message),
                "items": [_item(item) for item in items],
            }
        )
    if len({(meal["day"], meal["slot"]) for meal in meals}) != len(meals):
        raise InvalidPlanning(meal_message)
    meals.sort(key=lambda meal: (meal["day"], meal["start_local"], SLOT_KEYS.index(meal["slot"])))
    return {
        "week_start": week.isoformat(),
        "target_version": target_version,
        "food_build": _token(fields.get("food_build"), _TOKEN, "Name the food library build"),
        "created_by": created_by,
        "model": _token(fields.get("model"), _TOKEN, "Name the model that arranged the plan"),
        "prompt_version": _token(
            fields.get("prompt_version"), _TOKEN, "Name the prompt version of the plan"
        ),
        "share_id": _token(fields.get("share_id"), _SHARE_ID, "Use the share log identifier"),
        "solver": None if solver is None else _json(
            solver, dict, "Send the portion solver results as an object"
        ),
        "meals": meals,
    }


def _calendar_row(value: object) -> dict:
    message = "Send each calendar entry as a uid, a kind, a SHA-256 and an optional cancel date"
    row = _fields(value, ("uid", "kind", "state_sha256", "cancel_until"), message)
    if not {"uid", "kind", "state_sha256"} <= set(row):
        raise InvalidPlanning(message)
    cancel = row.get("cancel_until")
    return {
        "uid": _token(row["uid"], _UID, message),
        "kind": _choice(row["kind"], CALENDAR_KINDS, message),
        "state_sha256": _token(row["state_sha256"], _SHA256, message),
        "cancel_until": None if cancel is None else _date(cancel, message).isoformat(),
    }


# --------------------------------------------------------------------------- store


class PlanningStore:
    """Implements ``localdb.contracts.PlanningStoreContract`` over ``planning.sqlite3``.

    Volumes are small (one profile, a few bounds, tens of plan versions a year), so reads
    decrypt the rows they need. `now` is injectable for proposal expiry and stamps in tests.
    """

    def __init__(self, home: Path, *, now: Callable[[], datetime] | None = None):
        self._path = Path(home) / FILE_NAME
        self._now = now or (lambda: datetime.now(UTC))
        root = (Path(home) / "store-key").read_bytes()
        self._cipher = AESGCM(digest(root, _KEY_PURPOSE, "sha256"))
        self._path.touch(mode=0o600, exist_ok=True)
        with closing(sqlite3.connect(self._path, timeout=5)) as connection:
            connection.execute("PRAGMA journal_mode=WAL").fetchone()
            with connection:
                for statement in _SCHEMA:
                    connection.execute(statement)

    @property
    def path(self) -> Path:
        return self._path

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self._path, timeout=5)

    def _stamp(self) -> str:
        return self._now().astimezone(UTC).isoformat()

    # ----- sealing. The associated data binds each row to its table and key.

    def _seal(self, record: dict, table: str, key: str) -> bytes:
        nonce = secrets.token_bytes(_NONCE_BYTES)
        plaintext = json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode()
        return nonce + self._cipher.encrypt(nonce, plaintext, self._aad(table, key))

    def _open(self, data: object, table: str, key: str) -> dict:
        if type(data) is not bytes or not _NONCE_BYTES + _TAG_BYTES < len(data) <= (
            _MAX_SEALED_BYTES
        ):
            raise UnreadablePlanning
        try:
            record = json.loads(
                self._cipher.decrypt(
                    data[:_NONCE_BYTES], data[_NONCE_BYTES:], self._aad(table, key)
                )
            )
        except (InvalidTag, UnicodeDecodeError, ValueError, RecursionError):
            raise UnreadablePlanning from None
        if not isinstance(record, dict):
            raise UnreadablePlanning
        return record

    @staticmethod
    def _aad(table: str, key: str) -> bytes:
        return b"planning " + table.encode("ascii") + b" v1\x00" + key.encode("ascii")

    # ----- nutrition profile and the N-2 re-check

    def _read_profile(self, connection) -> dict | None:
        row = connection.execute("SELECT data FROM nutrition_profile WHERE slot = 1").fetchone()
        return None if row is None else self._open(row[0], "nutrition_profile", "1")

    def profile(self) -> dict | None:
        with closing(self._connect()) as connection:
            return self._read_profile(connection)

    def save_profile(
        self, fields: dict, revision: int, review: Callable[..., list[dict]], today: date
    ) -> dict:
        """Replace the profile and re-check open plans in one transaction (N-2).

        If `review` raises, the profile and every plan stay as they were.
        """
        profile = validate_profile(fields)
        revision = _revision(revision)
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            stored = self._read_profile(connection)
            if (stored["revision"] if stored else 0) != revision:
                raise RevisionConflict
            record = {**profile, "revision": revision + 1, "updated_at": self._stamp()}
            connection.execute(
                "INSERT INTO nutrition_profile VALUES (1, ?) ON CONFLICT(slot) DO UPDATE "
                "SET data = excluded.data",
                (self._seal(record, "nutrition_profile", "1"),),
            )
            moved = self._recheck(connection, record, review, today)
        return {"profile": record, "needs_review": moved}

    def recheck_plans(self, review: Callable[..., list[dict]], today: date) -> list[dict]:
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            return self._recheck(connection, self._read_profile(connection), review, today)

    def _recheck(self, connection, profile, review, today: date) -> list[dict]:
        if not isinstance(today, date):
            raise InvalidPlanning("Use a valid date")
        earliest = (today - timedelta(days=6)).isoformat()
        open_plans = [
            plan
            for plan in self._all_plans(connection)
            if plan["state"] in {"draft", "accepted"} and plan["week_start"] >= earliest
        ]
        by_key = {(plan["plan_id"], plan["version"]): plan for plan in open_plans}
        results = review(copy.deepcopy(profile), copy.deepcopy(open_plans))
        if not isinstance(results, list):
            raise InvalidPlanning("The plan re-check returned an unexpected result")
        moved = []
        for result in results:
            if not isinstance(result, dict) or set(result) != {
                "plan_id",
                "version",
                "review_codes",
            }:
                raise InvalidPlanning("The plan re-check returned an unexpected result")
            plan = by_key.get((result["plan_id"], result["version"]))
            codes = _codes(
                result["review_codes"], REVIEW_CODES, "The plan re-check used an unknown code"
            )
            if plan is None or not codes or plan["state"] == "needs_review":
                raise InvalidPlanning("The plan re-check returned an unexpected result")
            plan.update(state="needs_review", review_codes=codes)
            self._write_plan(connection, plan, update=True)
            moved.append(
                {"plan_id": plan["plan_id"], "version": plan["version"], "review_codes": codes}
            )
        return sorted(moved, key=lambda item: (item["plan_id"], item["version"]))

    # ----- clinician bounds (4.1, N-1)

    def _read_bound(self, connection, nutrient: str) -> dict | None:
        row = connection.execute(
            "SELECT data FROM safety_bound WHERE nutrient = ?", (nutrient,)
        ).fetchone()
        return None if row is None else self._open(row[0], "safety_bound", nutrient)

    def bounds(self) -> list[dict]:
        with closing(self._connect()) as connection:
            rows = connection.execute("SELECT nutrient, data FROM safety_bound").fetchall()
        bounds = [self._open(data, "safety_bound", nutrient) for nutrient, data in rows]
        return sorted(bounds, key=lambda bound: BOUND_NUTRIENTS.index(bound["nutrient"]))

    def set_bound(self, nutrient: str, fields: dict, revision: int) -> dict:
        bound = validate_bound(nutrient, fields)
        revision = _revision(revision)
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            stored = self._read_bound(connection, bound["nutrient"])
            if (stored["revision"] if stored else 0) != revision:
                raise RevisionConflict
            record = {**bound, "entered_at": self._stamp(), "revision": revision + 1}
            connection.execute(
                "INSERT INTO safety_bound VALUES (?, ?) ON CONFLICT(nutrient) DO UPDATE "
                "SET data = excluded.data",
                (bound["nutrient"], self._seal(record, "safety_bound", bound["nutrient"])),
            )
        return record

    def delete_bound(self, nutrient: str, revision: int) -> bool:
        if type(nutrient) is not str or nutrient not in BOUND_NUTRIENTS:
            return False
        revision = _revision(revision)
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            stored = self._read_bound(connection, nutrient)
            if stored is None:
                return False
            if stored["revision"] != revision:
                raise RevisionConflict
            connection.execute("DELETE FROM safety_bound WHERE nutrient = ?", (nutrient,))
        return True

    # ----- target proposals (N2)

    def _proposal_payload(self, proposal_id: str, record: dict) -> dict:
        state = record["state"]
        created = datetime.fromisoformat(record["created_at"])
        if state == "proposed" and self._now() >= created + timedelta(days=PROPOSAL_DAYS):
            state = "expired"
        return {"proposal_id": proposal_id, **record, "state": state}

    def _read_proposal(self, connection, proposal_id: str) -> dict | None:
        if type(proposal_id) is not str or not _ID.fullmatch(proposal_id):
            return None
        row = connection.execute(
            "SELECT data FROM target_proposal WHERE id = ?", (proposal_id,)
        ).fetchone()
        if row is None:
            return None
        return self._proposal_payload(
            proposal_id, self._open(row[0], "target_proposal", proposal_id)
        )

    def _write_proposal(self, connection, proposal: dict, *, update: bool) -> None:
        proposal_id = proposal["proposal_id"]
        record = {key: value for key, value in proposal.items() if key != "proposal_id"}
        sealed = self._seal(record, "target_proposal", proposal_id)
        if update:
            connection.execute(
                "UPDATE target_proposal SET data = ? WHERE id = ?", (sealed, proposal_id)
            )
        else:
            connection.execute("INSERT INTO target_proposal VALUES (?, ?)", (proposal_id, sealed))

    def create_proposal(self, fields: dict) -> dict:
        proposal = {
            "proposal_id": secrets.token_hex(16),
            "created_at": self._stamp(),
            **validate_proposal(fields),
        }
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            self._write_proposal(connection, proposal, update=False)
        return self._proposal_payload(proposal["proposal_id"], proposal)

    def proposal(self, proposal_id: str) -> dict | None:
        with closing(self._connect()) as connection:
            return self._read_proposal(connection, proposal_id)

    def proposals(self, limit: int) -> list[dict]:
        if type(limit) is not int or not PROPOSAL_PAGE[0] <= limit <= PROPOSAL_PAGE[1]:
            raise InvalidPlanning(
                f"Use a page size from {PROPOSAL_PAGE[0]} to {PROPOSAL_PAGE[1]}"
            )
        with closing(self._connect()) as connection:
            rows = connection.execute("SELECT id, data FROM target_proposal").fetchall()
        proposals = [
            self._proposal_payload(identifier, self._open(data, "target_proposal", identifier))
            for identifier, data in rows
        ]
        proposals.sort(key=lambda item: (item["created_at"], item["proposal_id"]), reverse=True)
        return proposals[:limit]

    def reject_proposal(self, proposal_id: str) -> dict | None:
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            proposal = self._read_proposal(connection, proposal_id)
            if proposal is None:
                return None
            if proposal["state"] != "proposed":
                raise InvalidPlanning("Only an open proposal can be rejected")
            proposal["state"] = "rejected"
            self._write_proposal(connection, proposal, update=True)
        return proposal

    # ----- target sets: append-only history

    def _target_history(self, connection) -> list[dict]:
        rows = connection.execute("SELECT version, data FROM target_set ORDER BY version")
        return [
            {"version": version, **self._open(data, "target_set", str(version))}
            for version, data in rows
        ]

    def targets(self) -> dict | None:
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT version, data FROM target_set ORDER BY version DESC LIMIT 1"
            ).fetchone()
        if row is None:
            return None
        return {"version": row[0], **self._open(row[1], "target_set", str(row[0]))}

    def target_history(self) -> list[dict]:
        with closing(self._connect()) as connection:
            return self._target_history(connection)

    def add_targets(self, fields: dict, current_version: int) -> dict:
        targets = validate_targets(fields)
        current_version = _revision(current_version)
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            (newest,) = connection.execute(
                "SELECT coalesce(max(version), 0) FROM target_set"
            ).fetchone()
            if newest != current_version:
                raise RevisionConflict
            if targets["proposal_id"] is not None:
                proposal = self._read_proposal(connection, targets["proposal_id"])
                if proposal is None or proposal["state"] != "proposed":
                    raise InvalidPlanning("This proposal can no longer be accepted")
                proposal["state"] = "accepted"
                self._write_proposal(connection, proposal, update=True)
            version = newest + 1
            record = {"accepted_at": self._stamp(), **targets}
            connection.execute(
                "INSERT INTO target_set VALUES (?, ?)",
                (version, self._seal(record, "target_set", str(version))),
            )
        return {"version": version, **record}

    # ----- meal plans

    @staticmethod
    def _plan_key(plan_id: str, version: int) -> str:
        return f"{plan_id}:{version}"

    def _plan_payload(self, plan_id: str, version: int, data: object) -> dict:
        record = self._open(data, "meal_plan", self._plan_key(plan_id, version))
        return {"plan_id": plan_id, "version": version, **record}

    def _all_plans(self, connection) -> list[dict]:
        rows = connection.execute("SELECT plan_id, version, data FROM meal_plan").fetchall()
        return [self._plan_payload(plan_id, version, data) for plan_id, version, data in rows]

    def _lineage(self, connection, plan_id: str) -> list[dict]:
        if type(plan_id) is not str or not _ID.fullmatch(plan_id):
            return []
        rows = connection.execute(
            "SELECT version, data FROM meal_plan WHERE plan_id = ? ORDER BY version", (plan_id,)
        ).fetchall()
        return [self._plan_payload(plan_id, version, data) for version, data in rows]

    def _write_plan(self, connection, plan: dict, *, update: bool) -> None:
        key = self._plan_key(plan["plan_id"], plan["version"])
        record = {k: value for k, value in plan.items() if k not in {"plan_id", "version"}}
        sealed = self._seal(record, "meal_plan", key)
        if update:
            connection.execute(
                "UPDATE meal_plan SET data = ? WHERE plan_id = ? AND version = ?",
                (sealed, plan["plan_id"], plan["version"]),
            )
        else:
            connection.execute(
                "INSERT INTO meal_plan VALUES (?, ?, ?)", (plan["plan_id"], plan["version"], sealed)
            )

    @staticmethod
    def _plan_sort(plan: dict) -> tuple:
        return (plan["week_start"], plan["plan_id"], plan["version"])

    def plans(self, first: date, last: date) -> list[dict]:
        if not isinstance(first, date) or not isinstance(last, date) or last < first:
            raise InvalidPlanning("Use a first date on or before the last date")
        if (last - first).days + 1 > MAX_PLAN_WINDOW_DAYS:
            raise InvalidPlanning(f"Use a window of at most {MAX_PLAN_WINDOW_DAYS} days")
        low, high = (first - timedelta(days=6)).isoformat(), last.isoformat()
        with closing(self._connect()) as connection:
            plans = self._all_plans(connection)
        return sorted(
            (plan for plan in plans if low <= plan["week_start"] <= high), key=self._plan_sort
        )

    def plan(self, plan_id: str, version: int | None) -> dict | None:
        with closing(self._connect()) as connection:
            lineage = self._lineage(connection, plan_id)
        if not lineage:
            return None
        if version is None:
            return lineage[-1]
        return next((plan for plan in lineage if plan["version"] == version), None)

    def plan_history(self, plan_id: str) -> list[dict] | None:
        with closing(self._connect()) as connection:
            return self._lineage(connection, plan_id) or None

    def _new_version(self, plan_id: str, version: int, plan: dict) -> dict:
        return {
            "plan_id": plan_id,
            "version": version,
            **plan,
            "state": "draft",
            "review_codes": [],
            "created_at": self._stamp(),
            "accepted_at": None,
            "clinician_confirmed": None,
        }

    def create_plan(self, fields: dict) -> dict:
        plan = self._new_version(secrets.token_hex(16), 1, validate_plan(fields))
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            self._write_plan(connection, plan, update=False)
        return plan

    def revise_plan(self, plan_id: str, fields: dict, version: int) -> dict | None:
        version = _revision(version)
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            lineage = self._lineage(connection, plan_id)
            if not lineage:
                return None
            newest = lineage[-1]
            if newest["version"] != version:
                raise RevisionConflict
            plan = validate_plan(fields, date.fromisoformat(newest["week_start"]))
            revised = self._new_version(plan_id, version + 1, plan)
            self._write_plan(connection, revised, update=False)
        return revised

    def accept_plan(self, plan_id: str, version: int, clinician_confirmed: bool) -> dict | None:
        version = _revision(version)
        if type(clinician_confirmed) is not bool:
            raise InvalidPlanning("Send the clinician confirmation as true or false")
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            lineage = self._lineage(connection, plan_id)
            if not lineage:
                return None
            plan = lineage[-1]
            if plan["version"] != version:
                raise RevisionConflict
            if plan["state"] == "needs_review":
                raise InvalidPlanning("Edit the plan before accepting it")
            if plan["state"] != "draft":
                raise InvalidPlanning("Only a draft plan can be accepted")
            # One accepted plan per week: older versions of this lineage and accepted or
            # needs_review plans of other lineages for the same week are superseded.
            for other in self._all_plans(connection):
                if (other["plan_id"], other["version"]) == (plan_id, version):
                    continue
                same_lineage = other["plan_id"] == plan_id and other["state"] != "superseded"
                same_week = other["week_start"] == plan["week_start"] and other["state"] in {
                    "accepted",
                    "needs_review",
                }
                if same_lineage or same_week:
                    other["state"] = "superseded"
                    self._write_plan(connection, other, update=True)
            plan.update(
                state="accepted", accepted_at=self._stamp(), clinician_confirmed=clinician_confirmed
            )
            self._write_plan(connection, plan, update=True)
        return plan

    def acceptance_count(self, created_by: str) -> int:
        _choice(created_by, CREATED_BY, "Say whether the owner or the AI made the plan")
        with closing(self._connect()) as connection:
            plans = self._all_plans(connection)
        return sum(
            plan["accepted_at"] is not None and plan["created_by"] == created_by for plan in plans
        )

    # ----- calendar entry states (6.3)

    def _calendar_payload(self, uid: str, data: object) -> dict:
        return {"uid": uid, **self._open(data, "calendar_entry", uid)}

    def calendar_entries(self) -> list[dict]:
        with closing(self._connect()) as connection:
            rows = connection.execute("SELECT uid, data FROM calendar_entry ORDER BY uid")
            return [self._calendar_payload(uid, data) for uid, data in rows]

    def stamp_calendar(self, rendered: list[dict]) -> list[dict]:
        message = f"Send at most {MAX_CALENDAR_ENTRIES:,} calendar entries, each uid once"
        if not isinstance(rendered, list) or len(rendered) > MAX_CALENDAR_ENTRIES:
            raise InvalidPlanning(message)
        rows = [_calendar_row(row) for row in rendered]
        if len({row["uid"] for row in rows}) != len(rows):
            raise InvalidPlanning(message)
        stamped_at = self._stamp()
        result = []
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            for row in rows:
                uid = row["uid"]
                found = connection.execute(
                    "SELECT data FROM calendar_entry WHERE uid = ?", (uid,)
                ).fetchone()
                stored = None if found is None else self._calendar_payload(uid, found[0])
                if stored is not None and stored["kind"] != row["kind"]:
                    raise InvalidPlanning("A calendar uid keeps its kind")
                if stored is not None and (
                    stored["state_sha256"],
                    stored["cancel_until"],
                ) == (row["state_sha256"], row["cancel_until"]):
                    result.append(stored)
                    continue
                entry = {
                    **row,
                    "sequence": 0 if stored is None else stored["sequence"] + 1,
                    "stamped_at": stamped_at,
                }
                record = {key: value for key, value in entry.items() if key != "uid"}
                connection.execute(
                    "INSERT INTO calendar_entry VALUES (?, ?) ON CONFLICT(uid) DO UPDATE "
                    "SET data = excluded.data",
                    (uid, self._seal(record, "calendar_entry", uid)),
                )
                result.append(entry)
        return [
            {
                key: entry[key]
                for key in ("uid", "kind", "state_sha256", "sequence", "stamped_at", "cancel_until")
            }
            for entry in result
        ]

    def prune_calendar(self, today: date) -> int:
        if not isinstance(today, date):
            raise InvalidPlanning("Use a valid date")
        day = today.isoformat()
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute("SELECT uid, data FROM calendar_entry").fetchall()
            expired = [
                uid
                for uid, data in rows
                if (until := self._calendar_payload(uid, data)["cancel_until"]) is not None
                and until < day
            ]
            connection.executemany(
                "DELETE FROM calendar_entry WHERE uid = ?", [(uid,) for uid in expired]
            )
        return len(expired)

    # ----- risk acceptance (RA-1): insert-only

    def accept_risk(self, text_version: str, text_sha256: str) -> dict:
        record = {
            "text_version": _token(text_version, _TEXT_VERSION, "Use the text version shown"),
            "text_sha256": _token(text_sha256, _SHA256, "Use the SHA-256 of the text shown"),
            "accepted_at": self._stamp(),
        }
        if record["text_version"] is None or record["text_sha256"] is None:
            raise InvalidPlanning("Use the text version and SHA-256 of the text shown")
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            (identifier,) = connection.execute(
                "SELECT coalesce(max(id), 0) + 1 FROM risk_acceptance"
            ).fetchone()
            connection.execute(
                "INSERT INTO risk_acceptance VALUES (?, ?)",
                (identifier, self._seal(record, "risk_acceptance", str(identifier))),
            )
        return record

    def risk_acceptance(self, text_version: str) -> dict | None:
        if type(text_version) is not str or not _TEXT_VERSION.fullmatch(text_version):
            return None
        with closing(self._connect()) as connection:
            rows = connection.execute(
                "SELECT id, data FROM risk_acceptance ORDER BY id DESC"
            ).fetchall()
        for identifier, data in rows:
            record = self._open(data, "risk_acceptance", str(identifier))
            if record["text_version"] == text_version:
                return record
        return None

    # ----- the one-off move to PostgreSQL (CONTAINER_PLATFORM.md 9.1)

    def export_all(self) -> dict[str, list]:
        """Every stored row, each record exactly as sealed, in one read.

        ``nutrition_profile``: none or one ``{"record"}``; ``safety_bound``: ``{"nutrient",
        "record"}``; ``target_proposal``: ``{"id", "record"}`` (the stored state: ``expired`` is
        never stored); ``target_set``: ``{"version", "record"}``; ``meal_plan``: ``{"plan_id",
        "version", "record"}``; ``calendar_entry``: ``{"uid", "record"}``; ``risk_acceptance``:
        ``{"id", "record"}``. Insertion order, or key order where the key is the order. Raises
        UnreadablePlanning for a row that does not open.
        """
        tables = {
            "nutrition_profile": ("SELECT slot, data FROM nutrition_profile", ("slot",)),
            "safety_bound": (
                "SELECT nutrient, data FROM safety_bound ORDER BY rowid",
                ("nutrient",),
            ),
            "target_proposal": ("SELECT id, data FROM target_proposal ORDER BY rowid", ("id",)),
            "target_set": ("SELECT version, data FROM target_set ORDER BY version", ("version",)),
            "meal_plan": (
                "SELECT plan_id, version, data FROM meal_plan ORDER BY rowid",
                ("plan_id", "version"),
            ),
            "calendar_entry": ("SELECT uid, data FROM calendar_entry ORDER BY uid", ("uid",)),
            "risk_acceptance": ("SELECT id, data FROM risk_acceptance ORDER BY id", ("id",)),
        }
        export: dict[str, list] = {}
        with closing(self._connect()) as connection:
            connection.execute("BEGIN")
            for table, (query, names) in tables.items():
                rows = []
                for *key, data in connection.execute(query):
                    if table == "meal_plan":
                        aad_key = self._plan_key(*key)
                    else:
                        aad_key = str(key[0])
                    record = self._open(data, table, aad_key)
                    row = dict(zip(names, key, strict=True))
                    row.pop("slot", None)
                    rows.append({**row, "record": record})
                export[table] = rows
        return export
