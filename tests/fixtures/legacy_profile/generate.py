"""Synthetic legacy profile generator for the CONT-17 migration rehearsal (CONTAINER_PLATFORM.md 14).

Builds, in an empty folder outside the checkout, a legacy host profile shaped like
``%LOCALAPPDATA%\\PersonalHealthSync`` on the owner's PC, filled with **synthetic data only**:

* ``create_profile(home, "127.0.0.1/32", 8743)``: ``store-key``, ``upload-token``, the receiver
  certificate set (``server.pem``, ``server-key.pem``, ``sync-ca.cer``) and ``profile.json``;
* ``scripts/local_storage.py`` ``initialise``: ``storage/`` with its credentials, including
  ``storage/secrets/backup-key``, which the platform ``init`` requires (``legacy_missing``
  otherwise);
* every store through its own legacy write path, reusing the CONT-13 fills that
  ``tests/integration/platform/test_legacy_verify.py`` proves verify equal: Apple samples,
  sleep, workouts with details, daily-total labels, conflicts and an ECG original; clinical
  documents, reviews, a cross-check through a fake transport (never the network), results,
  checklist, reminder, calendar and exam plans; profile, plan revisions and training
  preference; medicines and doses; journal; nutrition planning;
* then **bulk Apple samples** up to ``samples``, sent as Health Auto Export JSON uploads of at
  most 20 000 samples each through ``parse_full_export`` and the legacy ``SyncStore.save``,
  exactly as the receiver stores them: one normalised record and one archived original per
  sample. Values are seeded, so a given ``samples`` and ``end`` always give the same rows.

Nothing here reads a real profile, the checkout ``.env`` or a running service.

Command line (from the checkout root)::

    uv run --locked python tests/fixtures/legacy_profile/generate.py --samples 2000000 OUT

``OUT`` must not exist yet; a ``legacy-profile`` and an empty ``legacy-research-home`` folder are
created inside it, and one JSON line of counts and seconds is printed.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import random
import shutil
import sys
import time
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
CHECKOUT = HERE.parents[2]
SRC = CHECKOUT / "src"
PLATFORM_TESTS = CHECKOUT / "tests" / "integration" / "platform"
UNIT_TESTS = CHECKOUT / "tests" / "unit"
for _folder in (SRC, UNIT_TESTS, PLATFORM_TESTS, CHECKOUT):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

#: The design's scale (CONTAINER_PLATFORM.md 9.4 step 0 and 14): two million samples.
DESIGN_SAMPLES = 2_000_000
#: Samples per upload: the receiver's ``MAX_RECORDS``.
UPLOAD_SAMPLES = 20_000
DEFAULT_ZONE = "Australia/Sydney"
SEED = 20261212
SOURCE = "Synthetic Watch"
#: (HAE metric name, unit, minutes between samples, low, high, decimals): 2 736 samples a day,
#: about a minute-level watch, so two million samples cover about two years.
METRICS = (
    ("heart_rate", "count/min", 1, 52, 150, 0),
    ("active_energy", "kcal", 2, 0.1, 9.0, 2),
    ("step_count", "count", 5, 0, 900, 0),
    ("walking_running_distance", "km", 5, 0.0, 0.7, 3),
)
PROFILE_DIR = "legacy-profile"
RESEARCH_DIR = "legacy-research-home"


# --------------------------------------------------------------------------- record stores


@contextlib.contextmanager
def _offline_clock() -> Iterator[object]:
    """The CONT-13d fills' clock and network refusal, as their pytest fixtures set them."""
    import http.client

    import test_legacy_verify as verify_case

    from api import (
        medicines,
        openrouter_client,
        panel_crosscheck,
        personal_clinical,
        personal_profile,
        training_preferences,
    )
    from api import sync_store as sqlite_sync

    def refuse(*arguments, **options):
        raise AssertionError("The generator tried to open a network connection")

    clock = verify_case.Clock()
    with contextlib.ExitStack() as stack:
        for module in (
            personal_clinical,
            panel_crosscheck,
            personal_profile,
            training_preferences,
            medicines,
            sqlite_sync,
        ):
            stack.enter_context(mock.patch.object(module, "datetime", clock.datetime))
        stack.enter_context(mock.patch.object(http.client, "HTTPSConnection", refuse))
        stack.enter_context(mock.patch.object(openrouter_client, "_https_transport", refuse))
        stack.enter_context(
            mock.patch.object(openrouter_client, "DEFAULT_ENV_FILE", HERE / "unset" / ".env")
        )
        stack.enter_context(mock.patch.object(openrouter_client, "_pause", lambda seconds: None))
        environment = {
            name: value
            for name, value in os.environ.items()
            if name not in (openrouter_client.KEY_VARIABLE, openrouter_client.MODEL_VARIABLE)
        }
        stack.enter_context(mock.patch.dict(os.environ, environment, clear=True))
        yield clock


