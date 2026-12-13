"""Apple Health vitals history: one pure projection for both backends (EXT-05).

HEALTH_RECORD_EXTENSIONS.md 4.4. The stores narrow their rows and pass them here; the
projection rules live only in this module (ADR-015 decision 4). Nothing here reads a store,
writes anything or sends data anywhere.

* ``metric_history_payload`` builds the ``metric_history`` contract payload for one family.
* ``metric_units_payload`` builds the Units diagnostics: names, unit labels and counts only.
* ``derived_vitals`` rebuilds blood-pressure and sleep-stage records from one archived
  original with the parser's own code, for the vitals backfill (4.5).

Rules (4.2): a unit outside the table is never converted, plotted or averaged. ``null`` is
"not recorded" and never 0. A reversed blood-pressure pair is ``pair_reversed`` and is listed,
not drawn. Plotting ranges are drawing limits, never reference ranges.

Choices made where the design is silent (recorded in the EXT-05 handoff):

* A daily ``"last"`` value is the reading with the newest start that day, whatever its state;
  on equal starts the later arrival wins. Its ``value`` is the canonical value, or None when
  the unit is not recognised.
* A daily ``"mean"`` averages the day's ``ok`` readings. A day without one falls back to its
  newest reading, with ``aggregate: "last"``.
* ``point.readings`` counts the readings the value comes from; ``point.excluded`` counts the
  day's other readings that are not ``ok``, by state.
* Readings carry the value and unit as received plus ``canonical_value`` (rounded to 3 places).
* Blood pressure has no daily aggregate, so its ``days[].point`` is always None; every reading
  is listed in ``readings``.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Iterable
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from . import apple_metric_rules as rules
from .apple_full_export import SUMMARY_SLEEP_STAGES, _metric_records
from .health_overview import (
    _SLEEP_MARGIN,
    ASLEEP,
    SLEEP_SESSION_GAP,
    HealthOverview,
    instant,
)

SCHEMA_VERSION = 1
MAX_DAYS = 366
MAX_UNRECOGNISED_UNITS = 10
#: Not-``ok`` states, in the order of the design's ``excluded`` example.
EXCLUDED_STATES = (
    rules.UNIT_NOT_RECOGNISED,
    rules.OUTSIDE_PLOTTED_RANGE,
    rules.PAIR_REVERSED,
    rules.ZERO,
)
#: Hours keys of a sleep-stage point, and the stored segment stage each one reads.
SEGMENT_STAGES = {
    "awake": "awake",
    "rem": "rem",
    "core": "core",
    "deep": "deep",
    "asleep_unspecified": "asleep",
}
#: The same keys from the daily summary's derived ``sleep_stage_*`` names.
SUMMARY_STAGES = {
    "sleep_stage_awake": "awake",
    "sleep_stage_rem": "rem",
    "sleep_stage_core": "core",
    "sleep_stage_deep": "deep",
    "sleep_stage_asleep": "asleep_unspecified",
}
SUMMARY_IN_BED = "sleep_stage_in_bed"
#: Families the vitals backfill derives (4.5).
DERIVED_FAMILIES = ("blood_pressure", "sleep_stage")
#: Archived metric groups the vitals backfill reads (4.5).
BACKFILL_NAMES = ("blood_pressure", "sleep_analysis")
_SUMMARY_STAGE_KEYS = tuple(key for key, _ in SUMMARY_SLEEP_STAGES)
_DIGITS = 3
_UTC = ZoneInfo("UTC")


def validate_window(family: object, zone: object, first: object, last: object) -> None:
    """ValueError for an unknown family or a bad window (at most ``MAX_DAYS`` days)."""
    if not isinstance(family, str) or family not in rules.FAMILIES:
        raise ValueError("Unknown metric family.")
    valid = (
        isinstance(zone, ZoneInfo)
        and type(first) is date
        and type(last) is date
        and first <= last
        and first.year > 1
        and last.year < 9999
    )
    if not valid:
        raise ValueError("Invalid history window.")
    if (last - first).days + 1 > MAX_DAYS:
        raise ValueError(f"The history window is longer than {MAX_DAYS} days.")


def wanted(family: str, row: dict) -> bool:
    """Whether a stored row can contribute to ``family``'s history. Cheap; for narrowing."""
    if row.get("provider") != "apple":
        return False
    kind = row.get("kind")
    if family == "sleep_stage":
        if kind == "sleep":
            return True
        return kind == "metric" and (
            row.get("name") == "sleep_total" or rules.family_for_name(row.get("name")) == family
        )
    return kind == "metric" and rules.family_for_name(row.get("name")) == family


