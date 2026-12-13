"""Derive a typed summary and a display detail from one archived Version 2 workout original.

`derive` is pure: it reads one Health Auto Export workout object, as archived in the
`workouts` section, and returns a `WorkoutDetail`, or None when the object is not a usable
Version 2 workout (shown as `summary_only`). Both storage backends call it, so the API
payload is the same for SQLite and PostgreSQL (TRAINING_WORKOUTS.md 2.1, ADR-017).

Missing values stay None and are never turned into 0. The full-precision original is not
changed; only the derived copy is rounded, bounded and simplified.
"""

from __future__ import annotations

import math
import re
from bisect import bisect_left
from dataclasses import dataclass, field
from datetime import datetime
from itertools import pairwise

from .apple_auto_export_payload import _timestamp, _workout
from .apple_full_export import _label
from .health_overview import unit_scale

DERIVATION_VERSION = 2

MAX_ROUTE_POINTS = 200_000
MAX_SERIES_POINTS = 100_000
MAX_ITEMS = 2_000
MAX_SHOWN_ROUTE_POINTS = 2_000
# Simplification cost bounds (security review M5, 2.5): even thinning before
# Ramer–Douglas–Peucker, and one budget of point-to-segment distance evaluations shared by
# every tolerance pass. When it runs out the route is thinned by stride and flagged.
MAX_THINNED_ROUTE_POINTS = 10_000
SIMPLIFY_BUDGET = 2_000_000
STRIDE_FLAG = "route_simplified_by_stride"
SIMPLIFY_TOLERANCE_M = 2.0
COORDINATE_DECIMALS = 5
HEART_RATE_RANGE = (0.0, 400.0)
SPEED_RANGE = (0.0, 60.0)
EARTH_RADIUS_M = 6_371_008.8

ACTIVITIES = (
    "running",
    "walking",
    "hiking",
    "cycling",
    "indoor_cycling",
    "swim_pool",
    "swim_open_water",
    "strength",
    "hiit",
    "yoga",
    "rowing",
    "elliptical",
    "other",
)

# Normalised names: casefold, with spaces, hyphens and underscores removed (2.4). The names
# marked "seen" were in the owner's archive on 11 Dec 2026 (TRAINING-03 key report).
_NAMES = {
    "running": "running",
    "run": "running",
    "outdoorrun": "running",  # seen
    "indoorrun": "running",
    "trackrunning": "running",
    "walking": "walking",
    "walk": "walking",
    "outdoorwalk": "walking",  # seen
    "indoorwalk": "walking",  # seen
    "hiking": "hiking",
    "hike": "hiking",
    "cycling": "cycling",
    "outdoorcycle": "cycling",
    "biking": "cycling",
    "indoorcycle": "indoor_cycling",
    "poolswim": "swim_pool",
    "openwaterswim": "swim_open_water",
    "swimming": "swimming",  # resolved by location below
    "traditionalstrengthtraining": "strength",
    "functionalstrengthtraining": "strength",  # seen
    "strengthtraining": "strength",
    "weighttraining": "strength",
    "coretraining": "strength",  # seen; deviation from the 2.4 table, reported to the lead
    "highintensityintervaltraining": "hiit",
    "hiit": "hiit",
    "yoga": "yoga",
    "rowing": "rowing",
    "indoorrow": "rowing",
    "elliptical": "elliptical",
}

_LOCATIONS = {"indoor": "indoor", "outdoor": "outdoor", "pool": "pool", "openwater": "open_water"}

# HealthKit HKWorkoutEventType raw values. HAE sends `typeCode` beside a `type` string whose
# exact spelling is undocumented, so the code is preferred.
_EVENT_TYPES = {
    1: "pause",
    2: "resume",
    3: "lap",
    4: "marker",
    5: "motion_paused",
    6: "motion_resumed",
    7: "segment",
    8: "pause_or_resume_request",
}
_PAUSE_STARTS = {"pause", "motion_paused"}
_PAUSE_ENDS = {"resume", "motion_resumed"}

