"""The Apple Health status projection over PostgreSQL (LOCAL_STORAGE.md 2.6, STORAGE-06).

The rules stay in :mod:`api.health_overview`. The queries here select only the rows a
projection can depend on and hand them to the unchanged ``HealthOverview``, so the payload is the
one :meth:`api.sync_store.SyncStore.status` builds by decrypting every record.

All zone arithmetic happens in Python: day boundaries arrive as UTC instants and PostgreSQL's
time-zone database is never consulted. Metric ids are resolved first, in their own query, and
passed as ``int[]`` parameters; no status query joins samples to ``metric`` by name or uses
``ANY`` over a subquery (STORAGE-05 planner findings). Q2 is the ``UNION`` of an index range scan
on ``health_sample_series`` and an index scan on ``daily_total_label_day``.

Every function takes a connection inside the caller's ``REPEATABLE READ, READ ONLY``
transaction and never writes.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta, timezone
from functools import lru_cache
from zoneinfo import ZoneInfo

from ..apple_full_export import SECTIONS
from ..health_overview import (
    _SLEEP_MARGIN,
    ASLEEP,
    FUTURE_TOLERANCE,
    HEIGHT,
    KIND_FOR_NAME,
    WEIGHT,
    HealthOverview,
)
from ..sync_store import _MEAN_TREND_METRICS, _TREND_METRICS

APPLE = 1
SLEEP_SUMMARY = "sleep_total"
TOTAL_METRICS = frozenset(KIND_FOR_NAME)
BODY_METRICS = frozenset(WEIGHT | HEIGHT)
REPORT_DAYS = 7
_RECENT_WORKOUTS = 7
_EARLIEST = datetime.min.replace(tzinfo=UTC)
_LATEST = datetime.max.replace(tzinfo=UTC)

# --------------------------------------------------------------------------- queries

#: Q0, the change token. Rows are only ever added, and every write adds an upload batch or a
#: label, so an unchanged token means an unchanged projection, whichever process wrote.
CHANGE_QUERY = (
    "SELECT (SELECT max(batch_id) FROM health.upload_batch), max(rank), min(rank), count(*)"
    " FROM health.daily_total_label"
)

METRIC_IDS = "SELECT name, metric_id FROM health.metric WHERE name = ANY(%s::text[])"

#: Q1: count, latest reading at or before the horizon (ties to the earlier arrival) and the
#: first reading after it, per Apple metric.
LATEST = """
SELECT m.name, st.sample_count, l.start_at, l.start_offset_min, l.value, l.unit, l.source,
       f.next_future
FROM health.sample_stat st
JOIN health.metric m ON m.metric_id = st.metric_id
LEFT JOIN LATERAL (
    SELECT s.start_at, s.start_offset_min, s.value, u.label AS unit, src.label AS source
    FROM health.health_sample s
    JOIN health.unit u ON u.unit_id = s.unit_id
    LEFT JOIN health.source src ON src.source_id = s.source_id
    WHERE s.provider_id = st.provider_id AND s.metric_id = st.metric_id
      AND s.start_at <= %(horizon)s
    ORDER BY s.start_at DESC, s.sample_id
    LIMIT 1) l ON true
LEFT JOIN LATERAL (
    SELECT min(s.start_at) AS next_future
    FROM health.health_sample s
    WHERE s.provider_id = st.provider_id AND s.metric_id = st.metric_id
      AND s.start_at > %(horizon)s) f ON true
WHERE st.provider_id = 1
ORDER BY st.metric_id
"""

MAX_SPAN = (
    "SELECT coalesce(max(max_span), interval '0') FROM health.sample_stat"
    " WHERE provider_id = 1 AND metric_id = ANY(%s::int[])"
)

#: Q2: every row of the five activity totals that touches the window (the look-back by
#: ``max_span`` is exact), plus every labelled total whose own date is in the window.
TOTAL_ROWS = """
SELECT q.sample_id, q.metric_id, q.start_at, q.start_offset_min, q.end_at, q.end_offset_min,
       q.value, u.label, src.label, q.rank
