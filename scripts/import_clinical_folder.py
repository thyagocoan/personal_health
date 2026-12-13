"""Review PDFs locally and optionally keep their originals in Personal Health."""

import argparse
import os
import re
import sqlite3
from collections import Counter
from contextlib import contextmanager
from pathlib import Path

from cryptography.exceptions import InvalidTag

from src.api import openrouter_client, panel_crosscheck
from src.api.clinical_exams import inspect_pdf, inspect_pdf_path
from src.api.local_sync import DEFAULT_STORAGE, STORAGE_BACKENDS, local_path, open_script_pool
from src.api.localdb.contracts import LocalStorageError, LocalStorageUnavailable
from src.api.personal_clinical import (
    DATE_EXTRACTED,
    DOCUMENT_CATEGORIES,
    MAX_DOCUMENT_BYTES,
    ClinicalStore,
)

CHECKOUT = Path(__file__).resolve().parents[1]
DEFAULT_PROFILE = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "PersonalHealthSync"


@contextmanager
def clinical_store(profile: Path, storage: str = DEFAULT_STORAGE):
    """The PostgreSQL clinical store for `--storage postgres`, closing its pool afterwards.

    None for SQLite: the functions below then open the SQLite store themselves, after their
    own checks, as before.
    """
    if storage == "sqlite":
        yield None
        return
    from src.api.localdb.clinical_store import ClinicalStore as PostgresClinicalStore
    from src.api.localdb.config import load_root_key

    root_key = load_root_key(profile)
    pool = open_script_pool(profile, "phi-clinical-import")
    try:
        yield PostgresClinicalStore(pool, home=profile, root_key=root_key)
    finally:
        pool.close()


def import_pdfs(folder: Path, profile: Path | None = None, *, store=None) -> Counter:
    """Review the folder's PDFs; with `profile` (or `store`) also keep their originals.

    A database that is unavailable stops the run with LocalStorageUnavailable.
    """
    if store is None and profile:
        store = ClinicalStore(profile)
    outcome = Counter()
    for source in sorted(folder.rglob("*.pdf"), key=lambda item: str(item).casefold()):
        outcome["pdfs"] += 1
        try:
            if (
                source.is_symlink()
                or not source.resolve().is_relative_to(folder)
                or not source.is_file()
            ):
                outcome["skipped"] += 1
                continue
            with source.open("rb") as handle:
                raw = handle.read(MAX_DOCUMENT_BYTES + 1)
            if not raw.startswith(b"%PDF-") or len(raw) > MAX_DOCUMENT_BYTES:
                outcome["skipped"] += 1
                continue
            review = (
                inspect_pdf(raw, private_directory=profile) if profile else inspect_pdf_path(source)
            )
            category = review.get("kind")
            if category not in DOCUMENT_CATEGORIES:
                category = "other"
            outcome[category] += 1
            outcome["with_identified_exams"] += bool(review.get("exams"))
            outcome["draft_result_rows"] += len(review.get("candidates", []))
            # Requested exams for which the request itself states a repeat interval.
            outcome["requested_with_interval"] += sum(
                isinstance(exam, dict) and bool(exam.get("interval"))
                for exam in review.get("request_exams", [])
            )
            outcome["manual_only"] += review.get("extraction") == "manual"
            if store:
                title = (
                    re.sub(r"[\x00-\x1f\x7f-\x9f]", "", source.stem).strip() or "Clinical document"
                )
                metadata = {
                    "title": title[:145],
                    "filename": title[:145] + ".pdf",
                    "date": review.get("report_date"),
                    "category": category,
                    "media_type": "application/pdf",
                    "_review": review,
                }
                # The printed collection date is machine-read: an agreed cross-check may replace
                # it, and any owner edit makes it the owner's.
                if metadata["date"]:
                    metadata["date_source"] = DATE_EXTRACTED
                _, inserted = store.capture_document(metadata, raw)
                outcome["added" if inserted else "already_saved"] += 1
        except LocalStorageUnavailable:
            raise
        except (OSError, sqlite3.Error, ValueError, LocalStorageError):
            outcome["unavailable"] += 1
    return outcome


def refresh_reviews(profile: Path, *, store=None) -> Counter:
    """Re-run extraction for saved PDFs whose review predates the current extractor.

    `override_dropped` counts the owner's repeat intervals removed with checklist items whose
    exam the refreshed review no longer lists.
    """
    if not (profile / "store-key").is_file():
        raise ValueError
    return (store or ClinicalStore(profile)).refresh_reviews()


class NotConfigured(Exception):
    """The cross-check has no usable key or model."""


