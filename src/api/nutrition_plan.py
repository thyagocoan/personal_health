"""Pure nutrition planning rules (NUTRITION_AND_CALENDAR.md 4.1, 5.1, 5.2 and 5.5; NUT-06).

This module computes; it never reads files, the network or a database. The caller (NUT-08)
passes in everything it needs:

- the parsed source register (`src/api/nutrition_sources.json`), whose `usable_as_bound` flag
  decides at run time whether the NHMRC AMDR is a bound (lead decision 1);
- the owner's daily history rows (`SyncStore.daily_history`) for the app limit and the
  resting-energy floor;
- the owner's clinician bounds, targets, profile, routine and training plan as stored;
- a food source with `lookup(food_ref)` and `conflicts(food_ref, allergens)` (for example
  `food_library.FoodLibrary`). Allergen decisions are only ever `conflicts()`.

Rules carried here:

- N-1: clinician bounds only narrow AI proposals; owner targets may follow a clinician bound
  past the app limit; the resting-energy floor applies to every target and plan. Without a
  floor nothing below the app limit is allowed, and without either no energy target is saved.
  No `lose` proposal when BMI is under 18.5 or cannot be computed.
- N-2: `make_review(library)` is the `review(profile, plans)` callable the planning store runs
  inside its write transaction. Unknown foods and `uncertain` allergens fail closed.
- N-7 and N-9: every text this module returns is a fixed label from the design. Numbers and
  closed codes carry everything else. There are no streaks, countdowns or "earned" energy.
- Totals (lead decision 2): known amounts are summed, values below the limit of reporting
  count as 0 and are labelled, and a nutrient with any missing item is `partial`, never
  complete. Decimal rules are those of `nutrition.py`.

It does not diagnose, advise, or decide anything for the owner; the routes refuse or accept on
the codes it returns.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_EVEN, Decimal, localcontext
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from .food_library import (
    DERIVED_NUTRIENTS,
    INTOLERANCE_NOTICE,
    NUTRIENTS,
    PATTERN_NOTICE,
    PLAN_FILTER_NOTICE,
    FoodQueryError,
    planning_nutrients,
)
from .goal_planning import DAY_TYPES, WEEKDAYS
from .nutrition import _CALC_CONTEXT, _decimal_text
from .planning_store import (
    ALLERGENS,
    BOUND_NUTRIENTS,
    GOALS,
    GRAMS,
    INTOLERANCES,
    ITEM_NUTRIENTS,
    PATTERNS,
    REVIEW_CODES,
    SLOT_KEYS,
    TARGET_NUTRIENTS,
)

# --------------------------------------------------------------------------- fixed texts
# Every string the module returns comes from this block, quoted from the design.

TEXTS = {
    # 4.1 energy rows and rule 3
    "not_enough_recorded_days": "Not enough recorded days.",
    # 4.1 weight-loss row (N-7)
    "lose_not_proposed": (
        "Weight-loss targets are not proposed at the weight and height in your profile. "
        "This is a fixed product rule. Your clinician can help with goals."
    ),
    # 5.1 step 3
    "no_start_time": "Add a start time to your training plan to place meals around it.",
    # 5.1 step 5 (N-9)
    "not_moved": (
        "This meal could not be moved around your session; it stays at its usual time."
    ),
    # 5.1 step 2
    "spacing_setting": "your spacing setting",
    # 5.2 floor refusal (N-1)
    "plan_below_floor": (
        "A day's energy total is below the energy floor (your recorded average resting energy "
        "use), or it is missing or partial, so it cannot be checked against the floor. Edit the "
        "plan before accepting it."
    ),
    # 5.2 totals, N0 label
    "planned_by_owner": "Planned by you.",
}
#: NUT-11 N3: context for "Not enough recorded days.". Design 4.1 pins that sentence, so the
#: context is a separate field, `requirement`: always set in `energy_baseline`, and set beside
#: the sentence (else None) in the target check and the plan acceptance check.
RECORDED_DAYS_REQUIREMENT = (
    "At least 14 of the last 28 days need resting energy (and active energy for the app limit) "
    "from Apple Health."
)
#: Total labels (lead, after the allergen health review). Each label is also returned as a
#: code with its counts, so a page can render it itself.
TOTAL_LABELS = {
    "below_reporting_limit": (
        "Includes {n} values reported as 0 or below the limit of reporting; they are counted "
        "as 0."
    ),
    "partial": (
        "Partial total: {n} of {m} foods have no {nutrient} value in the source database, so "
        "this total counts only the others."
    ),
}
#: Nutrient names inside the partial-total sentence.
TOTAL_NUTRIENT_NAMES = {
    "energy_kj": "energy",
    "energy_kcal": "energy",
    "protein_g": "protein",
    "fat_g": "fat",
    "saturated_fat_g": "saturated fat",
    "carb_g": "carbohydrate",
    "sugars_g": "sugars",
    "fibre_g": "fibre",
    "sodium_mg": "sodium",
}
#: 4.1 display: each bound is labelled with its source (N-8 name for the AMDR).
BOUND_LABELS = {
    "reference": "NHMRC population range for adults (AMDR)",
    "app_limit": (
        "App limit: within 10 % of your recorded average daily energy use. "
        "Not a clinical recommendation."
    ),
    "floor": "Energy floor: your recorded average resting energy use. A fixed product rule.",
}
CLINICIAN_LABEL = "Entered by you from your clinician on {date}"
#: 5.2 residual display, for example "Energy 2,410 of 2,450 kcal (−1.6 %)".
RESIDUAL_LINE = "{nutrient} {total} of {target} {unit} ({change})"
#: NUT-11 S1: a solved total with no value at all is never shown as 0 or as a percentage.
RESIDUAL_MISSING_LINE = "{nutrient}: no value in the source database (target {target} {unit})"
#: NUT-11 S1: appended to the residual line of a partial total.
RESIDUAL_PARTIAL_SUFFIX = ", partial total"
#: 5.2 residual refusal (N-7).
RESIDUAL_TEXT = (
    "Totals differ from your accepted targets by more than 10 %: {line}. "
    "Edit the plan before accepting it."
)
#: 5.2 N-2 text.
NEEDS_REVIEW_TEXT = (
    "This plan has foods that no longer pass your allergy or food entries: {foods}. "
    "Edit the plan before using it."
)
_NUTRIENT_NAMES = {
    "energy_kcal": "Energy",
    "protein_g": "Protein",
    "carb_g": "Carbohydrate",
    "fat_g": "Fat",
    "fibre_g": "Fibre",
}
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_MINUS = "\u2212"
#: Codes of `check_owner_targets` and `check_ai_proposal` that carry a design text.
_TARGET_MESSAGES = ("lose_not_proposed", "not_enough_recorded_days")

# --------------------------------------------------------------------------- closed codes

#: Why an owner target or an AI proposal is refused (4.1, 4.3 numeric validators only).
TARGET_CODES = (
    "below_floor",
    "energy_needed_for_percent",
    "incomplete_values",
    "lose_not_proposed",
    "macro_energy_mismatch",
    "not_enough_recorded_days",
    "outside_bounds",
    "reference_bound_unavailable",
)
#: Why a solved plan cannot be accepted (5.2).
SOLVER_CODES = (
    "below_floor",
    "energy_floor_unavailable",
    "residual_over_limit",
    "supplement",
    "total_partial",
    "unknown_food",
)
#: Placement notes (5.1).
PLACEMENT_CODES = ("no_routine", "no_spacing_setting", "no_start_time", "not_moved")
TOTAL_STATES = ("known", "partial", "missing")

# --------------------------------------------------------------------------- constants

BASELINE_DAYS = 28
MIN_BASELINE_DAYS = 14
APP_LIMIT_FRACTION = Decimal("0.10")
BMI_LOSE_MINIMUM = Decimal("18.5")
#: Atwater general factors, kcal per gram, for percent of energy and the 4.3 consistency check.
KCAL_PER_G = {"protein_g": Decimal(4), "carb_g": Decimal(4), "fat_g": Decimal(9)}
PERCENT_DIMENSIONS = {"protein_pct": "protein_g", "fat_pct": "fat_g", "carb_pct": "carb_g"}
MACRO_ENERGY_TOLERANCE = Decimal("0.05")
AMDR_ITEM = "nrv_amdr_adults"
_AMDR_VALUES = {
    "protein_pct": "protein_pct_energy",
    "fat_pct": "fat_pct_energy",
    "carb_pct": "carbohydrate_pct_energy",
}
SOLVER_VERSION = 1
SOLVER_FACTORS = (Decimal("0.5"), Decimal("2.0"))
SOLVED_NUTRIENTS = ("energy_kcal", "protein_g", "carb_g", "fat_g")
#: Weights of the relative errors. Energy counts double, so the floor is met first.
SOLVER_WEIGHTS = {"energy_kcal": 2.0, "protein_g": 1.0, "carb_g": 1.0, "fat_g": 1.0}
SOLVER_MAX_SWEEPS = 500
RESIDUAL_LIMIT_PCT = Decimal(10)
_GRAM_STEP = Decimal("0.1")
_CLOCK = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")
_PCT_STEP = Decimal("0.1")

#: Pattern compatibility by the allergen map rule that classified the food (fail closed:
#: recipes, unclassified foods and unknown rules pass only `omnivore`). `sugars` includes
#: honey, so it is not offered to `vegan`.
_ALL_PATTERNS = frozenset(PATTERNS)
_PATTERN_BY_BASIS = {
    "rule:fruit": _ALL_PATTERNS,
    "rule:vegetables": _ALL_PATTERNS,
    "rule:nuts_and_seeds": _ALL_PATTERNS,
    "rule:legumes": _ALL_PATTERNS,
    "rule:grains": _ALL_PATTERNS,
    "rule:oils": _ALL_PATTERNS,
    "rule:water": _ALL_PATTERNS,
    "rule:sugars": frozenset({"omnivore", "pescatarian", "vegetarian"}),
    "rule:dairy": frozenset({"omnivore", "pescatarian", "vegetarian"}),
    "rule:egg": frozenset({"omnivore", "pescatarian", "vegetarian"}),
    "rule:seafood": frozenset({"omnivore", "pescatarian"}),
    "rule:meat": frozenset({"omnivore"}),
}
#: Allergens that rule a food out of a pattern whatever its rule (belt and braces).
_PATTERN_ALLERGENS = {
    "omnivore": (),
    "pescatarian": (),
    "vegetarian": ("fish", "crustacea", "molluscs"),
    "vegan": ("fish", "crustacea", "molluscs", "milk", "egg"),
}
_INTOLERANCE_ALLERGENS = {"lactose": ("milk",), "gluten": ("gluten_cereals", "wheat")}
_UNITS = {**NUTRIENTS, **DERIVED_NUTRIENTS}



class FoodSource(Protocol):
    """What this module needs from the food library (`food_library.FoodLibrary` fits)."""

    def lookup(self, food_ref: str) -> Mapping[str, Any] | None: ...

    def conflicts(self, food_ref: str, allergens: frozenset[str]) -> bool: ...

Interval = tuple[Decimal | None, Decimal | None]


class NutritionPlanError(ValueError):
    """Input that breaks this module's contract. The message is fixed and never echoes input."""