def metric_history_payload(
    rows: Iterable[tuple[int, dict]], family: str, zone: ZoneInfo, first: date, last: date
) -> dict:
    """The ``metric_history`` payload from stored rows ``(arrival order, row)``.

    Rows of other families and providers are ignored, so a store may pass more than it needs.
    """
    validate_window(family, zone, first, last)
    selected = [(order, row) for order, row in rows if wanted(family, row)]
    payload = {
        "schema_version": SCHEMA_VERSION,
        "family": family,
        "zone": str(zone),
        "first": first.isoformat(),
        "last": last.isoformat(),
        "rules_version": rules.RULES_VERSION,
        "canonical_unit": rules.FAMILIES[family].canonical_unit,
        "plotting_range": _plotting_range(family),
    }
    if family == "sleep_stage":
        payload.update(_sleep_history(selected, zone, first, last))
    elif family == "blood_pressure":
        payload.update(_blood_pressure_history(selected, zone, first, last))
    else:
        payload.update(_single_history(selected, family, zone, first, last))
    return payload


def metric_units_payload(rows: Iterable[dict]) -> dict:
    """Units diagnostics (4.4): per family, received names and unit labels with counts and
    states, and the names of other metrics. Names, unit labels and counts only."""
    names: dict[str, Counter] = {family: Counter() for family in rules.FAMILIES}
    units: dict[str, Counter] = {family: Counter() for family in rules.FAMILIES}
    states: dict[str, Counter] = {family: Counter() for family in rules.FAMILIES}
    outside: Counter = Counter()
    pressure = []
    for order, row in enumerate(rows):
        if row.get("provider") != "apple" or row.get("kind") != "metric":
            continue
        name = row.get("name")
        if not isinstance(name, str):
            continue
        family = rules.family_for_name(name)
        if family is None:
            outside[name] += 1
            continue
        names[family][name] += 1
        unit = row.get("unit")
        units[family][unit if isinstance(unit, str) else ""] += 1
        if family == "blood_pressure":
            pressure.append((order, row))
            continue
        reading = _classified(family, row)
        if reading is not None:
            states[family][reading["state"]] += 1
    for reading in _pressure_readings(pressure, None):
        for part in rules.BLOOD_PRESSURE_PARTS:
            if reading[part] is not None:
                states["blood_pressure"][reading[part]["state"]] += 1
    return {
        "families": [
            {
                "family": family,
                "received_names": dict(sorted(names[family].items())),
                "units": {
                    label: {"count": count, "rule": _unit_rule(family, label)}
                    for label, count in sorted(units[family].items())
                },
                "states": {state: states[family][state] for state in rules.STATES},
            }
            for family in rules.FAMILIES
        ],
        "names_outside_families": dict(sorted(outside.items())),
    }


def derived_vitals(archived: object) -> list[dict] | None:
    """Blood-pressure and sleep-stage records rebuilt from one archived metrics original.

    ``archived`` is the stored archive payload (``kind: apple_detail``). None when the original
    is not a ``blood_pressure`` sample or a ``sleep_analysis`` daily summary (segments were
    already projected on upload), or a summary without stage hours. An empty list when nothing
    can be derived from it. The records come from the parser's own ``_metric_records``, so
    they have the identity an upload would give them and the store's normal dedupe applies
    (4.3, 4.5).
    """
    if not isinstance(archived, dict) or archived.get("section") != "metrics":
        return None
    detail = archived.get("detail")
    if not isinstance(detail, dict) or "sample" not in detail:
        return None
    descriptor = detail.get("metric")
    sample = detail["sample"]
    if not isinstance(descriptor, dict) or not isinstance(sample, dict):
        return None
    name = descriptor.get("name")
    if name not in BACKFILL_NAMES:
        return None
    if name == "sleep_analysis" and (
        "totalSleep" not in sample or not any(key in sample for key in _SUMMARY_STAGE_KEYS)
    ):
        return None
    group = {"name": name, "data": [sample]}
    if "units" in descriptor:
        group["units"] = descriptor["units"]
    try:
        records = _metric_records(group)
    except (ValueError, OverflowError, RecursionError):
        return []
    return [
        record
        for record in records
        if record.get("kind") == "metric"
        and rules.family_for_name(record.get("name")) in DERIVED_FAMILIES
    ]


# --------------------------------------------------------------------------- helpers


def _plotting_range(family: str):
    if family == "blood_pressure":
        return {
            part: list(rules.plotting_range(family, part)) for part in rules.BLOOD_PRESSURE_PARTS
        }
    return list(rules.plotting_range(family))