# Unit conversion to the display unit of each dimension. Keys are casefolded labels.
_LENGTH_M = {
    "m": 1.0,
    "km": 1000.0,
    "mi": 1609.344,
    "ft": 0.3048,
    "yd": 0.9144,
    "cm": 0.01,
}
# "cal" is decided by `unit_scale`, case-sensitively: lower-case "cal" is the small calorie
# (x 0.001), "Cal" the dietary Calorie (a kilocalorie), any other casing is not converted.
_ENERGY_KCAL = {"kcal": 1.0, "cal": 0.001, "kj": 1 / 4.184}
_SPEED_MS = {
    "m/s": 1.0,
    "km/h": 1 / 3.6,
    "km/hr": 1 / 3.6,
    "kph": 1 / 3.6,
    "mi/h": 0.44704,
    "mi/hr": 0.44704,
    "mph": 0.44704,
    "ft/s": 0.3048,
}
_HEART_RATE = {"bpm": 1.0, "count/min": 1.0}


@dataclass
class WorkoutDetail:
    """The derived summary (small, listable) and detail (series, route, splits, events)."""

    summary: dict
    detail: dict
    version: int = DERIVATION_VERSION
    unmapped_name: bool = False
    truncated: list = field(default_factory=list)
    dropped: dict = field(default_factory=dict)


def normalise_name(name: str) -> str:
    return re.sub(r"[\s_-]", "", name.casefold())


def activity_for(name: object, location: object = None, is_indoor: object = None) -> str:
    """Map a display name to an icon key; anything unknown is `other` (2.4)."""
    if not isinstance(name, str):
        return "other"
    activity = _NAMES.get(normalise_name(name), "other")
    kind = location_kind(location, is_indoor)
    if activity == "swimming":
        return {"pool": "swim_pool", "open_water": "swim_open_water"}.get(kind, "other")
    if activity == "cycling" and is_indoor is True:
        return "indoor_cycling"
    return activity


def location_kind(location: object, is_indoor: object = None) -> str | None:
    if isinstance(location, str) and (kind := _LOCATIONS.get(normalise_name(location))):
        return kind
    if is_indoor is True:
        return "indoor"
    if is_indoor is False:
        return "outdoor"
    return None


def _finite(value: object) -> float | None:
    if type(value) in (int, float) and math.isfinite(value):
        return float(value)
    return None


def _plain(value: float) -> int | float:
    rounded = round(value, 3)
    return int(rounded) if rounded == int(rounded) else rounded


def quantity(item: object, table: dict, unit: str, *, basis: str = "recorded") -> dict | None:
    """Convert `{qty, units}` to the display unit. An unknown unit is kept as received."""
    if not isinstance(item, dict):
        return None
    value = _finite(item.get("qty"))
    if value is None or value < 0:
        return None
    label = item.get("units")
    # The dashboard's own rule, so "cal" and "Cal" mean the same here as in daily totals.
    factor = unit_scale(label, table)
    if factor is None:
        kept = _label(label)
        if kept is None:
            return None
        return {"value": _plain(value), "unit": kept, "basis": basis, "converted": False}
    return {"value": _plain(value * factor), "unit": unit, "basis": basis}


def _temperature(item: object) -> dict | None:
    if not isinstance(item, dict) or (value := _finite(item.get("qty"))) is None:
        return None
    label = item.get("units")
    unit = label.casefold().replace("°", "deg") if isinstance(label, str) else None
    if unit in {"degc", "c"}:
        return {"value": _plain(value), "unit": "degC", "basis": "recorded"}
    if unit in {"degf", "f"}:
        return {"value": _plain((value - 32) / 1.8), "unit": "degC", "basis": "recorded"}
    if (kept := _label(label)) is None:
        return None
    return {"value": _plain(value), "unit": kept, "basis": "recorded", "converted": False}


def _as_received(item: object) -> dict | None:
    """Keep a value whose unit has no conversion (humidity, intensity, cadence, effort)."""
    if not isinstance(item, dict) or (value := _finite(item.get("qty"))) is None or value < 0:
        return None
    unit = _label(item.get("units"))
    return {"value": _plain(value), "unit": unit, "basis": "recorded", "converted": False}


