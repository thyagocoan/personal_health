"""Project daily Apple Health activity and body measurements."""

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

WEIGHT = {"weight", "weight_body_mass", "weight_and_body_mass", "body_mass"}
HEIGHT = {"height"}
_ENERGY_KCAL = {"kcal": 1, "cal": 0.001, "kj": 1 / 4.184}
_MINUTES = {
    "min": 1,
    "mins": 1,
    "minute": 1,
    "minutes": 1,
    "s": 1 / 60,
    "sec": 1 / 60,
    "hr": 60,
    "hrs": 60,
    "h": 60,
    "hour": 60,
    "hours": 60,
}
METRIC_TOTALS = {
    "steps": ({"step_count"}, {"count": 1, "steps": 1}),
    "active_energy_kcal": ({"active_energy", "active_energy_burned"}, _ENERGY_KCAL),
    "basal_energy_kcal": (
        {"basal_energy", "basal_energy_burned", "resting_energy"},
        _ENERGY_KCAL,
    ),
    "exercise_minutes": ({"apple_exercise_time"}, _MINUTES),
    "distance_km": (
        {"walking_running_distance", "walking_and_running_distance", "distance_walking_running"},
        {"km": 1, "m": 0.001, "mi": 1.609344},
    ),
}
WEIGHT_UNITS = {"kg": 1, "g": 0.001, "lb": 0.45359237, "lbs": 0.45359237}
HEIGHT_UNITS = {"m": 1, "cm": 0.01, "mm": 0.001, "in": 0.0254, "ft": 0.3048}
SLEEP_HOURS = {name: scale / 60 for name, scale in _MINUTES.items()}
ASLEEP = {"asleep", "core", "rem", "deep"}
KIND_FOR_NAME = {name: target for target, (names, _) in METRIC_TOTALS.items() for name in names}
# Asleep segments closer together than this belong to one night or nap.
SLEEP_SESSION_GAP = timedelta(hours=3)
# Segments this far outside the reporting window cannot belong to a session that ends inside it.
_SLEEP_MARGIN = timedelta(days=2)
# Clock differences and offsets can place a real reading slightly ahead of this computer.
FUTURE_TOLERANCE = timedelta(hours=24)
# "Cal" is the dietary Calorie, a kilocalorie. Lower-case "cal" is the small calorie.
_CALORIE_SPELLINGS = {"cal": "cal", "Cal": "kcal"}


def instant(value: str) -> datetime:
    return datetime.fromisoformat(value).astimezone(UTC)


def reporting_zone(name: str) -> ZoneInfo:
    """Resolve an IANA zone name and report every failed lookup as invalid input."""
    try:
        if not name or len(name) > 80:
            raise ValueError
        return ZoneInfo(name)
    except (OSError, ValueError, ZoneInfoNotFoundError):
        # A directory of the zone database, such as "America", fails with an operating-system error.
        raise ValueError("Unknown reporting timezone.") from None


def unit_scale(unit: object, units: dict) -> float | None:
    """Return the conversion factor for a reported unit, or None when it is unsupported."""
    if not isinstance(unit, str):
        return None
    unit = unit.strip()
    name = unit.casefold()
    if name == "cal":
        name = _CALORIE_SPELLINGS.get(unit)
    return units.get(name)


def _convert(record: dict, units: dict) -> float | None:
    scale = unit_scale(record["unit"], units)
    return None if scale is None else record["value"] * scale


def snapshot_day(row: dict) -> date | None:
    """Return the calendar day a daily total declares with its own offset, if it has that shape."""
    start = datetime.fromisoformat(row["start"])
    if start.utcoffset() is None or start.time() != time.min:
        return None
    if (end_value := row.get("end")) is not None:
        end = datetime.fromisoformat(end_value)
        next_midnight = (
            end.utcoffset() is not None
            and end.time() == time.min
            and end.date() - start.date() == timedelta(days=1)
            and end > start
        )
        if end != start and not next_midnight:
            return None
    return start.date()


