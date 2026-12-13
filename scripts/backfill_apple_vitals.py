"""Derive blood-pressure and sleep-stage records from Apple Health originals already stored.

Health Auto Export uploads received before the dashboard read blood pressure and the daily
sleep stages hold them only in the encrypted archive of originals. This tool rebuilds those
records with the parser's own code and stores them through the store's normal dedupe path
(docs/architecture/HEALTH_RECORD_EXTENSIONS.md 4.5, EXT-07).

Without --apply this is a dry run: it opens the store read-only, prints counts and changes
nothing. With --apply the new records are written in batches of 500 originals, each in one
short transaction, so an interruption leaves whole batches and running it again resumes. A
second --apply derives nothing new: every record counts as already_present. The last upload
shown on the dashboard is not changed.

With --storage postgres the same counts come from the PostgreSQL store named in the profile's
storage/storage.json; the batches are written as uploads with route "backfill".

The running services are refused (the dashboard, the receiver and the mobile backend), for the
dry run as well. The output is counts only: no names, dates, sources or values, and failures
are listed by exception class, never by message.
"""

import argparse
import sqlite3
import sys
from pathlib import Path

from cryptography.exceptions import InvalidTag

from scripts.reset_local_health import (
    DASHBOARD_TASK,
    DEFAULT_PROFILE,
    RECEIVER_TASK,
    STOP_TASKS,
    Refused,
    _in_use,
    _listening,
    _settings,
)
from src.api.local_sync import (
    DEFAULT_STORAGE,
    LOCAL_PORT,
    STORAGE_BACKENDS,
    local_path,
    open_script_pool,
)
from src.api.localdb.contracts import LocalStorageError
from src.api.sync_store import SyncStore

CHECKOUT = Path(__file__).resolve().parents[1]
DATABASE = "records.sqlite3"
# The receiver's usual port and the mobile backend's published port (compose.mobile-health).
RECEIVER_PORT = 8743
MOBILE_PORT = 8745
MOBILE_SERVICE = "Personal Health mobile backend"
EXIT_UNREADABLE = 1
EXIT_REFUSED = 2
COUNTS = ("scanned", "matched", "derived_records", "already_present", "unusable")


class Unreadable(Exception):
    """The store could not be opened, read or written. Batches already written are whole."""


def _running(receiver: tuple[str, int]) -> list[str]:
    """Services listening now, by the reset tool's bind probe. Anything unclear counts."""
    probes = {
        ("127.0.0.1", LOCAL_PORT): DASHBOARD_TASK,
        ("127.0.0.1", RECEIVER_PORT): RECEIVER_TASK,
        receiver: RECEIVER_TASK,
        ("127.0.0.1", MOBILE_PORT): MOBILE_SERVICE,
    }
    running = []
    for (address, port), name in probes.items():
        if name not in running and _listening(address, port):
            running.append(name)
    return running


def _count(counts: dict, name: str) -> int:
    value = counts.get(name)
    # Only whole numbers are printed; anything else would be a store fault, shown as 0.
    return value if type(value) is int else 0


def _report(counts: dict) -> list[str]:
    lines = [f"{name}: {_count(counts, name)}" for name in COUNTS]
    failed = counts.get("failed_kinds")
    kinds = ", ".join(
        f"{name} {number}"
        for name, number in (failed.items() if isinstance(failed, dict) else ())
        if isinstance(name, str) and name.isidentifier() and type(number) is int
    )
    lines.append(f"failed: {_count(counts, 'failed')}" + (f" ({kinds})" if kinds else ""))
    return lines


def _progress(counts: dict) -> None:
    print("Progress: " + ", ".join(f"{name} {_count(counts, name)}" for name in COUNTS[:3]))


def _postgres_counts(home: Path, apply: bool) -> dict:
    """The backfill over PostgreSQL. Storage errors carry a reason code or SQLSTATE only."""
    from src.api.localdb.config import load_root_key
    from src.api.localdb.sync_store import SyncStore as PostgresSyncStore

    try:
        root_key = load_root_key(home)
        pool = open_script_pool(home, "phi-vitals-backfill")
    except ValueError as error:
        raise Refused(str(error)) from None
    try:
        store = PostgresSyncStore(pool, root_key=root_key)
        return store.backfill_derived_metrics(apply=apply, progress=_progress)
    except LocalStorageError as error:
        raise Unreadable(
            f"The Apple Health store could not be read or written ({error})."
        ) from None
    finally:
        pool.close()


def _counts(home: Path, apply: bool, storage: str) -> dict:
    if storage == "postgres":
        return _postgres_counts(home, apply)
    database = home / DATABASE
    if not database.is_file():
        raise Refused("There is no Apple Health store in this profile directory yet.")
    if apply and _in_use(database):
        raise Refused(f"The Apple Health store is in use by another program.\n{STOP_TASKS}")
    return SyncStore(home).backfill_derived_metrics(apply=apply, progress=_progress)


def run(home: Path, apply: bool, storage: str = DEFAULT_STORAGE) -> int:
    """Return the exit status. Refused and Unreadable are raised before anything is written."""
    try:
        home = local_path(home, CHECKOUT)
    except ValueError as error:
        raise Refused(str(error)) from None
    receiver = _settings(home)
    # Checked before the store is opened, for the dry run as well (4.5).
    running = _running(receiver)
    if running:
        raise Refused(f"Running now: {', '.join(running)}.\n{STOP_TASKS}")
    try:
        counts = _counts(home, apply, storage)
    except (Refused, Unreadable):
        raise
    except InvalidTag:
        raise Unreadable(
            "The store key in this profile does not open the Apple Health store."
        ) from None
    except (OSError, sqlite3.Error):
        raise Unreadable("The Apple Health store could not be opened, read or written.") from None
    except Exception as error:  # noqa: BLE001 - only the kind is shown, never the text
        raise Unreadable(f"The backfill stopped ({type(error).__name__}).") from None
    print(f"Profile directory {home}")
    print("Dry run: nothing was changed." if not apply else "Applied.")
    print("\n".join(_report(counts)))
    if not apply:
        print("Add --apply to store the derived records.")
    elif _count(counts, "failed"):
        print("Originals that failed were skipped; the other records were stored.")
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            f"Stop the Windows tasks '{DASHBOARD_TASK}' and '{RECEIVER_TASK}', and the mobile "
            "backend,\nfirst. Exit status: 0 done or dry run, 1 the store could not be read or "
            "written\n(batches already written stay whole), 2 refused before opening the store."
        ),
    )
    parser.add_argument("--home", type=Path, default=DEFAULT_PROFILE, help="Profile directory")
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Store the derived records. Without it, only count what would be stored",
    )
    parser.add_argument(
        "--storage",
        choices=STORAGE_BACKENDS,
        default=DEFAULT_STORAGE,
        help="The Apple Health store to read: sqlite (default) or postgres",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        return run(args.home, args.apply, args.storage)
    except Refused as refusal:
        print(f"{refusal}\nNothing was changed.", file=sys.stderr)
        return EXIT_REFUSED
    except Unreadable as failure:
        print(
            f"{failure}\nAny batch already written is whole; running this again resumes.",
            file=sys.stderr,
        )
        return EXIT_UNREADABLE


if __name__ == "__main__":
    sys.exit(main())