# --------------------------------------------------------------------------- number helpers


def _decimal(value: object, message: str, *, minimum: Decimal | None = None) -> Decimal:
    if type(value) not in {int, float} or (type(value) is float and not math.isfinite(value)):
        raise NutritionPlanError(message)
    result = Decimal(str(value)) if type(value) is float else Decimal(value)
    if minimum is not None and result < minimum:
        raise NutritionPlanError(message)
    return result


def _optional_decimal(value: object, message: str) -> Decimal | None:
    return None if value is None else _decimal(value, message, minimum=Decimal(0))


def _json_number(value: Decimal | None) -> int | float | None:
    if value is None:
        return None
    return int(value) if value == value.to_integral_value() else float(value)


def _whole(value: Decimal, rounding: str) -> Decimal:
    return value.quantize(Decimal(1), rounding=rounding)


def _display(value: Decimal) -> str:
    """Whole units with a thousands separator, as in "2,410"."""
    return f"{int(_whole(value, ROUND_HALF_EVEN)):,}"


def _signed_pct(value: Decimal) -> str:
    text = f"{abs(value):.1f} %"
    if value > 0:
        return "+" + text
    if value < 0:
        return _MINUS + text
    return text


def _date_label(value: date) -> str:
    return f"{value.day} {_MONTHS[value.month - 1]} {value.year}"


# --------------------------------------------------------------------------- 4.1 bounds


def energy_baseline(history: Iterable[Mapping[str, Any]], today: date) -> dict:
    """The app limit and the resting-energy floor from the owner's recorded days (4.1, N-1).

    The window is the 28 complete local days before `today`. The app limit is ±10 % of the
    mean of active plus resting energy over days that have both, with at least 14 such days.
    The floor is the mean resting energy over days with a resting total, with at least 14 days.
    A resting total of 0 means the watch recorded nothing, so it is not counted. Edges round
    inward and the floor rounds up, so the numbers shown are the numbers checked.
    """
    if type(today) is not date:
        raise NutritionPlanError("Use a valid date")
    first, last = today - timedelta(days=BASELINE_DAYS), today - timedelta(days=1)
    message = "Send each history day as an ISO date with energy totals or null"
    seen: set[str] = set()
    totals: list[Decimal] = []
    resting: list[Decimal] = []
    for row in history:
        if not isinstance(row, Mapping) or type(row.get("day")) is not str:
            raise NutritionPlanError(message)
        try:
            day = date.fromisoformat(row["day"])
        except ValueError:
            raise NutritionPlanError(message) from None
        if row["day"] in seen:
            raise NutritionPlanError(message)
        seen.add(row["day"])
        active = _optional_decimal(row.get("active_energy_kcal"), message)
        basal = _optional_decimal(row.get("basal_energy_kcal"), message)
        if not first <= day <= last or basal is None or basal == 0:
            continue
        resting.append(basal)
        if active is not None:
            totals.append(active + basal)
    with localcontext(_CALC_CONTEXT):
        app_limit = None
        if len(totals) >= MIN_BASELINE_DAYS:
            mean = sum(totals, Decimal(0)) / len(totals)
            app_limit = {
                "low": _json_number(_whole(mean * (1 - APP_LIMIT_FRACTION), ROUND_CEILING)),
                "high": _json_number(_whole(mean * (1 + APP_LIMIT_FRACTION), ROUND_FLOOR)),
                "mean": _json_number(_whole(mean, ROUND_HALF_EVEN)),
                "days": len(totals),
                "source": "app_limit",
                "label": BOUND_LABELS["app_limit"],
            }
        floor = None
        if len(resting) >= MIN_BASELINE_DAYS:
            mean = sum(resting, Decimal(0)) / len(resting)
            floor = {
                "value": _json_number(_whole(mean, ROUND_CEILING)),
                "days": len(resting),
                "source": "floor",
                "label": BOUND_LABELS["floor"],
            }
    codes = [] if app_limit is not None else ["not_enough_recorded_days"]
    return {
        "window": {"first": first.isoformat(), "last": last.isoformat()},
        "app_limit": app_limit,
        "floor": floor,
        "codes": codes,
        "messages": [TEXTS[code] for code in codes],
        "requirement": RECORDED_DAYS_REQUIREMENT,
    }