def _total(
    samples: list[tuple[datetime, datetime, str, float]], *, require_interval_consistency: bool
) -> float | None:
    if not samples or len({source for _, _, source, _ in samples}) != 1:
        return None
    samples.sort()
    previous_start = previous_end = None
    for start, end, _, _ in samples:
        if require_interval_consistency and len(samples) > 1 and start == end:
            return None
        if previous_start == start or (previous_end and start < previous_end):
            return None
        previous_start, previous_end = start, end
    return round(sum(value for _, _, _, value in samples), 3)


def _sleep_sessions(segments: list[tuple[datetime, datetime]]) -> list[tuple[datetime, float]]:
    """Group one source's asleep segments into (wake time, asleep seconds) sessions."""
    sessions = []
    wake = None
    seconds = 0.0
    for start, end in sorted(segments):
        if wake is not None and start - wake >= SLEEP_SESSION_GAP:
            sessions.append((wake, seconds))
            wake = None
            seconds = 0.0
        covered_until = start if wake is None else wake
        seconds += max(0.0, (end - max(start, covered_until)).total_seconds())
        wake = end if wake is None else max(wake, end)
    if wake is not None:
        sessions.append((wake, seconds))
    return sessions


class _DailyActivity:
    def __init__(self, day: date, zone: ZoneInfo, *, require_interval_consistency: bool):
        self.day = day
        self.start = datetime.combine(day, time.min, zone).astimezone(UTC)
        self.end = datetime.combine(day + timedelta(days=1), time.min, zone).astimezone(UTC)
        self.totals = {name: [] for name in METRIC_TOTALS}
        self.snapshots: dict[str, tuple[int, float]] = {}
        self.incomplete = set()
        self.require_interval_consistency = require_interval_consistency

    def add(self, row: dict, start: datetime, end: datetime):
        target = KIND_FOR_NAME[row["name"]]
        if start < self.start < end:
            self.incomplete.add(target)
        if not self.start <= start < self.end:
            return
        if end > self.end:
            self.incomplete.add(target)
            return
        value = _convert(row, METRIC_TOTALS[target][1])
        if value is not None and value >= 0:
            self.totals[target].append((start, end, row.get("source", ""), value))
        else:
            self.incomplete.add(target)

    def add_snapshot(self, target: str, value: float, order: int):
        # The newest labelled upload wins, whichever source string it carries.
        previous = self.snapshots.get(target)
        if previous is None or order > previous[0]:
            self.snapshots[target] = (order, value)

    def _activity_total(self, name: str) -> float | None:
        # A labelled snapshot replaces individual readings for its metric and day.
        if name in self.snapshots:
            return round(self.snapshots[name][1], 3)
        if name in self.incomplete:
            return None
        return _total(self.totals[name], require_interval_consistency=self.require_interval_consistency)

    def values(self, sleep_hours: float | None) -> dict:
        return {
            "day": self.day.isoformat(),
            **{name: self._activity_total(name) for name in METRIC_TOTALS},
            "sleep_hours": sleep_hours,
        }