FROM (
    SELECT s.sample_id, s.metric_id, s.start_at, s.start_offset_min, s.end_at, s.end_offset_min,
           s.value, s.unit_id, s.source_id, l.rank
    FROM health.health_sample s
    LEFT JOIN health.daily_total_label l ON l.sample_id = s.sample_id
    WHERE s.provider_id = 1 AND s.metric_id = ANY(%(metric_ids)s::int[])
      AND s.start_at < %(window_end)s
      AND s.start_at >= %(look_back)s
      AND coalesce(s.end_at, s.start_at) >= %(window_start)s
    UNION
    SELECT s.sample_id, s.metric_id, s.start_at, s.start_offset_min, s.end_at, s.end_offset_min,
           s.value, s.unit_id, s.source_id, l.rank
    FROM health.daily_total_label l
    JOIN health.health_sample s ON s.sample_id = l.sample_id
    WHERE l.local_day BETWEEN %(first_day)s AND %(last_day)s AND s.provider_id = 1
) q
JOIN health.unit u ON u.unit_id = q.unit_id
LEFT JOIN health.source src ON src.source_id = q.source_id
ORDER BY q.sample_id
"""

#: Weight and height up to the horizon (low volume), and sleep summaries near the window.
SAMPLES_BETWEEN = """
SELECT s.sample_id, s.metric_id, s.start_at, s.start_offset_min, s.end_at, s.end_offset_min,
       s.value, u.label, src.label, NULL::bigint
FROM health.health_sample s
JOIN health.unit u ON u.unit_id = s.unit_id
LEFT JOIN health.source src ON src.source_id = s.source_id
WHERE s.provider_id = 1 AND s.metric_id = ANY(%(metric_ids)s::int[])
  AND s.start_at >= %(low)s AND s.start_at <= %(high)s
ORDER BY s.sample_id
"""

SLEEP_SEGMENTS = """
SELECT g.start_at, g.start_offset_min, g.end_at, g.end_offset_min, g.stage, src.label
FROM health.sleep_segment g
LEFT JOIN health.source src ON src.source_id = g.source_id
WHERE g.provider_id = 1 AND g.stage = ANY(%(stages)s::text[])
  AND g.end_at > %(low)s AND g.start_at < %(high)s
ORDER BY g.segment_id
"""

WORKOUT_COUNT = "SELECT count(*) FROM health.workout WHERE provider_id = 1"

RECENT_WORKOUTS = """
SELECT name, start_at, start_offset_min, end_at, end_offset_min, duration_seconds
FROM health.workout
WHERE provider_id = 1
ORDER BY start_at DESC, workout_id
LIMIT %s
"""

SECTION_COUNTS = "SELECT section, record_count FROM health.archive_stat WHERE record_count > 0"

#: Q3: per metric, day bucket and unit: count, sum in arrival order, and the newest reading.
TREND = """
SELECT q.metric_id, q.day_index, u.label, q.readings, q.total, q.last_value, q.last_at,
       q.last_offset, q.last_id
FROM (
    SELECT s.metric_id,
           width_bucket(s.start_at, %(bounds)s::timestamptz[]) AS day_index,
           s.unit_id,
           count(*) AS readings,
           sum(s.value ORDER BY s.sample_id) AS total,
           (array_agg(s.value ORDER BY s.start_at DESC, s.sample_id))[1] AS last_value,
           (array_agg(s.start_at ORDER BY s.start_at DESC, s.sample_id))[1] AS last_at,
           (array_agg(s.start_offset_min ORDER BY s.start_at DESC, s.sample_id))[1]
               AS last_offset,
           (array_agg(s.sample_id ORDER BY s.start_at DESC, s.sample_id))[1] AS last_id
    FROM health.health_sample s
    WHERE s.provider_id = 1 AND s.metric_id = ANY(%(metric_ids)s::int[])
      AND s.start_at >= %(window_start)s AND s.start_at < %(window_end)s
      AND s.start_at <= %(horizon)s
    GROUP BY 1, 2, 3) q
JOIN health.unit u ON u.unit_id = q.unit_id
"""

WORKOUTS_BY_DAY = """
SELECT width_bucket(start_at, %(bounds)s::timestamptz[]), count(*)
FROM health.workout
WHERE provider_id = 1 AND start_at >= %(window_start)s AND start_at < %(window_end)s
GROUP BY 1
"""

ECGS_BY_DAY = """
SELECT width_bucket(start_at, %(bounds)s::timestamptz[]), count(*)
FROM health.apple_archive_record
WHERE section = 'ecg' AND start_at >= %(window_start)s AND start_at < %(window_end)s
GROUP BY 1
"""

LAST_UPLOAD = """
SELECT received_at, received, projected, unprojected
FROM health.upload_batch
WHERE provider_id = 1 AND route IN ('detail', 'daily')
ORDER BY batch_id DESC
LIMIT 1
"""

WORKOUT_CONFLICTS = (
    "SELECT count(*) FROM health.workout_conflict c"
    " JOIN health.workout w ON w.workout_id = c.workout_id WHERE w.provider_id = 1"
)


# --------------------------------------------------------------------------- values


@lru_cache(maxsize=512)
def _offset(minutes: int) -> timezone:
    return UTC if minutes == 0 else timezone(timedelta(minutes=minutes))


def local_iso(moment: datetime, offset_minutes: int) -> str:
    """The instant as the ISO string it was written with: its own offset, ``isoformat()``."""
    return moment.astimezone(_offset(offset_minutes)).isoformat()


def number(value: float) -> int | float:
    """An integral value as an integer, as the upload parsers' ``_number`` returns it."""
    return int(value) if value.is_integer() else value