def _unit_rule(family: str, label: str) -> str | None:
    return rules.unit_rule(family, label) if label else None


def _round(value: float | None) -> float | None:
    if value is None:
        return None
    rounded = round(value, _DIGITS)
    return 0.0 if rounded == 0 else rounded  # never "-0.0"


def _classified(family: str, row: dict, part: str | None = None) -> dict | None:
    """The rules' reading for a stored row, or None for a row without a usable number."""
    value = row.get("value")
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        return None
    try:
        return rules.classify(family, value, row.get("unit"), part=part)
    except (TypeError, ValueError):
        return None


def _excluded() -> dict:
    return dict.fromkeys(EXCLUDED_STATES, 0)


def _local_day(row: dict, zone: ZoneInfo) -> tuple[datetime, date] | None:
    try:
        start = instant(row["start"])
    except (KeyError, TypeError, ValueError):
        return None
    return start, start.astimezone(zone).date()


class _Units:
    """Unit labels not recognised, as received, at most ``MAX_UNRECOGNISED_UNITS``."""

    def __init__(self):
        self.labels: list[str] = []

    def add(self, unit: object) -> None:
        label = unit if isinstance(unit, str) else ""
        if label not in self.labels and len(self.labels) < MAX_UNRECOGNISED_UNITS:
            self.labels.append(label)


def _reading(row: dict, at: datetime, zone: ZoneInfo, reading: dict) -> dict:
    return {
        "at": at.astimezone(zone).isoformat(),
        "value": row["value"],
        "canonical_value": _round(reading["canonical_value"]),
        "state": reading["state"],
        "unit": row.get("unit"),
        "converted_by": reading["converted_by"],
        "source": row.get("source"),
    }


def _single_history(selected, family: str, zone: ZoneInfo, first: date, last: date) -> dict:
    aggregate = rules.FAMILIES[family].daily_value
    by_day: dict[date, list] = {}
    excluded = _excluded()
    unknown = _Units()
    for order, row in selected:
        located = _local_day(row, zone)
        reading = _classified(family, row) if located else None
        if reading is None:
            continue
        start, day = located
        if not first <= day <= last:
            continue
        by_day.setdefault(day, []).append((start, order, row, reading))
        if reading["state"] != rules.OK:
            excluded[reading["state"]] += 1
        if reading["state"] == rules.UNIT_NOT_RECOGNISED:
            unknown.add(row.get("unit"))
    days = []
    newest = None
    for offset in range((last - first).days + 1):
        day = first + timedelta(days=offset)
        entries = by_day.get(day)
        point = None
        if entries:
            entries.sort(key=lambda entry: (entry[0], entry[1]))
            point = _daily_point(entries, aggregate)
            if newest is None or entries[-1][:2] > newest[:2]:
                newest = entries[-1]
        days.append({"day": day.isoformat(), "point": point})
    latest = None if newest is None else _reading(newest[2], newest[0], zone, newest[3])
    return {
        "days": days,
        "latest": latest,
        "excluded": excluded,
        "unrecognised_units": unknown.labels,
    }


def _daily_point(entries: list, aggregate: str) -> dict:
    """One day's point from its readings, oldest first (see the module notes)."""
    usable = [entry for entry in entries if entry[3]["state"] == rules.OK]
    if aggregate == rules.MEAN and usable:
        values = [entry[3]["canonical_value"] for entry in usable]
        converted = {entry[3]["converted_by"] for entry in usable}
        used = set(map(id, usable))
        point = {
            "value": _round(sum(values) / len(values)),
            "state": rules.OK,
            "readings": len(values),
            "aggregate": rules.MEAN,
            "converted_by": converted.pop() if len(converted) == 1 else None,
        }
    else:
        newest = entries[-1]
        used = {id(newest)}
        point = {
            "value": _round(newest[3]["canonical_value"]),
            "state": newest[3]["state"],
            "readings": 1,
            "aggregate": rules.LAST,
            "converted_by": newest[3]["converted_by"],
        }
    excluded = _excluded()
    for entry in entries:
        if id(entry) not in used and entry[3]["state"] != rules.OK:
            excluded[entry[3]["state"]] += 1
    return {
        "value": point["value"],
        "state": point["state"],
        "readings": point["readings"],
        "excluded": excluded,
        "aggregate": point["aggregate"],
        "converted_by": point["converted_by"],
    }


