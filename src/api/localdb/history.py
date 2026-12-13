"""Activity history over PostgreSQL: goal suggestions (STORAGE-10b) and daily history (HEALTH-02).

The rules stay in :func:`api.goal_planning.build_history` and
:meth:`api.sync_store.SyncStore.build_daily_history`. The queries here select the Apple rows those
rules can depend on and rebuild them as the records the SQLite store decrypts, in arrival order,
so both stores give the same :class:`~api.goal_planning.ActivityHistory` and the same
``daily_history`` rows (HEALTH_PAGE_AND_CHAT.md 2.3).

``daily_history`` reads LOCAL_STORAGE.md's Q2 and sleep queries over the window, with one exact
optimisation: a labelled daily total that converts to a non-negative value always wins for its
(target, day), so raw readings are fetched only where they can touch a (target, day) without such
a label. ``optimise=False`` fetches every raw reading of the window instead; the tests compare
both paths.

Every query runs inside the caller's ``REPEATABLE READ, READ ONLY`` transaction, is parameterised
and never writes. Database errors leave through the pool as :mod:`api.localdb.contracts` errors.
"""

from __future__ import annotations

import threading
from copy import deepcopy
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from ..goal_planning import (
    _HISTORY_METRICS,
    ENERGY_WINDOW_DAYS,
    ActivityHistory,
    HistoryWindow,
    build_history,
    history_window,
)
from ..health_overview import ASLEEP, KIND_FOR_NAME, METRIC_TOTALS, snapshot_day, unit_scale
from ..sync_store import MAX_HISTORY_DAYS, SyncStore
from .projection import METRIC_IDS, _shift, change_token, local_iso, number

SLEEP_SUMMARY = "sleep_total"
HISTORY_NAMES = frozenset(
    name for name, kind in KIND_FOR_NAME.items() if kind in _HISTORY_METRICS
)

MAX_SPAN = (
    "SELECT coalesce(max(max_span), interval '0') FROM health.sample_stat"
    " WHERE provider_id = 1 AND metric_id = ANY(%s::int[])"
)

#: Every history reading that touches the window; the look-back by ``max_span`` is exact.
HISTORY_SAMPLES = """
SELECT s.sample_id, s.metric_id, s.start_at, s.start_offset_min, s.end_at, s.end_offset_min,
       s.value, u.label, src.label, l.rank
FROM health.health_sample s
LEFT JOIN health.daily_total_label l ON l.sample_id = s.sample_id
JOIN health.unit u ON u.unit_id = s.unit_id
LEFT JOIN health.source src ON src.source_id = s.source_id
WHERE s.provider_id = 1 AND s.metric_id = ANY(%(metric_ids)s::int[])
  AND s.start_at <= %(window_end)s
  AND s.start_at >= %(look_back)s
  AND coalesce(s.end_at, s.start_at) >= %(window_start)s
"""

#: Sleep summaries whose own date can fall between the first and last day.
SUMMARIES = """
SELECT s.sample_id, s.metric_id, s.start_at, s.start_offset_min, s.end_at, s.end_offset_min,
       s.value, u.label, src.label, l.rank
FROM health.health_sample s
LEFT JOIN health.daily_total_label l ON l.sample_id = s.sample_id
JOIN health.unit u ON u.unit_id = s.unit_id
LEFT JOIN health.source src ON src.source_id = s.source_id
WHERE s.provider_id = 1 AND s.metric_id = %(metric_id)s
  AND s.start_at >= %(low)s AND s.start_at < %(high)s
"""

SEGMENTS = """
SELECT g.segment_id, g.start_at, g.start_offset_min, g.end_at, g.end_offset_min, g.stage,
       src.label
FROM health.sleep_segment g
LEFT JOIN health.source src ON src.source_id = g.source_id
WHERE g.provider_id = 1 AND g.stage = ANY(%(stages)s::text[])
  AND g.end_at >= %(low)s AND g.start_at <= %(high)s
ORDER BY g.segment_id
"""

WORKOUTS = """
SELECT workout_id, name, start_at, start_offset_min, end_at, end_offset_min, duration_seconds
FROM health.workout
WHERE provider_id = 1 AND start_at >= %(low)s AND start_at < %(high)s
ORDER BY workout_id
"""