def _shift(moment: datetime, delta: timedelta) -> datetime:
    try:
        return moment + delta
    except OverflowError:
        return _EARLIEST if delta < timedelta(0) else _LATEST


def _metric_row(row: tuple, names: dict[int, str]) -> tuple[int, dict, int | None]:
    sample_id, metric_id, start_at, start_offset, end_at, end_offset, value, unit, source, rank = row
    record = {
        "kind": "metric",
        "name": names[metric_id],
        "start": local_iso(start_at, start_offset),
        "value": number(value),
        "unit": unit,
    }
    if end_at is not None:
        record["end"] = local_iso(end_at, end_offset)
    if source is not None:
        record["source"] = source
    return sample_id, record, rank


# --------------------------------------------------------------------------- projection


def change_token(connection) -> tuple:
    return tuple(connection.execute(CHANGE_QUERY).fetchone())


def project(
    connection,
    *,
    zone: ZoneInfo,
    day: date,
    moment: datetime,
    require_interval_consistency: bool,
    include_metric_trend: bool,
) -> tuple[dict, datetime | None, datetime | None]:
    """Build the projection. Also return the first and last instants it holds for."""
    horizon = moment + FUTURE_TOLERANCE
    overview = HealthOverview(
        day,
        zone,
        days=REPORT_DAYS,
        require_interval_consistency=require_interval_consistency,
        now=moment,
    )
    days = overview.days
    window_start, window_end = days[0].start, days[-1].end
    wanted = TOTAL_METRICS | BODY_METRICS | {SLEEP_SUMMARY}
    if include_metric_trend:
        wanted |= _TREND_METRICS
    ids = dict(connection.execute(METRIC_IDS, (sorted(wanted),)).fetchall())
    names = {metric_id: name for name, metric_id in ids.items()}

    def ids_of(group) -> list[int]:
        return sorted(ids[name] for name in group if name in ids)

    # Q1: counts, latest and the cache validity window.
    counts: dict[str, int] = {}
    latest: dict[str, dict] = {}
    newest_included = earliest_excluded = None
    for name, count, start_at, offset, value, unit, source, next_future in connection.execute(
        LATEST, {"horizon": horizon}
    ):
        counts[name] = count
        if start_at is not None:
            reading = {"start": local_iso(start_at, offset), "value": number(value), "unit": unit}
            if source is not None:
                reading["source"] = source
            latest[name] = reading
            if newest_included is None or start_at > newest_included:
                newest_included = start_at
        if next_future is not None and (earliest_excluded is None or next_future < earliest_excluded):
            earliest_excluded = next_future

    # Q2 and the low-volume series HealthOverview reads, added in arrival order.
    rows: list[tuple[int, dict, int | None]] = []
    total_ids = ids_of(TOTAL_METRICS)
    if total_ids:
        (max_span,) = connection.execute(MAX_SPAN, (total_ids,)).fetchone()
        for row in connection.execute(
            TOTAL_ROWS,
            {
                "metric_ids": total_ids,
                "window_start": window_start,
                "window_end": window_end,
                "look_back": _shift(window_start, -max_span),
                "first_day": days[0].day,
                "last_day": days[-1].day,
            },
        ):
            rows.append(_metric_row(row, names))
    body_ids = ids_of(BODY_METRICS)
    if body_ids:
        for row in connection.execute(
            SAMPLES_BETWEEN, {"metric_ids": body_ids, "low": _EARLIEST, "high": horizon}
        ):
            rows.append(_metric_row(row, names))
    if SLEEP_SUMMARY in ids:
        # A summary names the date of its start in its own offset, which is less than a day
        # from UTC; HealthOverview keeps those inside the window.
        low = _shift(datetime.combine(days[0].day, time.min, UTC), -timedelta(days=1))
        high = _shift(datetime.combine(days[-1].day, time.min, UTC), timedelta(days=2))
        for row in connection.execute(
            SAMPLES_BETWEEN, {"metric_ids": [ids[SLEEP_SUMMARY]], "low": low, "high": high}
        ):
            rows.append(_metric_row(row, names))
    rows.sort(key=lambda entry: entry[0])
    for sample_id, record, rank in rows:
        overview.add(record, daily_snapshot_order=rank, order=sample_id)

    for start_at, start_offset, end_at, end_offset, stage, source in connection.execute(
        SLEEP_SEGMENTS,
        {
            "stages": sorted(ASLEEP),
            "low": _shift(window_start, -_SLEEP_MARGIN),
            "high": _shift(window_end, _SLEEP_MARGIN),
        },
    ):
        segment = {
            "kind": "sleep",
            "stage": stage,
            "start": local_iso(start_at, start_offset),
            "end": local_iso(end_at, end_offset),
        }
        if source is not None:
            segment["source"] = source
        overview.add(segment)

    (workout_count,) = connection.execute(WORKOUT_COUNT).fetchone()
    recent = [
        {
            "name": name,
            "start": local_iso(start_at, start_offset),
            "end": local_iso(end_at, end_offset),
            "duration_seconds": number(duration),
        }
        for name, start_at, start_offset, end_at, end_offset, duration in connection.execute(
            RECENT_WORKOUTS, (_RECENT_WORKOUTS,)
        )
    ]
    stored_sections = dict(connection.execute(SECTION_COUNTS).fetchall())
    sections = {name: stored_sections[name] for name in SECTIONS if name in stored_sections}

    trend = overview.daily_values()
    projection = {
        "counts": counts,
        "sections": sections,
        "latest": latest,
        "body": overview.body_values(),
        "daily": trend[-1],
        "trend": trend,
        "workouts": {"apple": workout_count},
        "recent_workouts": recent,
    }
    if include_metric_trend:
        projection["metric_trend"] = _metric_trend(
            connection, overview, names, ids_of(_TREND_METRICS), horizon
        )
    return (
        projection,
        newest_included - FUTURE_TOLERANCE if newest_included else None,
        earliest_excluded - FUTURE_TOLERANCE if earliest_excluded else None,
    )


