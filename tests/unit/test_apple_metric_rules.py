"""Named unit rules and plotting ranges (HEALTH_RECORD_EXTENSIONS.md 4.2, task EXT-03).

Synthetic values only. Each alias and named conversion is tested, as are unknown units, zero,
range edges, ``Cal`` versus ``cal``, blood pressure order and body fat sent as a fraction.
"""

from __future__ import annotations

import math

import pytest

from api import apple_metric_rules as rules
from api.health_overview import WEIGHT

# The design table, restated so a change to the module has to change this test as well.
TABLE = {
    "resting_heart_rate": {
        "names": {"resting_heart_rate"},
        "canonical": "count/min",
        "aliases": {"count/min", "bpm", "beats/min"},
        "conversions": {},
        "range": (20, 250),
        "daily": "last",
    },
    "hrv_sdnn": {
        "names": {"heart_rate_variability", "heart_rate_variability_sdnn", "hrv", "hrv_sdnn"},
        "canonical": "ms",
        "aliases": {"ms"},
        "conversions": {"s_to_ms": ({"s"}, 1000)},
        "range": (1, 500),
        "daily": "last",
    },
    "vo2_max": {
        "names": {"vo2_max"},
        "canonical": "mL/(kg·min)",
        "aliases": {
            "ml/(kg·min)",
            "ml/(kg*min)",
            "ml/kg/min",
            "ml/min·kg",
            "ml/(min·kg)",
            "ml/kg·min",
        },
        "conversions": {},
        "range": (5, 100),
        "daily": "last",
    },
    "respiratory_rate": {
        "names": {"respiratory_rate"},
        "canonical": "count/min",
        "aliases": {"count/min", "breaths/min"},
        "conversions": {},
        "range": (3, 80),
        "daily": "mean",
    },
    "body_mass": {
        "names": set(WEIGHT),
        "canonical": "kg",
        "aliases": {"kg"},
        "conversions": {"g_to_kg": ({"g"}, 0.001), "lb_to_kg": ({"lb", "lbs"}, 0.45359237)},
        "range": (2, 500),
        "daily": "last",
    },
    "body_fat": {
        "names": {"body_fat_percentage", "body_fat"},
        "canonical": "%",
        "aliases": {"%"},
        "conversions": {},
        "range": (1, 75),
        "daily": "last",
    },
    "blood_pressure": {
        "names": {"blood_pressure_systolic", "blood_pressure_diastolic"},
        "canonical": "mmHg",
        "aliases": {"mmhg", "mm[hg]"},
        "conversions": {"kpa_to_mmhg": ({"kpa"}, 7.50061683)},
        "range": None,
        "daily": "every",
    },
    "sleep_stage": {
        "names": {
            "sleep_stage_core",
            "sleep_stage_deep",
            "sleep_stage_rem",
            "sleep_stage_awake",
            "sleep_stage_asleep",
            "sleep_stage_in_bed",
        },
        "canonical": "hr",
        "aliases": {"hr", "h", "hours"},
        "conversions": {"min_to_hr": ({"min"}, 1 / 60), "s_to_hr": ({"s"}, 1 / 3600)},
        "range": (0, 24),
        "daily": "per_wake_day",
    },
}
SINGLE = [name for name, row in TABLE.items() if row["range"] is not None]


def test_rules_version_states_and_families_match_the_design():
    assert rules.RULES_VERSION == 1
    assert rules.STATES == (
        "ok",
        "zero",
        "outside_plotted_range",
        "pair_reversed",
        "unit_not_recognised",
    )
    assert set(rules.FAMILIES) == set(TABLE)
    for name, row in TABLE.items():
        family = rules.FAMILIES[name]
        assert family.received_names == row["names"], name
        assert family.canonical_unit == row["canonical"], name
        assert family.aliases == row["aliases"], name
        assert family.daily_value == row["daily"], name
        conversions = {item.name: (set(item.units), item.factor) for item in family.conversions}
        assert conversions == row["conversions"], name