def _pressure_readings(selected, zone: ZoneInfo | None) -> list[dict]:
    """Pair stored systolic and diastolic rows into readings.

    The parser emits both parts of a sample with the same interval, unit and source, one after
    the other, so parts are paired on those fields in arrival order. A part without a partner
    is listed alone, with the other part None.
    """
    groups: dict[tuple, dict[str, list]] = {}
    for order, row in selected:
        name = row.get("name")
        part = name.removeprefix("blood_pressure_") if isinstance(name, str) else None
        if part not in rules.BLOOD_PRESSURE_PARTS:
            continue
        located = _local_day(row, zone or _UTC)
        value = row.get("value")
        if (
            located is None
            or isinstance(value, bool)
            or not isinstance(value, int | float)
            or not math.isfinite(value)
        ):
            continue
        key = (located[0], row.get("end"), row.get("unit"), row.get("source"))
        groups.setdefault(key, {"systolic": [], "diastolic": []})[part].append((order, row))
    readings = []
    for (start, _, unit, source), parts in groups.items():
        upper = sorted(parts["systolic"], key=lambda item: item[0])
        lower = sorted(parts["diastolic"], key=lambda item: item[0])
        for index in range(max(len(upper), len(lower))):
            systolic = upper[index] if index < len(upper) else None
            diastolic = lower[index] if index < len(lower) else None
            readings.append(_pressure_reading(start, unit, source, systolic, diastolic, zone))
    readings.sort(key=lambda item: (item["_start"], item["_order"]))
    return readings


def _pressure_reading(start, unit, source, systolic, diastolic, zone) -> dict:
    if systolic is not None and diastolic is not None:
        pair = rules.classify_blood_pressure(systolic[1]["value"], diastolic[1]["value"], unit)
    else:
        pair = {
            part: rules.classify("blood_pressure", item[1]["value"], unit, part=part)
            for part, item in (("systolic", systolic), ("diastolic", diastolic))
            if item is not None
        }
    rows = {"systolic": systolic, "diastolic": diastolic}
    converted = next(
        (pair[part]["converted_by"] for part in pair if pair[part]["converted_by"]), None
    )
    return {
        "_start": start,
        "_order": min(item[0] for item in rows.values() if item is not None),
        "at": start.astimezone(zone).isoformat() if zone else start.isoformat(),
        **{
            part: None
            if rows[part] is None
            else {
                "value": rows[part][1]["value"],
                "canonical_value": _round(pair[part]["canonical_value"]),
                "state": pair[part]["state"],
            }
            for part in rules.BLOOD_PRESSURE_PARTS
        },
        "unit": unit,
        "converted_by": converted,
        "source": source,
    }


def _blood_pressure_history(selected, zone: ZoneInfo, first: date, last: date) -> dict:
    excluded = _excluded()
    unknown = _Units()
    readings = []
    for reading in _pressure_readings(selected, zone):
        if not first <= reading["_start"].astimezone(zone).date() <= last:
            continue
        del reading["_start"], reading["_order"]
        states = {reading[part]["state"] for part in rules.BLOOD_PRESSURE_PARTS if reading[part]}
        for state in states - {rules.OK}:
            excluded[state] += 1
        if rules.UNIT_NOT_RECOGNISED in states:
            unknown.add(reading["unit"])
        readings.append(reading)
    days = [
        {"day": (first + timedelta(days=offset)).isoformat(), "point": None}
        for offset in range((last - first).days + 1)
    ]
    return {
        "days": days,
        "readings": readings,
        "latest": readings[-1] if readings else None,
        "excluded": excluded,
        "unrecognised_units": unknown.labels,
    }


# --------------------------------------------------------------------------- sleep stages


def _sessions(segments: list[tuple[datetime, datetime]]) -> list[tuple[datetime, datetime]]:
    """(first asleep start, wake) per session: the grouping of ``health_overview._sleep_sessions``."""
    sessions = []
    begin = wake = None
    for start, end in sorted(segments):
        if wake is not None and start - wake >= SLEEP_SESSION_GAP:
            sessions.append((begin, wake))
            begin = wake = None
        if wake is None:
            begin, wake = start, end
        else:
            wake = max(wake, end)
    if wake is not None:
        sessions.append((begin, wake))
    return sessions


def _union_seconds(intervals: list[tuple[datetime, datetime]]) -> float:
    total = 0.0
    covered = None
    for start, end in sorted(intervals):
        if covered is not None and start < covered:
            start = covered
        if end > start:
            total += (end - start).total_seconds()
        covered = end if covered is None else max(covered, end)
    return total


def _clipped(intervals, low: datetime, high: datetime) -> list[tuple[datetime, datetime]]:
    return [
        (max(start, low), min(end, high)) for start, end in intervals if start < high and end > low
    ]


