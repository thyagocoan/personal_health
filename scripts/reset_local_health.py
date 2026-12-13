"""Empty the local Personal Health stores so everything can be imported again.

Without --apply this is a dry run: it lists what would be cleared, as kinds of file with
counts and sizes, and changes nothing. With --apply and the confirmation phrase, the cleared
files are moved into a new reset-backup-<UTC time> folder inside the profile directory and
empty stores are created in their place. The store key, the certificate files, the upload
token and profile.json are never touched, so a paired iPad keeps working.
"""

import argparse
import errno
import json
import os
import re
import secrets
import shutil
import socket
import sqlite3
import stat
import sys
import time
from collections.abc import Callable
from contextlib import closing, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from ipaddress import IPv4Address
from pathlib import Path
from tempfile import TemporaryDirectory

from src.api.clinical_exams import TRANSIENT_MAX_AGE_SECONDS, TRANSIENT_PREFIX
from src.api.journal import JournalStore
from src.api.local_sync import LOCAL_PORT, local_path
from src.api.medicines import MedicineStore
from src.api.mobile_health import MOBILE_READ_FILENAME
from src.api.personal_clinical import ClinicalStore
from src.api.personal_profile import ProfileStore
from src.api.planning_store import PlanningStore
from src.api.sync_store import SyncStore

CHECKOUT = Path(__file__).resolve().parents[1]
DEFAULT_PROFILE = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "PersonalHealthSync"
PHRASE = "erase my local health data"
# The task names registered by scripts/register_local_health.ps1.
DASHBOARD_TASK = "Personal Health Dashboard"
RECEIVER_TASK = "Personal Health Receiver"
LOCK_TIMEOUT_SECONDS = 0.5
# SQLite keeps these beside a database: the write-ahead log, its index and a rollback journal.
SIDE_SUFFIXES = ("-wal", "-shm", "-journal")
CERTIFICATE_NAMES = ("sync-ca.cer", "server.pem", "server-key.pem")
# Pairing, credentials and settings. Certificate renewal keeps replaced files as `.previous`.
KEPT_NAMES = frozenset(
    {"store-key", "profile.json", "upload-token", MOBILE_READ_FILENAME}
    | set(CERTIFICATE_NAMES)
    | {name + ".previous" for name in CERTIFICATE_NAMES}
)
BACKUP_PREFIX = "reset-backup-"
BACKUP_NAME = re.compile(re.escape(BACKUP_PREFIX) + r"\d{8}T\d{6}Z")
EXIT_REFUSED = 1
EXIT_INCOMPLETE = 3
STOP_TASKS = (
    "Stop the two Windows tasks first, then run this again:\n"
    f"  Stop-ScheduledTask -TaskName '{DASHBOARD_TASK}'\n"
    f"  Stop-ScheduledTask -TaskName '{RECEIVER_TASK}'\n"
    "If you started the dashboard or receiver by hand, close those terminals instead."
)


class Refused(Exception):
    """A precondition failed and nothing was changed."""


class Incomplete(Exception):
    """Part of the work was done. The message says which part."""


def _records_store(home: Path) -> SyncStore:
    store = SyncStore(home)
    store.initialize()
    return store


@dataclass(frozen=True)
class Store:
    scope: str
    label: str
    # Builds the store in a directory, creating an empty initialized database when none exists.
    open_empty: Callable[[Path], object]
    # The attribute in which the store keeps the path of its database.
    path_attribute: str


STORES = (
    Store("apple", "Apple Health and Health Auto Export records", _records_store, "path"),
    Store(
        "clinical",
        "Clinical records store (documents, results, checklist items, reminder)",
        ClinicalStore,
        "_path",
    ),
    Store(
        "profile",
        "Personal profile (name, date of birth, measurements, goals, routine, training plan, "
        "training settings)",
        ProfileStore,
        "_path",
    ),
    # Entered by the owner and never imported again, so only --only clears them; the default
    # and --include-profile keep them, as `local_storage reset` does on PostgreSQL (EXT-27).
    Store(
        "medicines", "Medicines and supplements (entries and logged doses)", MedicineStore, "path"
    ),
    Store("journal", "Journal notes", JournalStore, "path"),
    Store("planning", "Nutrition planning (targets, bounds and plans)", PlanningStore, "path"),
)
ENTERED_SCOPES = ("medicines", "journal", "planning")


