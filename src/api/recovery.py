"""Local bootstrap, authenticated synthetic backup, and isolated restore CLI."""

from __future__ import annotations

import argparse
import base64
import json
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any

import psycopg
from cryptography.fernet import Fernet, InvalidToken

from .records import decode_manifest, decode_record, write_record
from .storage import (
    MAX_ORIGINAL_BYTES,
    Storage,
    StorageIntegrityError,
    _atomic_write,
    _digest,
    _json_bytes,
    _key,
    _sync_directory,
    _uuid_text,
    validate_wearable_manifest,
    wearable_capture_id,
)

MAX_BACKUP_RAW_BYTES = 64 * 1024 * 1024
MAX_BACKUP_ENCRYPTED_BYTES = 128 * 1024 * 1024
MAX_BACKUP_PLAINTEXT_BYTES = MAX_BACKUP_ENCRYPTED_BYTES * 3 // 4 - 256
MAX_BACKUP_SESSIONS = 1000


def _backup_cipher() -> Fernet:
    key = _key("PHI_BACKUP_KEY_FILE")
    if key in {_key("PHI_OBJECT_KEY_FILE"), _key("PHI_LEDGER_KEY_FILE")}:
        raise StorageIntegrityError("Backup key must be separate")
    return Fernet(key)


def save_backup(storage: Storage, destination: Path, cipher: Fernet) -> int:
    """Copy committed source bytes and manifests at a consistent ledger checkpoint."""
    with storage.ledger.locked() as ledger:
        storage._check_quarantine()
        originals = []
        total_bytes = 0
        serialized_bytes = 1024
        with storage.connect() as conn:
            source = storage.prepare_schema(conn, ledger.instance)
            storage._check_binding(conn)
            with conn.cursor("backup_sessions") as cursor:
                cursor.execute(
                    """
                    SELECT 'insole' AS kind, session_id, capture_id, source_size, source_sha256,
                        NULL::text AS source_format, NULL::jsonb AS normalized
                    FROM public.insole_sessions
                    UNION ALL
                    SELECT 'wearable', import_id, capture_id, source_size, source_sha256,
                        source_format, normalized FROM public.wearable_imports
                    ORDER BY session_id
                    """
                )
                for row in cursor:
                    session_id = str(row["session_id"])
                    kind = row["kind"]
                    if ledger.entry_for_session(session_id, kind):
                        continue
                    size = row["source_size"]
                    total_bytes += size
                    if total_bytes > MAX_BACKUP_RAW_BYTES or len(originals) >= MAX_BACKUP_SESSIONS:
                        raise StorageIntegrityError("Synthetic backup capacity exceeded")
                    digest = row["source_sha256"]
                    raw = storage.read_original(session_id, size, digest)
                    original = {
                        "kind": kind,
                        "session_id": session_id,
                        "capture_id": str(row["capture_id"]),
                        "size": size,
                        "sha256": digest,
                        "data": base64.b64encode(raw).decode("ascii"),
                    }
                    if kind == "wearable":
                        validate_wearable_manifest(row["source_format"], row["normalized"])
                        original.update(
                            source_format=row["source_format"], normalized=row["normalized"]
                        )
                    serialized_bytes += len(_json_bytes(original)) + 1
                    if serialized_bytes > MAX_BACKUP_PLAINTEXT_BYTES:
                        raise StorageIntegrityError("Synthetic backup capacity exceeded")
                    originals.append(original)
            with conn.cursor("backup_workspace_records") as cursor:
                cursor.execute("SELECT * FROM public.workspace_records ORDER BY ledger_id")
                for row in cursor:
                    key = str(row["ledger_id"])
                    if ledger.entry_for_session(key, "record"):
                        continue
                    raw = _json_bytes(decode_manifest(storage, row))
                    total_bytes += len(raw)
                    if total_bytes > MAX_BACKUP_RAW_BYTES or len(originals) >= MAX_BACKUP_SESSIONS:
                        raise StorageIntegrityError("Synthetic backup capacity exceeded")
                    record = {
                        "kind": "record",
                        "session_id": key,
                        "capture_id": key,
                        "size": len(raw),
                        "sha256": _digest(raw),
                        "data": base64.b64encode(raw).decode("ascii"),
                    }
                    serialized_bytes += len(_json_bytes(record)) + 1
                    if serialized_bytes > MAX_BACKUP_PLAINTEXT_BYTES:
                        raise StorageIntegrityError("Synthetic backup capacity exceeded")
                    originals.append(record)
            payload = {
                "version": 3 if any(row["kind"] == "record" for row in originals) else 2,
                "source_instance": source,
                "ledger_checkpoint": ledger.checkpoint(),
                "originals": originals,
            }
        encrypted = cipher.encrypt(_json_bytes(payload))
        if len(encrypted) > MAX_BACKUP_ENCRYPTED_BYTES:
            raise StorageIntegrityError("Synthetic backup capacity exceeded")
        _atomic_write(destination, encrypted, replace=False)
        return len(originals)


