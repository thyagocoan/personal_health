"""Apple vitals history and Units diagnostics over PostgreSQL (HEALTH_RECORD_EXTENSIONS.md 4.4, EXT-06).

The rules stay in :mod:`api.apple_metric_history`, used unchanged (ADR-015 decision 4). The
queries here select the Apple rows a family's history can depend on and rebuild them as the
records the SQLite store decrypts, so both stores return the same ``metric_history`` and
``metric_units`` payloads:

* Single-value families and blood pressure: the family's samples whose start lies in the window
  widened by a day on each side (``health_sample_series``). The pure module keeps those whose
  local day, in the requested zone, is in the window.
* Sleep stages: ``sleep_stage_*`` and ``sleep_total`` samples whose own date can fall in the
  window (a summary names its own day, less than a day from its UTC date), and every sleep
  segment within ``HealthOverview``'s margin of the window (``sleep_segment_time``), as the pure
  module filters them.
* Arrival order is the sample id, as SQLite's rowid; it decides only between samples (the later
  sleep summary for a day, equal starts). Segment ids are never compared with sample ids there.
* Units diagnostics read every sample of the vitals families, which are low-volume, and take
  the other names' counts from ``sample_stat`` (exact: maintained on insert and reset with the
  samples), so the per-minute metrics are never scanned.

Both payloads are cached per process by the projection change token (Q0), which also sees other
processes' writes; callers always get a copy. Every query runs in one ``REPEATABLE READ, READ
ONLY`` snapshot, is parameterised and never writes.
"""

from __future__ import annotations

import threading
from copy import deepcopy
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from .. import apple_metric_rules as rules
from ..apple_metric_history import (
    metric_history_payload,
    metric_units_payload,
    validate_window,
)
from ..health_overview import _SLEEP_MARGIN, HealthOverview
from ..sync_store import _MAX_CACHED_METRIC_HISTORIES
from .projection import _shift, change_token, local_iso, number

SLEEP_SUMMARY = "sleep_total"
_WINDOW_MARGIN = timedelta(days=1)

METRICS = "SELECT name, metric_id FROM health.metric"

#: One family's samples with a start in [low, high): index range scans of health_sample_series.
FAMILY_SAMPLES = """
SELECT s.sample_id, s.metric_id, s.start_at, s.start_offset_min, s.end_at, s.end_offset_min,
       s.value, u.label, src.label
FROM health.health_sample s
JOIN health.unit u ON u.unit_id = s.unit_id
LEFT JOIN health.source src ON src.source_id = s.source_id
WHERE s.provider_id = 1 AND s.metric_id = ANY(%(metric_ids)s::int[])
  AND s.start_at >= %(low)s AND s.start_at < %(high)s
ORDER BY s.sample_id
"""

#: Every sample of the vitals families, for the Units diagnostics.
ALL_FAMILY_SAMPLES = """
SELECT s.sample_id, s.metric_id, s.start_at, s.start_offset_min, s.end_at, s.end_offset_min,
       s.value, u.label, src.label
FROM health.health_sample s
JOIN health.unit u ON u.unit_id = s.unit_id
LEFT JOIN health.source src ON src.source_id = s.source_id
WHERE s.provider_id = 1 AND s.metric_id = ANY(%(metric_ids)s::int[])
ORDER BY s.sample_id
"""

#: Every stage: a segment point reads awake and in-bed segments too.
SEGMENTS = """
SELECT g.segment_id, g.start_at, g.start_offset_min, g.end_at, g.end_offset_min, g.stage,
       src.label
FROM health.sleep_segment g
LEFT JOIN health.source src ON src.source_id = g.source_id
WHERE g.provider_id = 1 AND g.end_at > %(low)s AND g.start_at < %(high)s
ORDER BY g.segment_id
"""

SAMPLE_COUNTS = (
    "SELECT metric_id, sample_count FROM health.sample_stat"
    " WHERE provider_id = 1 AND sample_count > 0"
)


def _sample(row: tuple, names: dict[int, str]) -> tuple[int, dict]:
    sample_id, metric_id, start_at, start_offset, end_at, end_offset, value, unit, source = row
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
    return sample_id, record


def _segment(row: tuple) -> tuple[int, dict]:
    segment_id, start_at, start_offset, end_at, end_offset, stage, source = row
    record = {
        "provider": "apple",
        "kind": "sleep",
        "name": "sleep_analysis",
        "stage": stage,
        "start": local_iso(start_at, start_offset),
        "end": local_iso(end_at, end_offset),
    }
    if source is not None:
        record["source"] = source
    return segment_id, record