@dataclass(frozen=True)
class Entry:
    path: Path
    size: int
    modified: float = 0.0


@dataclass
class Inventory:
    # Each store's database comes first, followed by its side files.
    stores: dict[str, list[Entry]]
    transient: list[Entry] = field(default_factory=list)
    backups: list[Entry] = field(default_factory=list)
    kept: int = 0
    unrecognised: int = 0


def _database_names() -> dict[str, str]:
    """Ask each store class where it keeps its database, using an empty scratch profile.

    The clinical and profile stores create and change files as they are constructed, so
    they are never constructed in the owner's profile only to learn a file name.
    """
    names = {}
    try:
        with TemporaryDirectory(prefix="ph-reset-", ignore_cleanup_errors=True) as scratch:
            directory = Path(scratch)
            (directory / "store-key").write_bytes(secrets.token_bytes(32))
            for store in STORES:
                database = Path(getattr(store.open_empty(directory), store.path_attribute))
                if database.parent != directory:
                    raise ValueError
                names[store.scope] = database.name
    except (OSError, sqlite3.Error, AttributeError, TypeError, ValueError):
        raise Refused("The stores' file layout could not be determined.") from None
    # A store may never claim a kept file, or another store's database.
    claimed = {os.path.normcase(name) for name in names.values()}
    if len(claimed) != len(STORES) or claimed & {os.path.normcase(name) for name in KEPT_NAMES}:
        raise Refused("The stores' file layout could not be determined.")
    return names


def _settings(home: Path) -> tuple[str, int]:
    """Return the receiver's address and port from an initialized profile."""
    try:
        config = json.loads((home / "profile.json").read_text(encoding="utf-8"))
        address, port = config["bind"], config["port"]
        if type(address) is not str or type(port) is not int or not 0 < port < 65536:
            raise ValueError
        address = str(IPv4Address(address))
        if not stat.S_ISREG((home / "store-key").lstat().st_mode):
            raise ValueError
    except (OSError, KeyError, TypeError, ValueError):
        raise Refused(
            "This is not an initialized Personal Health profile directory. "
            "Check --home; the default is %LOCALAPPDATA%\\PersonalHealthSync."
        ) from None
    return address, port


def _tree_size(folder: Path) -> int:
    total = 0
    for directory, _, names in os.walk(folder):
        for name in names:
            with suppress(OSError):
                total += os.lstat(os.path.join(directory, name)).st_size
    return total


def _inventory(home: Path, databases: dict[str, str]) -> Inventory:
    """Sort the profile directory's own entries into what this tool knows and what it does not."""
    owners = {
        os.path.normcase(name + suffix): scope
        for scope, name in databases.items()
        for suffix in ("", *SIDE_SUFFIXES)
    }
    kept = {os.path.normcase(name) for name in KEPT_NAMES}
    transient = os.path.normcase(TRANSIENT_PREFIX), os.path.normcase(".pdf")
    found = Inventory({scope: [] for scope in databases})
    try:
        for path in sorted(home.iterdir()):
            name = os.path.normcase(path.name)
            details = path.lstat()
            regular = stat.S_ISREG(details.st_mode)
            if name in owners:
                if not regular:
                    raise Refused(f"{path.name} in the profile directory is not a regular file.")
                found.stores[owners[name]].append(Entry(path, details.st_size))
            elif regular and name.startswith(transient[0]) and name.endswith(transient[1]):
                found.transient.append(Entry(path, details.st_size, details.st_mtime))
            elif name in kept:
                found.kept += 1
            elif (
                BACKUP_NAME.fullmatch(path.name)
                and stat.S_ISDIR(details.st_mode)
                and not path.is_junction()
            ):
                found.backups.append(Entry(path, _tree_size(path)))
            else:
                found.unrecognised += 1
    except OSError:
        raise Refused("The profile directory could not be read.") from None
    return found


