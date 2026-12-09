"""Authoritative synthetic capture manifests and encrypted local persistence."""

from __future__ import annotations

import errno
import hashlib
import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from itertools import combinations
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import IO, Any, Literal
from uuid import UUID, uuid4, uuid5

import psycopg
from cryptography.fernet import Fernet
from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .wearables import WEARABLE_FORMATS

MAX_ORIGINAL_BYTES = 8 * 1024 * 1024
MAX_WEARABLE_NORMALIZED_BYTES = 16 * 1024 * 1024
MAX_TIMELINE_MANIFEST_BYTES = 32 * 1024 * 1024
WEARABLE_CAPTURE_NAMESPACE = UUID("431c9c84-0494-4af5-8890-0f416424093c")
WEARABLE_BINDING_SUFFIX = ":wearable-v1"
RECORD_BINDING_SUFFIX = ":workspace-record-v1"
ResourceKind = Literal["insole", "wearable", "record"]
_MANIFESTS = {
    "insole": (sql.Identifier("public", "insole_sessions"), sql.Identifier("session_id")),
    "wearable": (sql.Identifier("public", "wearable_imports"), sql.Identifier("import_id")),
    "record": (sql.Identifier("public", "workspace_records"), sql.Identifier("ledger_id")),
}


class StorageConflict(Exception):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class StorageIntegrityError(RuntimeError):
    """Private storage is missing, inconsistent, or unsuitable for use."""


