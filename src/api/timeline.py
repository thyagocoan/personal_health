"""Read-only calendar view over stored synthetic wearable observations."""

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_SOURCE_ORDER = ("fit", "tcx", "apple-health", "gpx", "csv")
INTERVAL_METRICS = {"workout", "sleep_stage"}
MAX_EVENTS = 5_000


def _utc(text: str | None) -> datetime | None:
    if not text:
        return None
    instant = datetime.fromisoformat(text)
    if instant.tzinfo is None or instant.utcoffset() is None:
        raise ValueError("An observation has no timezone")
    return instant.astimezone(UTC)


def _stamp(instant: datetime) -> str:
    return instant.isoformat().replace("+00:00", "Z")


def _bounds(day: date, name: str) -> tuple[datetime, datetime]:
    try:
        zone = ZoneInfo(name)
        start = datetime.combine(day, time.min, zone).astimezone(UTC)
        end = datetime.combine(day + timedelta(days=1), time.min, zone).astimezone(UTC)
    except (ValueError, OverflowError, ZoneInfoNotFoundError) as error:
        raise ValueError("Invalid day or timezone") from error
    if start >= end:
        raise ValueError("This calendar day does not exist in the selected timezone")
    return start, end


def _same_workout(first: dict, second: dict) -> bool:
    if first["value"] != second["value"]:
        return False
    overlap = min(first["end"], second["end"]) - max(first["start"], second["start"])
    shorter = min(first["end"] - first["start"], second["end"] - second["start"])
    return overlap > timedelta(0) and overlap * 2 >= shorter


def _workout_display(events: list[dict], preferred: str | None) -> None:
    ranks = {name: index for index, name in enumerate(DEFAULT_SOURCE_ORDER)}
    if preferred is not None:
        if preferred not in ranks:
            raise ValueError("Unknown preferred wearable source")
        ranks[preferred] = -1
    chosen = []
    workouts = [
        event for event in events if event["metric"] == "workout" and event["end"] > event["start"]
    ]
    for event in sorted(
        workouts, key=lambda e: (ranks.get(e["format"], 99), e["start"], e["event_id"])
    ):
        overlap = next(
            (
                winner
                for winner in chosen
                if winner["import_id"] != event["import_id"] and _same_workout(winner, event)
            ),
            None,
        )
        if overlap:
            event["overlaps_with"] = overlap["event_id"]
        else:
            chosen.append(event)


def _gaps(events: list[dict], lower: datetime, upper: datetime) -> list[dict]:
    windows = sorted(
        (max(event["start"], lower), min(event["end"], upper))
        for event in events
        if event["metric"] in INTERVAL_METRICS
        and event["end"] > event["start"]
        and "overlaps_with" not in event
    )
    cursor = lower
    gaps = []
    for start, end in windows:
        if start > cursor:
            gaps.append({"start_at": _stamp(cursor), "end_at": _stamp(start)})
        cursor = max(cursor, end)
    if cursor < upper:
        gaps.append({"start_at": _stamp(cursor), "end_at": _stamp(upper)})
    return gaps


def _tcx_activity_ends(records: list[dict]) -> dict[int, datetime]:
    laps = {}
    durations = {}
    for row in records:
        metric = row["metric"]
        if metric not in {"workout_lap", "lap_duration"}:
            continue
        source = row.get("source", {})
        key = (source.get("activity_index"), source.get("lap_index"))
        if None in key:
            continue
        if metric == "workout_lap":
            laps[key] = _utc(row.get("start_at"))
        else:
            durations[key] = row["value"]

    ends = {}
    incomplete = set()
    for key, start in laps.items():
        activity, _ = key
        duration = durations.get(key)
        if start is None or duration is None or duration <= 0:
            incomplete.add(activity)
            continue
        try:
            end = start + timedelta(seconds=duration)
        except (OverflowError, TypeError, ValueError):
            incomplete.add(activity)
            continue
        ends[activity] = max(end, ends.get(activity, end))
    return {activity: end for activity, end in ends.items() if activity not in incomplete}


def daily_timeline(
    imports: list[dict], day: date, timezone: str, preferred: str | None = None
) -> dict:
    lower, upper = _bounds(day, timezone)
    events = []
    untimed = 0
    for item in imports:
        tcx_ends = _tcx_activity_ends(item["records"]) if item["source_format"] == "tcx" else {}
        for index, observation in enumerate(item["records"]):
            start = _utc(observation.get("start_at"))
            if start is None:
                untimed += 1
                continue
            end = _utc(observation.get("end_at"))
            derived = False
            if end is None and observation["metric"] == "workout":
                activity = observation.get("source", {}).get("activity_index")
                lap_end = tcx_ends.get(activity)
                if lap_end is not None and lap_end > start:
                    end = lap_end
                    derived = True
            end = end or start
            if end < start:
                raise ValueError("An observation ends before it starts")
            visible = lower <= start < upper if start == end else start < upper and end > lower
            if not visible:
                continue
            if len(events) >= MAX_EVENTS:
                raise ValueError("The day exceeds the synthetic timeline limit")
            events.append(
                {
                    "event_id": f"{item['id']}:{index}",
                    "import_id": item["id"],
                    "format": item["source_format"],
                    "metric": observation["metric"],
                    "value": observation.get("value"),
                    "unit": observation.get("unit"),
                    "source": observation.get("source", {}),
                    "start": start,
                    "end": end,
                }
            )
            if derived:
                events[-1]["end_provenance"] = "tcx-lap-start-and-duration"
    _workout_display(events, preferred)
    events.sort(key=lambda event: (event["start"], event["event_id"]))
    gaps = _gaps(events, lower, upper)
    for event in events:
        start = event.pop("start")
        end = event.pop("end")
        event["start_at"] = _stamp(start)
        if start != end:
            event["end_at"] = _stamp(end)
        if event["unit"] is None:
            del event["unit"]
    return {
        "synthetic": True,
        "day": day.isoformat(),
        "timezone": timezone,
        "start_at": _stamp(lower),
        "end_at": _stamp(upper),
        "day_seconds": int((upper - lower).total_seconds()),
        "untimed_records_excluded": untimed,
        "gaps_between_recorded_intervals": gaps,
        "events": events,
    }