def hard_energy_floor(baseline: Mapping[str, Any]) -> dict:
    """Rule 3: the floor; without it the lower edge of the app limit; without both, nothing.

    Returns `{"value": number | None, "basis": "floor" | "app_limit" | None}`. With no value,
    no energy target can be saved and no plan can be accepted.
    """
    floor = baseline.get("floor")
    if floor is not None:
        return {"value": floor["value"], "basis": "floor"}
    app_limit = baseline.get("app_limit")
    if app_limit is not None:
        return {"value": app_limit["low"], "basis": "app_limit"}
    return {"value": None, "basis": None}


def reference_bounds(register: object) -> dict[str, dict]:
    """The AMDR percent-of-energy bounds, only while the register marks them usable.

    The flag is read from the register on every call. Anything malformed means the bound is
    not used (NUT-01: "or marked unavailable (then the bound is not used)").
    """
    if not isinstance(register, Mapping) or not isinstance(register.get("reference_items"), list):
        return {}
    item = next(
        (
            entry
            for entry in register["reference_items"]
            if isinstance(entry, Mapping) and entry.get("id") == AMDR_ITEM
        ),
        None,
    )
    if item is None or item.get("usable_as_bound") is not True:
        return {}
    values = item.get("values_reported")
    if not isinstance(values, Mapping):
        return {}
    bounds = {}
    for nutrient, key in _AMDR_VALUES.items():
        pair = values.get(key)
        if (
            not isinstance(pair, list)
            or len(pair) != 2
            or any(type(edge) not in {int, float} for edge in pair)
            or not all(math.isfinite(edge) for edge in pair)
            or not 0 <= pair[0] <= pair[1] <= 100
        ):
            return {}
        bounds[nutrient] = {
            "low": pair[0],
            "high": pair[1],
            "source": "reference",
            "item_id": AMDR_ITEM,
            "label": BOUND_LABELS["reference"],
        }
    return bounds


def clinician_bounds(records: Iterable[Mapping[str, Any]]) -> dict[str, dict]:
    """The owner's clinician bounds as stored (`PlanningStore.bounds()`), keyed by nutrient."""
    message = "Send each clinician bound as stored"
    bounds: dict[str, dict] = {}
    for record in records:
        if not isinstance(record, Mapping):
            raise NutritionPlanError(message)
        nutrient = record.get("nutrient")
        if nutrient not in BOUND_NUTRIENTS or nutrient in bounds:
            raise NutritionPlanError(message)
        if record.get("source", "clinician") != "clinician":
            raise NutritionPlanError(message)
        low = _optional_decimal(record.get("low"), message)
        high = _optional_decimal(record.get("high"), message)
        if (low is None and high is None) or (low is not None and high is not None and low > high):
            raise NutritionPlanError(message)
        entered = record.get("entered_at")
        try:
            entered_on = datetime.fromisoformat(entered).date() if type(entered) is str else None
        except ValueError:
            raise NutritionPlanError(message) from None
        if entered_on is None:
            raise NutritionPlanError(message)
        bounds[nutrient] = {
            "low": _json_number(low),
            "high": _json_number(high),
            "source": "clinician",
            "entered_on": entered_on.isoformat(),
            "label": CLINICIAN_LABEL.format(date=_date_label(entered_on)),
        }
    return {nutrient: bounds[nutrient] for nutrient in BOUND_NUTRIENTS if nutrient in bounds}


def bound_set(
    *,
    register: object,
    baseline: Mapping[str, Any],
    clinician: Iterable[Mapping[str, Any]],
) -> dict:
    """Every bound with its source and label, plus the owner and AI ranges per dimension.

    Dimensions are `energy_kcal`, the three percents of energy, `protein_g` and `fibre_g`.
    `owner` is the N0 range (rule 2: a clinician edge replaces the app or reference edge on its
    side, and the floor still applies). `ai` is the N2 range (rule 1: the intersection), or
    None where the AI may not propose (no app limit, or no usable reference bound).
    """
    reference = reference_bounds(register)
    clinician_by_nutrient = clinician_bounds(clinician)
    app_limit = baseline.get("app_limit")
    floor = hard_energy_floor(baseline)
    ranges = {}
    for dimension in BOUND_NUTRIENTS:
        base: Interval = (None, None)
        sources = []
        if dimension == "energy_kcal" and app_limit is not None:
            base = (_decimal(app_limit["low"], "app"), _decimal(app_limit["high"], "app"))
            sources.append("app_limit")
        if dimension in reference:
            base = (
                _decimal(reference[dimension]["low"], "ref"),
                _decimal(reference[dimension]["high"], "ref"),
            )
            sources.append("reference")
        own = clinician_by_nutrient.get(dimension)
        own_interval: Interval = (None, None)
        if own is not None:
            own_interval = (
                None if own["low"] is None else _decimal(own["low"], "own"),
                None if own["high"] is None else _decimal(own["high"], "own"),
            )
            sources.append("clinician")
        owner = (
            own_interval[0] if own_interval[0] is not None else base[0],
            own_interval[1] if own_interval[1] is not None else base[1],
        )
        ai: Interval | None = _intersect(base, own_interval)
        if dimension == "energy_kcal" and app_limit is None:
            ai = None
        if dimension in PERCENT_DIMENSIONS and dimension not in reference:
            ai = None
        if dimension == "energy_kcal":
            hard = None if floor["value"] is None else _decimal(floor["value"], "floor")
            if floor["basis"] is not None:
                sources.append(floor["basis"])
            owner = (_max(owner[0], hard), owner[1])
            if ai is not None:
                ai = (_max(ai[0], hard), ai[1])
        ranges[dimension] = {
            "owner": _interval_payload(owner),
            "ai": None if ai is None else _interval_payload(ai),
            "sources": sorted(set(sources)),
        }
    return {
        "reference": reference,
        "app_limit": app_limit,
        "floor": baseline.get("floor"),
        "hard_floor": floor,
        "clinician": clinician_by_nutrient,
        "ranges": ranges,
    }


