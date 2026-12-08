"""Revisioned synthetic workspace records under the canonical deletion ledger."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from uuid import UUID, uuid5

from .storage import StorageConflict, StorageIntegrityError, _digest, _json_bytes

if TYPE_CHECKING:
    from .storage import Storage

RECORD_NAMESPACE = UUID("325e17b7-4dad-4788-8c63-c97f983ca1d1")
RECORD_FAMILIES = frozenset(
    {"fixture-note", "diary", "capture", "lab", "training", "rehab", "imaging", "supplement"}
)
MAX_RECORD_BYTES = 512 * 1024
MAX_REVISIONS = 20
MAX_RECORD_LIST = 100


def record_key(family: str, record_id: UUID) -> str:
    if family not in RECORD_FAMILIES:
        raise ValueError("Unknown synthetic record family")
    return str(uuid5(RECORD_NAMESPACE, f"{family}/{record_id}"))


def verify_record(data: dict, key: str) -> None:
    if (
        not isinstance(data, dict)
        or set(data) != {"version", "synthetic", "id", "family", "revisions"}
        or type(data["version"]) is not int
        or data["version"] != 1
        or data["synthetic"] is not True
        or record_key(data["family"], UUID(data["id"])) != key
        or not isinstance(data["revisions"], list)
        or not 1 <= len(data["revisions"]) <= MAX_REVISIONS
    ):
        raise StorageIntegrityError("Invalid workspace record")
    for entry in data["revisions"]:
        if (
            not isinstance(entry, dict)
            or set(entry) != {"saved_at", "payload"}
            or not isinstance(entry["payload"], dict)
            or entry["payload"].get("synthetic") is not True
            or datetime.fromisoformat(entry["saved_at"]).tzinfo != UTC
        ):
            raise StorageIntegrityError("Invalid workspace record revision")


def decode_record(raw: bytes, key: str) -> dict:
    try:
        if not 0 < len(raw) <= MAX_RECORD_BYTES:
            raise StorageIntegrityError("Workspace record exceeds capacity")
        data = json.loads(raw)
        verify_record(data, key)
        if raw != _json_bytes(data):
            raise StorageIntegrityError("Workspace record bytes are noncanonical")
    except (ValueError, TypeError, AttributeError, KeyError, RecursionError):
        raise StorageIntegrityError("Invalid workspace record") from None
    return data


def decode_manifest(storage: Storage, row: dict) -> dict:
    key = str(row["ledger_id"])
    raw = storage.object_cipher.decrypt(bytes(row["sealed"]))
    if len(raw) != row["source_size"] or _digest(raw) != row["source_sha256"]:
        raise StorageIntegrityError("Workspace record failed manifest verification")
    data = decode_record(raw, key)
    if (
        data["family"] != row["family"]
        or data["id"] != str(row["record_id"])
        or len(data["revisions"]) != row["revision"]
    ):
        raise StorageIntegrityError("Workspace record metadata mismatch")
    return data


def write_record(storage: Storage, conn, key: str, data: dict) -> None:
    raw = _json_bytes(data)
    decode_record(raw, key)
    storage._mark_record_binding(conn)
    conn.execute(
        """
        INSERT INTO public.workspace_records
            (ledger_id, record_id, family, revision, source_sha256, source_size, sealed)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (ledger_id) DO UPDATE SET revision = EXCLUDED.revision,
            source_sha256 = EXCLUDED.source_sha256, source_size = EXCLUDED.source_size,
            sealed = EXCLUDED.sealed
        """,
        (
            key,
            data["id"],
            data["family"],
            len(data["revisions"]),
            _digest(raw),
            len(raw),
            storage.object_cipher.encrypt(raw),
        ),
    )


def _view(data: dict) -> dict:
    return {
        "synthetic": True,
        "id": data["id"],
        "family": data["family"],
        "revision": len(data["revisions"]),
        **data["revisions"][-1],
    }


class WorkspaceRecords:
    def __init__(self, storage: Storage):
        self.storage = storage

    def save(self, family: str, record_id: UUID, revision: int, payload: dict) -> dict:
        key = record_key(family, record_id)
        if type(revision) is not int or not 0 <= revision <= MAX_REVISIONS:
            raise ValueError("Invalid workspace record revision")
        normalized = _json_bytes(payload)
        with self.storage.ledger.locked() as state:
            self.storage._check_quarantine()
            if state.entry_for_session(key, "record"):
                raise StorageConflict("record_deleted")
            with self.storage.connect() as conn:
                self.storage._check_binding(conn)
                row = conn.execute(
                    "SELECT * FROM public.workspace_records WHERE ledger_id = %s", (key,)
                ).fetchone()
                data = (
                    decode_manifest(self.storage, row)
                    if row
                    else {
                        "id": str(record_id),
                        "family": family,
                        "synthetic": True,
                        "version": 1,
                        "revisions": [],
                    }
                )
                saved = data["revisions"]
                if len(saved) == revision + 1 and _json_bytes(saved[-1]["payload"]) == normalized:
                    return _view(data)
                if len(saved) != revision:
                    raise StorageConflict("revision_conflict")
                if len(saved) == MAX_REVISIONS:
                    raise StorageConflict("revision_limit")
                saved.append({"saved_at": datetime.now(UTC).isoformat(), "payload": payload})
                if len(_json_bytes(data)) > MAX_RECORD_BYTES:
                    raise StorageConflict("record_capacity")
                write_record(self.storage, conn, key, data)
                return _view(data)

    def get(self, family: str, record_id: UUID) -> dict | None:
        key = record_key(family, record_id)
        with self.storage.ledger.locked() as state:
            self.storage._check_quarantine()
            if state.entry_for_session(key, "record"):
                return None
            with self.storage.connect() as conn:
                self.storage._check_binding(conn)
                row = conn.execute(
                    "SELECT * FROM public.workspace_records WHERE ledger_id = %s", (key,)
                ).fetchone()
                return _view(decode_manifest(self.storage, row)) if row else None

    def list(
        self, family: str, after: UUID | None = None, limit: int = 20, *, details: bool = False
    ) -> dict:
        maximum = 20 if details else MAX_RECORD_LIST
        if family not in RECORD_FAMILIES or not 1 <= limit <= maximum:
            raise ValueError("Invalid workspace record page")
        with self.storage.ledger.locked() as state:
            self.storage._check_quarantine()
            with self.storage.connect() as conn:
                self.storage._check_binding(conn)
                rows = conn.execute(
                    """
                    SELECT record_id, ledger_id, revision, family, source_sha256, source_size,
                        CASE WHEN %s THEN sealed END AS sealed
                    FROM public.workspace_records
                    WHERE family = %s AND (%s::uuid IS NULL OR record_id > %s::uuid)
                    ORDER BY record_id LIMIT %s
                    """,
                    (details, family, after, after, limit + 1),
                ).fetchall()
            return {
                "records": [
                    _view(decode_manifest(self.storage, row))
                    if details
                    else {"id": str(row["record_id"]), "revision": row["revision"]}
                    for row in rows[:limit]
                    if not state.entry_for_session(str(row["ledger_id"]), "record")
                ],
                "next": str(rows[limit - 1]["record_id"]) if len(rows) > limit else None,
            }

    def delete(self, family: str, record_id: UUID) -> int:
        return self.storage._delete_resource(record_key(family, record_id), "record")

    def snapshot(
        self, keys: list[tuple[str, UUID]], *, audit_family: str | None = None
    ) -> tuple[dict[tuple[str, UUID], dict], list[dict]]:
        """Read exact selections and an optional family inventory under one ledger lock."""
        if len(keys) > 20 or (audit_family and audit_family not in RECORD_FAMILIES):
            raise ValueError("Workspace snapshot exceeds capacity")
        by_key = {record_key(family, record_id): (family, record_id) for family, record_id in keys}
        selected = {}
        inventory = []
        with self.storage.ledger.locked() as state:
            self.storage._check_quarantine()
            with self.storage.connect() as conn:
                self.storage._check_binding(conn)
                rows = conn.execute(
                    """
                    SELECT * FROM public.workspace_records
                    WHERE family = %s OR ledger_id = ANY(%s)
                    ORDER BY ledger_id LIMIT 41
                    """,
                    (audit_family, [UUID(key) for key in by_key]),
                ).fetchall()
            if len(rows) > 40:
                raise StorageConflict("selection_capacity")
            for row in rows:
                key = str(row["ledger_id"])
                if state.entry_for_session(key, "record"):
                    continue
                saved = _view(decode_manifest(self.storage, row))
                if row["family"] == audit_family:
                    inventory.append(saved)
                if key in by_key:
                    selected[by_key[key]] = saved
            if len(inventory) > 20:
                raise StorageConflict("selection_capacity")
        return selected, inventory