class HealthOverview:
    def __init__(
        self,
        day: date,
        zone: ZoneInfo,
        *,
        days: int = 1,
        require_interval_consistency: bool = False,
        now: datetime | None = None,
    ):
        self.zone = zone
        self.weight_by_day = {}
        self.height = None
        self.latest_allowed = (now or datetime.now(UTC)) + FUTURE_TOLERANCE
        end = day.toordinal()
        start = max(date.min.toordinal() + 1, end - days + 1)
        self.days = [
            _DailyActivity(
                date.fromordinal(index), zone, require_interval_consistency=require_interval_consistency
            )
            for index in range(start, end + 1)
        ]
        self._by_day = {entry.day: entry for entry in self.days}
        self._sleep: dict[str, list[tuple[datetime, datetime]]] = {}
        self._sleep_summaries: dict[date, tuple[int, float]] = {}
        self._added = 0

    def add(
        self, row: dict, *, daily_snapshot_order: int | None = None, order: int | None = None
    ):
        """Add one stored row. `order` ranks later uploads higher; arrival order is the default."""
        self._added += 1
        if order is None:
            order = self._added
        start = instant(row["start"])
        name = row.get("name")
        if row["kind"] == "sleep":
            self._add_sleep_segment(row, start)
            return
        if name in WEIGHT and start <= self.latest_allowed:
            day = start.astimezone(self.zone).date()
            weight = _convert(row, WEIGHT_UNITS)
            previous = self.weight_by_day.get(day)
            if weight is not None and weight > 0 and (previous is None or start > previous[0]):
                self.weight_by_day[day] = (start, weight)
        elif name in HEIGHT and start <= self.latest_allowed:
            height = _convert(row, HEIGHT_UNITS)
            if height and 0.1 <= height <= 4 and (self.height is None or start > self.height[0]):
                self.height = (start, height)
        elif name == "sleep_total":
            self._add_sleep_summary(row, order)
        elif name in KIND_FOR_NAME:
            if daily_snapshot_order is not None and (day := snapshot_day(row)) is not None:
                self._add_snapshot(row, day, daily_snapshot_order)
                return
            end = instant(row["end"]) if "end" in row else start
            for entry in self.days:
                if start < entry.end and end >= entry.start:
                    entry.add(row, start, end)

    def _add_snapshot(self, row: dict, day: date, order: int):
        entry = self._by_day.get(day)
        if entry is None:
            return
        target = KIND_FOR_NAME[row["name"]]
        value = _convert(row, METRIC_TOTALS[target][1])
        if value is not None and value >= 0:
            entry.add_snapshot(target, value, order)

    def _add_sleep_segment(self, row: dict, start: datetime):
        if row["stage"] not in ASLEEP:
            return
        end = instant(row["end"])
        if (
            start < end
            and end > self.days[0].start - _SLEEP_MARGIN
            and start < self.days[-1].end + _SLEEP_MARGIN
        ):
            self._sleep.setdefault(row.get("source", ""), []).append((start, end))

    def _add_sleep_summary(self, row: dict, order: int):
        # A summary names its own day. A revised summary for that day supersedes the earlier one.
        day = datetime.fromisoformat(row["start"]).date()
        hours = _convert(row, SLEEP_HOURS)
        previous = self._sleep_summaries.get(day)
        if (
            day in self._by_day
            and hours is not None
            and 0 <= hours <= 24
            and (previous is None or order > previous[0])
        ):
            self._sleep_summaries[day] = (order, hours)

    def _sleep_by_day(self) -> dict[date, float]:
        """Attribute each whole sleep session to the local date on which it ends."""
        asleep: dict[date, dict[str, float]] = {}
        for source, segments in self._sleep.items():
            for wake, seconds in _sleep_sessions(segments):
                by_source = asleep.setdefault(wake.astimezone(self.zone).date(), {})
                by_source[source] = by_source.get(source, 0.0) + seconds
        hours = {}
        for day in self._by_day:
            by_source = asleep.get(day, {})
            if len(by_source) == 1:
                hours[day] = round(next(iter(by_source.values())) / 3600, 3)
            elif day in self._sleep_summaries:
                # Segments from several sources overlap, and no segments leaves only the summary.
                hours[day] = round(self._sleep_summaries[day][1], 3)
        return hours

    def daily_values(self) -> list[dict]:
        sleep = self._sleep_by_day()
        return [day.values(sleep.get(day.day)) for day in self.days]

    def body_values(self) -> dict:
        history = sorted(self.weight_by_day.items())[-30:]
        weight_at, weight = history[-1][1] if history else (None, None)
        height_at, height = self.height or (None, None)
        return {
            "weight_kg": round(weight, 3) if weight else None,
            "height_m": round(height, 4) if height else None,
            "weight_at": weight_at.isoformat() if weight_at else None,
            "height_at": height_at.isoformat() if height_at else None,
            "bmi": round(weight / height**2, 2) if weight and height else None,
            "history": [
                {"start": recorded.isoformat(), "weight_kg": round(kg, 3)}
                for _, (recorded, kg) in history
            ],
        }

    def values(self) -> tuple[dict, dict]:
        return self.body_values(), self.daily_values()[-1]