def _offset(moment: object, start: datetime) -> int | None:
    try:
        return round((_timestamp(moment) - start).total_seconds())
    except (ValueError, OverflowError):
        return None


class _Counter:
    def __init__(self):
        self.truncated: list[str] = []
        self.dropped: dict[str, int] = {}

    def bound(self, name: str, items: object, limit: int) -> list:
        if not isinstance(items, list):
            return []
        if len(items) > limit:
            self.truncated.append(name)
            return items[:limit]
        return items

    def drop(self, name: str) -> None:
        self.dropped[name] = self.dropped.get(name, 0) + 1


def _heart_series(items: object, name: str, start: datetime, counter: _Counter) -> dict | None:
    if not isinstance(items, list):
        return None
    points = []
    for sample in counter.bound(name, items, MAX_SERIES_POINTS):
        if not isinstance(sample, dict):
            counter.drop(name)
            continue
        offset = _offset(sample.get("date"), start)
        # 0 bpm is a missing reading, never a recorded zero: without an average the sample
        # is dropped; a missing minimum or maximum is shown as missing.
        avg, low, high = (
            None if value is not None and _plain(value) == 0 else value
            for value in (_finite(sample.get(key)) for key in ("Avg", "Min", "Max"))
        )
        lowest, highest = HEART_RATE_RANGE
        values = [value for value in (avg, low, high) if value is not None]
        if (
            offset is None
            or avg is None
            or any(not lowest <= value <= highest for value in values)
            or (low is not None and low > avg)
            or (high is not None and high < avg)
        ):
            counter.drop(name)
            continue
        points.append([offset, *(None if v is None else _plain(v) for v in (avg, low, high))])
    points.sort(key=lambda point: point[0])
    return {"unit": "bpm", "points": points}


def _quantity_series(
    items: object, name: str, start: datetime, table: dict, unit: str, counter: _Counter
) -> dict | None:
    if not isinstance(items, list):
        return None
    points = []
    for sample in counter.bound(name, items, MAX_SERIES_POINTS):
        offset = _offset(sample.get("date"), start) if isinstance(sample, dict) else None
        converted = quantity(sample, table, unit) if offset is not None else None
        if converted is None or converted.get("converted") is False:
            # A sample in an unknown unit is never charted beside converted ones.
            counter.drop(name)
            continue
        points.append([offset, converted["value"]])
    points.sort(key=lambda point: point[0])
    return {"unit": unit, "points": points}


def _route(items: object, start: datetime, counter: _Counter) -> list[list]:
    """Return plausible route points as [lat, lon, altitude | None, offset_s | None]."""
    points = []
    for point in counter.bound("route", items, MAX_ROUTE_POINTS):
        if not isinstance(point, dict):
            counter.drop("route")
            continue
        latitude, longitude = _finite(point.get("latitude")), _finite(point.get("longitude"))
        speed = _finite(point.get("speed"))
        if (
            latitude is None
            or longitude is None
            or not -90 <= latitude <= 90
            or not -180 <= longitude < 180
            or (speed is not None and not SPEED_RANGE[0] <= speed <= SPEED_RANGE[1])
        ):
            counter.drop("route")
            continue
        offset = _offset(point["timestamp"], start) if "timestamp" in point else None
        points.append([latitude, longitude, _finite(point.get("altitude")), offset, speed])
    return points


def _plane(points: list) -> list[tuple[float, float]]:
    """Project every point once onto a local plane in metres (adequate at a 2 m tolerance)."""
    latitudes = [point[0] for point in points]
    scale = math.cos(math.radians((min(latitudes) + max(latitudes)) / 2)) * EARTH_RADIUS_M
    return [
        (math.radians(point[1]) * scale, math.radians(point[0]) * EARTH_RADIUS_M)
        for point in points
    ]