def _max(first: Decimal | None, second: Decimal | None) -> Decimal | None:
    if first is None:
        return second
    if second is None:
        return first
    return max(first, second)


def _min(first: Decimal | None, second: Decimal | None) -> Decimal | None:
    if first is None:
        return second
    if second is None:
        return first
    return min(first, second)


def _intersect(first: Interval, second: Interval) -> Interval:
    return (_max(first[0], second[0]), _min(first[1], second[1]))


def _interval_payload(interval: Interval) -> dict:
    return {"low": _json_number(interval[0]), "high": _json_number(interval[1])}


def _inside(value: Decimal, interval: Mapping[str, Any]) -> bool:
    low, high = interval["low"], interval["high"]
    if low is not None and high is not None and low > high:
        return False  # an empty intersection admits nothing
    return (low is None or value >= Decimal(str(low))) and (
        high is None or value <= Decimal(str(high))
    )


def _target_values(values: object, *, require_all: bool) -> dict[str, Decimal | None] | None:
    message = "Send the targets as numbers or null"
    if not isinstance(values, Mapping) or not set(values) <= set(TARGET_NUTRIENTS):
        raise NutritionPlanError(message)
    result = {name: _optional_decimal(values.get(name), message) for name in TARGET_NUTRIENTS}
    if require_all and any(value is None for value in result.values()):
        return None
    return result


def _percent(grams: Decimal, nutrient: str, energy: Decimal) -> Decimal:
    with localcontext(_CALC_CONTEXT):
        return grams * KCAL_PER_G[nutrient] * 100 / energy


def check_owner_targets(targets: object, bounds: Mapping[str, Any]) -> dict:
    """Check owner-entered targets (N0) against `bound_set(...)` (4.1 rule 2 and rule 3).

    Returns `{"ok": bool, "refused": {nutrient: [codes]}, "messages": [fixed texts],
    "requirement": str | None}`. Energy is refused without any floor ("Not enough recorded
    days.", with `RECORDED_DAYS_REQUIREMENT` beside it); the other targets can still be saved.
    A percent bound needs an energy target to check grams against.
    """
    values = _target_values(targets, require_all=False)
    ranges = bounds["ranges"]
    refused: dict[str, set[str]] = {}

    def refuse(nutrient: str, code: str) -> None:
        refused.setdefault(nutrient, set()).add(code)

    energy = values["energy_kcal"]
    if energy is not None:
        if bounds["hard_floor"]["value"] is None:
            refuse("energy_kcal", "not_enough_recorded_days")
        elif energy < Decimal(str(bounds["hard_floor"]["value"])):
            refuse("energy_kcal", "below_floor")
        elif not _inside(energy, ranges["energy_kcal"]["owner"]):
            refuse("energy_kcal", "outside_bounds")
    for nutrient in ("protein_g", "fibre_g"):
        if values[nutrient] is not None and not _inside(
            values[nutrient], ranges[nutrient]["owner"]
        ):
            refuse(nutrient, "outside_bounds")
    for dimension, nutrient in PERCENT_DIMENSIONS.items():
        grams = values[nutrient]
        owner = ranges[dimension]["owner"]
        if grams is None or (owner["low"] is None and owner["high"] is None):
            continue
        if energy is None or energy == 0:
            refuse(nutrient, "energy_needed_for_percent")
        elif not _inside(_percent(grams, nutrient, energy), owner):
            refuse(nutrient, "outside_bounds")
    codes = sorted({code for codes in refused.values() for code in codes})
    return {
        "ok": not refused,
        "refused": {name: sorted(refused[name]) for name in TARGET_NUTRIENTS if name in refused},
        "messages": [TEXTS[code] for code in codes if code in _TARGET_MESSAGES],
        "requirement": (
            RECORDED_DAYS_REQUIREMENT if "not_enough_recorded_days" in codes else None
        ),
    }


def lose_proposal_allowed(height_cm: object, weight_kg: object) -> bool:
    """4.1 and rule 4: no `lose` proposal under BMI 18.5, or when BMI cannot be computed."""
    try:
        height = _decimal(height_cm, "height", minimum=Decimal(1))
        weight = _decimal(weight_kg, "weight", minimum=Decimal(1))
    except NutritionPlanError:
        return False
    if height > 300 or weight > 1000:
        return False
    with localcontext(_CALC_CONTEXT):
        bmi = weight / (height / 100) ** 2
    return bmi >= BMI_LOSE_MINIMUM


def check_ai_proposal(
    values: object,
    bounds: Mapping[str, Any],
    *,
    goal: str,
    height_cm: object,
    weight_kg: object,
) -> list[str]:
    """The numeric N2 validators of 4.3 (pure; N2 itself is switched off pending NUT-RA-1b).

    Every value must lie inside the intersection of the bounds, energy not below the floor,
    macro energy within 5 % of the energy value, and no `lose` goal when BMI is under 18.5 or
    unknown. Returns the sorted rejection codes; an empty list means the numbers pass. Citation,
    wording and claim validators belong to NUTAI-03.
    """
    if goal not in GOALS:
        raise NutritionPlanError("Choose a goal from the list")
    codes: set[str] = set()
    if goal == "lose" and not lose_proposal_allowed(height_cm, weight_kg):
        codes.add("lose_not_proposed")
    numbers = _target_values(values, require_all=True)
    if numbers is None:
        codes.add("incomplete_values")
        return sorted(codes)
    ranges = bounds["ranges"]
    energy = numbers["energy_kcal"]
    floor = bounds["hard_floor"]["value"]
    if ranges["energy_kcal"]["ai"] is None or floor is None:
        codes.add("not_enough_recorded_days")
    elif energy < Decimal(str(floor)):
        codes.add("below_floor")
    elif not _inside(energy, ranges["energy_kcal"]["ai"]):
        codes.add("outside_bounds")
    for nutrient in ("protein_g", "fibre_g"):
        if not _inside(numbers[nutrient], ranges[nutrient]["ai"] or {"low": None, "high": None}):
            codes.add("outside_bounds")
    if energy == 0:
        codes.add("macro_energy_mismatch")
        return sorted(codes)
    for dimension, nutrient in PERCENT_DIMENSIONS.items():
        allowed = ranges[dimension]["ai"]
        if allowed is None:
            codes.add("reference_bound_unavailable")
        elif not _inside(_percent(numbers[nutrient], nutrient, energy), allowed):
            codes.add("outside_bounds")
    with localcontext(_CALC_CONTEXT):
        macro = sum((numbers[name] * KCAL_PER_G[name] for name in KCAL_PER_G), Decimal(0))
        if abs(macro - energy) > energy * MACRO_ENERGY_TOLERANCE:
            codes.add("macro_energy_mismatch")
    return sorted(codes)


# --------------------------------------------------------------------------- food filters


