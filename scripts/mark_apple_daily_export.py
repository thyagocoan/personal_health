"""Mark existing readings from an explicitly daily Health Auto Export ZIP."""

import argparse
import json
import os
import sqlite3
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from zipfile import BadZipFile, ZipFile

from src.api.apple_auto_export_payload import _invalid_constant, _json_object
from src.api.apple_daily_totals import validate_daily_totals
from src.api.apple_full_export import _finite_number, parse_full_export
from src.api.health_overview import KIND_FOR_NAME
from src.api.local_sync import DEFAULT_STORAGE, STORAGE_BACKENDS, local_path, open_script_pool
from src.api.localdb.contracts import LocalStorageError
from src.api.sync_store import SyncStore

CHECKOUT = Path(__file__).resolve().parents[1]
MAX_ARCHIVE_JSON = 100 * 1024 * 1024


def _export_entry(filename: str) -> bool:
    # Archives made on macOS add `__MACOSX/._name.json` resource forks beside the export.
    parts = PurePosixPath(filename.replace("\\", "/")).parts
    return filename.lower().endswith(".json") and not any(
        part == "__MACOSX" or part.startswith(".") for part in parts
    )


def cumulative_records(path: Path) -> list[dict]:
    with ZipFile(path) as archive:
        items = [entry for entry in archive.infolist() if _export_entry(entry.filename)]
        if len(items) != 1 or not 0 < items[0].file_size <= MAX_ARCHIVE_JSON:
            raise ValueError("Expected one bounded Health Auto Export JSON in the ZIP.")
        payload = json.loads(
            archive.read(items[0]).decode("utf-8"),
            object_pairs_hook=_json_object,
            parse_constant=_invalid_constant,
            parse_float=_finite_number,
        )
    data = payload.get("data") if isinstance(payload, dict) else None
    metrics = data.get("metrics") if isinstance(data, dict) else None
    if not isinstance(metrics, list) or any(not isinstance(group, dict) for group in metrics):
        raise ValueError("Missing Health Auto Export metric groups.")
    records = []
    for group in metrics:
        name = group.get("name")
        if isinstance(name, str) and name in KIND_FOR_NAME:
            raw = json.dumps({"data": {"metrics": [group]}}, allow_nan=False).encode("utf-8")
            records.extend(parse_full_export(raw))
    # Only completed days may be labelled, as on the daily upload route.
    return validate_daily_totals(
        records, completed_at=datetime.now(UTC), assume_system_zone=True
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("zip", type=Path, help="Previously imported ZIP containing daily totals")
    parser.add_argument(
        "--home", type=Path,
        default=Path(os.environ.get("LOCALAPPDATA", Path.home())) / "PersonalHealthSync",
    )
    parser.add_argument("--apply", action="store_true", help="Record the labels after a dry run")
    parser.add_argument(
        "--storage",
        choices=STORAGE_BACKENDS,
        default=DEFAULT_STORAGE,
        help="The Apple Health store to label: sqlite (default) or postgres",
    )
    args = parser.parse_args()
    pool = None
    try:
        home = local_path(args.home, CHECKOUT)
        records = cumulative_records(args.zip)
        if not records:
            raise ValueError("Daily readings and an existing sync profile are required.")
        if args.storage == "postgres":
            from src.api.localdb.config import load_root_key
            from src.api.localdb.sync_store import SyncStore as PostgresSyncStore

            root_key = load_root_key(home)
            pool = open_script_pool(home, "phi-mark-daily")
            store = PostgresSyncStore(pool, root_key=root_key)
        elif (home / "records.sqlite3").is_file():
            store = SyncStore(home)
        else:
            raise ValueError("Daily readings and an existing sync profile are required.")
        pending = store.mark_daily_totals(records, dry_run=True)
        if args.apply and pending:
            pending = store.mark_daily_totals(records)
    except LocalStorageError as error:
        # The reason code or SQLSTATE only (9.1 M1).
        parser.exit(1, f"Labeling failed: {error}.\n")
    except (BadZipFile, OSError, OverflowError, RecursionError, ValueError, sqlite3.Error):
        parser.exit(1, "Labeling failed. Verify the daily ZIP and the existing local profile.\n")
    finally:
        if pool is not None:
            pool.close()
    action = "New daily labels" if args.apply else "Daily labels to add"
    print(f"{action}: {pending}. Validated cumulative readings: {len(records)}.")


if __name__ == "__main__":
    main()