def _douglas_peucker(xy: list, tolerance: float, budget: list[int]) -> set[int] | None:
    """Indices kept by Ramer–Douglas–Peucker, iteratively (no recursion limit).

    `budget` is `[remaining, used]` distance evaluations, shared across calls. A span is
    evaluated only if the remaining budget covers it; otherwise this returns None, so a
    hostile route cannot take quadratic time (M5).
    """
    limit = tolerance * tolerance
    kept = {0, len(xy) - 1}
    stack = [(0, len(xy) - 1)]
    while stack:
        low, high = stack.pop()
        if high - low < 2:
            continue
        cost = high - low - 1
        if cost > budget[0]:
            return None
        budget[0] -= cost
        budget[1] += cost
        ax, ay = xy[low]
        lx, ly = xy[high][0] - ax, xy[high][1] - ay
        length = lx * lx + ly * ly
        worst, index = 0.0, None
        for position in range(low + 1, high):
            px, py = xy[position][0] - ax, xy[position][1] - ay
            if length:
                t = max(0.0, min(1.0, (px * lx + py * ly) / length))
                px, py = px - t * lx, py - t * ly
            distance = px * px + py * py
            if distance > worst:
                worst, index = distance, position
        if index is not None and worst > limit:
            kept.add(index)
            stack.extend(((low, index), (index, high)))
    return kept


def _evenly(indices: list[int], count: int) -> set[int]:
    """Pick at most `count` of the sorted indices, evenly spaced, keeping the first and last."""
    if len(indices) <= count:
        return set(indices)
    if count <= 1:
        return set(indices[:count])
    last = len(indices) - 1
    return {indices[round(k * last / (count - 1))] for k in range(count)}


def _pause_boundaries(points: list, pauses: list) -> set[int]:
    """The route point nearest each pause start and end, found by bisection."""
    timed = sorted((point[3], i) for i, point in enumerate(points) if point[3] is not None)
    offsets = [offset for offset, _ in timed]
    found = set()
    for moment in (moment for pause in pauses for moment in pause):
        position = bisect_left(offsets, moment)
        nearby = [p for p in (position - 1, position) if 0 <= p < len(timed)]
        if nearby:
            best = min(nearby, key=lambda p: (abs(offsets[p] - moment), timed[p][1]))
            found.add(timed[best][1])
    return found


def thin(points: list, pauses: list, *, limit: int = MAX_THINNED_ROUTE_POINTS) -> list[list]:
    """Keep every k-th point, k = ceil(n / limit), plus the ends and pause boundaries (2.5)."""
    if len(points) <= limit:
        return points
    boundaries = {0, len(points) - 1} | _pause_boundaries(points, pauses)
    stride = math.ceil(len(points) / limit)
    return [points[i] for i in sorted(set(range(0, len(points), stride)) | boundaries)]


def simplify(
    points: list,
    pauses: list,
    *,
    limit: int = MAX_SHOWN_ROUTE_POINTS,
    truncated: list | None = None,
    budget: list[int] | None = None,
    thinned: bool = False,
) -> list[list]:
    """Simplify for display: first, last and pause-boundary points are always kept (2.5).

    The cost is bounded (M5): the route is thinned to MAX_THINNED_ROUTE_POINTS, then
    Ramer–Douglas–Peucker runs at 2 m, doubling the tolerance until at most `limit` points
    remain, with SIMPLIFY_BUDGET distance evaluations shared by every pass. If the budget
    runs out, an even stride of the thinned points is taken instead and STRIDE_FLAG is added
    to `truncated`. `budget`, when given, is `[remaining, used]` and is updated in place.
    Pass `thinned=True` when the points already went through `thin`.
    """
    if not thinned:
        points = thin(points, pauses)
    if len(points) <= 2:
        return [_shown(point) for point in points]
    anchors = sorted({0, len(points) - 1} | _pause_boundaries(points, pauses))
    xy = _plane(points)
    budget = budget if budget is not None else [SIMPLIFY_BUDGET, 0]
    tolerance = SIMPLIFY_TOLERANCE_M
    while True:
        chosen = set(anchors)
        for low, high in pairwise(anchors):
            kept = _douglas_peucker(xy[low : high + 1], tolerance, budget)
            if kept is None:
                chosen = None
                break
            chosen.update(low + i for i in kept)
        if chosen is None:
            chosen = set(range(len(points)))
            if truncated is not None and STRIDE_FLAG not in truncated:
                truncated.append(STRIDE_FLAG)
            break
        if len(chosen) <= limit or tolerance > 1e6:
            break
        tolerance *= 2
    if len(chosen) > limit:
        # Keep the anchors (ends and pause boundaries) and fill the rest by even stride.
        if len(anchors) >= limit:
            chosen = _evenly(anchors, limit)
        else:
            others = sorted(chosen - set(anchors))
            chosen = set(anchors) | _evenly(others, limit - len(anchors))
    return [_shown(points[i]) for i in sorted(chosen)]


