"""Normalize activities, laps, and trackpoints from marked synthetic TCX."""

from typing import Any

from .wearable_xml import (
    append_record,
    child,
    child_text,
    invalid,
    measurement,
    namespace,
    numeric,
    parse_xml,
    times,
)

TCX_NAMESPACE = "{http://www.garmin.com/xmlschemas/TrainingCenterDatabase/v2}"
TCX_ROOTS = {"TrainingCenterDatabase", TCX_NAMESPACE + "TrainingCenterDatabase"}
SPORTS = {"Running": "running", "Biking": "cycling", "Other": "other"}
LAP_FIELDS = {
    "TotalTimeSeconds": ("lap_duration", "s"),
    "DistanceMeters": ("lap_distance", "m"),
    "MaximumSpeed": ("lap_max_speed", "m/s"),
    "Calories": ("lap_energy", "kcal"),
    "AverageHeartRateBpm/Value": ("lap_average_heart_rate", "bpm"),
    "MaximumHeartRateBpm/Value": ("lap_max_heart_rate", "bpm"),
}
POINT_FIELDS = {
    "HeartRateBpm/Value": ("heart_rate", "bpm", 0, None),
    "DistanceMeters": ("distance", "m", 0, None),
    "AltitudeMeters": ("elevation", "m", None, None),
    "Cadence": ("cadence", "rpm", 0, None),
    "Position/LatitudeDegrees": ("latitude", "deg", -90, 90),
    "Position/LongitudeDegrees": ("longitude", "deg", -180, 180),
}


def _path(prefix: str, path: str) -> str:
    return "/".join(prefix + part for part in path.split("/"))


def parse(raw: bytes) -> list[dict[str, Any]]:
    root = parse_xml(raw, TCX_ROOTS)
    prefix = namespace(root)
    activities = child(root, prefix + "Activities")
    if activities is None:
        return []
    records = []
    index = 0

    for activity_index, activity in enumerate(activities.iterfind(prefix + "Activity")):
        original_sport = activity.get("Sport")
        if original_sport is not None and original_sport not in SPORTS:
            invalid()
        source = {
            "format": "tcx",
            "record_type": "Activity",
            "index": index,
            "activity_index": activity_index,
        }
        index += 1
        creator = child_text(activity, _path(prefix, "Creator/Name"))
        if creator is not None:
            source["device"] = creator
        observed_at = times(child_text(activity, prefix + "Id"))
        if original_sport is not None:
            sport = SPORTS[original_sport]
            append_record(
                records,
                {
                    "metric": "workout",
                    "value": sport,
                    "sport": sport,
                    "original_value": original_sport,
                    **observed_at,
                    "source": source,
                },
            )

        for lap_index, lap in enumerate(activity.iterfind(prefix + "Lap")):
            source = {
                **source,
                "record_type": "Lap",
                "index": index,
                "lap_index": lap_index,
            }
            index += 1
            observed_at = times(lap.get("StartTime"))
            append_record(
                records,
                {"metric": "workout_lap", "value": lap_index + 1, **observed_at, "source": source},
            )
            for field, (metric, unit) in LAP_FIELDS.items():
                value = child_text(lap, _path(prefix, field))
                if value is not None:
                    append_record(
                        records,
                        measurement(metric, unit, value, numeric(value, 0), observed_at, source),
                    )

            for track_index, track in enumerate(lap.iterfind(prefix + "Track")):
                for point_index, point in enumerate(track.iterfind(prefix + "Trackpoint")):
                    point_source = {
                        **source,
                        "record_type": "Trackpoint",
                        "index": index,
                        "track_index": track_index,
                        "point_index": point_index,
                    }
                    index += 1
                    observed_at = times(child_text(point, prefix + "Time"))
                    for field, (metric, unit, minimum, maximum) in POINT_FIELDS.items():
                        value = child_text(point, _path(prefix, field))
                        if value is not None:
                            append_record(
                                records,
                                measurement(
                                    metric,
                                    unit,
                                    value,
                                    numeric(value, minimum, maximum),
                                    observed_at,
                                    point_source,
                                ),
                            )
    return records