def crosscheck_documents(
    profile: Path,
    *,
    force: bool = False,
    env_file: Path | None = None,
    transport=None,
    render=None,
    store=None,
) -> Counter:
    """Cross-check saved lab PDFs one after another and count what happened.

    Without `force` only documents that have no cross-check record are sent. A failure of one
    document does not stop the run; a rejected key does, because every later send would fail
    the same way.
    """
    if not (profile / "store-key").is_file():
        raise ValueError
    if openrouter_client.read_config(env_file) is None:
        raise NotConfigured
    store = store or ClinicalStore(profile)
    queue = store.crosscheck_queue(force=force)
    outcome = Counter(documents=len(queue))
    for position, identifier in enumerate(queue, start=1):
        try:
            result = panel_crosscheck.run(
                store, profile, identifier, env_file=env_file, transport=transport, render=render
            )
        except panel_crosscheck.CrossCheckFailure as failure:
            outcome["failed_" + failure.reason] += 1
            if failure.reason in {"provider-rejected-key", "not-configured"}:
                outcome["not_attempted"] = len(queue) - position
                break
            continue
        except LocalStorageUnavailable:
            raise
        except (OSError, sqlite3.Error, ValueError, InvalidTag, LocalStorageError):
            outcome["failed_unavailable"] += 1
            continue
        outcome["completed"] += 1
        outcome["imported"] += result["imported"]
        outcome["pending"] += result["pending"]
        outcome["date_" + result["date"]["status"]] += 1
        for label, count in result["counts"].items():
            outcome["rows_" + label] += count
    return outcome


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path, nargs="?")
    parser.add_argument("--home", type=Path, default=DEFAULT_PROFILE)
    parser.add_argument(
        "--apply", action="store_true", help="Archive originals without approving results"
    )
    parser.add_argument(
        "--refresh",
        action="store_true",
        help="Re-read saved PDFs with the current extractor; no folder is needed",
    )
    parser.add_argument(
        "--crosscheck",
        action="store_true",
        help="Send saved lab PDFs without a cross-check record to the configured vision model",
    )
    parser.add_argument(
        "--force", action="store_true", help="With --crosscheck, send every saved lab PDF again"
    )
    parser.add_argument(
        "--i-consent-to-send-full-pages",
        dest="consent",
        action="store_true",
        help="Required with --crosscheck: full page images, as printed, leave this computer",
    )
    parser.add_argument(
        "--storage",
        choices=STORAGE_BACKENDS,
        default=DEFAULT_STORAGE,
        help="The clinical store to use: sqlite (default) or postgres",
    )
    args = parser.parse_args()
    if args.crosscheck:
        if args.folder is not None or args.refresh or args.apply:
            parser.error("Use --crosscheck on its own; it works on the saved lab PDFs.")
        if not args.consent:
            parser.error(
                "--crosscheck sends full page images to the configured model. "
                "Add --i-consent-to-send-full-pages to confirm."
            )
        try:
            home = local_path(args.home, CHECKOUT)
            with clinical_store(home, args.storage) as store:
                counts = crosscheck_documents(home, force=args.force, store=store)
        except NotConfigured:
            parser.exit(1, "Cross-check is not set up. Nothing was sent.\n")
        except LocalStorageError as error:
            parser.exit(1, f"{error}. Nothing more was sent.\n")
        except (OSError, sqlite3.Error, ValueError, InvalidTag):
            parser.exit(1, "Clinical profile unavailable. Check the local directory.\n")
        # Counts only: titles, file names, exam names and values never reach the console.
        for label, count in sorted(counts.items()):
            print(f"{label}: {count}")
        if any(label.startswith("failed_") for label in counts):
            parser.exit(2, "Some documents could not be cross-checked.\n")
        return
    if args.force or args.consent:
        parser.error("--force and --i-consent-to-send-full-pages belong to --crosscheck.")
    if args.refresh == (args.folder is not None) or (args.refresh and args.apply):
        parser.error("Give a folder to review, or --refresh on its own to re-read saved PDFs.")
    if args.refresh:
        try:
            home = local_path(args.home, CHECKOUT)
            with clinical_store(home, args.storage) as store:
                counts = refresh_reviews(home, store=store)
        except LocalStorageError as error:
            parser.exit(1, f"{error}.\n")
        except (OSError, sqlite3.Error, ValueError, InvalidTag):
            parser.exit(1, "Clinical profile unavailable. Check the local directory.\n")
        # Counts only: document names, exam names and values never reach the console.
        for label, count in sorted(counts.items()):
            print(f"{label}: {count}")
        return
    try:
        root = local_path(args.folder, CHECKOUT)
        home = local_path(args.home, CHECKOUT)
        if (
            not root.is_dir()
            or root == home
            or home.is_relative_to(root)
            or root.is_relative_to(home)
        ):
            raise ValueError
        if args.apply:
            with clinical_store(home, args.storage) as store:
                counts = import_pdfs(root, home, store=store)
        else:
            counts = import_pdfs(root)
    except LocalStorageError as error:
        parser.exit(1, f"{error}. Run the import again when it is available.\n")
    except (OSError, sqlite3.Error, ValueError):
        parser.exit(1, "Clinical folder or profile unavailable. Check the local directories.\n")
    for label, count in sorted(counts.items()):
        print(f"{label}: {count}")
    if counts["unavailable"] or counts["skipped"]:
        parser.exit(2, "Some PDFs could not be processed. Review the original folder.\n")


if __name__ == "__main__":
    main()