def _shown(point: list) -> list:
    latitude, longitude, altitude, offset = point[:4]
    return [
        round(latitude, COORDINATE_DECIMALS),
        round(longitude, COORDINATE_DECIMALS),
        None if altitude is None else round(altitude, 1),
        offset,
    ]


def _events(items: object, start: datetime, counter: _Counter) -> list[dict]:
    events = []
    for item in counter.bound("events", items, MAX_ITEMS):
        if not isinstance(item, dict):
            counter.drop("events")
            continue
        code = item.get("typeCode")
        kind = _EVENT_TYPES.get(code) if type(code) is int else None
        if kind is None and (text := _label(item.get("type"))) is not None:
            kind = normalise_name(text)
        offset = _offset(item.get("start"), start)
        if kind is None or offset is None:
            counter.drop("events")
            continue
        end = _offset(item.get("end"), start) if item.get("end") is not None else None
        duration = end - offset if end is not None and end >= offset else None
        events.append({"type": kind, "offset_s": offset, "duration_s": duration})
    events.sort(key=lambda event: event["offset_s"])
    return events


def _pauses(events: list[dict]) -> list[list[int]]:
    """Pair pause and resume events; a pause with its own duration stands alone."""
    pauses, opened = [], None
    for event in events:
        if event["type"] in _PAUSE_STARTS:
            if event["duration_s"]:
                pauses.append([event["offset_s"], event["offset_s"] + event["duration_s"]])
            elif opened is None:
                opened = event["offset_s"]
        elif event["type"] in _PAUSE_ENDS and opened is not None:
            pauses.append([opened, event["offset_s"]])
            opened = None
    return pauses


def _basis(origin: object, default: str) -> str:
    """Map an undocumented `origin` / `boundaryOrigin` string to a basis, conservatively."""
    text = normalise_name(origin) if isinstance(origin, str) else ""
    if "estimat" in text or "interpolat" in text:
        return "estimated"
    if "record" in text or "measur" in text or "sampled" in text:
        return "recorded"
    return default


def _splits(items: object, start: datetime, counter: _Counter) -> list[dict]:
    """Flatten `splits[].items[]` into rows. HAE estimates splits, so that is the default."""
    rows = []
    groups = items if isinstance(items, list) else []
    for group in groups[:MAX_ITEMS]:
        if not isinstance(group, dict):
            continue
        target = quantity(group.get("targetDistance"), _LENGTH_M, "m")
        for item in group.get("items") if isinstance(group.get("items"), list) else []:
            if len(rows) >= MAX_ITEMS:
                if "splits" not in counter.truncated:
                    counter.truncated.append("splits")
                break
            if not isinstance(item, dict) or type(item.get("index")) is not int:
                counter.drop("splits")
                continue
            metrics = item.get("metrics") if isinstance(item.get("metrics"), dict) else {}
            distance = quantity(metrics.get("distance"), _LENGTH_M, "m")
            rows.append(
                {
                    "index": item["index"],
                    "offset_s": _offset(item.get("start"), start),
                    "target_distance_m": None if target is None else target["value"],
                    "distance_m": None if distance is None else distance["value"],
                    "duration_s": _finite(item.get("activeDuration")),
                    "elapsed_s": _finite(item.get("elapsedDuration")),
                    "partial": item.get("isPartial") is True,
                    "avg_heart_rate": _metric_value(metrics.get("heartRateAverage"), _HEART_RATE),
                    "basis": _basis(item.get("boundaryOrigin"), "estimated"),
                }
            )
    if isinstance(items, list) and len(items) > MAX_ITEMS and "splits" not in counter.truncated:
        counter.truncated.append("splits")
    return rows