def _load_backup(source: Path, cipher: Fernet) -> dict[str, Any]:
    with source.open("rb") as stream:
        encrypted = stream.read(MAX_BACKUP_ENCRYPTED_BYTES + 1)
    if len(encrypted) > MAX_BACKUP_ENCRYPTED_BYTES:
        raise StorageIntegrityError("Synthetic backup capacity exceeded")
    payload = json.loads(cipher.decrypt(encrypted))
    if (
        not isinstance(payload, dict)
        or type(payload["version"]) is not int
        or payload["version"] not in {1, 2, 3}
        or not isinstance(payload["source_instance"], str)
        or _uuid_text(payload["source_instance"]) != payload["source_instance"]
    ):
        raise StorageIntegrityError("Unknown backup format or identity")
    if (
        not isinstance(payload["originals"], list)
        or len(payload["originals"]) > MAX_BACKUP_SESSIONS
    ):
        raise StorageIntegrityError("Synthetic backup capacity exceeded")
    sessions = set()
    captures = set()
    total_bytes = 0
    for row in payload["originals"]:
        if not isinstance(row, dict):
            raise StorageIntegrityError("Invalid backup original manifest")
        kind = "insole" if payload["version"] == 1 else row["kind"]
        allowed_kinds = (
            {"insole", "wearable", "record"} if payload["version"] == 3 else {"insole", "wearable"}
        )
        if kind not in allowed_kinds:
            raise StorageIntegrityError("Unknown backup resource kind")
        session_id = row["session_id"]
        capture_id = row["capture_id"]
        raw = base64.b64decode(row.pop("data"), validate=True)
        total_bytes += len(raw)
        if (
            not isinstance(session_id, str)
            or not isinstance(capture_id, str)
            or _uuid_text(session_id) != session_id
            or _uuid_text(capture_id) != capture_id
            or session_id in sessions
            or (kind, capture_id) in captures
            or type(row["size"]) is not int
            or len(raw) != row["size"]
            or not 0 < len(raw) <= MAX_ORIGINAL_BYTES
            or total_bytes > MAX_BACKUP_RAW_BYTES
            or _digest(raw) != row["sha256"]
        ):
            raise StorageIntegrityError("Backup original failed manifest verification")
        if kind == "wearable":
            _verify_wearable_original(row, raw, capture_id)
        if kind == "record":
            if capture_id != session_id:
                raise StorageIntegrityError("Workspace backup identity mismatch")
            decode_record(raw, session_id)
        sessions.add(session_id)
        captures.add((kind, capture_id))
        row["kind"] = kind
        row["raw"] = raw
    return payload


def _verify_wearable_original(row: dict[str, Any], raw: bytes, capture_id: str) -> None:
    from .wearables import parse_wearable

    source_format = row["source_format"]
    persisted = validate_wearable_manifest(source_format, row["normalized"])
    if wearable_capture_id(source_format, row["sha256"]) != capture_id:
        raise StorageIntegrityError("Wearable backup identity does not match original")
    # Backup v2 stores wearable schema v1. Keep that parser available for future formats.
    replayed = parse_wearable(raw, source_format)
    if _normalize_json_numbers(validate_wearable_manifest(source_format, replayed)) != (
        _normalize_json_numbers(persisted)
    ):
        raise StorageIntegrityError("Wearable backup manifest does not match original")
    row["normalized"] = replayed


