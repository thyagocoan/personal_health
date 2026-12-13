"""Named unit rules and plotting ranges for Apple Health vitals (HEALTH_RECORD_EXTENSIONS.md 4.2).

Pure and read-only. Stored rows never change: these rules run when a reading is shown, so a
corrected rule changes the display without a migration.

Each family maps received metric names to one canonical unit. A spelling alias has factor 1.
A conversion is a named rule with an exact factor. A unit outside the table is never converted,
never plotted and never averaged: it gets ``state: "unit_not_recognised"`` with the value and
unit as received. A plotting range is a fixed drawing range for a data-quality state; it is
never a reference range or a clinical flag.

``RULES_VERSION`` and ``PLOTTING_RANGES`` are constants. Changing them needs a code change, a
test and a note in the design document.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from types import MappingProxyType

from .health_overview import WEIGHT

RULES_VERSION = 1

OK = "ok"
ZERO = "zero"
OUTSIDE_PLOTTED_RANGE = "outside_plotted_range"
UNIT_NOT_RECOGNISED = "unit_not_recognised"
# Blood pressure only (V-2): systolic not above diastolic. Kept as received and never drawn.
PAIR_REVERSED = "pair_reversed"
STATES = (OK, ZERO, OUTSIDE_PLOTTED_RANGE, PAIR_REVERSED, UNIT_NOT_RECOGNISED)

# How one day's value is formed (design 4.2, "Daily value").
LAST = "last"
MEAN = "mean"
EVERY = "every"
PER_WAKE_DAY = "per_wake_day"

# The received spellings of a calorie unit differ only by case, so they are not case-folded,
# as in ``health_overview._CALORIE_SPELLINGS``. No vitals family accepts either.
_CALORIE_SPELLINGS = MappingProxyType({"cal": "cal", "Cal": "kcal"})

# Lower and upper drawing bounds, inclusive, in the canonical unit.
PLOTTING_RANGES = MappingProxyType(
    {
        "resting_heart_rate": (20.0, 250.0),
        "hrv_sdnn": (1.0, 500.0),
        "vo2_max": (5.0, 100.0),
        "respiratory_rate": (3.0, 80.0),
        "body_mass": (2.0, 500.0),
        "body_fat": (1.0, 75.0),
        "blood_pressure_systolic": (40.0, 300.0),
        "blood_pressure_diastolic": (20.0, 200.0),
        "sleep_stage": (0.0, 24.0),
    }
)

SLEEP_STAGES = ("core", "deep", "rem", "awake", "asleep", "in_bed")
BLOOD_PRESSURE_PARTS = ("systolic", "diastolic")


@dataclass(frozen=True)
class Conversion:
    """A named conversion: received unit keys and the exact factor to the canonical unit."""

    name: str
    units: frozenset[str]
    factor: float


@dataclass(frozen=True)
class Family:
    name: str
    received_names: frozenset[str]
    canonical_unit: str
    aliases: frozenset[str]
    conversions: tuple[Conversion, ...]
    daily_value: str


def _family(name, received, canonical, aliases, conversions=(), daily=LAST) -> Family:
    return Family(
        name=name,
        received_names=frozenset(received),
        canonical_unit=canonical,
        aliases=frozenset(aliases),
        conversions=tuple(
            Conversion(rule, frozenset(units), factor) for rule, units, factor in conversions
        ),
        daily_value=daily,
    )


FAMILIES = MappingProxyType(
    {
        family.name: family
        for family in (
            _family(
                "resting_heart_rate",
                {"resting_heart_rate"},
                "count/min",
                {"count/min", "bpm", "beats/min"},
            ),
            _family(
                "hrv_sdnn",
                {"heart_rate_variability", "heart_rate_variability_sdnn", "hrv", "hrv_sdnn"},
                "ms",
                {"ms"},
                [("s_to_ms", {"s"}, 1000.0)],
            ),
            _family(
                "vo2_max",
                {"vo2_max"},
                "mL/(kg·min)",
                {
                    "ml/(kg·min)",
                    "ml/(kg*min)",
                    "ml/kg/min",
                    "ml/min·kg",
                    "ml/(min·kg)",
                    "ml/kg·min",
                },
            ),
            _family(
                "respiratory_rate",
                {"respiratory_rate"},
                "count/min",
                {"count/min", "breaths/min"},
                daily=MEAN,
            ),
            _family(
                "body_mass",
                WEIGHT,
                "kg",
                {"kg"},
                [("g_to_kg", {"g"}, 0.001), ("lb_to_kg", {"lb", "lbs"}, 0.45359237)],
            ),
            # No conversion for a 0-1 fraction labelled "%" (OD6): such readings stay visibly
            # outside the plotted range until a named rule is added from the owner's evidence.
            _family("body_fat", {"body_fat_percentage", "body_fat"}, "%", {"%"}),
            _family(
                "blood_pressure",
                {"blood_pressure_systolic", "blood_pressure_diastolic"},
                "mmHg",
                {"mmhg", "mm[hg]"},
                [("kpa_to_mmhg", {"kpa"}, 7.50061683)],
                daily=EVERY,
            ),
            _family(
                "sleep_stage",
                {f"sleep_stage_{stage}" for stage in SLEEP_STAGES},
                "hr",
                {"hr", "h", "hours"},
                [("min_to_hr", {"min"}, 1 / 60), ("s_to_hr", {"s"}, 1 / 3600)],
                daily=PER_WAKE_DAY,
            ),
        )
    }
)

_FAMILY_FOR_NAME = MappingProxyType(
    {name: family.name for family in FAMILIES.values() for name in family.received_names}
)


def family_for_name(name: object) -> str | None:
    """The family of a received metric name, or None when no family claims it."""
    if not isinstance(name, str):
        return None
    return _FAMILY_FOR_NAME.get(name.strip().casefold())


def unit_key(unit: object) -> str | None:
    """A received unit label as matched against the table: ``strip()`` plus ``casefold()``.

    ``cal`` and ``Cal`` keep their case-sensitive meaning (calorie and kilocalorie).
    """
    if not isinstance(unit, str):
        return None
    unit = unit.strip()
    key = unit.casefold()
    if key == "cal":
        return _CALORIE_SPELLINGS.get(unit)
    return key or None


def unit_rule(family: str, unit: object) -> str | None:
    """``"alias"``, the name of a conversion, or None when the unit is not recognised."""
    rules = _family_or_error(family)
    key = unit_key(unit)
    if key is None:
        return None
    if key in rules.aliases:
        return "alias"
    for conversion in rules.conversions:
        if key in conversion.units:
            return conversion.name
    return None


def plotting_range(family: str, part: str | None = None) -> tuple[float, float]:
    """The inclusive drawing range of a family, or of one blood pressure part."""
    _family_or_error(family)
    if family == "blood_pressure":
        if part not in BLOOD_PRESSURE_PARTS:
            raise ValueError("Blood pressure needs a part: systolic or diastolic.")
        return PLOTTING_RANGES[f"blood_pressure_{part}"]
    if part is not None:
        raise ValueError("Only blood pressure has parts.")
    return PLOTTING_RANGES[family]


def classify(family: str, value: object, unit: object, *, part: str | None = None) -> dict:
    """One reading under the rules.

    Returns ``{"value", "unit", "state", "canonical_value", "canonical_unit", "converted_by"}``.
    ``value`` and ``unit`` are as received. ``canonical_value`` is None only when the unit is
    not recognised. ``converted_by`` names the conversion, or is None for an alias.
    """
    rules = _family_or_error(family)
    low, high = plotting_range(family, part)
    number = _number(value)
    rule = unit_rule(family, unit)
    reading = {
        "value": number,
        "unit": unit,
        "state": UNIT_NOT_RECOGNISED,
        "canonical_value": None,
        "canonical_unit": rules.canonical_unit,
        "converted_by": None,
    }
    if rule is None:
        return reading
    canonical = number
    if rule != "alias":
        factor = next(item.factor for item in rules.conversions if item.name == rule)
        canonical = number * factor
        reading["converted_by"] = rule
    reading["canonical_value"] = canonical
    reading["state"] = _state(canonical, low, high)
    return reading


def classify_blood_pressure(systolic: object, diastolic: object, unit: object) -> dict:
    """A systolic and diastolic pair (design 4.2, V-2).

    A pair whose systolic is not above its diastolic is ``pair_reversed``: both readings keep
    their values as received, and neither is drawn. That state takes precedence over
    ``outside_plotted_range`` and ``zero``, whose text would misdescribe the reading. A pair
    with an unrecognised unit stays ``unit_not_recognised``, because it cannot be compared.
    """
    pair = {
        "systolic": classify("blood_pressure", systolic, unit, part="systolic"),
        "diastolic": classify("blood_pressure", diastolic, unit, part="diastolic"),
    }
    upper, lower = pair["systolic"], pair["diastolic"]
    if (
        upper["state"] != UNIT_NOT_RECOGNISED
        and upper["canonical_value"] <= lower["canonical_value"]
    ):
        upper["state"] = lower["state"] = PAIR_REVERSED
    return pair


def _state(canonical: float, low: float, high: float) -> str:
    if canonical == 0:
        return ZERO
    if canonical < low or canonical > high:
        return OUTSIDE_PLOTTED_RANGE
    return OK


def _number(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise TypeError("A reading needs a numeric value.")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("A reading needs a finite value.")
    return number


def _family_or_error(family: str) -> Family:
    try:
        return FAMILIES[family]
    except (KeyError, TypeError):
        raise ValueError("Unknown metric family.") from None