def _segments(items: object, start: datetime, counter: _Counter) -> list[dict]:
    rows = []
    for item in counter.bound("segments", items, MAX_ITEMS):
        if not isinstance(item, dict) or (offset := _offset(item.get("start"), start)) is None:
            counter.drop("segments")
            continue
        metrics = item.get("metrics") if isinstance(item.get("metrics"), dict) else {}
        distance = quantity(metrics.get("distance"), _LENGTH_M, "m")
        rows.append(
            {
                "index": item.get("index") if type(item.get("index")) is int else None,
                "offset_s": offset,
                "duration_s": _finite(item.get("elapsedDuration")),
                "distance_m": None if distance is None else distance["value"],
                "avg_heart_rate": _metric_value(metrics.get("heartRateAverage"), _HEART_RATE),
                "basis": _basis(item.get("boundaryOrigin"), "recorded"),
            }
        )
    return rows


def _metric_value(item: object, table: dict) -> int | float | None:
    converted = quantity(item, table, "")
    if converted is None or converted.get("converted") is False:
        return None
    value = converted["value"]
    if table is _HEART_RATE and not _plausible_heart_rate(value):
        return None
    return value


def _plausible_heart_rate(value: float) -> bool:
    """In range and not 0: a 0 bpm heart rate is a missing reading, never a recorded zero."""
    return value != 0 and HEART_RATE_RANGE[0] <= value <= HEART_RATE_RANGE[1]


def _heart_summary(item: object) -> dict | None:
    converted = quantity(item, _HEART_RATE, "bpm")
    if converted is None or converted["value"] == 0:
        return None  # 0 bpm is missing, in whatever unit it came
    if converted.get("converted") is False:
        return converted
    if not _plausible_heart_rate(converted["value"]):
        return None
    return converted


def _first(original: dict, flat: str, nested: str) -> object:
    """Prefer the flat `avgHeartRate`; fall back to `heartRate.avg` (both seen in the archive)."""
    if isinstance(original.get(flat), dict):
        return original[flat]
    group = original.get("heartRate")
    return group.get(nested) if isinstance(group, dict) else None