def _contains_any(record: Mapping[str, Any], allergens: Iterable[str]) -> bool:
    """Only names the code: `allergen` when the map says `contains`, else `allergen_uncertain`.

    Whether a food conflicts at all is decided by `FoodSource.conflicts` alone.
    """
    block = record.get("allergens")
    states = block.get("allergens") if isinstance(block, Mapping) else None
    return isinstance(states, Mapping) and any(states.get(name) == "contains" for name in allergens)


def _basis(record: Mapping[str, Any]) -> str | None:
    block = record.get("allergens")
    basis = block.get("basis") if isinstance(block, Mapping) else None
    return basis if type(basis) is str else None


def _profile_filters(profile: object) -> dict:
    message = "Send the nutrition profile as stored"
    if not isinstance(profile, Mapping):
        raise NutritionPlanError(message)
    allergens = profile.get("allergens") or []
    intolerances = profile.get("intolerances") or []
    pattern = profile.get("pattern", "omnivore")
    refs = profile.get("excluded_food_refs") or []
    groups = profile.get("excluded_groups") or []
    if (
        not isinstance(allergens, list)
        or not set(allergens) <= set(ALLERGENS)
        or not isinstance(intolerances, list)
        or not set(intolerances) <= set(INTOLERANCES)
        or pattern not in PATTERNS
        or not isinstance(refs, list)
        or not all(type(ref) is str for ref in refs)
        or not isinstance(groups, list)
        or not all(type(group) is str for group in groups)
    ):
        raise NutritionPlanError(message)
    return {
        "allergens": frozenset(allergens),
        "intolerances": tuple(intolerances),
        "pattern": pattern,
        "excluded_food_refs": frozenset(refs),
        "excluded_groups": frozenset(group.casefold() for group in groups),
    }


def _profile_notices(profile: Mapping[str, Any] | None) -> dict[str, str]:
    """Pattern and intolerance limit notices for a plan result (NUT-02d S2).

    `pattern_notice` when the pattern is not `omnivore`; `intolerance_notice` when any
    intolerance is set. No profile means no extra notices (the call shape before NUT-02d).
    """
    if profile is None:
        return {}
    filters = _profile_filters(profile)
    notices = {}
    if filters["pattern"] != "omnivore":
        notices["pattern_notice"] = PATTERN_NOTICE
    if filters["intolerances"]:
        notices["intolerance_notice"] = INTOLERANCE_NOTICE
    return notices


class _Foods:
    """Per-call cache over a `FoodSource`. A malformed reference is not in the build."""

    def __init__(self, library: FoodSource) -> None:
        self._library = library
        self._records: dict[str, Mapping[str, Any] | None] = {}
        self._codes: dict[str, set[str]] = {}

    def record(self, food_ref: object) -> Mapping[str, Any] | None:
        if type(food_ref) is not str:
            return None
        if food_ref not in self._records:
            try:
                found = self._library.lookup(food_ref)
            except FoodQueryError:
                found = None
            self._records[food_ref] = found if isinstance(found, Mapping) else None
        return self._records[food_ref]

    def codes(self, food_ref: object, filters: dict) -> set[str]:
        if type(food_ref) is not str:
            return {"unknown_food"}
        if food_ref not in self._codes:
            self._codes[food_ref] = self._judge(food_ref, filters)
        return self._codes[food_ref]

    def _judge(self, food_ref: str, filters: dict) -> set[str]:
        record = self.record(food_ref)
        if record is None:
            return {"unknown_food"}
        conflicts = self._library.conflicts
        codes = set()
        # F12: only an explicit `is_supplement: false` lets a food through.
        if record.get("is_supplement") is not False:
            codes.add("supplement")
        if food_ref in filters["excluded_food_refs"]:
            codes.add("excluded_food")
        if filters["excluded_groups"]:
            group = record.get("food_group")
            if type(group) is not str or group.casefold() in filters["excluded_groups"]:
                codes.add("excluded_group")  # a food with no group cannot be shown to pass
        allergens = filters["allergens"]
        if allergens and conflicts(food_ref, allergens):
            codes.add("allergen" if _contains_any(record, allergens) else "allergen_uncertain")
        for intolerance in filters["intolerances"]:
            if conflicts(food_ref, frozenset(_INTOLERANCE_ALLERGENS[intolerance])):
                codes.add("intolerance")
        pattern = filters["pattern"]
        if pattern != "omnivore":
            allowed = _PATTERN_BY_BASIS.get(_basis(record) or "", frozenset({"omnivore"}))
            animal = conflicts(food_ref, frozenset(_PATTERN_ALLERGENS[pattern]))
            if pattern not in allowed or animal:
                codes.add("pattern")
        return codes


def food_review_codes(food_ref: str, profile: Mapping[str, Any], library: FoodSource) -> list[str]:
    """Why a food fails the owner's entries (N-2 codes); empty when it passes every filter.

    Allergen and intolerance conflicts come only from `library.conflicts`, which counts
    `uncertain` as a conflict (lead decision 3). A food not in the build is `unknown_food`, and
    a food not marked `is_supplement: false` is `supplement` (fail closed).
    """
    return sorted(_Foods(library).codes(food_ref, _profile_filters(profile)))


def food_passes(food_ref: str, profile: Mapping[str, Any], library: FoodSource) -> bool:
    """True when the food passes every filter (search results and N1 candidates, 5.2)."""
    return not food_review_codes(food_ref, profile, library)