def _metric(row: tuple, names: dict[int, str]) -> tuple[int, dict, int | None]:
    sample_id, metric_id, start_at, start_offset, end_at, end_offset, value, unit, source, rank = row
    record = {
        "provider": "apple",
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


def history_rows(connection, window: HistoryWindow) -> list[tuple[int, dict, int | None]]:
    """The Apple rows :func:`build_history` reads for ``window``, as SQLite stores them."""
    wanted = sorted(HISTORY_NAMES | {SLEEP_SUMMARY})
    ids = dict(connection.execute(METRIC_IDS, (wanted,)).fetchall())
    names = {metric_id: name for name, metric_id in ids.items()}
    metrics: list[tuple[int, dict, int | None]] = []
    history_ids = sorted(ids[name] for name in HISTORY_NAMES if name in ids)
    if history_ids:
        (max_span,) = connection.execute(MAX_SPAN, (history_ids,)).fetchone()
        for row in connection.execute(
            HISTORY_SAMPLES,
            {
                "metric_ids": history_ids,
                "window_start": window.start,
                "window_end": window.end,
                "look_back": _shift(window.start, -max_span),
            },
        ):
            metrics.append(_metric(row, names))
    if SLEEP_SUMMARY in ids:
        # A summary's own date is less than a day from its UTC date.
        low = _shift(datetime.combine(window.first, time.min, UTC), -timedelta(days=1))
        high = _shift(datetime.combine(window.through, time.min, UTC), timedelta(days=2))
        for row in connection.execute(
            SUMMARIES, {"metric_id": ids[SLEEP_SUMMARY], "low": low, "high": high}
        ):
            metrics.append(_metric(row, names))
    # Arrival order, as SQLite's rowid: a later sleep summary for a day wins.
    metrics.sort(key=lambda entry: entry[0])

    rows = list(metrics)
    for segment_id, start_at, start_offset, end_at, end_offset, stage, source in connection.execute(
        SEGMENTS,
        {
            "stages": sorted(ASLEEP | {"in_bed"}),
            "low": _shift(window.start, -window.sleep_margin),
            "high": _shift(window.end, window.sleep_margin),
        },
    ):
        segment = {
            "provider": "apple",
            "kind": "sleep",
            "stage": stage,
            "start": local_iso(start_at, start_offset),
            "end": local_iso(end_at, end_offset),
        }
        if source is not None:
            segment["source"] = source
        rows.append((segment_id, segment, None))
    for workout_id, name, start_at, start_offset, end_at, end_offset, duration in (
        connection.execute(WORKOUTS, {"low": window.start, "high": window.end})
    ):
        rows.append(
            (
                workout_id,
                {
                    "provider": "apple",
                    "kind": "workout",
                    "name": name,
                    "start": local_iso(start_at, start_offset),
                    "end": local_iso(end_at, end_offset),
                    "duration_seconds": number(duration),
                },
                None,
            )
        )
    return rows


def load_history(
    pool, zone: ZoneInfo, through: date, *, days: int = ENERGY_WINDOW_DAYS
) -> ActivityHistory:
    """:func:`api.goal_planning.load_history` for the PostgreSQL store, in one snapshot."""
    window = history_window(zone, through, days=days)
    with pool.transaction(snapshot=True) as connection:
        rows = history_rows(connection, window)
    return build_history(rows, zone, through, days=days)


# --------------------------------------------------------------------------- daily history

#: The sleep segments the weekly projections may see lie within this margin of the window
#: (``api.sync_store._HISTORY_SLEEP_MARGIN``).
DAILY_SLEEP_MARGIN = timedelta(days=2)
_MAX_CACHED_DAILY = 8

#: Readings labelled as the daily total of a day in the window (daily_total_label_day index).
LABELLED_DAYS = """
SELECT s.sample_id, s.metric_id, s.start_at, s.start_offset_min, s.end_at, s.end_offset_min,
       s.value, u.label, src.label, l.rank
FROM health.daily_total_label l
JOIN health.health_sample s ON s.sample_id = l.sample_id
JOIN health.unit u ON u.unit_id = s.unit_id
LEFT JOIN health.source src ON src.source_id = s.source_id
WHERE l.local_day BETWEEN %(first)s AND %(last)s
  AND s.provider_id = 1 AND s.metric_id = ANY(%(metric_ids)s::int[])
"""

#: Raw readings that touch one run of days [low, high) of one metric: an index range scan of
#: health_sample_series per run. ``look_back`` is ``low`` less the metric's longest span, so the
#: range is exact. A reading spanning two runs comes back twice; the caller keeps one. OFFSET 0
#: keeps the planner from flattening the lateral subquery into one scan of every sample
#: (EXPLAIN on 3.1M synthetic samples, HEALTH-02: 234 ms parallel seq scan without it, 12 ms
#: index range scans with it).
RUN_SAMPLES = """
SELECT s.sample_id, s.metric_id, s.start_at, s.start_offset_min, s.end_at, s.end_offset_min,
       s.value, u.label, src.label, l.rank
FROM unnest(%(metric_ids)s::int[], %(low)s::timestamptz[], %(high)s::timestamptz[],
            %(look_back)s::timestamptz[]) AS w(metric_id, low, high, look_back)
CROSS JOIN LATERAL (
    SELECT x.sample_id, x.metric_id, x.start_at, x.start_offset_min, x.end_at,
           x.end_offset_min, x.value, x.unit_id, x.source_id
    FROM health.health_sample x
    WHERE x.provider_id = 1 AND x.metric_id = w.metric_id
      AND x.start_at < w.high AND x.start_at >= w.look_back
      AND coalesce(x.end_at, x.start_at) >= w.low
    OFFSET 0
) s
LEFT JOIN health.daily_total_label l ON l.sample_id = s.sample_id
JOIN health.unit u ON u.unit_id = s.unit_id
LEFT JOIN health.source src ON src.source_id = s.source_id
"""

MAX_SPANS = (
    "SELECT metric_id, max_span FROM health.sample_stat"
    " WHERE provider_id = 1 AND metric_id = ANY(%s::int[])"
)


def _day_start(day: date, zone: ZoneInfo) -> datetime:
    """The first instant of a local day, as ``HealthOverview`` computes it."""
    return datetime.combine(day, time.min, zone).astimezone(UTC)


def check_window(timezone: object, first: object, last: object) -> None:
    """The argument checks of the SQLite ``daily_history``, with the same ValueError messages."""
    valid = (
        isinstance(timezone, ZoneInfo)
        and type(first) is date
        and type(last) is date
        and first <= last
        and first.year > 1
        and last.year < 9999
    )
    if not valid:
        raise ValueError("Invalid history window.")
    if (last - first).days + 1 > MAX_HISTORY_DAYS:
        raise ValueError(f"The history window is longer than {MAX_HISTORY_DAYS} days.")


def _covered(labelled: list[tuple[int, dict, int | None]]) -> set[tuple[str, date]]:
    """(target, day) pairs whose labelled total wins outright (``HealthOverview._add_snapshot``)."""
    covered = set()
    for _, record, _ in labelled:
        target = KIND_FOR_NAME.get(record["name"])
        day = snapshot_day(record)
        if target is None or day is None:
            continue
        scale = unit_scale(record["unit"], METRIC_TOTALS[target][1])
        if scale is not None and record["value"] * scale >= 0:
            covered.add((target, day))
    return covered


def _runs(
    days: list[date], covered: set[tuple[str, date]], target: str, zone: ZoneInfo
) -> list[tuple[datetime, datetime]]:
    """Maximal runs of consecutive window days without a winning label, as [low, high)."""
    runs: list[tuple[datetime, datetime]] = []
    run_first = None
    for index, day in enumerate(days + [None]):
        open_day = day is not None and (target, day) not in covered
        if open_day and run_first is None:
            run_first = day
        elif not open_day and run_first is not None:
            runs.append((_day_start(run_first, zone), _day_start(days[index - 1] + timedelta(days=1), zone)))
            run_first = None
    return runs


def daily_history_rows(
    connection, zone: ZoneInfo, first: date, last: date, *, optimise: bool = True
) -> list[tuple[int, dict, int | None]]:
    """The Apple rows :meth:`SyncStore.build_daily_history` reads for the window."""
    window_start = _day_start(first, zone)
    window_end = _day_start(last + timedelta(days=1), zone)
    wanted = sorted(set(KIND_FOR_NAME) | {SLEEP_SUMMARY})
    ids = dict(connection.execute(METRIC_IDS, (wanted,)).fetchall())
    names = {metric_id: name for name, metric_id in ids.items()}
    total_ids = sorted(ids[name] for name in KIND_FOR_NAME if name in ids)
    metrics: dict[int, tuple[int, dict, int | None]] = {}
    if total_ids:
        covered: set[tuple[str, date]] = set()
        if optimise:
            for row in connection.execute(
                LABELLED_DAYS, {"first": first, "last": last, "metric_ids": total_ids}
            ):
                entry = _metric(row, names)
                metrics[entry[0]] = entry
            covered = _covered(list(metrics.values()))
        days = [first + timedelta(days=offset) for offset in range((last - first).days + 1)]
        spans = dict(connection.execute(MAX_SPANS, (total_ids,)).fetchall())
        run_ids, lows, highs, look_backs = [], [], [], []
        for metric_id in total_ids:
            target = KIND_FOR_NAME[names[metric_id]]
            runs = _runs(days, covered, target, zone) if optimise else [(window_start, window_end)]
            span = spans.get(metric_id, timedelta(0))
            for low, high in runs:
                run_ids.append(metric_id)
                lows.append(low)
                highs.append(high)
                look_backs.append(_shift(low, -span))
        if run_ids:
            for row in connection.execute(
                RUN_SAMPLES,
                {"metric_ids": run_ids, "low": lows, "high": highs, "look_back": look_backs},
            ):
                entry = _metric(row, names)
                metrics.setdefault(entry[0], entry)
    if SLEEP_SUMMARY in ids:
        # A summary's own date is less than a day from its UTC date.
        low = _shift(datetime.combine(first, time.min, UTC), -timedelta(days=1))
        high = _shift(datetime.combine(last, time.min, UTC), timedelta(days=2))
        for row in connection.execute(
            SUMMARIES, {"metric_id": ids[SLEEP_SUMMARY], "low": low, "high": high}
        ):
            entry = _metric(row, names)
            metrics[entry[0]] = entry
    # Arrival order, as SQLite's rowid: a later sleep summary for a day wins.
    rows = sorted(metrics.values(), key=lambda entry: entry[0])
    for segment_id, start_at, start_offset, end_at, end_offset, stage, source in connection.execute(
        SEGMENTS,
        {
            "stages": sorted(ASLEEP),
            "low": _shift(window_start, -DAILY_SLEEP_MARGIN),
            "high": _shift(window_end, DAILY_SLEEP_MARGIN),
        },
    ):
        segment = {
            "provider": "apple",
            "kind": "sleep",
            "stage": stage,
            "start": local_iso(start_at, start_offset),
            "end": local_iso(end_at, end_offset),
        }
        if source is not None:
            segment["source"] = source
        rows.append((segment_id, segment, None))
    for workout_id, name, start_at, start_offset, end_at, end_offset, duration in (
        connection.execute(WORKOUTS, {"low": window_start, "high": window_end})
    ):
        rows.append(
            (
                workout_id,
                {
                    "provider": "apple",
                    "kind": "workout",
                    "name": name,
                    "start": local_iso(start_at, start_offset),
                    "end": local_iso(end_at, end_offset),
                    "duration_seconds": number(duration),
                },
                None,
            )
        )
    return rows


def daily_history(
    pool,
    zone: ZoneInfo,
    first: date,
    last: date,
    *,
    cache: dict | None = None,
    lock: threading.Lock | None = None,
    optimise: bool = True,
) -> list[dict]:
    """``SyncStore.daily_history`` for the PostgreSQL store, in one read-only snapshot.

    Cached in ``cache`` by (zone, first, last) and the Q0 change token; callers get a copy.
    """
    check_window(zone, first, last)
    key = (str(zone), first, last)
    lock = lock or threading.Lock()
    with pool.transaction(snapshot=True) as connection:
        token = change_token(connection)
        if cache is not None and optimise:
            with lock:
                cached = cache.get(key)
            if cached is not None and cached[0] == token:
                return deepcopy(cached[1])
        rows = daily_history_rows(connection, zone, first, last, optimise=optimise)
    history = SyncStore.build_daily_history(rows, zone, first, last)
    if cache is not None and optimise:
        with lock:
            cache.pop(key, None)
            cache[key] = (token, history)
            while len(cache) > _MAX_CACHED_DAILY:
                del cache[next(iter(cache))]
    return deepcopy(history)


__all__ = ["daily_history", "daily_history_rows", "history_rows", "load_history"]