def test_plotting_ranges_are_the_documented_constants():
    assert dict(rules.PLOTTING_RANGES) == {
        "resting_heart_rate": (20, 250),
        "hrv_sdnn": (1, 500),
        "vo2_max": (5, 100),
        "respiratory_rate": (3, 80),
        "body_mass": (2, 500),
        "body_fat": (1, 75),
        "blood_pressure_systolic": (40, 300),
        "blood_pressure_diastolic": (20, 200),
        "sleep_stage": (0, 24),
    }
    with pytest.raises(TypeError):
        rules.PLOTTING_RANGES["body_fat"] = (0, 100)  # read-only constant
    assert rules.plotting_range("blood_pressure", "systolic") == (40, 300)
    assert rules.plotting_range("blood_pressure", "diastolic") == (20, 200)
    with pytest.raises(ValueError):
        rules.plotting_range("blood_pressure")
    with pytest.raises(ValueError):
        rules.plotting_range("vo2_max", "systolic")


@pytest.mark.parametrize("family", SINGLE)
def test_every_alias_keeps_the_value_and_is_matched_after_strip_and_casefold(family):
    low, high = TABLE[family]["range"]
    value = (low + high) / 2
    for alias in TABLE[family]["aliases"]:
        for spelling in (alias, alias.upper(), f"  {alias} "):
            reading = rules.classify(family, value, spelling)
            assert reading["state"] == "ok", (family, spelling)
            assert reading["canonical_value"] == value
            assert reading["converted_by"] is None
            assert reading["unit"] == spelling and reading["value"] == value
            assert reading["canonical_unit"] == TABLE[family]["canonical"]
            assert rules.unit_rule(family, spelling) == "alias"


def test_vo2_max_canonical_spelling_matches_its_own_alias():
    reading = rules.classify("vo2_max", 42.5, "mL/(kg·min)")
    assert reading["state"] == "ok" and reading["canonical_value"] == 42.5


@pytest.mark.parametrize(
    ("family", "value", "unit", "rule", "expected"),
    [
        ("hrv_sdnn", 0.045, "s", "s_to_ms", 45.0),
        ("body_mass", 72500, "g", "g_to_kg", 72.5),
        ("body_mass", 160, "lb", "lb_to_kg", 72.5747792),
        ("body_mass", 160, "LBS", "lb_to_kg", 72.5747792),
        ("sleep_stage", 90, "min", "min_to_hr", 1.5),
        ("sleep_stage", 5400, "s", "s_to_hr", 1.5),
    ],
)
def test_every_named_conversion_uses_its_exact_factor(family, value, unit, rule, expected):
    reading = rules.classify(family, value, unit)
    assert reading["converted_by"] == rule
    assert math.isclose(reading["canonical_value"], expected, rel_tol=1e-12)
    assert reading["state"] == "ok"
    assert reading["value"] == value and reading["unit"] == unit
    assert rules.unit_rule(family, unit) == rule


def test_kpa_converts_both_blood_pressure_parts():
    pair = rules.classify_blood_pressure(16, 10, "kPa")
    assert pair["systolic"]["converted_by"] == "kpa_to_mmhg"
    assert math.isclose(pair["systolic"]["canonical_value"], 16 * 7.50061683, rel_tol=1e-12)
    assert math.isclose(pair["diastolic"]["canonical_value"], 75.0061683, rel_tol=1e-12)
    assert pair["systolic"]["state"] == pair["diastolic"]["state"] == "ok"


@pytest.mark.parametrize("family", list(TABLE))
@pytest.mark.parametrize("unit", ["mg/dL", "lb ", "kcal", "", "   ", None, 7, "°C"])
def test_an_unknown_unit_is_never_converted(family, unit):
    if family == "body_mass" and isinstance(unit, str) and unit.strip() == "lb":
        unit = "stone"
    part = "systolic" if family == "blood_pressure" else None
    reading = rules.classify(family, 12, unit, part=part)
    assert reading["state"] == "unit_not_recognised"
    assert reading["canonical_value"] is None and reading["converted_by"] is None
    assert reading["value"] == 12 and reading["unit"] == unit
    assert rules.unit_rule(family, unit) is None