def derive(original: dict) -> WorkoutDetail | None:
    """Turn one archived Version 2 workout object into a summary and a detail.

    Returns None for a Version 1 or otherwise unusable workout: the caller shows it as
    `summary_only`. The input is never modified.
    """
    if not isinstance(original, dict):
        return None
    try:
        record = _workout(original)
    except (ValueError, OverflowError):
        return None
    start = datetime.fromisoformat(record["start"])
    end = datetime.fromisoformat(record["end"])
    counter = _Counter()
    name = record["name"]
    kind = location_kind(original.get("location"), original.get("isIndoor"))
    activity = activity_for(name, original.get("location"), original.get("isIndoor"))

    distance = quantity(original.get("distance"), _LENGTH_M, "m")
    moving = record["duration_seconds"]
    avg_speed = quantity(original.get("avgSpeed") or original.get("speed"), _SPEED_MS, "m/s")
    if avg_speed is None and distance and distance.get("converted") is not False and moving:
        avg_speed = {
            "value": _plain(distance["value"] / moving),
            "unit": "m/s",
            "basis": "calculated",
        }

    summary = {
        "activity": activity,
        "name": name,
        "location": kind,
        "start": record["start"],
        "end": record["end"],
        "duration_seconds": record["duration_seconds"],
        "elapsed_seconds": _plain((end - start).total_seconds()),
        "source": record.get("source"),
        "distance": distance,
        "active_energy": quantity(original.get("activeEnergyBurned"), _ENERGY_KCAL, "kcal"),
        "total_energy": quantity(original.get("totalEnergy"), _ENERGY_KCAL, "kcal"),
        "avg_heart_rate": _heart_summary(_first(original, "avgHeartRate", "avg")),
        "max_heart_rate": _heart_summary(_first(original, "maxHeartRate", "max")),
        "avg_speed": avg_speed,
        "max_speed": quantity(original.get("maxSpeed"), _SPEED_MS, "m/s"),
        "elevation_gain": quantity(original.get("elevationUp"), _LENGTH_M, "m"),
        "elevation_loss": quantity(original.get("elevationDown"), _LENGTH_M, "m"),
        "step_cadence": _as_received(original.get("stepCadence")),
        "swim_cadence": _as_received(original.get("swimCadence")),
        "total_strokes": _as_received(original.get("totalSwimmingStrokeCount")),
        "lap_length": quantity(original.get("lapLength"), _LENGTH_M, "m"),
        "stroke_style": _label(original.get("strokeStyle")),
        "swolf": _as_received(original.get("swolfScore")),
        "salinity": _label(original.get("salinity")),
        "temperature": _temperature(original.get("temperature")),
        "humidity": _as_received(original.get("humidity")),
        "intensity": _as_received(original.get("intensity")),
        "flights_climbed": _as_received(original.get("flightsClimbed")),
        "effort_score": _as_received(original.get("effortScore")),
        "estimated_effort_score": _as_received(original.get("estimatedEffortScore")),
    }

    # Free text and unconverted unit labels live only in the detail (L8). The summary keeps
    # the value with `unit: None, converted: False`.
    text = {"stroke_style": summary.pop("stroke_style"), "salinity": summary.pop("salinity")}
    unit_labels = {}
    for field_name, value in summary.items():
        if isinstance(value, dict) and value.get("converted") is False:
            if value["unit"] is not None:
                unit_labels[field_name] = value["unit"]
            summary[field_name] = {**value, "unit": None}

    events = _events(original.get("events"), start, counter)
    pauses = _pauses(events)
    plausible = _route(original.get("route"), start, counter)
    # Series and the drawing both come from the thinned points (2.5).
    route_points = thin(plausible, pauses)
    route = None
    if route_points and kind not in {"indoor", "pool"} and activity != "strength":
        shown = simplify(route_points, pauses, truncated=counter.truncated, thinned=True)
        route = {
            "points": shown,
            "point_count": len(plausible),
            "shown": len(shown),
            "pauses": pauses,
        }
    speed_points = [[p[3], _plain(p[4])] for p in route_points if None not in (p[3], p[4])]
    altitude_points = [[p[3], round(p[2], 1)] for p in route_points if None not in (p[2], p[3])]
    series = {
        "heart_rate": _heart_series(original.get("heartRateData"), "heart_rate", start, counter),
        "heart_rate_recovery": _heart_series(
            original.get("heartRateRecovery"), "heart_rate_recovery", start, counter
        ),
        "active_energy": _quantity_series(
            original.get("activeEnergy"), "active_energy", start, _ENERGY_KCAL, "kcal", counter
        ),
        "distance": _quantity_series(
            original.get("walkingAndRunningDistance") or original.get("cyclingDistance"),
            "distance",
            start,
            _LENGTH_M,
            "m",
            counter,
        ),
        "speed": {"unit": "m/s", "source": "route", "points": speed_points}
        if speed_points
        else None,
        "elevation": {"unit": "m", "source": "route_altitude", "points": altitude_points}
        if altitude_points
        else None,
        "cadence": None,
        "power": _quantity_series(
            original.get("cyclingPower"), "power", start, {"w": 1.0}, "W", counter
        ),
    }
    unmapped = activity == "other" and normalise_name(name) != "other"
    detail = {
        "series": series,
        "route": route,
        "splits": _splits(original.get("splits"), start, counter),
        "segments": _segments(original.get("segments"), start, counter),
        "laps": [],  # the owner's archive carries no `laps` key (TRAINING-03 report)
        "events": events,
        "text": text,
        "unit_labels": unit_labels,
        "truncated": counter.truncated,
        "dropped": counter.dropped,
    }
    return WorkoutDetail(
        summary=summary,
        detail=detail,
        unmapped_name=unmapped,
        truncated=counter.truncated,
        dropped=counter.dropped,
    )