def _listening(address: str, port: int) -> bool:
    """Whether a service holds this address and port. Anything unclear counts as running."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        try:
            probe.bind((address, port))
        except OSError as error:
            # An address this computer does not hold at the moment cannot have a listener.
            return error.errno != errno.EADDRNOTAVAIL
    return False


def _in_use(database: Path) -> bool:
    """Whether another connection holds the database. The file is never created."""
    try:
        with closing(
            sqlite3.connect(
                f"{database.resolve().as_uri()}?mode=rw",
                uri=True,
                timeout=LOCK_TIMEOUT_SECONDS,
                isolation_level=None,
            )
        ) as connection:
            connection.execute("BEGIN EXCLUSIVE")
            connection.execute("ROLLBACK")
    except sqlite3.DatabaseError as error:
        code = getattr(error, "sqlite_errorcode", None)
        # A damaged file is not in use and can still be set aside. Anything else is a refusal.
        return code is None or code & 0xFF not in {sqlite3.SQLITE_NOTADB, sqlite3.SQLITE_CORRUPT}
    return False


def _confirmed(args: argparse.Namespace) -> bool:
    if args.confirm is not None:
        return args.confirm.strip() == PHRASE
    if sys.stdin is None or not sys.stdin.isatty():
        return False
    try:
        return input(f'Type "{PHRASE}" to continue: ').strip() == PHRASE
    except EOFError:
        return False


def _require_confirmation(args: argparse.Namespace) -> None:
    if not _confirmed(args):
        raise Refused(
            "The confirmation phrase was not given. Type it when asked, or add "
            f'--confirm "{PHRASE}".'
        )


def _size(count: int) -> str:
    if count < 1024:
        return f"{count} B"
    value = float(count)
    for unit in ("KB", "MB", "GB"):
        value /= 1024
        if value < 1024 or unit == "GB":
            break
    return f"{value:.1f} {unit}"


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}" if number == 1 else f"{number} {noun}s"


def _timestamp() -> str:
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")


def _store_line(store: Store, entries: list[Entry], databases: dict[str, str]) -> str:
    database = sum(entry.path.name == databases[store.scope] for entry in entries)
    return (
        f"  {store.label}: {_count(database, 'database')}, "
        f"{_count(len(entries) - database, 'side file')}, "
        f"{_size(sum(entry.size for entry in entries))}"
    )


def _cleared_lines(
    found: Inventory, selected: list[Store], databases: dict[str, str], heading: str
) -> list[str]:
    lines = [heading]
    lines += [_store_line(store, found.stores[store.scope], databases) for store in selected]
    if any(store.scope == "clinical" for store in selected):
        lines.append(
            f"  Temporary extraction copies: {_count(len(found.transient), 'file')}, "
            f"{_size(sum(entry.size for entry in found.transient))} "
            "(deleted, never kept in a backup)"
        )
    return lines


def _untouched_lines(found: Inventory, selected: list[Store]) -> list[str]:
    lines = []
    others = [store for store in STORES if store not in selected]
    if others:
        lines.append("Not part of this reset:")
        lines += [f"  {store.label}: kept" for store in others]
    backups = _size(sum(entry.size for entry in found.backups))
    lines += [
        "Never touched:",
        f"  Store key, certificates, tokens and settings: {_count(found.kept, 'file')}",
        f"  Earlier reset backups: {_count(len(found.backups), 'folder')}, {backups}",
        f"  Left untouched (unrecognised): {_count(found.unrecognised, 'item')}",
    ]
    return lines


def _set_aside(entries: list[Entry], backup: Path) -> None:
    """Move every file into the backup folder, or put back the ones already moved."""
    moved: list[Path] = []
    try:
        for entry in entries:
            os.replace(entry.path, backup / entry.path.name)
            moved.append(entry.path)
    except (OSError, KeyboardInterrupt):
        stranded = []
        for path in reversed(moved):
            try:
                os.replace(backup / path.name, path)
            except OSError:
                stranded.append(path.name)
        if stranded:
            in_place = [entry.path.name for entry in entries if entry.path.name not in stranded]
            raise Incomplete(
                "The reset stopped part-way and could not be undone. No data was deleted and "
                "no empty store was created.\n"
                f"  Moved to {backup}: {', '.join(sorted(stranded))}\n"
                f"  Still in the profile directory: {', '.join(sorted(in_place))}\n"
                "Move the files in that folder back into the profile directory to restore them."
            ) from None
        with suppress(OSError):
            backup.rmdir()
        raise Refused(
            "The stores could not all be moved, so every file was put back. One may be open "
            "in another program.\n" + STOP_TASKS
        ) from None


def _next_steps(selected: list[Store]) -> list[str]:
    scopes = {store.scope for store in selected}
    dashboard = f"http://127.0.0.1:{LOCAL_PORT}"
    start = (
        "Start the two Windows tasks again:\n"
        f"     Start-ScheduledTask -TaskName '{DASHBOARD_TASK}'\n"
        f"     Start-ScheduledTask -TaskName '{RECEIVER_TASK}'"
    )
    steps = [start]
    if "apple" in scopes:
        steps.append(
            "On the iPad, tap Run Now on each Health Auto Export automation, and use "
            "Manual Upload for earlier dates."
        )
    if "clinical" in scopes:
        steps.append(
            f"Import your documents again at {dashboard}/records, or with\n"
            "     uv run --locked python -m scripts.import_clinical_folder <folder> --apply"
        )
    if "profile" in scopes:
        steps.append(f"Enter your profile again at {dashboard}/profile")
    if "medicines" in scopes:
        steps.append(f"Enter your medicines and supplements again at {dashboard}/medicines")
    if "journal" in scopes:
        steps.append(f"Journal notes start again empty at {dashboard}/timeline")
    if "planning" in scopes:
        steps.append(f"Set up nutrition planning again at {dashboard}/nutrition")
    return ["Next steps:", *(f"  {number}. {step}" for number, step in enumerate(steps, 1))]


def _reset(home: Path, args: argparse.Namespace, receiver: tuple[str, int]) -> None:
    databases = _database_names()
    scopes = {args.only} if args.only else {"apple", "clinical"}
    if args.include_profile:
        scopes.add("profile")
    selected = [store for store in STORES if store.scope in scopes]
    found = _inventory(home, databases)
    outcome = "permanently deleted" if args.delete else "moved to a new reset backup folder"
    print(f"Profile directory {home}")
    print("\n".join(_cleared_lines(found, selected, databases, f"Would be {outcome}:")))
    print("\n".join(_untouched_lines(found, selected)))
    running = [
        task
        for task, address, port in (
            (DASHBOARD_TASK, "127.0.0.1", LOCAL_PORT),
            (RECEIVER_TASK, *receiver),
        )
        if _listening(address, port)
    ]
    blockers = []
    if running:
        blockers.append(f"Running now: {', '.join(running)}.\n{STOP_TASKS}")
    # The stores keep a plaintext copy this long while a document is read, so a newer copy
    # means an upload or a folder import is at work, or stopped unexpectedly a moment ago.
    recent = time.time() - TRANSIENT_MAX_AGE_SECONDS
    if "clinical" in scopes and any(entry.modified > recent for entry in found.transient):
        blockers.append(
            "A document import is running or stopped unexpectedly in the last "
            f"{TRANSIENT_MAX_AGE_SECONDS} seconds. Let it finish, then run this again."
        )
    if not args.apply:
        for blocker in blockers:
            print(f"--apply would refuse at the moment. {blocker}")
        print(f'Dry run: nothing was changed. Add --apply and type "{PHRASE}" to do it.')
        return
    if blockers:
        raise Refused("\n".join(blockers))
    _require_confirmation(args)
    busy = [
        store.label
        for store in selected
        if (home / databases[store.scope]).is_file() and _in_use(home / databases[store.scope])
    ]
    if busy:
        raise Refused(f"In use by another program: {'; '.join(busy)}.\n{STOP_TASKS}")

    # Checking the locks lets SQLite fold a write-ahead log into its database, so look again.
    found = _inventory(home, databases)
    entries = [entry for store in selected for entry in found.stores[store.scope]]
    backup = None
    if entries:
        backup = home / (BACKUP_PREFIX + _timestamp())
        try:
            backup.mkdir(mode=0o700)
        except FileExistsError:
            raise Refused(f"{backup.name} was made a moment ago. Run this again.") from None
        except OSError:
            raise Refused("A new reset backup folder could not be created.") from None
        _set_aside(entries, backup)

    problems = []
    if "clinical" in scopes:
        undeleted = 0
        for entry in found.transient:
            try:
                entry.path.unlink(missing_ok=True)
            except OSError:
                undeleted += 1
        if undeleted:
            problems.append(
                f"{undeleted} temporary extraction copies could not be deleted. The dashboard "
                "removes them when it next starts."
            )
    # Say where the data went before anything else can fail.
    print("\n".join(_cleared_lines(found, selected, databases, "Cleared:")))
    if backup:
        print(f"Moved the cleared files to {backup}")
    for store in selected:
        try:
            store.open_empty(home)
        except (OSError, sqlite3.Error):
            problems.append(
                f"An empty store could not be created for: {store.label}. The dashboard and "
                "receiver create it when they start."
            )
    if backup and args.delete:
        if problems:
            problems.append(f"The cleared files were therefore kept in {backup}.")
        else:
            try:
                shutil.rmtree(backup)
            except OSError:
                problems.append(
                    "The cleared files could not all be deleted. What remains is in "
                    f"{backup}. Run this tool with --purge-backups --apply to delete it."
                )
            else:
                print("Permanently deleted that folder. No backup was kept.")
    elif backup:
        print(
            "To undo, stop both tasks and move those files back into the profile directory, "
            "replacing the empty ones. To delete them for good, use --purge-backups --apply."
        )
    if problems:
        raise Incomplete("The reset finished with problems:\n  " + "\n  ".join(problems))
    print("\n".join(_next_steps(selected)))


def _purge(home: Path, args: argparse.Namespace) -> None:
    backups = _inventory(home, {}).backups
    total = _size(sum(entry.size for entry in backups))
    print(f"Profile directory {home}")
    print(f"Earlier reset backups: {_count(len(backups), 'folder')}, {total}")
    if not args.apply:
        print(f'Dry run: nothing was changed. Add --apply and type "{PHRASE}" to delete them.')
        return
    if not backups:
        print("There is nothing to delete.")
        return
    _require_confirmation(args)
    remaining = 0
    for entry in backups:
        try:
            shutil.rmtree(entry.path)
        except OSError:
            remaining += 1
    print(f"Permanently deleted {_count(len(backups) - remaining, 'reset backup folder')}.")
    if remaining:
        raise Incomplete(
            f"{_count(remaining, 'reset backup folder')} could not be deleted completely "
            "and what is left is still in the profile directory."
        )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Stop the Windows tasks "
            f"'{DASHBOARD_TASK}' and '{RECEIVER_TASK}' before using --apply.\n"
            f'The confirmation phrase is: "{PHRASE}"\n'
            "Exit status: 0 done or dry run, 1 refused and nothing changed, 3 finished with\n"
            "problems that the output lists."
        ),
    )
    parser.add_argument("--home", type=Path, default=DEFAULT_PROFILE, help="Profile directory")
    parser.add_argument(
        "--only",
        choices=["apple", "clinical", *ENTERED_SCOPES],
        help="Clear one store: imported Apple Health data, clinical records, or one that you "
        "entered yourself (medicines, journal notes, nutrition planning). Only this option "
        "clears those three",
    )
    parser.add_argument(
        "--include-profile",
        action="store_true",
        help="Also clear the personal profile: name, date of birth, measurements, goals, "
        "routine, training plan, training settings",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Make the change. Without it, only show what would be cleared",
    )
    parser.add_argument(
        "--confirm",
        metavar="PHRASE",
        help=f'Give the confirmation phrase without a prompt: --confirm "{PHRASE}"',
    )
    parser.add_argument(
        "--delete",
        action="store_true",
        help="Permanently delete the cleared files instead of moving them to a backup "
        "folder. Deleted data cannot be recovered",
    )
    parser.add_argument(
        "--purge-backups",
        action="store_true",
        help="Permanently delete earlier reset-backup folders and clear nothing else. "
        "Deleted data cannot be recovered",
    )
    return parser


def main() -> None:
    parser = _parser()
    args = parser.parse_args()
    if args.purge_backups and (args.only or args.include_profile or args.delete):
        parser.error("Use --purge-backups on its own, with --apply to delete the backups.")
    if args.only and args.include_profile:
        parser.error("Use --include-profile without --only.")
    try:
        try:
            home = local_path(args.home, CHECKOUT)
        except ValueError as error:
            raise Refused(str(error)) from None
        receiver = _settings(home)
        if args.purge_backups:
            _purge(home, args)
        else:
            _reset(home, args, receiver)
    except Refused as refusal:
        parser.exit(EXIT_REFUSED, f"{refusal}\nNothing was changed.\n")
    except Incomplete as failure:
        parser.exit(EXIT_INCOMPLETE, f"{failure}\n")


if __name__ == "__main__":
    main()