def _hours(seconds: float) -> float:
    return _round(seconds / 3600)


def _sleep_history(selected, zone: ZoneInfo, first: date, last: date) -> dict:
    overview = HealthOverview(last, zone, days=(last - first).days + 1)
    window_start, window_end = overview.days[0].start, overview.days[-1].end
    segments: dict[str, dict[str, list]] = {}
    summaries: dict[date, dict[str, tuple]] = {}
    excluded = _excluded()
    unknown = _Units()
    for order, row in selected:
        kind = row.get("kind")
        if kind == "sleep":
            try:
                start, end = instant(row["start"]), instant(row["end"])
            except (KeyError, TypeError, ValueError):
                continue
            stage = row.get("stage")
            # The margin HealthOverview applies, so both group the same segments into sessions.
            if (
                not start < end
                or not isinstance(stage, str)
                or end <= window_start - _SLEEP_MARGIN
                or start >= window_end + _SLEEP_MARGIN
            ):
                continue
            overview.add(row, order=order)
            by_stage = segments.setdefault(row.get("source", ""), {})
            by_stage.setdefault(stage, []).append((start, end))
            continue
        name = row.get("name")
        if name == "sleep_total":
            overview.add(row, order=order)
            continue
        try:
            day = datetime.fromisoformat(row["start"]).date()  # a summary names its own day
        except (KeyError, TypeError, ValueError):
            continue
        if not first <= day <= last:
            continue
        reading = _classified("sleep_stage", row)
        if reading is None:
            continue
        if reading["state"] != rules.OK:
            excluded[reading["state"]] += 1
        if reading["state"] == rules.UNIT_NOT_RECOGNISED:
            unknown.add(row.get("unit"))
            continue
        previous = summaries.setdefault(day, {}).get(name)
        if previous is None or order > previous[0]:
            summaries[day][name] = (order, reading["canonical_value"])
    asleep = {
        date.fromisoformat(values["day"]): values["sleep_hours"]
        for values in overview.daily_values()
    }
    # Sessions per source, attributed to the local day on which they end (as HealthOverview).
    sessions_by_day: dict[date, dict[str, list]] = {}
    for source, by_stage in segments.items():
        asleep_segments = [
            interval for stage, items in by_stage.items() if stage in ASLEEP for interval in items
        ]
        for begin, wake in _sessions(asleep_segments):
            wake_day = wake.astimezone(zone).date()
            sessions_by_day.setdefault(wake_day, {}).setdefault(source, []).append((begin, wake))
    days = []
    for offset in range((last - first).days + 1):
        day = first + timedelta(days=offset)
        by_source = sessions_by_day.get(day, {})
        if len(by_source) == 1:
            source, windows = next(iter(by_source.items()))
            point = _segment_point(segments[source], windows)
        elif day in summaries:
            point = _summary_point(summaries[day])
        elif asleep.get(day) is not None:
            point = _summary_point({})
        else:
            point = None
        if point is not None:
            point["asleep_hours"] = asleep.get(day)
        days.append({"day": day.isoformat(), "point": point})
    latest = next(({**entry} for entry in reversed(days) if entry["point"] is not None), None)
    return {
        "days": days,
        "latest": latest,
        "excluded": excluded,
        "unrecognised_units": unknown.labels,
    }


def _segment_point(by_stage: dict[str, list], windows: list[tuple[datetime, datetime]]) -> dict:
    hours = {}
    for key, stage in SEGMENT_STAGES.items():
        items = by_stage.get(stage, [])
        clipped = [piece for begin, wake in windows for piece in _clipped(items, begin, wake)]
        hours[key] = _hours(_union_seconds(clipped)) if clipped else None
    in_bed = [
        (start, end)
        for start, end in by_stage.get("in_bed", [])
        if any(start < wake and end > begin for begin, wake in windows)
    ]
    return {
        "basis": "segments",
        "hours": hours,
        "in_bed_hours": _hours(_union_seconds(in_bed)) if in_bed else None,
        "asleep_hours": None,
    }


def _summary_point(stages: dict[str, tuple]) -> dict:
    hours = {
        key: _round(stages[name][1]) if name in stages else None
        for name, key in SUMMARY_STAGES.items()
    }
    in_bed = stages.get(SUMMARY_IN_BED)
    return {
        "basis": "summary",
        "hours": {key: hours[key] for key in SEGMENT_STAGES},
        "in_bed_hours": _round(in_bed[1]) if in_bed else None,
        "asleep_hours": None,
    }