def _metric_trend(
    connection, overview: HealthOverview, names: dict[int, str], trend_ids: list[int], horizon
) -> dict:
    days = overview.days
    bounds = [entry.start for entry in days] + [days[-1].end]
    window = {"bounds": bounds, "window_start": bounds[0], "window_end": bounds[-1]}
    # (metric, day index) -> the unit group holding the day's newest reading, and every group.
    newest: dict[tuple[str, int], tuple] = {}
    groups: dict[tuple[str, int, str], tuple] = {}
    if trend_ids:
        for metric_id, index, unit, readings, total, value, at, offset, last_id in connection.execute(
            TREND, {**window, "metric_ids": trend_ids, "horizon": horizon}
        ):
            if not 1 <= index <= len(days):
                continue
            name = names[metric_id]
            group = (at, last_id, value, offset, unit)
            groups[(name, index, unit)] = (total, readings)
            current = newest.get((name, index))
            # The newest reading wins; at the same instant, the earlier arrival (as SQLite).
            if current is None or (at, -last_id) > (current[0], -current[1]):
                newest[(name, index)] = group
    workouts = dict(connection.execute(WORKOUTS_BY_DAY, window).fetchall())
    ecgs = dict(connection.execute(ECGS_BY_DAY, window).fetchall())

    by_day: dict[int, dict] = {index: {} for index in range(1, len(days) + 1)}
    for (name, index), (at, _, value, offset, unit) in sorted(
        newest.items(), key=lambda item: (item[0][1], item[1][1])
    ):
        reading = {"start": local_iso(at, offset), "value": number(value), "unit": unit}
        if name in _MEAN_TREND_METRICS:
            total, readings = groups[(name, index, unit)]
            reading["value"] = round(total / readings, 1)
            reading["aggregate"] = "mean"
        by_day[index][name] = reading

    metric_trend = {}
    for index, entry in enumerate(days, start=1):
        daily = by_day[index]
        if entry.day in overview.weight_by_day:
            _, weight = overview.weight_by_day[entry.day]
            daily["weight_kg"] = {"value": round(weight, 3), "unit": "kg"}
        daily["workout_count"] = {"value": workouts.get(index, 0), "unit": "workouts"}
        daily["ecg_count"] = {"value": ecgs.get(index, 0), "unit": "recordings"}
        metric_trend[entry.day.isoformat()] = daily
    return metric_trend


def upload_metadata(connection) -> dict:
    """``last_upload``, ``last_upload_result`` and ``workout_conflicts`` for Apple."""
    row = connection.execute(LAST_UPLOAD).fetchone()
    (conflicts,) = connection.execute(WORKOUT_CONFLICTS).fetchone()
    if row is None:
        return {"last_upload": None, "last_upload_result": None, "workout_conflicts": conflicts}
    received_at, received, projected, unprojected = row
    return {
        "last_upload": received_at.astimezone(UTC).isoformat(),
        "last_upload_result": {
            "received": received,
            "projected": projected,
            "unprojected": unprojected,
        },
        "workout_conflicts": conflicts,
    }