def _normalize_json_numbers(encoded: bytes) -> Any:
    # JSONB can expand exponents and remove negative zero. Tuples keep numbers distinct
    # from booleans while comparing their decimal values across those normalizations.
    def number(token: str) -> tuple[Decimal]:
        return (Decimal(token),)

    return json.loads(encoded, parse_int=number, parse_float=number)


def restore_backup(storage: Storage, source: Path, cipher: Fernet) -> tuple[int, int]:
    """Restore into a separate empty target, serialized against canonical deletions."""
    payload = _load_backup(source, cipher)
    storage.object_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    with storage.ledger.locked() as ledger:
        storage._check_quarantine()
        if not ledger.covers(payload["ledger_checkpoint"]):
            raise StorageIntegrityError("Canonical deletion ledger does not cover the backup")
        restored = 0
        excluded = 0
        with storage.connect() as conn:
            target = storage.prepare_schema(conn, ledger.instance)
            if target == payload["source_instance"]:
                raise StorageIntegrityError("Restore target is the source database")
            target_state = conn.execute(
                """
                SELECT EXISTS (SELECT 1 FROM public.insole_sessions)
                    OR EXISTS (SELECT 1 FROM public.wearable_imports)
                    OR EXISTS (SELECT 1 FROM public.workspace_records) AS occupied
                """
            ).fetchone()
            if (
                target_state is None
                or target_state["occupied"]
                or any(storage.object_dir.glob("*.fernet"))
            ):
                raise StorageIntegrityError("Restore requires an empty isolated target")
        storage.bind_object_directory(target)
        with storage.connect() as conn:
            storage._check_binding(conn)
            _atomic_write(storage.restore_pending, b"quarantined\n", replace=False)
            for row in payload["originals"]:
                kind = row["kind"]
                if ledger.contains_capture(row["capture_id"], kind) or ledger.entry_for_session(
                    row["session_id"], kind
                ):
                    excluded += 1
                    continue
                if kind == "wearable":
                    storage._insert_wearable(
                        conn,
                        row["session_id"],
                        row["capture_id"],
                        row["source_format"],
                        row["raw"],
                        row["sha256"],
                        row["normalized"],
                    )
                elif kind == "record":
                    key = row["session_id"]
                    write_record(storage, conn, key, decode_record(row["raw"], key))
                else:
                    storage._insert(
                        conn, row["session_id"], row["capture_id"], row["raw"], row["sha256"]
                    )
                restored += 1
        # Unquarantine only after the database commits, with the canonical ledger lock held.
        storage.restore_pending.unlink()
        _sync_directory(storage.object_dir)
        return restored, excluded


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init-ledger")
    backup = commands.add_parser("backup")
    backup.add_argument("destination", type=Path)
    restore = commands.add_parser("restore")
    restore.add_argument("source", type=Path)
    restore.add_argument(
        "--isolated",
        required=True,
        action="store_true",
        help="Confirm the PostgreSQL and object targets are isolated, empty and offline.",
    )
    args = parser.parse_args()
    try:
        storage = Storage.from_env()
        if args.command == "init-ledger":
            storage.ledger.bootstrap()
            print("Canonical deletion ledger is ready.")
        elif args.command == "backup":
            count = save_backup(storage, args.destination, _backup_cipher())
            print(f"Encrypted backup complete. Captures included: {count}.")
        else:
            count, excluded = restore_backup(storage, args.source, _backup_cipher())
            print(f"Isolated restore complete. Captures restored: {count}, excluded: {excluded}.")
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        InvalidToken,
        psycopg.Error,
        StorageIntegrityError,
    ):
        print(
            "Recovery refused. Check configured storage, keys, and target isolation.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