def fill_stores(home: Path, scratch: Path) -> None:
    """Every legacy store through its own write paths (the CONT-13d verify fill)."""
    import test_legacy_clinical as clinical_case
    import test_legacy_verify as verify_case

    env = scratch / "checkout" / ".env"
    env.parent.mkdir(parents=True)
    # A synthetic key for the fake transport only; nothing is sent anywhere.
    env.write_text(f"# synthetic\nOPENROUTER_API_KEY={clinical_case.KEY}\nOPENROUTER_MODEL=\n")
    with _offline_clock() as clock:
        verify_case.fill(home, clock, env)


# --------------------------------------------------------------------------- bulk Apple samples


def _bounds(day: date, zone: ZoneInfo) -> tuple[datetime, datetime]:
    """The day's first and next day's first instant (23 or 25 hours apart across DST)."""
    after = day + timedelta(days=1)
    start = datetime(day.year, day.month, day.day, tzinfo=zone).astimezone(UTC)
    return start, datetime(after.year, after.month, after.day, tzinfo=zone).astimezone(UTC)


def _steps(day: date, zone: ZoneInfo, minutes: int) -> int:
    start, stop = _bounds(day, zone)
    return min(24 * 60 // minutes, -(-int((stop - start).total_seconds()) // (minutes * 60)))


def _days(samples: int, end: date, zone: ZoneInfo) -> list[date]:
    """The days, oldest first, whose samples cover ``samples`` (the oldest may be partial)."""
    days, total = [], 0
    while total < samples:
        day = end - timedelta(days=len(days))
        total += sum(_steps(day, zone, minutes) for _, _, minutes, *_ in METRICS)
        days.append(day)
    return days[::-1]


def _day_samples(day: date, zone: ZoneInfo, rng: random.Random) -> dict[str, list[dict]]:
    """One day's samples; a 23-hour day has fewer and a 25-hour day leaves its last hour out, so
    no two samples of a metric share an instant."""
    start, _ = _bounds(day, zone)
    found: dict[str, list[dict]] = {}
    for name, _unit, minutes, low, high, decimals in METRICS:
        rows = []
        for step in range(_steps(day, zone, minutes)):
            moment = (start + timedelta(minutes=step * minutes)).astimezone(zone)
            value = round(rng.uniform(low, high), decimals)
            rows.append(
                {
                    "date": moment.strftime("%Y-%m-%d %H:%M:%S %z"),
                    "qty": int(value) if decimals == 0 else value,
                    "source": SOURCE,
                }
            )
        found[name] = rows
    return found


def uploads(samples: int, end: date, zone: ZoneInfo, seed: int = SEED) -> Iterator[bytes]:
    """Health Auto Export JSON bodies, oldest first, ``UPLOAD_SAMPLES`` at most each."""
    rng = random.Random(seed)
    units = {name: unit for name, unit, *_ in METRICS}
    left = samples
    batch: dict[str, list[dict]] = {}
    size = 0

    def body() -> bytes:
        metrics = [{"name": n, "units": units[n], "data": rows} for n, rows in batch.items()]
        return json.dumps({"data": {"metrics": metrics}}, separators=(",", ":")).encode()

    days = _days(samples, end, zone)
    skip = (
        sum(_steps(day, zone, minutes) for day in days for _, _, minutes, *_ in METRICS) - samples
    )  # the oldest day's first samples are left out
    for day in days:
        rows_of_day = _day_samples(day, zone, rng)
        for name, rows in rows_of_day.items():
            dropped = min(skip, len(rows))
            skip -= dropped
            rows = rows[dropped:][:left]
            left -= len(rows)
            while rows:
                room = UPLOAD_SAMPLES - size
                batch.setdefault(name, []).extend(rows[:room])
                size += len(rows[:room])
                rows = rows[room:]
                if size == UPLOAD_SAMPLES:
                    yield body()
                    batch, size = {}, 0
            if left == 0:
                break
        if left == 0:
            break
    if size:
        yield body()


def add_samples(home: Path, samples: int, *, end: date, zone: ZoneInfo) -> dict[str, int]:
    """``samples`` bulk samples through the receiver's parse and the legacy store's save."""
    from api.apple_full_export import parse_full_export
    from api.sync_store import SyncStore

    store = SyncStore(home)
    store.initialize()
    totals = {"uploads": 0, "samples": 0, "records": 0, "stored": 0, "body_bytes": 0}
    for raw in uploads(samples, end, zone):
        records = parse_full_export(raw)
        result = store.save("apple", records)
        totals["uploads"] += 1
        totals["body_bytes"] += len(raw)
        totals["records"] += len(records)
        totals["samples"] += result["projected"]
        totals["stored"] += result["stored"]
    return totals


# --------------------------------------------------------------------------- profile


def tree_digests(root: Path) -> dict[str, str]:
    """SHA-256 of every file under ``root`` by relative POSIX path (the 9.4 step 15 check)."""
    found = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            digest = hashlib.sha256()
            with path.open("rb") as handle:
                for chunk in iter(lambda: handle.read(1 << 20), b""):
                    digest.update(chunk)
            found[path.relative_to(root).as_posix()] = digest.hexdigest()
    return found


def build(
    out: Path,
    *,
    samples: int = DESIGN_SAMPLES,
    zone: str = DEFAULT_ZONE,
    end: date | None = None,
) -> dict[str, int | float | str]:
    """Create ``out/legacy-profile`` and ``out/legacy-research-home``; return counts and timings.

    ``end`` is the last day of bulk samples (default: yesterday in ``zone``), so the 400-day
    status window the verification reads holds data.
    """
    from api.local_sync import create_profile
    from scripts import local_storage

    out = Path(out)
    if out.exists():
        raise FileExistsError("choose an output folder that does not exist yet")
    if out.resolve().is_relative_to(CHECKOUT):
        raise ValueError("the profile must be outside the checkout")
    out.mkdir(parents=True)
    home, research = out / PROFILE_DIR, out / RESEARCH_DIR
    research.mkdir()
    tz = ZoneInfo(zone)
    end = end or (datetime.now(tz).date() - timedelta(days=1))
    started = time.perf_counter()
    create_profile(home, "127.0.0.1/32", 8743)
    local_storage.initialise(home)
    scratch = out / "generator-scratch"
    scratch.mkdir()
    fill_stores(home, scratch)
    shutil.rmtree(scratch)
    filled = time.perf_counter()
    bulk = add_samples(home, samples, end=end, zone=tz)
    done = time.perf_counter()
    profile_bytes = sum(p.stat().st_size for p in home.rglob("*") if p.is_file())
    return {
        **bulk,
        "requested_samples": samples,
        "first_day": _days(samples, end, tz)[0].isoformat() if samples else end.isoformat(),
        "last_day": end.isoformat(),
        "profile_bytes": profile_bytes,
        "fill_seconds": round(filled - started, 1),
        "bulk_seconds": round(done - filled, 1),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("out", type=Path)
    parser.add_argument("--samples", type=int, default=DESIGN_SAMPLES)
    parser.add_argument("--zone", default=DEFAULT_ZONE)
    args = parser.parse_args(argv)
    print(json.dumps(build(args.out, samples=args.samples, zone=args.zone), sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