def test_units_from_another_family_are_not_borrowed():
    assert rules.classify("resting_heart_rate", 60, "ms")["state"] == "unit_not_recognised"
    assert rules.classify("hrv_sdnn", 60, "bpm")["state"] == "unit_not_recognised"
    assert rules.classify("body_fat", 18, "kg")["state"] == "unit_not_recognised"
    # Minutes and hours are sleep units only.
    assert rules.classify("hrv_sdnn", 1, "min")["state"] == "unit_not_recognised"
    assert rules.classify("respiratory_rate", 15, "count")["state"] == "unit_not_recognised"


def test_cal_and_capital_cal_keep_their_meaning_and_neither_is_a_vitals_unit():
    assert rules.unit_key("cal") == "cal"
    assert rules.unit_key("Cal") == "kcal"
    assert rules.unit_key(" Cal ") == "kcal"
    assert rules.unit_key("CAL") is None
    assert rules.unit_key("KG") == "kg"
    for family in TABLE:
        part = "systolic" if family == "blood_pressure" else None
        for unit in ("cal", "Cal", "CAL"):
            reading = rules.classify(family, 10, unit, part=part)
            assert reading["state"] == "unit_not_recognised", (family, unit)


@pytest.mark.parametrize("family", SINGLE)
def test_range_edges_are_inside_and_just_beyond_is_outside(family):
    low, high = TABLE[family]["range"]
    unit = min(TABLE[family]["aliases"])
    if low > 0:
        assert rules.classify(family, low, unit)["state"] == "ok"
        assert rules.classify(family, low - 0.01, unit)["state"] == "outside_plotted_range"
    assert rules.classify(family, high, unit)["state"] == "ok"
    beyond = rules.classify(family, high + 0.01, unit)
    assert beyond["state"] == "outside_plotted_range"
    assert beyond["canonical_value"] == high + 0.01  # the value is kept, never clipped


@pytest.mark.parametrize("family", SINGLE)
def test_zero_is_its_own_state_and_keeps_the_value(family):
    unit = min(TABLE[family]["aliases"])
    for value in (0, 0.0, -0.0):
        reading = rules.classify(family, value, unit)
        assert reading["state"] == "zero", family
        assert reading["canonical_value"] == 0


def test_negative_and_converted_values_are_ranged_after_conversion():
    assert rules.classify("respiratory_rate", -4, "count/min")["state"] == "outside_plotted_range"
    # 0.0005 s is 0.5 ms, below the 1 ms edge; 0.001 s is exactly the edge.
    assert rules.classify("hrv_sdnn", 0.0005, "s")["state"] == "outside_plotted_range"
    assert rules.classify("hrv_sdnn", 0.001, "s")["state"] == "ok"
    assert rules.classify("sleep_stage", 1500, "min")["state"] == "outside_plotted_range"
    assert rules.classify("body_mass", 1500, "g")["state"] == "outside_plotted_range"
    assert rules.classify("sleep_stage", 0, "min")["state"] == "zero"


def test_blood_pressure_part_ranges_and_order():
    ok = rules.classify_blood_pressure(128, 82, "mmHg")
    assert ok["systolic"]["state"] == ok["diastolic"]["state"] == "ok"
    assert ok["systolic"]["canonical_unit"] == "mmHg"
    edges = rules.classify_blood_pressure(300, 20, "mm[Hg]")
    assert edges["systolic"]["state"] == edges["diastolic"]["state"] == "ok"
    beyond = rules.classify_blood_pressure(301, 19, "mmhg")
    assert beyond["systolic"]["state"] == beyond["diastolic"]["state"] == "outside_plotted_range"
    unknown = rules.classify_blood_pressure(82, 128, "cmH2O")
    # An unrecognised unit cannot be compared, so the pair is not called reversed.
    assert {unknown[part]["state"] for part in ("systolic", "diastolic")} == {"unit_not_recognised"}
    unknown = rules.classify_blood_pressure(128, 82, "cmH2O")
    assert {unknown[part]["state"] for part in ("systolic", "diastolic")} == {"unit_not_recognised"}
    with pytest.raises(ValueError):
        rules.classify("blood_pressure", 120, "mmHg")