def _json_bytes(value: Any) -> bytes:
    return json.dumps(
        value, allow_nan=False, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode()


def _digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _key(variable: str) -> bytes:
    return Path(os.environ[variable]).read_bytes().strip()


def _sync_directory(directory: Path) -> None:
    if os.name == "nt":
        return
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            os.fsync(fd)
        except OSError as exc:
            if exc.errno not in {errno.EINVAL, errno.EOPNOTSUPP}:
                raise
    finally:
        os.close(fd)


def _atomic_write(path: Path, data: bytes, *, replace: bool = True) -> None:
    with NamedTemporaryFile(dir=path.parent, prefix=".writing-", delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            stream.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        if replace:
            os.replace(temp, path)
        else:
            os.link(temp, path)
        _sync_directory(path.parent)
    finally:
        temp.unlink(missing_ok=True)


@contextmanager
def _exclusive_file(path: Path) -> Iterator[IO[bytes]]:
    """The ledger mount must provide shared filesystem locks across processes."""
    with os.fdopen(os.open(path, os.O_CREAT | os.O_RDWR, 0o600), "r+b") as lock:
        if os.name == "nt":
            import msvcrt

            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield lock
            finally:
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                yield lock
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)


def _uuid_text(value: str) -> str | None:
    try:
        return str(UUID(value))
    except (ValueError, TypeError, AttributeError):
        return None


def wearable_capture_id(source_format: str, digest: str) -> str:
    if source_format not in WEARABLE_FORMATS:
        raise StorageIntegrityError("Unsupported wearable source format")
    return str(uuid5(WEARABLE_CAPTURE_NAMESPACE, f"{source_format}:{digest}"))


def validate_wearable_manifest(source_format: str, normalized: Any) -> bytes:
    if (
        source_format not in WEARABLE_FORMATS
        or not isinstance(normalized, dict)
        or set(normalized) != {"schema_version", "source_format", "synthetic", "records"}
        or type(normalized["schema_version"]) is not int
        or normalized["schema_version"] != 1
        or normalized["source_format"] != source_format
        or normalized["synthetic"] is not True
        or not isinstance(normalized["records"], list)
        or any(not isinstance(record, dict) for record in normalized["records"])
    ):
        raise StorageIntegrityError("Invalid normalized wearable manifest")
    encoded = _json_bytes(normalized)
    if len(encoded) > MAX_WEARABLE_NORMALIZED_BYTES:
        raise StorageIntegrityError("Normalized wearable data exceeds the synthetic limit")
    return encoded


@dataclass
class _LedgerState:
    instance: str
    entries: list[dict[str, str]]
    _by_session: dict[str, dict[str, str]] = field(init=False, repr=False)
    _by_capture: set[tuple[str, str]] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self._by_session = {entry["session_id"]: entry for entry in self.entries}
        self._by_capture = {
            (entry.get("kind", "insole"), entry["capture_id"]) for entry in self.entries
        }
        if (
            len(self._by_session) != len(self.entries)
            or len(self._by_capture) != len(self.entries)
            or any(kind not in _MANIFESTS for kind, _ in self._by_capture)
        ):
            raise StorageIntegrityError("Invalid deletion ledger")

    def checkpoint(self, count: int | None = None) -> dict[str, Any]:
        entries = self.entries if count is None else self.entries[:count]
        return {
            "instance": self.instance,
            "count": len(entries),
            "hash": _digest(_json_bytes(entries)),
        }

    def covers(self, checkpoint: dict[str, Any]) -> bool:
        count = checkpoint["count"]
        return isinstance(count, int) and count >= 0 and self.checkpoint(count) == checkpoint

    def contains_capture(self, capture_id: str, kind: ResourceKind = "insole") -> bool:
        return (kind, capture_id) in self._by_capture

    def entry_for_session(
        self, session_id: str, kind: ResourceKind = "insole"
    ) -> dict[str, str] | None:
        entry = self._by_session.get(session_id)
        return entry if entry and entry.get("kind", "insole") == kind else None


class _Ledger:
    def __init__(self, directory: Path, head_dir: Path, cipher: Fernet) -> None:
        self.directory = directory
        self.head_dir = head_dir
        self.cipher = cipher
        self.state_path = directory / "deletions.fernet"
        self.anchor_path = head_dir / "head.fernet"
        self.lock_path = directory / "ledger.lock"

    def bootstrap(self) -> None:
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.head_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        with _exclusive_file(self.lock_path):
            if self.state_path.exists() or self.anchor_path.exists():
                self._read()
                return
            state = _LedgerState(str(uuid4()), [])
            self._write_state(state)

    def _read(self) -> _LedgerState:
        if not self.state_path.is_file() or not self.anchor_path.is_file():
            raise StorageIntegrityError("Canonical deletion ledger is unavailable")
        decoded = json.loads(self.cipher.decrypt(self.state_path.read_bytes()))
        anchor = json.loads(self.cipher.decrypt(self.anchor_path.read_bytes()))
        state = _LedgerState(decoded["instance"], decoded["entries"])
        if anchor == state.checkpoint():
            return state
        # Recover a crash between durable ledger publication and its high-water update.
        if len(state.entries) == anchor["count"] + 1 and state.covers(anchor):
            self._write_anchor(state)
            return state
        raise StorageIntegrityError("Deletion ledger is stale or inconsistent")

    def _write_anchor(self, state: _LedgerState) -> None:
        _atomic_write(self.anchor_path, self.cipher.encrypt(_json_bytes(state.checkpoint())))

    def _write_state(self, state: _LedgerState) -> None:
        payload = {"instance": state.instance, "entries": state.entries}
        _atomic_write(self.state_path, self.cipher.encrypt(_json_bytes(payload)))
        self._write_anchor(state)

    @contextmanager
    def locked(self) -> Iterator[_LedgerState]:
        if not self.directory.is_dir():
            raise StorageIntegrityError("Canonical deletion ledger is unavailable")
        with _exclusive_file(self.lock_path):
            yield self._read()

    def append(
        self, state: _LedgerState, session_id: str, capture_id: str, kind: ResourceKind = "insole"
    ) -> None:
        entry = {"session_id": session_id, "capture_id": capture_id}
        if kind != "insole":
            entry["kind"] = kind
        entries = [*state.entries, entry]
        self._write_state(_LedgerState(state.instance, entries))


class Storage:
    """One owner per PostgreSQL database and canonical ledger."""

    def __init__(
        self,
        dsn: str,
        object_dir: Path,
        ledger_dir: Path,
        ledger_head_dir: Path,
        object_key: bytes,
        ledger_key: bytes,
    ) -> None:
        if object_key == ledger_key:
            raise StorageIntegrityError("Object and ledger keys must differ")
        directories = [path.resolve() for path in (object_dir, ledger_dir, ledger_head_dir)]
        for left, right in combinations(directories, 2):
            if (
                left.is_relative_to(right)
                or right.is_relative_to(left)
                or (left.exists() and right.exists() and left.samefile(right))
            ):
                raise StorageIntegrityError(
                    "Object, ledger and ledger head directories must be disjoint"
                )
        self._dsn = dsn
        self.object_dir, ledger_dir, ledger_head_dir = directories
        self.object_cipher = Fernet(object_key)
        self.ledger = _Ledger(ledger_dir, ledger_head_dir, Fernet(ledger_key))
        self.restore_pending = self.object_dir / "restore.pending"
        self.object_binding = self.object_dir / ".database-binding"

    @classmethod
    def from_env(cls) -> Storage:
        dsn_file = os.getenv("PHI_DATABASE_URL_FILE")
        dsn = (
            Path(dsn_file).read_text(encoding="utf-8").strip()
            if dsn_file
            else os.environ["PHI_DATABASE_URL"]
        )
        return cls(
            dsn,
            Path(os.environ["PHI_OBJECT_DIR"]),
            Path(os.environ["PHI_LEDGER_DIR"]),
            Path(os.environ["PHI_LEDGER_HEAD_DIR"]),
            _key("PHI_OBJECT_KEY_FILE"),
            _key("PHI_LEDGER_KEY_FILE"),
        )

    def connect(self) -> psycopg.Connection[dict[str, Any]]:
        return psycopg.connect(self._dsn, row_factory=dict_row, connect_timeout=5)

    def _check_quarantine(self) -> None:
        if self.restore_pending.exists():
            raise StorageIntegrityError("The restore target is quarantined")

    def object_path(self, session_id: str) -> Path:
        normalized = _uuid_text(session_id)
        if normalized is None:
            raise StorageIntegrityError("Invalid storage identity")
        return self.object_dir / f"{normalized}.fernet"

    def read_original(self, session_id: str, size: int, digest: str) -> bytes:
        if not 0 < size <= MAX_ORIGINAL_BYTES:
            raise StorageIntegrityError("Original size is outside the synthetic limit")
        # A Fernet token's base64 expansion and fixed overhead fit within this bound.
        limit = 2 * size + 256
        with self.object_path(session_id).open("rb") as stream:
            encrypted = stream.read(limit + 1)
        if len(encrypted) > limit:
            raise StorageIntegrityError("Encrypted original exceeds its manifest bound")
        raw = self.object_cipher.decrypt(encrypted)
        if len(raw) != size or _digest(raw) != digest:
            raise StorageIntegrityError("Original bytes failed manifest verification")
        return raw

    def _capture_lock(self, conn: psycopg.Connection[dict[str, Any]], capture_id: str) -> None:
        lock_id = int.from_bytes(
            hashlib.sha256(capture_id.encode()).digest()[:8], "big", signed=True
        )
        conn.execute("SELECT pg_advisory_xact_lock(%s::bigint)", (lock_id,))

    def _reconcile_deletions(
        self, conn: psycopg.Connection[dict[str, Any]], state: _LedgerState
    ) -> None:
        for entry in state.entries:
            self._capture_lock(conn, entry["capture_id"])
            kind = entry.get("kind", "insole")
            self._purge_original(conn, entry["session_id"], kind)
        _sync_directory(self.object_dir)

    def _purge_original(
        self, conn: psycopg.Connection[dict[str, Any]], session_id: str, kind: ResourceKind
    ) -> None:
        table, id_column = _MANIFESTS[kind]
        if kind != "record":
            self.object_path(session_id).unlink(missing_ok=True)
        conn.execute(
            sql.SQL("DELETE FROM {} WHERE {} = %s").format(table, id_column),
            (session_id,),
        )

    def prepare_schema(self, conn: psycopg.Connection[dict[str, Any]], ledger_id: str) -> str:
        conn.execute(Path(__file__).with_name("schema.sql").read_text(encoding="utf-8"))
        conn.execute(
            """
            INSERT INTO public.storage_identity (singleton, instance_id, ledger_id)
            VALUES (TRUE, %s, %s) ON CONFLICT (singleton) DO NOTHING
            """,
            (uuid4(), ledger_id),
        )
        identity = conn.execute(
            "SELECT instance_id, ledger_id FROM public.storage_identity"
        ).fetchone()
        if identity is None or str(identity["ledger_id"]) != ledger_id:
            raise StorageIntegrityError("Database and canonical ledger identity mismatch")
        return str(identity["instance_id"])

    def bind_object_directory(self, instance_id: str) -> None:
        if not self.object_binding.exists():
            if any(self.object_dir.glob("*.fernet")):
                raise StorageIntegrityError("Unbound object directory contains originals")
            _atomic_write(
                self.object_binding, self.object_cipher.encrypt(instance_id.encode()), replace=False
            )
        self._verify_object_binding(instance_id)

    def _verify_object_binding(self, instance_id: str) -> bool:
        if not self.object_binding.is_file():
            raise StorageIntegrityError("Object directory and database identity mismatch")
        value = self.object_cipher.decrypt(self.object_binding.read_bytes()).decode()
        if value in {instance_id + WEARABLE_BINDING_SUFFIX, instance_id + RECORD_BINDING_SUFFIX}:
            return True
        if value != instance_id:
            raise StorageIntegrityError("Object directory and database identity mismatch")
        return False

    def _check_binding(self, conn: psycopg.Connection[dict[str, Any]]) -> tuple[str, bool]:
        identity = conn.execute("SELECT instance_id FROM public.storage_identity").fetchone()
        if identity is None:
            raise StorageIntegrityError("Object directory and database identity mismatch")
        instance_id = str(identity["instance_id"])
        return instance_id, self._verify_object_binding(instance_id)

    def _mark_wearable_binding(self, conn: psycopg.Connection[dict[str, Any]]) -> None:
        instance_id, wearable_enabled = self._check_binding(conn)
        if not wearable_enabled:
            # Older binaries compare the exact UUID and must refuse before orphan cleanup.
            binding = (instance_id + WEARABLE_BINDING_SUFFIX).encode()
            _atomic_write(self.object_binding, self.object_cipher.encrypt(binding))

    def _mark_record_binding(self, conn: psycopg.Connection[dict[str, Any]]) -> None:
        instance_id, _ = self._check_binding(conn)
        current = self.object_cipher.decrypt(self.object_binding.read_bytes()).decode()
        marker = instance_id + RECORD_BINDING_SUFFIX
        if current != marker:
            _atomic_write(self.object_binding, self.object_cipher.encrypt(marker.encode()))

    def initialize(self) -> None:
        self.object_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        with self.ledger.locked() as state:
            self._check_quarantine()
            with self.connect() as conn:
                instance_id = self.prepare_schema(conn, state.instance)
            self.bind_object_directory(instance_id)
            with self.connect() as conn:
                self._check_binding(conn)
                self._reconcile_deletions(conn, state)
                named = {
                    self.object_path(str(row["session_id"]))
                    for row in conn.execute(
                        """
                        SELECT session_id FROM public.insole_sessions
                        UNION ALL SELECT import_id AS session_id FROM public.wearable_imports
                        """
                    )
                }
                for candidate in self.object_dir.glob("*.fernet"):
                    if candidate not in named and _uuid_text(candidate.stem) is not None:
                        candidate.unlink()
                # No other writer can create a temporary file while holding this ledger lock.
                for candidate in self.object_dir.glob(".writing-*"):
                    if candidate.is_file():
                        candidate.unlink()
                _sync_directory(self.object_dir)

    def _write_original(self, session_id: str, raw: bytes, digest: str) -> None:
        _atomic_write(self.object_path(session_id), self.object_cipher.encrypt(raw), replace=False)
        self.read_original(session_id, len(raw), digest)

    def _insert(
        self,
        conn: psycopg.Connection[dict[str, Any]],
        session_id: str,
        capture_id: str,
        raw: bytes,
        digest: str,
    ) -> None:
        data = json.loads(raw)
        provenance = {
            name: data[name]
            for name in (
                "schema_version",
                "generator_version",
                "started_at",
                "unit",
                "calibration",
                "sides",
            )
        }
        if data["capture_id"] != capture_id or data["synthetic"] is not True:
            raise StorageIntegrityError("Original capture metadata failed manifest verification")
        self._write_original(session_id, raw, digest)
        conn.execute(
            """
            INSERT INTO public.insole_sessions
            (session_id, capture_id, source_sha256, source_size, provenance)
            VALUES (%s, %s, %s, %s, %s)
            """,
            (session_id, capture_id, digest, len(raw), Jsonb(provenance)),
        )

    def create(self, capture_id: str, raw: bytes) -> tuple[str, bool]:
        if _uuid_text(capture_id) != capture_id or not 0 < len(raw) <= MAX_ORIGINAL_BYTES:
            raise StorageIntegrityError("Original violates storage invariants")
        digest = _digest(raw)
        with self.ledger.locked() as state:
            self._check_quarantine()
            with self.connect() as conn:
                self._check_binding(conn)
                self._capture_lock(conn, capture_id)
                if state.contains_capture(capture_id):
                    raise StorageConflict("capture_deleted")
                match = conn.execute(
                    "SELECT session_id, source_sha256 FROM public.insole_sessions WHERE capture_id = %s",
                    (capture_id,),
                ).fetchone()
                if match:
                    if match["source_sha256"] != digest:
                        raise StorageConflict("capture_conflict")
                    self.read_original(str(match["session_id"]), len(raw), digest)
                    return str(match["session_id"]), False
                session_id = str(uuid4())
                self._insert(conn, session_id, capture_id, raw, digest)
                return session_id, True

    def get(self, session_id: str) -> tuple[bytes, str] | None:
        session_id = _uuid_text(session_id)
        if session_id is None:
            return None
        with self.ledger.locked() as state:
            self._check_quarantine()
            if state.entry_for_session(session_id):
                return None
            with self.connect() as conn:
                self._check_binding(conn)
                row = conn.execute(
                    """
                    SELECT source_sha256, source_size FROM public.insole_sessions
                    WHERE session_id = %s
                    """,
                    (session_id,),
                ).fetchone()
                if row is None:
                    return None
                digest = row["source_sha256"]
                return self.read_original(session_id, row["source_size"], digest), digest

    def _insert_wearable(
        self,
        conn: psycopg.Connection[dict[str, Any]],
        import_id: str,
        capture_id: str,
        source_format: str,
        raw: bytes,
        digest: str,
        normalized: dict[str, Any],
    ) -> None:
        self._mark_wearable_binding(conn)
        self._write_original(import_id, raw, digest)
        conn.execute(
            """
            INSERT INTO public.wearable_imports
            (import_id, capture_id, source_format, source_sha256, source_size, normalized)
            VALUES (%s, %s, %s, %s, %s, %s)
            """,
            (import_id, capture_id, source_format, digest, len(raw), Jsonb(normalized)),
        )

    def create_wearable(
        self, source_format: str, raw: bytes, normalized: dict[str, Any]
    ) -> tuple[str, bool]:
        if not 0 < len(raw) <= MAX_ORIGINAL_BYTES:
            raise StorageIntegrityError("Original violates storage invariants")
        validate_wearable_manifest(source_format, normalized)
        digest = _digest(raw)
        capture_id = wearable_capture_id(source_format, digest)
        with self.ledger.locked() as state:
            self._check_quarantine()
            with self.connect() as conn:
                self._check_binding(conn)
                self._capture_lock(conn, capture_id)
                if state.contains_capture(capture_id, "wearable"):
                    raise StorageConflict("capture_deleted")
                match = conn.execute(
                    """
                    SELECT import_id, source_sha256, source_format
                    FROM public.wearable_imports WHERE capture_id = %s
                    """,
                    (capture_id,),
                ).fetchone()
                if match:
                    if match["source_sha256"] != digest or match["source_format"] != source_format:
                        raise StorageConflict("capture_conflict")
                    self.read_original(str(match["import_id"]), len(raw), digest)
                    return str(match["import_id"]), False
                import_id = str(uuid4())
                self._insert_wearable(
                    conn, import_id, capture_id, source_format, raw, digest, normalized
                )
                return import_id, True

    def get_wearable(self, import_id: str) -> dict[str, Any] | None:
        import_id = _uuid_text(import_id)
        if import_id is None:
            return None
        with self.ledger.locked() as state:
            self._check_quarantine()
            if state.entry_for_session(import_id, "wearable"):
                return None
            with self.connect() as conn:
                self._check_binding(conn)
                row = conn.execute(
                    """
                    SELECT source_format, source_sha256, source_size, normalized
                    FROM public.wearable_imports WHERE import_id = %s
                    """,
                    (import_id,),
                ).fetchone()
                if row is None:
                    return None
                self.read_original(import_id, row["source_size"], row["source_sha256"])
                validate_wearable_manifest(row["source_format"], row["normalized"])
                return {**row["normalized"], "id": import_id, "source_sha256": row["source_sha256"]}

    def list_wearables(self) -> list[dict[str, Any]]:
        with self.ledger.locked() as state:
            self._check_quarantine()
            with self.connect() as conn:
                self._check_binding(conn)
                manifests = conn.execute(
                    """
                    SELECT import_id, octet_length(normalized::text) AS size
                    FROM public.wearable_imports ORDER BY import_id LIMIT 129
                    """
                ).fetchall()
                if len(manifests) > 128:
                    raise ValueError("The timeline supports up to 128 stored wearable imports")
                visible = [
                    row
                    for row in manifests
                    if not state.entry_for_session(str(row["import_id"]), "wearable")
                ]
                if sum(row["size"] for row in visible) > MAX_TIMELINE_MANIFEST_BYTES:
                    raise ValueError("The timeline exceeds the total normalized data limit")
                rows = conn.execute(
                    """
                    SELECT import_id, source_format, normalized
                    FROM public.wearable_imports WHERE import_id = ANY(%s) ORDER BY import_id
                    """,
                    ([row["import_id"] for row in visible],),
                ).fetchall()
            imports = []
            for row in rows:
                validate_wearable_manifest(row["source_format"], row["normalized"])
                imports.append({**row["normalized"], "id": str(row["import_id"])})
            return imports

    def list_insole_starts(self) -> tuple[list[dict[str, str]], bool]:
        with self.ledger.locked() as state:
            self._check_quarantine()
            with self.connect() as conn:
                self._check_binding(conn)
                rows = conn.execute(
                    """
                    SELECT session_id, provenance ->> 'started_at' AS started_at
                    FROM public.insole_sessions ORDER BY session_id LIMIT 129
                    """
                ).fetchall()
            items = [
                {"id": str(row["session_id"]), "started_at": row["started_at"]}
                for row in rows[:128]
                if not state.entry_for_session(str(row["session_id"]))
            ]
            return items, len(rows) > 128

    def delete_wearable(self, import_id: str) -> int:
        return self._delete_resource(import_id, "wearable")

    def delete(self, session_id: str) -> int:
        return self._delete_resource(session_id, "insole")

    def _delete_resource(self, session_id: str, kind: ResourceKind) -> int:
        session_id = _uuid_text(session_id)
        if session_id is None:
            return 404
        marked = False
        with self.ledger.locked() as state:
            self._check_quarantine()
            try:
                with self.connect() as conn:
                    self._check_binding(conn)
                    entry = state.entry_for_session(session_id, kind)
                    if entry is None:
                        table, id_column = _MANIFESTS[kind]
                        capture_column = sql.Identifier(
                            "ledger_id" if kind == "record" else "capture_id"
                        )
                        row = conn.execute(
                            sql.SQL("SELECT {} AS capture_id FROM {} WHERE {} = %s").format(
                                capture_column, table, id_column
                            ),
                            (session_id,),
                        ).fetchone()
                        if row is None:
                            return 404
                        capture_id = str(row["capture_id"])
                        self._capture_lock(conn, capture_id)
                        self.ledger.append(state, session_id, capture_id, kind)
                    else:
                        self._capture_lock(conn, entry["capture_id"])
                    marked = True
                    self._purge_original(conn, session_id, kind)
                    _sync_directory(self.object_dir)
                return 204
            except (OSError, psycopg.Error):
                if marked:
                    return 202
                raise