def _plan_items(plan: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    meals = plan.get("meals")
    if not isinstance(meals, list):
        raise NutritionPlanError("Send each plan as stored")
    items = []
    for meal in meals:
        if not isinstance(meal, Mapping) or not isinstance(meal.get("items"), list):
            raise NutritionPlanError("Send each plan as stored")
        items.extend(meal["items"])
    return items


def failing_foods(
    profile: Mapping[str, Any], plan: Mapping[str, Any], library: FoodSource
) -> list[dict]:
    """The plan's foods that fail the owner's entries, once each, in plan order (N-2 text)."""
    filters = _profile_filters(profile)
    foods = _Foods(library)
    failing: dict[str, dict] = {}
    for item in _plan_items(plan):
        food_ref = item.get("food_ref") if isinstance(item, Mapping) else None
        if type(food_ref) is not str or food_ref in failing:
            continue
        codes = foods.codes(food_ref, filters)
        if codes:
            failing[food_ref] = {
                "food_ref": food_ref,
                "food_name": item.get("food_name"),
                "review_codes": sorted(codes),
            }
    return list(failing.values())


def needs_review_text(failing: Iterable[Mapping[str, Any]]) -> str:
    """The fixed N-2 sentence with the failing food names (from the plan's snapshots)."""
    names = [str(food["food_name"]) for food in failing]
    return NEEDS_REVIEW_TEXT.format(foods=", ".join(names))


def review_plans(profile: object, plans: object, library: FoodSource) -> list[dict]:
    """The N-2 re-check: `[{plan_id, version, review_codes}]` for each plan that now fails.

    Only `draft` and `accepted` plans are judged. Storage errors from the library propagate,
    so the store refuses the profile save and nothing changes (5.2 "Failure").
    """
    filters = _profile_filters(profile)
    if not isinstance(plans, list):
        raise NutritionPlanError("Send each plan as stored")
    foods = _Foods(library)
    results = []
    for plan in plans:
        if not isinstance(plan, Mapping) or plan.get("state") not in {"draft", "accepted"}:
            continue
        codes: set[str] = set()
        for item in _plan_items(plan):
            codes |= foods.codes(item.get("food_ref") if isinstance(item, Mapping) else None, filters)
        if codes:
            results.append(
                {
                    "plan_id": plan.get("plan_id"),
                    "version": plan.get("version"),
                    "review_codes": [code for code in REVIEW_CODES if code in codes],
                }
            )
    return sorted(results, key=lambda result: (str(result["plan_id"]), result["version"]))


def make_review(library: FoodSource) -> Callable[[dict, list[dict]], list[dict]]:
    """The `review(profile, plans)` callable `PlanningStore.save_profile` expects (N-2)."""

    def review(profile: dict, plans: list[dict]) -> list[dict]:
        return review_plans(profile, plans, library)

    return review


# --------------------------------------------------------------------------- totals


def _snapshot_entry(item: object, nutrient: str) -> tuple[str, Decimal]:
    message = "Send each item with its nutrient snapshot"
    if not isinstance(item, Mapping) or not isinstance(item.get("nutrients"), Mapping):
        raise NutritionPlanError(message)
    entry = item["nutrients"].get(nutrient)
    if not isinstance(entry, Mapping):
        raise NutritionPlanError(message)
    state, amount = entry.get("state"), entry.get("amount")
    if state == "missing" and amount is None:
        return "missing", Decimal(0)
    if state == "below_reporting_limit" and amount == "0":
        return "below_reporting_limit", Decimal(0)
    if state == "known" and type(amount) is str:
        try:
            value = Decimal(amount)
        except ArithmeticError:
            raise NutritionPlanError(message) from None
        if value.is_finite() and value >= 0:
            return "known", value
    raise NutritionPlanError(message)


def _total_label(code: str, count: int, items: int, nutrient: str) -> dict:
    name = TOTAL_NUTRIENT_NAMES[nutrient]
    return {
        "code": code,
        "n": count,
        "m": items,
        "nutrient": name,
        "text": TOTAL_LABELS[code].format(n=count, m=items, nutrient=name),
    }


def nutrient_totals(items: Iterable[object]) -> dict[str, dict]:
    """Totals per snapshot nutrient (lead decision 2, `nutrition.py` decimal rules).

    `known`: every item has a value. `partial`: some items are missing; the amount is the sum
    of the known values and `missing_items` says how many are missing; never shown as complete.
    `missing`: no item has a value (amount None). Values below the limit of reporting count as
    0. Each label is `{"code", "n", "m", "nutrient", "text"}` with the `TOTAL_LABELS` text.
    """
    items = list(items)
    totals = {}
    with localcontext(_CALC_CONTEXT):
        for nutrient in ITEM_NUTRIENTS:
            amount = Decimal(0)
            missing = below = 0
            for item in items:
                state, value = _snapshot_entry(item, nutrient)
                amount += value
                missing += state == "missing"
                below += state == "below_reporting_limit"
            if missing == len(items):
                state, value_text = "missing", None
            else:
                state = "partial" if missing else "known"
                value_text = _decimal_text(amount)
            labels = []
            if state != "missing" and below:
                labels.append(_total_label("below_reporting_limit", below, len(items), nutrient))
            if state == "partial":
                labels.append(_total_label("partial", missing, len(items), nutrient))
            totals[nutrient] = {
                "amount": value_text,
                "state": state,
                "complete": state == "known",
                "unit": _UNITS[nutrient],
                "items": len(items),
                "missing_items": missing,
                "below_reporting_limit_items": below,
                "labels": labels,
            }
    return totals


def plan_totals(plan: Mapping[str, Any], *, profile: Mapping[str, Any] | None = None) -> dict:
    """Per-day and week totals of a stored plan; every day of the week is listed.

    Every plan result carries `filter_notice` (`food_library.PLAN_FILTER_NOTICE`). With the
    owner's nutrition `profile` it also carries `pattern_notice` and `intolerance_notice` when
    they apply (`_profile_notices`).
    """
    notices = _profile_notices(profile)
    week = _week_start(plan.get("week_start"))
    days: dict[str, list] = {(week + timedelta(days=offset)).isoformat(): [] for offset in range(7)}
    meals = plan.get("meals")
    if not isinstance(meals, list):
        raise NutritionPlanError("Send each plan as stored")
    for meal in meals:
        if not isinstance(meal, Mapping) or meal.get("day") not in days:
            raise NutritionPlanError("Send each plan as stored")
        if not isinstance(meal.get("items"), list):
            raise NutritionPlanError("Send each plan as stored")
        days[meal["day"]].extend(meal["items"])
    return {
        "days": [{"day": day, "totals": nutrient_totals(items)} for day, items in days.items()],
        "week": nutrient_totals(item for items in days.values() for item in items),
        "filter_notice": PLAN_FILTER_NOTICE,
        **notices,
    }


def _week_start(value: object) -> date:
    message = "Start the plan week on a Monday"
    if type(value) is date:
        week = value
    elif type(value) is str:
        try:
            week = date.fromisoformat(value)
        except ValueError:
            raise NutritionPlanError(message) from None
    else:
        raise NutritionPlanError(message)
    if week.weekday() != 0:
        raise NutritionPlanError(message)
    return week


# --------------------------------------------------------------------------- 5.2 solver


def _per_gram(record: Mapping[str, Any], nutrient: str) -> float:
    """Per-gram amount for the fit; missing and below-the-limit values add nothing."""
    entry = record.get("nutrients", {}).get(nutrient) if isinstance(record, Mapping) else None
    if not isinstance(entry, Mapping) or entry.get("state") != "value":
        return 0.0
    value = entry.get("per_100g")
    if type(value) not in {int, float} or not math.isfinite(value) or value < 0:
        return 0.0
    return float(value) / 100.0


def _factors(
    coefficients: list[dict[str, float]],
    grams: list[float],
    targets: dict[str, float],
) -> list[float]:
    """Box-bounded least squares on relative errors, by cyclic coordinate descent.

    Each coordinate step is the exact minimiser of the quadratic in that factor, clamped to
    its bounds, so the objective never rises. Fixed order and sweeps make it deterministic.
    """
    count = len(grams)
    low_factor, high_factor = float(SOLVER_FACTORS[0]), float(SOLVER_FACTORS[1])
    limits = [
        (max(low_factor, GRAMS[0] / grams[i]), min(high_factor, GRAMS[1] / grams[i]))
        for i in range(count)
    ]
    factors = [min(max(1.0, low), high) for low, high in limits]
    if not targets:
        return factors
    # a[i][n]: share of target n that item i gives at factor 1.
    shares = [
        {name: coefficients[i][name] * grams[i] / target for name, target in targets.items()}
        for i in range(count)
    ]
    residual = {
        name: sum(shares[i][name] * factors[i] for i in range(count)) - 1.0 for name in targets
    }
    for _sweep in range(SOLVER_MAX_SWEEPS):
        largest = 0.0
        for i in range(count):
            weight = sum(SOLVER_WEIGHTS[name] * shares[i][name] ** 2 for name in targets)
            if weight == 0:
                continue
            gradient = sum(
                SOLVER_WEIGHTS[name] * shares[i][name] * residual[name] for name in targets
            )
            low, high = limits[i]
            new = min(max(factors[i] - gradient / weight, low), high)
            change = new - factors[i]
            if change:
                for name in targets:
                    residual[name] += shares[i][name] * change
                factors[i] = new
                largest = max(largest, abs(change))
        if largest < 1e-12:
            break
    return factors


def _round_grams(grams: Decimal, base: Decimal) -> Decimal:
    low = max(Decimal(GRAMS[0]), (base * SOLVER_FACTORS[0]).quantize(_GRAM_STEP, ROUND_CEILING))
    high = min(Decimal(GRAMS[1]), (base * SOLVER_FACTORS[1]).quantize(_GRAM_STEP, ROUND_FLOOR))
    rounded = grams.quantize(_GRAM_STEP, ROUND_HALF_EVEN)
    return min(max(rounded, low), high)


def _solver_targets(targets: object) -> dict[str, Decimal]:
    values = _target_values(targets, require_all=False)
    return {
        name: values[name]
        for name in SOLVED_NUTRIENTS
        if values[name] is not None and values[name] > 0
    }


def residual_line(nutrient: str, total: Decimal, target: Decimal, pct: Decimal) -> str:
    """One residual as the design shows it, for example `Energy 2,410 of 2,450 kcal (-1.6 %)`."""
    return RESIDUAL_LINE.format(
        nutrient=_NUTRIENT_NAMES[nutrient],
        total=_display(total),
        target=_display(target),
        unit=_UNITS[nutrient],
        change=_signed_pct(pct),
    )


def residual_missing_line(nutrient: str, target: Decimal) -> str:
    """A residual whose total has no value in the source database (no amount, no percentage)."""
    return RESIDUAL_MISSING_LINE.format(
        nutrient=_NUTRIENT_NAMES[nutrient], target=_display(target), unit=_UNITS[nutrient]
    )


def solve_plan(
    meals: object,
    targets: object,
    library: FoodSource,
    *,
    energy_floor: float | None,
    profile: Mapping[str, Any] | None = None,
) -> dict:
    """The portion solver (5.2): per day, scale item grams by factors in [0.5, 2.0].

    Nutrient values come only from `library.lookup`; item snapshots are rebuilt
    with `food_library.planning_nutrients`. Returns `{"meals", "solver", "acceptable",
    "codes", "messages"}`. A plan cannot be accepted when a residual exceeds 10 %, when a
    solved total is partial, when a day's energy is below `energy_floor` (the value of
    `hard_energy_floor`), when there is no floor at all, when a food is not in the build, or
    when a food is not marked `is_supplement: false` (F12: never placed or sized). Such items are
    kept as they were. Days with no meals are not judged. The result carries `filter_notice`,
    and with the owner's nutrition `profile` also `pattern_notice` and `intolerance_notice` when
    they apply.
    """
    notices = _profile_notices(profile)
    if not isinstance(meals, list):
        raise NutritionPlanError("Send each plan as stored")
    floor = None if energy_floor is None else _decimal(energy_floor, "Send the floor as a number")
    goal = _solver_targets(targets)
    foods = _Foods(library)
    by_day: dict[str, list[tuple[int, int]]] = {}
    for meal_index, meal in enumerate(meals):
        if (
            not isinstance(meal, Mapping)
            or type(meal.get("day")) is not str
            or not isinstance(meal.get("items"), list)
        ):
            raise NutritionPlanError("Send each plan as stored")
        for item_index in range(len(meal["items"])):
            by_day.setdefault(meal["day"], []).append((meal_index, item_index))
    solved = [{**meal, "items": [dict(item) for item in meal["items"]]} for meal in meals]
    codes: set[str] = set()
    messages: list[str] = []
    days = []
    if floor is None:
        codes.add("energy_floor_unavailable")
    for day in sorted(by_day):
        positions = by_day[day]
        day_codes: set[str] = set()
        records, coefficients, grams = [], [], []
        for meal_index, item_index in positions:
            item = solved[meal_index]["items"][item_index]
            food_ref = item.get("food_ref")
            record = foods.record(food_ref)
            if record is not None and record.get("is_supplement") is not False:
                day_codes.add("supplement")
                record = None  # F12: a supplement is never sized
            elif record is None:
                day_codes.add("unknown_food")
            base = _decimal(item.get("grams"), "Send each item with its grams")
            if not GRAMS[0] <= base <= GRAMS[1]:
                raise NutritionPlanError("Send each item with its grams")
            records.append(record)
            grams.append(float(base))
            coefficients.append(
                {
                    name: 0.0 if record is None else _per_gram(record, name)
                    for name in SOLVED_NUTRIENTS
                }
            )
        fit = {
            name: float(target)
            for name, target in goal.items()
            if any(row[name] for row in coefficients)
        }
        factors = _factors(coefficients, grams, fit)
        for (meal_index, item_index), record, base, factor in zip(
            positions, records, grams, factors, strict=True
        ):
            item = solved[meal_index]["items"][item_index]
            if record is None:
                continue  # unknown food or supplement: kept as it was; cannot be accepted
            base_grams = Decimal(str(base))
            new_grams = _round_grams(Decimal(base * factor), base_grams)
            item["grams"] = float(new_grams)
            item["nutrients"] = planning_nutrients(record, float(new_grams))["nutrients"]
        totals = nutrient_totals(
            solved[meal_index]["items"][item_index] for meal_index, item_index in positions
        )
        residuals = {}
        for name, target in goal.items():
            total = totals[name]
            if total["state"] == "missing":
                # S1: no value is not 0, and a percentage of nothing is not shown.
                pct, line = None, residual_missing_line(name, target)
            else:
                amount = Decimal(total["amount"])
                with localcontext(_CALC_CONTEXT):
                    pct = ((amount - target) * 100 / target).quantize(
                        _PCT_STEP, ROUND_HALF_EVEN
                    )
                line = residual_line(name, amount, target, pct)
                if total["state"] == "partial":
                    line += RESIDUAL_PARTIAL_SUFFIX
            residuals[name] = {
                "total": total["amount"],
                "target": _decimal_text(target),
                "pct": None if pct is None else str(pct),
                "state": total["state"],
                "line": line,
            }
            if total["state"] != "known":
                day_codes.add("total_partial")
            elif abs(pct) > RESIDUAL_LIMIT_PCT:
                day_codes.add("residual_over_limit")
                messages.append(RESIDUAL_TEXT.format(line=residuals[name]["line"]))
        energy = totals["energy_kcal"]
        energy_known = Decimal(energy["amount"]) if energy["amount"] is not None else Decimal(0)
        below = floor is not None and energy_known < floor
        if below:
            day_codes.add("below_floor")
        days.append(
            {
                "day": day,
                "energy_total": energy["amount"],
                "energy_state": energy["state"],
                "below_floor": below,
                "residuals": residuals,
                "codes": sorted(day_codes),
            }
        )
        codes |= day_codes
    if "below_floor" in codes:
        messages.append(TEXTS["plan_below_floor"])
    ordered = sorted(codes)
    return {
        "meals": solved,
        "solver": {
            "version": SOLVER_VERSION,
            "factor_bounds": [str(SOLVER_FACTORS[0]), str(SOLVER_FACTORS[1])],
            "weights": dict(SOLVER_WEIGHTS),
            "residual_limit_pct": str(RESIDUAL_LIMIT_PCT),
            "energy_floor": None if floor is None else _json_number(floor),
            "days": days,
            "codes": ordered,
            "acceptable": not ordered,
        },
        "acceptable": not ordered,
        "codes": ordered,
        "messages": messages,
        "filter_notice": PLAN_FILTER_NOTICE,
        **notices,
    }


# --------------------------------------------------------------------------- 5.1 placement


def _clock(value: object, message: str) -> time:
    if type(value) is not str or not _CLOCK.fullmatch(value):
        raise NutritionPlanError(message)
    return time(int(value[:2]), int(value[3:]))


def _instant(day: date, clock: time, zone: ZoneInfo) -> datetime:
    return datetime.combine(day, clock, tzinfo=zone).astimezone(UTC)


def _local(instant: datetime, zone: ZoneInfo) -> datetime:
    return instant.astimezone(zone)


def place_meals(
    *,
    week_start: object,
    profile: Mapping[str, Any],
    routine: Mapping[str, Any] | None,
    training_plan: Mapping[str, Any] | None,
    timezone: ZoneInfo,
) -> list[dict]:
    """Deterministic meal placement for one week (5.1, N-9).

    Slots come from `profile["meal_schedule"]` for each day's `day_type` in `routine`. On a
    planned session with a `start_time`, a slot strictly inside
    `[start - gap_before, end + gap_after]` moves to the nearer edge (the earlier edge on a
    tie). A move never crosses local midnight and never lands on another meal's time; then the
    other edge is tried, and if both fail the meal stays (`not_moved`). Times are computed as
    instants in `timezone`, so a session across a daylight-saving change keeps its real length.
    Completed workouts are not an input: they never move meals.
    """
    week = _week_start(week_start)
    if not isinstance(timezone, ZoneInfo):
        raise NutritionPlanError("Use a valid time zone")
    if not isinstance(profile, Mapping):
        raise NutritionPlanError("Send the nutrition profile as stored")
    schedule = profile.get("meal_schedule") or {}
    if not isinstance(schedule, Mapping) or not set(schedule) <= set(DAY_TYPES):
        raise NutritionPlanError("Send the nutrition profile as stored")
    gap_before = profile.get("training_gap_before_min")
    gap_after = profile.get("training_gap_after_min")
    for gap in (gap_before, gap_after):
        if gap is not None and (type(gap) is not int or gap < 0):
            raise NutritionPlanError("Send the nutrition profile as stored")
    days = []
    for offset in range(7):
        day = week + timedelta(days=offset)
        key = WEEKDAYS[day.weekday()]
        routine_day = routine.get(key) if isinstance(routine, Mapping) else None
        day_type = routine_day.get("day_type") if isinstance(routine_day, Mapping) else None
        session_day = training_plan.get(key) if isinstance(training_plan, Mapping) else None
        days.append(
            _place_day(day, key, day_type, schedule, session_day, gap_before, gap_after, timezone)
        )
    return days


def _place_day(day, key, day_type, schedule, session_day, gap_before, gap_after, zone) -> dict:
    codes: set[str] = set()
    session = None
    if isinstance(session_day, Mapping) and session_day.get("type") not in {None, "rest"}:
        minutes = session_day.get("minutes")
        if type(minutes) is not int or minutes < 1:
            raise NutritionPlanError("Send the training plan as stored")
        start = session_day.get("start_time")
        if start is not None:
            _clock(start, "Send the training plan as stored")
        session = {"type": session_day.get("type"), "minutes": minutes, "start_time": start}
    if day_type not in DAY_TYPES:
        codes.add("no_routine")
        return _day_payload(day, key, None, session, None, [], codes)
    slots = schedule.get(day_type) or []
    if not isinstance(slots, list):
        raise NutritionPlanError("Send the nutrition profile as stored")
    meals = []
    for slot in slots:
        if not isinstance(slot, Mapping) or slot.get("slot") not in SLOT_KEYS:
            raise NutritionPlanError("Send the nutrition profile as stored")
        clock = _clock(slot.get("time"), "Send the nutrition profile as stored")
        meals.append(
            {
                "slot": slot["slot"],
                "scheduled_local": clock.strftime("%H:%M"),
                "start_local": clock.strftime("%H:%M"),
                "timing_basis": "schedule",
                "not_moved": False,
                "_instant": _instant(day, clock, zone),
            }
        )
    meals.sort(key=lambda meal: (meal["_instant"], SLOT_KEYS.index(meal["slot"])))
    window = None
    if session is not None and session["start_time"] is None:
        codes.add("no_start_time")
    elif session is not None and (gap_before is None or gap_after is None):
        codes.add("no_spacing_setting")
    elif session is not None:
        start = _instant(day, _clock(session["start_time"], "start"), zone)
        low = start - timedelta(minutes=gap_before)
        high = start + timedelta(minutes=session["minutes"] + gap_after)
        window = (low, high)
        inside = [meal for meal in meals if low < meal["_instant"] < high]
        inside_ids = {id(meal) for meal in inside}
        taken = {meal["start_local"] for meal in meals if id(meal) not in inside_ids}
        for meal in inside:
            edges = sorted(
                (low, high), key=lambda edge: (abs(edge - meal["_instant"]), edge)
            )
            placed = False
            for edge in edges:
                local = _local(edge, zone)
                text = local.strftime("%H:%M")
                if local.date() != day or text in taken:
                    continue
                meal.update(
                    start_local=text, timing_basis="moved_for_training", _instant=edge
                )
                placed = True
                break
            if not placed:
                meal["not_moved"] = True
                codes.add("not_moved")
            taken.add(meal["start_local"])
        meals.sort(key=lambda meal: (meal["_instant"], SLOT_KEYS.index(meal["slot"])))
    for meal in meals:
        del meal["_instant"]
    return _day_payload(day, key, day_type, session, window, meals, codes, zone)


def _day_payload(day, key, day_type, session, window, meals, codes, zone=None) -> dict:
    ordered = [code for code in PLACEMENT_CODES if code in codes]
    return {
        "day": day.isoformat(),
        "weekday": key,
        "day_type": day_type,
        "session": session,
        "window": None
        if window is None
        else {
            "start": _local(window[0], zone).isoformat(),
            "end": _local(window[1], zone).isoformat(),
            "label": TEXTS["spacing_setting"],
        },
        "meals": meals,
        "codes": ordered,
        "messages": [TEXTS[code] for code in ordered if code in TEXTS],
    }