@pytest.mark.parametrize(
    ("systolic", "diastolic", "unit"),
    [
        (82, 128, "mmHg"),  # reversed, both parts inside their ranges
        (90, 90, "mmHg"),  # equal is "not above"
        (150, 190, "mmHg"),  # diastolic alone is inside 20-200
        (35, 210, "mmHg"),  # both parts outside their ranges: still pair_reversed (V-2)
        (10, 250, "mmHg"),
        (0, 70, "mmHg"),  # a zero part does not hide the reversal
        (0, 0, "mmHg"),
        (8, 12, "kPa"),  # compared after conversion
    ],
)
def test_a_reversed_pair_is_pair_reversed_and_keeps_the_values_as_received(
    systolic, diastolic, unit
):
    """V-2: precedence over outside_plotted_range (and zero); values never swapped."""
    pair = rules.classify_blood_pressure(systolic, diastolic, unit)
    assert pair["systolic"]["state"] == pair["diastolic"]["state"] == "pair_reversed"
    assert pair["systolic"]["value"] == systolic and pair["diastolic"]["value"] == diastolic
    assert pair["systolic"]["unit"] == pair["diastolic"]["unit"] == unit
    assert pair["systolic"]["canonical_value"] is not None


def test_pair_order_is_compared_on_canonical_values_and_only_for_pairs():
    # 16/10 kPa is 120/75 mmHg: in order.
    pair = rules.classify_blood_pressure(16, 10, "kPa")
    assert pair["systolic"]["state"] == pair["diastolic"]["state"] == "ok"
    # One part out of range in an ordered pair keeps outside_plotted_range on that part only.
    pair = rules.classify_blood_pressure(310, 82, "mmHg")
    assert pair["systolic"]["state"] == "outside_plotted_range"
    assert pair["diastolic"]["state"] == "ok"
    # classify() alone never produces pair_reversed: it sees one part.
    assert rules.classify("blood_pressure", 60, "mmHg", part="systolic")["state"] == "ok"


def test_body_fat_sent_as_a_fraction_stays_visibly_outside_the_plotted_range():
    """OD6: no silent rescaling. 0.184 with "%" is kept as 0.184 and drawn as outside."""
    for value in (0.184, 0.25, 0.99):
        reading = rules.classify("body_fat", value, "%")
        assert reading["state"] == "outside_plotted_range"
        assert reading["canonical_value"] == value and reading["converted_by"] is None
    assert rules.classify("body_fat", 18.4, "%")["state"] == "ok"
    assert all(
        item.name != "fraction_to_percent" for item in rules.FAMILIES["body_fat"].conversions
    )


def test_family_lookup_by_received_name():
    for family, row in TABLE.items():
        for name in row["names"]:
            assert rules.family_for_name(name) == family
            assert rules.family_for_name(f" {name.upper()} ") == family
    assert rules.family_for_name("heart_rate") is None
    assert rules.family_for_name("sleep_total") is None
    assert rules.family_for_name("blood_pressure") is None
    assert rules.family_for_name(None) is None


@pytest.mark.parametrize("value", [True, "72", None])
def test_a_non_numeric_value_is_refused(value):
    with pytest.raises(TypeError):
        rules.classify("body_mass", value, "kg")


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -float("inf")])
def test_a_non_finite_value_is_refused(value):
    with pytest.raises(ValueError):
        rules.classify("body_mass", value, "kg")


def test_an_unknown_family_is_refused():
    for family in ("heart_rate", "", None, "BODY_MASS"):
        with pytest.raises(ValueError):
            rules.classify(family, 70, "kg")