def _day_start(day: date, zone: ZoneInfo) -> datetime:
    return datetime.combine(day, time.min, zone).astimezone(UTC)


def family_rows(
    connection, family: str, zone: ZoneInfo, first: date, last: date
) -> list[tuple[int, dict]]:
    """``(arrival order, record)`` for every Apple row ``family``'s history can depend on."""
    names = {metric_id: name for name, metric_id in connection.execute(METRICS).fetchall()}
    rows: list[tuple[int, dict]] = []
    if family == "sleep_stage":
        wanted = [
            metric_id
            for metric_id, name in names.items()
            if name == SLEEP_SUMMARY or rules.family_for_name(name) == family
        ]
        # A summary's own date is less than a day from its UTC date.
        low = _shift(datetime.combine(first, time.min, UTC), -_WINDOW_MARGIN)
        high = _shift(datetime.combine(last, time.min, UTC), 2 * _WINDOW_MARGIN)
    else:
        wanted = [
            metric_id for metric_id, name in names.items() if rules.family_for_name(name) == family
        ]
        low = _shift(_day_start(first, zone), -_WINDOW_MARGIN)
        high = _shift(_day_start(last + timedelta(days=1), zone), _WINDOW_MARGIN)
    if wanted:
        rows.extend(
            _sample(row, names)
            for row in connection.execute(
                FAMILY_SAMPLES, {"metric_ids": sorted(wanted), "low": low, "high": high}
            )
        )
    if family == "sleep_stage":
        # The pure module keeps a segment unless it ends before or starts after the margin.
        overview = HealthOverview(last, zone, days=(last - first).days + 1)
        start, end = overview.days[0].start, overview.days[-1].end
        rows.extend(
            _segment(row)
            for row in connection.execute(
                SEGMENTS,
                {"low": _shift(start, -_SLEEP_MARGIN), "high": _shift(end, _SLEEP_MARGIN)},
            )
        )
    return rows


def metric_history(
    pool,
    family: str,
    zone: ZoneInfo,
    first: date,
    last: date,
    *,
    cache: dict | None = None,
    lock: threading.Lock | None = None,
) -> dict:
    """``SyncStore.metric_history`` for PostgreSQL, from one read-only snapshot.

    ValueError for an unknown family or a bad window, before any query. Cached in ``cache`` by
    (family, zone, first, last) and the change token.
    """
    validate_window(family, zone, first, last)
    key = (family, str(zone), first, last)
    lock = lock or threading.Lock()
    with pool.transaction(snapshot=True) as connection:
        token = change_token(connection)
        if cache is not None:
            with lock:
                cached = cache.get(key)
            if cached is not None and cached[0] == token:
                return deepcopy(cached[1])
        rows = family_rows(connection, family, zone, first, last)
    payload = metric_history_payload(rows, family, zone, first, last)
    if cache is not None:
        with lock:
            cache.pop(key, None)
            cache[key] = (token, payload)
            while len(cache) > _MAX_CACHED_METRIC_HISTORIES:
                del cache[next(iter(cache))]
    return deepcopy(payload)


def metric_units(pool, *, cache: dict | None = None, lock: threading.Lock | None = None) -> dict:
    """``SyncStore.metric_units`` for PostgreSQL: names, unit labels and counts only."""
    lock = lock or threading.Lock()
    with pool.transaction(snapshot=True) as connection:
        token = change_token(connection)
        if cache is not None:
            with lock:
                cached = cache.get("units")
            if cached is not None and cached[0] == token:
                return deepcopy(cached[1])
        names = {metric_id: name for name, metric_id in connection.execute(METRICS).fetchall()}
        families = sorted(
            metric_id for metric_id, name in names.items() if rules.family_for_name(name)
        )
        rows = []
        if families:
            rows = [
                record
                for _, record in (
                    _sample(row, names)
                    for row in connection.execute(ALL_FAMILY_SAMPLES, {"metric_ids": families})
                )
            ]
        outside = {
            names[metric_id]: count
            for metric_id, count in connection.execute(SAMPLE_COUNTS)
            if rules.family_for_name(names[metric_id]) is None
        }
    payload = metric_units_payload(rows)
    payload["names_outside_families"] = dict(sorted(outside.items()))
    if cache is not None:
        with lock:
            cache["units"] = (token, payload)
    return deepcopy(payload)


__all__ = ["family_rows", "metric_history", "metric_units"]
