"""Backup, restore drill, retention, research prune and reset (STORAGE-12, RESEARCH-16 backup).

Acceptance (docs/architecture/LOCAL_STORAGE.md 6.1 to 6.3, 9.1 M1, M3, M4, M5, L5, L8, L10 and
RESEARCH_LAYER.md 3.5 and 8):

* the stream format rejects truncation, reordering, appending, bit flips and manifest edits,
  and ``pg_restore`` is never started for such a file;
* a backup of a migrated health store and of a research store (with AI summaries) restores into
  an empty database with equal row counts, a passing key check and decryptable originals;
* row counts come from the dump's own snapshot;
* the reset lists cover every table of ``health`` exactly once, truncate without CASCADE, keep
  the send record with titles blanked, and run as the migrator;
* research rows past retention are deleted only by the research migrator;
* 0009 (EXT-01): the reset scopes stay closed under foreign keys with the new ``medicines`` and
  ``journal`` scopes and the plan revisions in ``profile``; each clears on its own; a restore
  drill brings the sealed medicine and journal columns back byte for byte;
* end to end through Docker Compose on a throwaway profile and project: ``start`` (with the L5
  check), ``backup``, ``verify``, ``status``, ``restore --drill``, ``reset``; no secret and no
  stored value in any output.

Tests without the ``postgres`` mark need nothing. The others need ``pytest --postgres`` with the
harness's own container (Docker mode), because ``pg_dump`` and ``pg_restore`` run inside it.
Synthetic data only.
"""

from __future__ import annotations

import hmac
import io
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import psycopg
import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.types.json import Jsonb

from api.askme import ledger as askme_ledger
from api.localdb import maintenance, migrate
from api.localdb.config import derive_key
from api.localdb.identity import make_key_check

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[2]
MIGRATIONS = REPO_ROOT / "src" / "api" / "localdb" / "migrations"
RESEARCH_MIGRATIONS = REPO_ROOT / "src" / "api" / "research" / "migrations"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))  # `scripts` is a namespace package of the checkout

STORE_KEY = bytes(range(50, 82))
BACKUP_KEY = bytes(range(100, 132))
CANARY = "synthetic-canary-m7q2"
T0 = datetime(2026, 12, 1, 14, 30, tzinfo=UTC)
RESEARCH_ROLES = ("phi_research_migrator", "phi_research_job", "phi_research_ui")
postgres = pytest.mark.postgres


# --------------------------------------------------------------------------- stream format


def encrypt(plaintext: bytes, *, chunk_size: int = 64, key: bytes = BACKUP_KEY) -> bytes:
    sink = io.BytesIO()
    encryptor = maintenance.StreamEncryptor(key, sink, chunk_size=chunk_size)
    for start in range(0, len(plaintext), 37):  # writes that do not line up with chunks
        encryptor.write(plaintext[start : start + 37])
    digest, size = encryptor.finish()
    data = sink.getvalue()
    assert size == len(data) and digest == maintenance.hashlib.sha256(data).hexdigest()
    return data


def decrypt(data: bytes, key: bytes = BACKUP_KEY) -> bytes:
    return b"".join(maintenance.decrypt_chunks(key, io.BytesIO(data)))


@pytest.mark.parametrize("length", [0, 1, 63, 64, 65, 128, 200, 1000])
def test_stream_round_trip(length):
    plaintext = os.urandom(length)
    data = encrypt(plaintext)
    assert decrypt(data) == plaintext
    chunks = max(1, -(-length // 64))
    assert len(data) == maintenance.HEADER_SIZE + length + chunks * maintenance.TAG_SIZE


def sealed_chunks(data: bytes, chunk_size: int = 64) -> tuple[bytes, list[bytes]]:
    header, body = data[: maintenance.HEADER_SIZE], data[maintenance.HEADER_SIZE :]
    size = chunk_size + maintenance.TAG_SIZE
    return header, [body[i : i + size] for i in range(0, len(body), size)]


def tampered_variants(data: bytes) -> dict[str, bytes]:
    header, chunks = sealed_chunks(data)
    assert len(chunks) >= 3
    flipped = bytearray(data)
    flipped[maintenance.HEADER_SIZE + 70] ^= 0x01
    header_flip = bytearray(data)
    header_flip[20] ^= 0x80
    tag_flip = bytearray(data)
    tag_flip[-1] ^= 0x01
    return {
        "drop last chunk": header + b"".join(chunks[:-1]),
        "cut inside a chunk": data[:-5],
        "header only": header,
        "half a header": header[:20],
        "swap chunks": header + chunks[1] + chunks[0] + b"".join(chunks[2:]),
        "repeat a chunk": header + chunks[0] + b"".join(chunks),
        "append bytes": data + b"\x00" * 7,
        "append the final chunk again": data + chunks[-1],
        "flip a body bit": bytes(flipped),
        "flip a header bit": bytes(header_flip),
        "flip a tag bit": bytes(tag_flip),
        "empty": b"",
    }


@pytest.mark.parametrize("variant", list(tampered_variants(encrypt(os.urandom(300)))))
def test_stream_rejects_tampering(variant):
    data = encrypt(os.urandom(300))
    with pytest.raises(maintenance.BackupFormatError):
        decrypt(tampered_variants(data)[variant])


def test_stream_rejects_another_key():
    with pytest.raises(maintenance.BackupFormatError):
        decrypt(encrypt(b"PGDMP synthetic"), key=bytes(32))


# --------------------------------------------------------------------------- files, manifest


def write_backup(root: Path, plaintext: bytes, *, kind="manual", store="health", stamp=T0,
                 chunk_size=64) -> Path:
    name = maintenance.backup_name(kind, store, stamp, 7)
    path = root / name
    path.write_bytes(encrypt(plaintext, chunk_size=chunk_size))
    data = path.read_bytes()
    document = {
        "format": maintenance.MANIFEST_FORMAT, "file": name, "kind": kind, "store": store,
        "database": "phi_test_x", "created_at": "2026-12-01T14:30:00Z", "schema_version": 7,
        "data_class": "test", "instance_id": str(uuid.uuid4()), "tables": {"health.metric": 3},
        "size": len(data), "sha256": maintenance.hashlib.sha256(data).hexdigest(),
        "encryption": {"scheme": "aes-256-gcm-stream/1", "chunk_size": chunk_size},
    }
    maintenance.manifest_path(path).write_text(
        json.dumps(maintenance.seal_manifest(BACKUP_KEY, document)), encoding="utf-8"
    )
    return path


def test_verify_accepts_a_good_file_and_names_parse(tmp_path):
    path = write_backup(tmp_path, b"PGDMP" + os.urandom(500))
    manifest = maintenance.verify_backup(path, BACKUP_KEY)
    assert manifest["tables"] == {"health.metric": 3}
    parsed = maintenance.parse_backup_name(path)
    assert (parsed.kind, parsed.store, parsed.version, parsed.stamp) == ("manual", "health", 7, T0)
    assert path.name == "manual-phi-local-20261201T143000Z-v0007.pgdump.enc"
    (tmp_path / "notes.txt").write_text("not a backup")
    (tmp_path / "phi-local-2026-v1.pgdump.enc").write_text("bad name")
    assert [item.path for item in maintenance.list_backups(tmp_path)] == [path]


@pytest.mark.parametrize(
    "edit",
    ["count", "file", "size", "sha256", "drop mac", "kind", "other key", "not json"],
)
def test_manifest_edits_are_rejected(tmp_path, edit):
    path = write_backup(tmp_path, b"PGDMP" + os.urandom(200))
    manifest_file = maintenance.manifest_path(path)
    document = json.loads(manifest_file.read_text(encoding="utf-8"))
    if edit == "count":
        document["tables"]["health.metric"] = 4
    elif edit == "file":
        document["file"] = "phi-local-20261201T143000Z-v0007.pgdump.enc"
    elif edit == "size":
        document["size"] += 1
    elif edit == "sha256":
        document["sha256"] = "0" * 64
    elif edit == "drop mac":
        del document["mac"]
    elif edit == "kind":
        document["kind"] = "scheduled"
    elif edit == "other key":
        document = maintenance.seal_manifest(bytes(32), document)
    manifest_file.write_text(
        "{not json" if edit == "not json" else json.dumps(document), encoding="utf-8"
    )
    with pytest.raises(maintenance.BackupFormatError):
        maintenance.verify_backup(path, BACKUP_KEY)


def test_a_file_swapped_under_a_manifest_is_rejected(tmp_path):
    first = write_backup(tmp_path, b"PGDMP" + os.urandom(200))
    other = tmp_path / "other"
    other.mkdir()
    second = write_backup(other, b"PGDMP" + os.urandom(200))
    shutil.copyfile(second, first)
    with pytest.raises(maintenance.BackupFormatError, match="does not match its manifest"):
        maintenance.verify_backup(first, BACKUP_KEY)


def test_a_non_dump_is_rejected(tmp_path):
    path = write_backup(tmp_path, b"not a pg_dump archive")
    with pytest.raises(maintenance.BackupFormatError, match="PostgreSQL archive"):
        maintenance.verify_backup(path, BACKUP_KEY)


class FakeProcess:
    def __init__(self) -> None:
        self.stdin = io.BytesIO()
        self.stderr = io.BytesIO()
        self.returncode = 0
        self.received = b""

    def wait(self, timeout=None):
        return 0

    def poll(self):
        return 0

    def kill(self):
        pass


class FakePopen:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.process = FakeProcess()
        self.process.stdin.close = self._capture  # keep the bytes when the caller closes stdin

    def _capture(self):
        self.process.received = self.process.stdin.getvalue()

    def __call__(self, command, **kwargs):
        self.calls.append(list(command))
        return self.process


@pytest.mark.parametrize("variant", ["swap chunks", "drop last chunk", "flip a body bit",
                                     "append bytes"])
def test_pg_restore_receives_nothing_from_a_tampered_file(tmp_path, variant):
    path = write_backup(tmp_path, b"PGDMP" + os.urandom(300))
    path.write_bytes(tampered_variants(path.read_bytes())[variant])
    popen = FakePopen()
    with pytest.raises(maintenance.BackupFormatError):
        maintenance.restore_backup(path, BACKUP_KEY, exec_prefix=("x",), database="phi_test_x",
                                   popen=popen)
    assert popen.calls == []


def test_pg_restore_receives_the_plaintext_after_verification(tmp_path):
    plaintext = b"PGDMP" + os.urandom(1000)
    path = write_backup(tmp_path, plaintext)
    popen = FakePopen()
    maintenance.restore_backup(path, BACKUP_KEY, exec_prefix=("docker", "exec", "-i", "c"),
                               database="phi_test_x", popen=popen)
    assert popen.process.received == plaintext
    command = popen.calls[0]
    assert command[:5] == ["docker", "exec", "-i", "c", "pg_restore"]
    assert "--single-transaction" in command and "--exit-on-error" in command


# --------------------------------------------------------------------------- retention, paths


def test_retention_keeps_seven_daily_and_four_weekly_and_ignores_other_kinds(tmp_path):
    now = datetime(2026, 12, 11, 13, 0, tzinfo=UTC)
    files = []
    for days in range(60):
        for store in ("health", "research"):
            stamp = now - timedelta(days=days)
            files.append(maintenance.BackupFile(
                tmp_path / maintenance.backup_name("scheduled", store, stamp, 7),
                "scheduled", store, stamp, 7))
    extra_stamp = now - timedelta(days=1, hours=2)  # a second backup on one day
    files.append(maintenance.BackupFile(tmp_path / "x", "scheduled", "health", extra_stamp, 7))
    for kind in ("manual", "pre-migration", "reset"):
        stamp = now - timedelta(days=400)
        files.append(maintenance.BackupFile(tmp_path / kind, kind, "health", stamp, 7))
    keep, delete = maintenance.retention_plan(files)
    for store in ("health", "research"):
        kept = sorted((f.stamp for f in keep if f.store == store), reverse=True)
        assert len(kept) == 11
        assert kept[:7] == [now - timedelta(days=d) for d in range(7)]
        weeks = {stamp.isocalendar()[:2] for stamp in kept[7:]}
        assert len(weeks) == 4
    assert all(f.kind == "scheduled" for f in keep + delete)
    assert any(f.stamp == extra_stamp for f in delete)
    assert len(keep) + len(delete) == 121


def test_retention_always_keeps_the_newest():
    stamp = T0 - timedelta(days=3000)
    only = maintenance.BackupFile(Path("a"), "scheduled", "health", stamp, 1)
    assert maintenance.retention_plan([only], daily=0, weekly=0) == ([only], [])


def test_delete_backups_removes_the_manifest_too(tmp_path):
    write_backup(tmp_path, b"PGDMP" + b"x" * 10, kind="reset")
    assert maintenance.delete_backups(maintenance.list_backups(tmp_path)) == (1, 0)
    assert list(tmp_path.iterdir()) == []


def test_backup_root_is_refused_in_the_checkout_or_cloud_sync(tmp_path, monkeypatch):
    with pytest.raises(maintenance.MaintenanceError, match="outside the checkout"):
        maintenance.check_backup_root(REPO_ROOT / "backups", REPO_ROOT, create=True)
    with pytest.raises(maintenance.MaintenanceError, match="cloud-sync"):
        maintenance.check_backup_root(tmp_path / "OneDrive" / "b", REPO_ROOT, create=True)
    monkeypatch.setenv("OneDrive", str(tmp_path / "sync"))
    (tmp_path / "sync").mkdir()
    with pytest.raises(maintenance.MaintenanceError, match="cloud-sync"):
        maintenance.check_backup_root(tmp_path / "sync" / "b", REPO_ROOT, create=True)
    with pytest.raises(maintenance.MaintenanceError, match="does not exist"):
        maintenance.check_backup_root(tmp_path / "missing", REPO_ROOT)
    created = maintenance.check_backup_root(tmp_path / "backups", REPO_ROOT, create=True)
    assert created.is_dir()


def test_pinned_images_match_the_compose_file():
    from scripts import local_storage

    text = (REPO_ROOT / "compose.local-health.yaml").read_text(encoding="utf-8")
    images = re.findall(r"^\s+image:\s*(\S+)\s*$", text, re.MULTILINE)
    assert sorted(images) == sorted(local_storage.EXPECTED_IMAGES.values())


def test_reset_scopes_are_disjoint():
    tables = [t for scope in maintenance.RESET_SCOPES.values() for t in scope]
    tables += list(maintenance.RESET_KEPT)
    assert len(tables) == len(set(tables))


# --------------------------------------------------------------------------- database fixtures


def give_to(server, name: str, owner: str) -> None:
    with server.connect(autocommit=True) as conn:
        conn.execute(sql.SQL("ALTER DATABASE {} OWNER TO {}").format(
            sql.Identifier(name), sql.Identifier(owner)))


@pytest.fixture(scope="module")
def health_template(postgres_server, postgres_roles) -> Iterator[str]:
    def init(database) -> None:
        give_to(postgres_server, database.name, postgres_roles.migrator)
        target = make_conninfo(database.conninfo, user=postgres_roles.migrator,
                               password=postgres_roles.passwords[postgres_roles.migrator])
        with psycopg.connect(target, autocommit=True, connect_timeout=10) as conn:
            out = io.StringIO()
            code = migrate.apply(
                conn, MIGRATIONS, expect_class="test",
                initialize=migrate.InitializeIdentity(
                    "test", lambda instance: make_key_check(STORE_KEY, instance)),
                out=out)
        assert code == migrate.EXIT_OK, out.getvalue()

    name = postgres_server.create_template(init)
    yield name
    postgres_server.drop_database(name)


@dataclass
class Db:
    name: str
    conninfo: str = field(repr=False)
    passwords: dict = field(repr=False)

    def connect(self, role: str | None = None, **kwargs):
        kwargs.setdefault("autocommit", True)
        target = self.conninfo if role is None else make_conninfo(
            self.conninfo, user=role, password=self.passwords[role])
        return psycopg.connect(target, connect_timeout=10, **kwargs)


def need_container(server) -> None:
    if server.container_id is None:
        pytest.skip("pg_dump and pg_restore run inside the harness's own container")


@pytest.fixture
def health_db(postgres_server, postgres_roles, health_template) -> Iterator[Db]:
    need_container(postgres_server)
    database = postgres_server.create_database(template=health_template)
    give_to(postgres_server, database.name, postgres_roles.migrator)
    yield Db(database.name, database.conninfo, dict(postgres_roles.passwords))
    postgres_server.drop_database(database.name)


@pytest.fixture
def empty_db(postgres_server, postgres_roles) -> Iterator[Db]:
    database = postgres_server.create_database()
    give_to(postgres_server, database.name, postgres_roles.migrator)
    yield Db(database.name, database.conninfo, dict(postgres_roles.passwords))
    postgres_server.drop_database(database.name)


@pytest.fixture
def research_passwords(postgres_server, postgres_roles) -> dict:
    """The research roles with fresh passwords (cluster-wide, so set on every use)."""
    passwords = {role: secrets.token_urlsafe(24) for role in RESEARCH_ROLES}
    with postgres_server.connect(autocommit=True) as conn:
        for role, password in passwords.items():
            exists = conn.execute("SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = %s)",
                                  (role,)).fetchone()[0]
            conn.execute(sql.SQL(
                "{} ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS "
                "PASSWORD {}").format(sql.SQL("ALTER" if exists else "CREATE"),
                                      sql.Identifier(role), sql.Literal(password)))
    return passwords


def new_research_db(server, passwords: dict, *, migrate_it: bool) -> Db:
    database = server.create_database()
    give_to(server, database.name, RESEARCH_ROLES[0])
    db = Db(database.name, database.conninfo, passwords)
    if migrate_it:
        with db.connect(RESEARCH_ROLES[0]) as conn:
            out = io.StringIO()
            code = migrate.apply(conn, RESEARCH_MIGRATIONS, schema="research",
                                 expect_class="test",
                                 initialize=migrate.InitializeIdentity("test"), out=out)
        assert code == migrate.EXIT_OK, out.getvalue()
    return db


@pytest.fixture
def research_db(postgres_server, research_passwords) -> Iterator[Db]:
    need_container(postgres_server)
    db = new_research_db(postgres_server, research_passwords, migrate_it=True)
    yield db
    postgres_server.drop_database(db.name)


def docker_prefix(server) -> tuple[str, ...]:
    return (server.docker_cli or "docker", "exec", "-i", server.container_id)


# --------------------------------------------------------------------------- synthetic data


def seal(root_key: bytes, purpose: str, data: bytes, associated: bytes) -> bytes:
    nonce = os.urandom(12)
    return nonce + AESGCM(derive_key(root_key, purpose)).encrypt(nonce, data, associated)


def seed_health(conn, root_key: bytes = STORE_KEY) -> None:
    """One upload with an archived original, one document, one send. Synthetic only."""
    batch = conn.execute(
        "INSERT INTO health.upload_batch (provider_id, route, received_at, received, stored,"
        " projected, unprojected) VALUES (1, 'detail', %s, 1, 1, 0, 1) RETURNING batch_id",
        (T0,)).fetchone()[0]
    payload = json.dumps({"name": f"Synthetic ECG {CANARY}"}).encode()
    content_key = hmac.digest(derive_key(root_key, maintenance.ARCHIVE_IDENTITY), payload, "sha256")
    conn.execute(
        "INSERT INTO health.apple_archive_record (start_at, batch_id, start_offset_min, section,"
        " content_key, payload_enc) VALUES (%s, %s, 0, 'ecg', %s, %s)",
        (T0, batch, content_key, seal(root_key, maintenance.ARCHIVE_ENCRYPTION, payload,
                                      content_key)))
    document_id = uuid.uuid4()
    content = b"%PDF-1.4 synthetic " + CANARY.encode()
    conn.execute(
        "INSERT INTO health.clinical_document (document_id, byte_size, category, title, filename,"
        " media_type, content_key) VALUES (%s, %s, 'lab', %s, 'synthetic.pdf',"
        " 'application/pdf', %s)",
        (document_id, len(content), f"Synthetic panel {CANARY}",
         hmac.digest(derive_key(root_key, maintenance.CLINICAL_IDENTITY), content, "sha256")))
    conn.execute(
        "INSERT INTO health.clinical_document_content (document_id, content_enc) VALUES (%s, %s)",
        (document_id, seal(root_key, maintenance.CLINICAL_CONTENT, content,
                           f"content:{document_id.hex}".encode())))
    egress_id = uuid.uuid4()
    conn.execute(
        "INSERT INTO health.egress_log (egress_id, started_at, document_id, page_count, pages,"
        " document_title, model, provider_policy) VALUES (%s, %s, %s, 1, '{1}', %s,"
        " 'synthetic/model', %s)",
        (egress_id, T0, document_id, f"Synthetic panel {CANARY}", Jsonb({"zdr": True})))
    conn.execute(
        "INSERT INTO health.egress_completion (egress_id, requests, status) VALUES (%s, 1,"
        " 'completed')", (egress_id,))


def seed_research(conn) -> None:
    conn.execute(
        "INSERT INTO research.source (source_id, host, terms_url, attribution,"
        " rights_reviewed_on) VALUES ('pubmed', 'eutils.ncbi.nlm.nih.gov',"
        " 'https://example.org/terms', 'Synthetic attribution', DATE '2026-12-11')")
    item_id = uuid.uuid4()
    conn.execute(
        "INSERT INTO research.item (item_id, canonical_key, source_id, kind, pmid, title,"
        " rights_class, record_revision, content_sha256, first_seen_at, last_seen_at)"
        " VALUES (%s, 'pmid:31000001', 'pubmed', 'article', 31000001, 'Synthetic title',"
        " 'abstract_only', 'v1', %s, %s, %s)", (item_id, os.urandom(32), T0, T0))
    conn.execute(
        "INSERT INTO research.ai_summary (item_id, content_sha256, model, prompt_version, state,"
        " plain_summary, basis, cost_usd) VALUES (%s, %s, 'synthetic/model', 'summary_v1',"
        " 'passed', 'A synthetic summary.', 'abstract', 0.0001)", (item_id, os.urandom(32)))
    conn.execute(
        "INSERT INTO research.model_request (at, feature, model, includes_owner_question,"
        " outcome) VALUES (%s, 'summary', 'synthetic/model', false, 'ok')", (T0,))


def counts(conn, store: str) -> dict[str, int]:
    return maintenance.table_counts(conn, store)


# --------------------------------------------------------------------------- backup and restore


@postgres
def test_health_backup_restores_with_equal_counts_and_a_passing_key_check(
    postgres_server, health_db, empty_db, tmp_path
):
    with health_db.connect("phi_migrator") as conn:
        seed_health(conn)
        before = counts(conn, "health")
    source = maintenance.DumpSource(
        "health", health_db.name,
        lambda: health_db.connect("phi_migrator", autocommit=False), docker_prefix(postgres_server))
    result = maintenance.backup_database(source, backup_key=BACKUP_KEY, root=tmp_path,
                                         kind="manual", stamp=T0)
    assert result.manifest["tables"] == before
    assert result.manifest["tables"]["health.workout_detail"] == 0  # 0007 tables are counted
    assert {"health.model_draft", "health.calendar_event", "health.workout_preference",
            "health.egress_completion"} <= set(before)
    raw = result.path.read_bytes() + result.path.with_name(
        result.path.name.replace(".pgdump.enc", ".manifest.json")).read_bytes()
    assert CANARY.encode() not in raw and b"Synthetic panel" not in raw
    newest = max(migration.version for migration in migrate.load_migrations(migrate.MIGRATIONS_DIR))
    assert maintenance.verify_backup(result.path, BACKUP_KEY)["schema_version"] == newest

    maintenance.restore_backup(result.path, BACKUP_KEY, exec_prefix=docker_prefix(postgres_server),
                               database=empty_db.name)
    with empty_db.connect("phi_migrator") as conn:
        lines = maintenance.check_restored(conn, result.manifest, root_key=STORE_KEY,
                                           migrations_dir=MIGRATIONS)
    assert "key check: passed" in lines
    assert any("archived record: one decrypted" in line for line in lines)
    assert any("document: one decrypted" in line for line in lines)
    with empty_db.connect("phi_app") as conn:
        assert migrate.verify(conn, MIGRATIONS, expect_class="test") == migrate.EXIT_OK
        assert not conn.execute("SELECT has_table_privilege('health.egress_log', 'UPDATE')"
                                ).fetchone()[0]


@postgres
def test_counts_come_from_the_dump_snapshot(postgres_server, health_db, empty_db, tmp_path):
    with health_db.connect("phi_migrator") as conn:
        seed_health(conn)
        before = counts(conn, "health")
    real_popen = subprocess.Popen

    def popen_after_a_write(command, **kwargs):
        # Runs after the snapshot was exported and counted, before pg_dump starts.
        with health_db.connect("phi_migrator") as writer:
            writer.execute("INSERT INTO health.metric (name) VALUES ('synthetic_late_metric')")
        return real_popen(command, **kwargs)

    source = maintenance.DumpSource(
        "health", health_db.name,
        lambda: health_db.connect("phi_migrator", autocommit=False), docker_prefix(postgres_server))
    result = maintenance.backup_database(source, backup_key=BACKUP_KEY, root=tmp_path,
                                         kind="manual", stamp=T0, popen=popen_after_a_write)
    assert result.manifest["tables"] == before
    maintenance.restore_backup(result.path, BACKUP_KEY, exec_prefix=docker_prefix(postgres_server),
                               database=empty_db.name)
    with empty_db.connect("phi_migrator") as conn:
        maintenance.check_restored(conn, result.manifest, root_key=STORE_KEY,
                                   migrations_dir=MIGRATIONS)
        assert conn.execute("SELECT count(*) FROM health.metric WHERE name ="
                            " 'synthetic_late_metric'").fetchone()[0] == 0


@postgres
def test_wrong_store_key_fails_the_drill_check(postgres_server, health_db, empty_db, tmp_path):
    with health_db.connect("phi_migrator") as conn:
        seed_health(conn)
    source = maintenance.DumpSource(
        "health", health_db.name,
        lambda: health_db.connect("phi_migrator", autocommit=False), docker_prefix(postgres_server))
    result = maintenance.backup_database(source, backup_key=BACKUP_KEY, root=tmp_path,
                                         kind="manual", stamp=T0)
    maintenance.restore_backup(result.path, BACKUP_KEY, exec_prefix=docker_prefix(postgres_server),
                               database=empty_db.name)
    with empty_db.connect("phi_migrator") as conn, pytest.raises(
        maintenance.MaintenanceError, match="key_mismatch"
    ):
        maintenance.check_restored(conn, result.manifest, root_key=bytes(32),
                                   migrations_dir=MIGRATIONS)


@postgres
def test_a_tampered_backup_leaves_the_target_untouched(postgres_server, health_db, empty_db,
                                                       tmp_path):
    source = maintenance.DumpSource(
        "health", health_db.name,
        lambda: health_db.connect("phi_migrator", autocommit=False), docker_prefix(postgres_server))
    result = maintenance.backup_database(source, backup_key=BACKUP_KEY, root=tmp_path,
                                         kind="manual", stamp=T0, chunk_size=4096)
    data = bytearray(result.path.read_bytes())
    data[len(data) // 2] ^= 0x01
    result.path.write_bytes(bytes(data))
    with pytest.raises(maintenance.BackupFormatError):
        maintenance.restore_backup(result.path, BACKUP_KEY,
                                   exec_prefix=docker_prefix(postgres_server),
                                   database=empty_db.name)
    with empty_db.connect() as conn:
        assert conn.execute("SELECT to_regnamespace('health') IS NULL").fetchone()[0]


@postgres
def test_backup_refuses_a_database_without_identity(postgres_server, empty_db, tmp_path):
    need_container(postgres_server)
    source = maintenance.DumpSource(
        "health", empty_db.name,
        lambda: empty_db.connect("phi_migrator", autocommit=False), docker_prefix(postgres_server))
    with pytest.raises(maintenance.MaintenanceError):
        maintenance.backup_database(source, backup_key=BACKUP_KEY, root=tmp_path, kind="manual",
                                    stamp=T0)
    assert list(tmp_path.iterdir()) == []


@postgres
def test_research_backup_keeps_ai_summaries(postgres_server, research_db, research_passwords,
                                             tmp_path):
    with research_db.connect(RESEARCH_ROLES[0]) as conn:
        seed_research(conn)
        before = counts(conn, "research")
    assert before["research.ai_summary"] == 1 and before["research.model_request"] == 1
    source = maintenance.DumpSource(
        "research", research_db.name,
        lambda: research_db.connect(RESEARCH_ROLES[0], autocommit=False),
        docker_prefix(postgres_server))
    result = maintenance.backup_database(source, backup_key=BACKUP_KEY, root=tmp_path,
                                         kind="scheduled", stamp=T0)
    assert result.path.name.startswith("phi-research-20261201T143000Z-v")
    target = new_research_db(postgres_server, research_passwords, migrate_it=False)
    try:
        maintenance.restore_backup(result.path, BACKUP_KEY,
                                   exec_prefix=docker_prefix(postgres_server),
                                   database=target.name)
        with target.connect(RESEARCH_ROLES[0]) as conn:
            lines = maintenance.check_restored(conn, result.manifest)
        assert any("all equal" in line for line in lines)
        with target.connect("phi_research_job") as conn:
            assert conn.execute("SELECT count(*) FROM research.ai_summary").fetchone()[0] == 1
    finally:
        postgres_server.drop_database(target.name)


# --------------------------------------------------------------------------- research prune


@postgres
def test_research_prune_deletes_old_rows_as_the_migrator_only(research_db):
    now = datetime(2026, 12, 11, tzinfo=UTC)
    old, recent = now - timedelta(days=800), now - timedelta(days=10)
    with research_db.connect(RESEARCH_ROLES[0]) as conn:
        for at in (old, recent):
            conn.execute("INSERT INTO research.model_request (at, feature, model,"
                         " includes_owner_question, outcome) VALUES (%s, 'summary', 'm', false,"
                         " 'ok')", (at,))
        old_run = conn.execute("INSERT INTO research.fetch_run (started_at, finished_at, outcome)"
                               " VALUES (%s, %s, 'done') RETURNING run_id",
                               (old, old + timedelta(minutes=5))).fetchone()[0]
        conn.execute("INSERT INTO research.fetch_run (started_at) VALUES (%s)", (old,))  # open
        conn.execute("INSERT INTO research.fetch_run (started_at, finished_at, outcome)"
                     " VALUES (%s, %s, 'done')", (recent, recent))
        conn.execute(
            "INSERT INTO research.index_run (fetch_run_id, build, mode, embedding_model,"
            " embedding_revision, dimensions, chunking_version, started_at, finished_at, outcome)"
            " VALUES (%s, 'public_literature__x__v1', 'full', 'synthetic/model', 'r1', 8, 'c1',"
            " %s, %s, 'done')", (old_run, old, old))
        for at in (now - timedelta(days=91), recent):
            conn.execute("INSERT INTO research.outbound_request (run_id, at, host, path) VALUES"
                         " (%s, %s, 'api.crossref.org', '/works')", (old_run, at))
        expected = {"model_request": 1, "index_run": 1, "outbound_request": 1, "fetch_run": 1}
        assert maintenance.prune_research(conn, now=now) == expected
        assert maintenance.prune_research(conn, now=now) == expected  # dry run changed nothing
        assert maintenance.prune_research(conn, now=now, apply=True) == expected
        assert set(maintenance.prune_research(conn, now=now).values()) == {0}
        assert conn.execute("SELECT count(*) FROM research.fetch_run").fetchone()[0] == 2
        assert conn.execute("SELECT run_id FROM research.outbound_request").fetchall() == [(None,)]
    for role in RESEARCH_ROLES[1:]:
        with research_db.connect(role) as conn:
            for table in ("model_request", "fetch_run", "index_run"):
                assert not conn.execute("SELECT has_table_privilege(%s, 'DELETE')",
                                        (f"research.{table}",)).fetchone()[0], (role, table)
            with pytest.raises(maintenance.MaintenanceError, match="must connect as"):
                maintenance.prune_research(conn, now=now, apply=True)


# --------------------------------------------------------------------------- reset


@postgres
def test_reset_lists_cover_every_health_table_once(health_db):
    with health_db.connect("phi_migrator") as conn:
        tables = set(maintenance.store_tables(conn, "health"))
    listed = [t for scope in maintenance.RESET_SCOPES.values() for t in scope]
    listed += list(maintenance.RESET_KEPT)
    assert sorted(listed) == sorted(tables)


@postgres
def test_reset_clears_each_scope_without_cascade_and_keeps_the_send_record(health_db):
    with health_db.connect("phi_migrator") as conn:
        seed_health(conn)
        maintenance.check_identity_present(conn, "test")
        with pytest.raises(maintenance.MaintenanceError):
            maintenance.check_identity_present(conn, "real")
        before = counts(conn, "health")
        assert maintenance.clear_scopes(conn, {"apple"}) == 0
        after = counts(conn, "health")
        for table in maintenance.RESET_SCOPES["apple"]:
            assert after[f"health.{table}"] == 0
        assert after["health.clinical_document"] == before["health.clinical_document"] == 1
        assert conn.execute("SELECT count(document_title) FROM health.egress_log"
                            ).fetchone()[0] == 1
        assert maintenance.clear_scopes(conn, {"clinical", "profile"}) == 1
        after = counts(conn, "health")
        assert maintenance.remaining_rows(conn, set(maintenance.RESET_SCOPES)) == 0
        assert after["health.egress_log"] == after["health.egress_completion"] == 1
        assert conn.execute("SELECT document_title FROM health.egress_log").fetchone() == (None,)
        assert after["health.local_store_identity"] == 1
        assert after["health.schema_migrations"] == before["health.schema_migrations"]
        assert after["health.provider"] == before["health.provider"]
        batch = conn.execute(
            "INSERT INTO health.upload_batch (provider_id, route, received_at, received, stored,"
            " projected, unprojected) VALUES (1, 'daily', %s, 0, 0, 0, 0) RETURNING batch_id",
            (T0,)).fetchone()[0]
        assert batch == 1  # RESTART IDENTITY
        maintenance.vacuum_scopes(conn, {"apple"})


@postgres
def test_reset_sees_application_sessions_as_the_migrator(health_db):
    with health_db.connect("phi_migrator") as conn:
        assert maintenance.application_sessions(conn) == 0
        with health_db.connect("phi_app"):
            assert maintenance.application_sessions(conn) == 1


@postgres
def test_the_application_role_cannot_reset(health_db):
    with health_db.connect("phi_app") as conn, pytest.raises(maintenance.MaintenanceError,
                                                             match="SQLSTATE 42501"):
        maintenance.clear_scopes(conn, {"apple"})


# --------------------------------------------------------------------------- 0009 (EXT-01)

MEDICINE_PURPOSE = b"pg medicine v1"  # HEALTH_RECORD_EXTENSIONS.md 3.2 (KEY_PURPOSES: EXT-11)
JOURNAL_PURPOSE = b"pg journal v1"  # 5.1 (KEY_PURPOSES: EXT-13)


def seal_raw(purpose: bytes, data: bytes, associated: bytes) -> bytes:
    nonce = os.urandom(12)
    key = hmac.digest(STORE_KEY, purpose, "sha256")
    return nonce + AESGCM(key).encrypt(nonce, data, associated)


def open_raw(purpose: bytes, sealed: bytes, associated: bytes) -> bytes:
    key = hmac.digest(STORE_KEY, purpose, "sha256")
    return AESGCM(key).decrypt(sealed[:12], sealed[12:], associated)


def seed_extensions(conn) -> dict[str, uuid.UUID]:
    """A medicine with two doses, a journal note and a saved plan revision. Synthetic only."""
    medicine, entry = uuid.uuid4(), uuid.uuid4()
    entry_text = json.dumps({"name": f"Example medicine A {CANARY}", "amount_text": "1 tablet",
                             "schedule_text": "as entered", "notes": ""}).encode()
    conn.execute(
        "INSERT INTO health.medicine (medicine_id, revision, start_date, kind, form, entry_enc)"
        " VALUES (%s, 1, DATE '2026-01-01', 'medicine', 'tablet', %s)",
        (medicine, seal_raw(MEDICINE_PURPOSE, entry_text,
                            medicine.bytes + b"entry" + (1).to_bytes(4, "big"))))
    for day in (1, 2):
        dose = uuid.uuid4()
        conn.execute(
            "INSERT INTO health.medicine_dose (dose_id, medicine_id, taken_on, dose_enc)"
            " VALUES (%s, %s, %s, %s)",
            (dose, medicine, datetime(2026, 1, day).date(),
             seal_raw(MEDICINE_PURPOSE, json.dumps({"note": CANARY}).encode(),
                      dose.bytes + b"dose")))
    conn.execute(
        "INSERT INTO health.journal_entry (entry_id, entry_date, revision, entry_enc)"
        " VALUES (%s, DATE '2026-01-03', 1, %s)",
        (entry, seal_raw(JOURNAL_PURPOSE, json.dumps({"text": f"Synthetic note {CANARY}"}).encode(),
                         entry.bytes + b"journal" + (1).to_bytes(4, "big"))))
    if conn.execute("SELECT count(*) FROM health.owner_profile").fetchone()[0] == 0:
        conn.execute("INSERT INTO health.owner_profile (display_name) VALUES ('Synthetic Owner')")
    with conn.transaction():
        revision = conn.execute(
            "INSERT INTO health.training_plan_revision (saved_at, cleared) VALUES (%s, false)"
            " RETURNING revision_id", (T0,)).fetchone()[0]
        for weekday in ("mon", "tue", "wed", "thu", "fri", "sat", "sun"):
            conn.execute(
                "INSERT INTO health.training_plan_revision_day (revision_id, weekday, session_type)"
                " VALUES (%s, %s, 'rest')", (revision, weekday))
    return {"medicine": medicine, "entry": entry}


@postgres
def test_reset_scopes_are_closed_under_foreign_keys(health_db):
    """L10: no scope's TRUNCATE can be refused by, or leave behind, a row of another scope."""
    scope_of = {table: scope for scope, tables in maintenance.RESET_SCOPES.items()
                for table in tables}
    with health_db.connect("phi_migrator") as conn:
        links = conn.execute(
            "SELECT c.conrelid::regclass::text, c.confrelid::regclass::text FROM pg_constraint c"
            " JOIN pg_namespace n ON n.oid = c.connamespace"
            " WHERE n.nspname = 'health' AND c.contype = 'f'"
        ).fetchall()
    assert links
    for child, parent in links:
        child, parent = child.removeprefix("health."), parent.removeprefix("health.")
        if parent in maintenance.RESET_KEPT:
            continue  # never truncated, so it cannot refuse or outlive a scope's rows
        if child in maintenance.RESET_DERIVED.get(scope_of[parent], ()):
            continue  # 0013: derived Ask me index rows are truncated with their source scope
        assert scope_of.get(child) == scope_of[parent], (child, parent)
    assert maintenance.RESET_SCOPES["medicines"] == ("medicine", "medicine_dose")
    assert maintenance.RESET_SCOPES["journal"] == ("journal_entry",)
    assert {"training_plan_revision", "training_plan_revision_day"} <= set(
        maintenance.RESET_SCOPES["profile"])
    assert set(maintenance.RESET_LABELS) == set(maintenance.RESET_SCOPES)
    assert maintenance.RESET_LABELS["medicines"] == "Medicines and supplements you entered"
    assert maintenance.RESET_LABELS["journal"] == "Journal notes"


@postgres
def test_reset_clears_medicines_journal_and_plan_revisions_by_scope(health_db):
    def rows(conn) -> dict[str, int]:
        found = counts(conn, "health")
        return {table: found[f"health.{table}"] for table in (
            "medicine", "medicine_dose", "journal_entry", "training_plan_revision",
            "training_plan_revision_day", "owner_profile", "clinical_document")}

    with health_db.connect("phi_migrator") as conn:
        seed_health(conn)
        seed_extensions(conn)
        assert rows(conn) == {"medicine": 1, "medicine_dose": 2, "journal_entry": 1,
                              "training_plan_revision": 1, "training_plan_revision_day": 7,
                              "owner_profile": 1, "clinical_document": 1}
        assert [size.rows for size in maintenance.reset_inventory(conn, {"medicines", "journal"})
                ] == [3, 1]
        assert maintenance.clear_scopes(conn, {"medicines"}) == 0
        assert rows(conn) == {"medicine": 0, "medicine_dose": 0, "journal_entry": 1,
                              "training_plan_revision": 1, "training_plan_revision_day": 7,
                              "owner_profile": 1, "clinical_document": 1}
        assert maintenance.clear_scopes(conn, {"journal"}) == 0
        assert rows(conn)["journal_entry"] == 0
        assert maintenance.clear_scopes(conn, {"profile"}) == 0
        assert rows(conn) == {"medicine": 0, "medicine_dose": 0, "journal_entry": 0,
                              "training_plan_revision": 0, "training_plan_revision_day": 0,
                              "owner_profile": 0, "clinical_document": 1}
        assert maintenance.remaining_rows(conn, {"medicines", "journal", "profile"}) == 0
        # RESTART IDENTITY: the next revision starts again at 1.
        seed_extensions(conn)
        assert conn.execute("SELECT revision_id FROM health.training_plan_revision"
                            ).fetchall() == [(1,)]


@postgres
def test_backup_drill_restores_medicines_journal_and_plan_revisions(
    postgres_server, health_db, empty_db, tmp_path
):
    """Restore drill on synthetic data: the sealed columns come back byte for byte and open."""
    with health_db.connect("phi_migrator") as conn:
        seed_health(conn)
        ids = seed_extensions(conn)
        before = counts(conn, "health")
        sealed = conn.execute(
            "SELECT m.entry_enc, j.entry_enc FROM health.medicine m, health.journal_entry j"
        ).fetchone()
    source = maintenance.DumpSource(
        "health", health_db.name,
        lambda: health_db.connect("phi_migrator", autocommit=False), docker_prefix(postgres_server))
    result = maintenance.backup_database(source, backup_key=BACKUP_KEY, root=tmp_path,
                                         kind="manual", stamp=T0)
    for table, count in (("medicine", 1), ("medicine_dose", 2), ("journal_entry", 1),
                         ("training_plan_revision", 1), ("training_plan_revision_day", 7)):
        assert result.manifest["tables"][f"health.{table}"] == count, table
    raw = result.path.read_bytes() + maintenance.manifest_path(result.path).read_bytes()
    assert CANARY.encode() not in raw and b"Example medicine" not in raw

    maintenance.restore_backup(result.path, BACKUP_KEY, exec_prefix=docker_prefix(postgres_server),
                               database=empty_db.name)
    with empty_db.connect("phi_migrator") as conn:
        lines = maintenance.check_restored(conn, result.manifest, root_key=STORE_KEY,
                                           migrations_dir=MIGRATIONS)
        assert "key check: passed" in lines
        assert counts(conn, "health") == before
        restored = conn.execute(
            "SELECT m.entry_enc, j.entry_enc FROM health.medicine m, health.journal_entry j"
        ).fetchone()
        assert restored == sealed
        medicine = json.loads(open_raw(MEDICINE_PURPOSE, restored[0], ids["medicine"].bytes
                                       + b"entry" + (1).to_bytes(4, "big")))
        note = json.loads(open_raw(JOURNAL_PURPOSE, restored[1], ids["entry"].bytes + b"journal"
                                   + (1).to_bytes(4, "big")))
        assert CANARY in medicine["name"] and CANARY in note["text"]
    # Grants and the revision check survive the restore.
    with empty_db.connect("phi_app") as conn:
        assert migrate.verify(conn, MIGRATIONS, expect_class="test") == migrate.EXIT_OK
        assert not conn.execute(
            "SELECT has_table_privilege('health.training_plan_revision', 'DELETE')").fetchone()[0]
        with pytest.raises(psycopg.Error) as excinfo:
            conn.execute("INSERT INTO health.training_plan_revision (saved_at, cleared)"
                         " VALUES (now(), false)")
        assert excinfo.value.diag.constraint_name == "training_plan_revision_complete"


# --------------------------------------------------------------------------- 0013 Ask me ledger
# ASKME-01 (ASK_ME.md 7.5, 7.6, C10, C13; CONTAINER_PLATFORM 7.5 M-5). Synthetic conversations:
# the sealed columns hold random bytes. The ledger directory stands in for the askme-ledger volume.


def seed_conversations(conn, count: int, *, turns: int = 2) -> list[uuid.UUID]:
    ids = []
    for _ in range(count):
        conversation = uuid.uuid4()
        conn.execute(
            "INSERT INTO health.askme_conversation (conversation_id, revision, turn_count,"
            " conversation_enc) VALUES (%s, 1, %s, %s)", (conversation, turns, os.urandom(60)))
        for ordinal in range(1, turns + 1):
            conn.execute(
                "INSERT INTO health.askme_turn (turn_id, conversation_id, ordinal, pending,"
                " seal_revision, turn_enc) VALUES (%s, %s, %s, false, 2, %s)",
                (uuid.uuid4(), conversation, ordinal, os.urandom(80)))
        ids.append(conversation)
    conn.execute(
        "INSERT INTO health.ai_share_log (share_id, feature, step, model, provider_policy,"
        " field_classes, item_count, question_chars, turn) VALUES (%s, 'askme', 'answer',"
        " 'synthetic/model', 'zdr', '{lab_result}', 3, 40, 1)", (uuid.uuid4(),))
    return ids


def conversations(db) -> set[uuid.UUID]:
    with db.connect("phi_migrator") as conn:
        return {row[0] for row in conn.execute(
            "SELECT conversation_id FROM health.askme_conversation")}


def set_door(db, *, open_: bool) -> None:
    """CONTAINER_PLATFORM 7.3: close the door (REVOKE CONNECT) before, open it after."""
    statement = ("GRANT CONNECT ON DATABASE {} TO phi_app" if open_
                 else "REVOKE CONNECT ON DATABASE {} FROM PUBLIC, phi_app")
    with db.connect("phi_migrator") as conn:
        conn.execute(sql.SQL(statement).format(sql.Identifier(db.name)))


def askme_source(db, server) -> maintenance.DumpSource:
    return maintenance.DumpSource(
        "health", db.name, lambda: db.connect("phi_migrator", autocommit=False),
        docker_prefix(server))


def askme_restore(db, book, **kwargs) -> maintenance.AskMeRestore:
    return maintenance.AskMeRestore(connect=lambda: db.connect("phi_migrator"),
                                    root_keys=(STORE_KEY,), live=book.path, **kwargs)


@pytest.fixture
def book(tmp_path) -> askme_ledger.AskMeLedger:
    volume = tmp_path / "askme-ledger"
    volume.mkdir()
    return askme_ledger.AskMeLedger.from_environment(
        STORE_KEY, {askme_ledger.ENV_DIR: str(volume)})


@postgres
def test_askme_backup_carries_the_ledger_copy_inside_the_manifest_mac(
    postgres_server, health_db, tmp_path, book
):
    with health_db.connect("phi_app") as conn:
        ids = seed_conversations(conn, 2)
        book.record_delete(ids[0])
        conn.execute("DELETE FROM health.askme_conversation WHERE conversation_id = %s",
                     (ids[0],))
    root = tmp_path / "backups"
    root.mkdir()
    result = maintenance.backup_database(
        askme_source(health_db, postgres_server), backup_key=BACKUP_KEY, root=root,
        kind="manual", stamp=T0,
        askme_ledger_snapshot=lambda: askme_ledger.snapshot(book.path, [STORE_KEY]))
    facts = result.manifest["askme_ledger"]
    assert (facts["count"], facts["head_mac"], facts["key_generation"]) == (
        1, book.read().head_mac.hex(), book.generation)
    manifest = maintenance.verify_backup(result.path, BACKUP_KEY)
    copy = maintenance.askme_ledger_copy(manifest, BACKUP_KEY, [STORE_KEY])
    assert copy.status == "ok" and copy.entries == book.read().entries
    raw = maintenance.manifest_path(result.path).read_bytes()
    assert str(ids[0]).encode() not in raw  # the copy is sealed with backup-key
    assert maintenance.askme_ledger_copy({**manifest, "file": "other.pgdump.enc"}, BACKUP_KEY,
                                         [STORE_KEY]).status == "damaged"  # bound to its set
    assert maintenance.askme_ledger_copy(manifest, BACKUP_KEY, [bytes(32)]).status == (
        "key_unknown")
    # (count, head MAC, key generation) sit inside the manifest's own MAC.
    for key, value in (("head_mac", "0" * 64), ("count", 0), ("key_generation", "0" * 16)):
        document = json.loads(raw)
        document["askme_ledger"][key] = value
        maintenance.manifest_path(result.path).write_text(json.dumps(document))
        with pytest.raises(maintenance.BackupFormatError, match="failed authentication"):
            maintenance.verify_backup(result.path, BACKUP_KEY)
    maintenance.manifest_path(result.path).write_bytes(raw)
    assert maintenance.verify_backup(result.path, BACKUP_KEY)["askme_ledger"]["count"] == 1


@postgres
def test_askme_backup_refuses_a_ledger_it_cannot_read(postgres_server, health_db, tmp_path):
    root = tmp_path / "backups"
    root.mkdir()
    for path, missing_ok in ((tmp_path / "not-mounted" / "ledger", True),
                             (tmp_path / "ledger", False)):
        with pytest.raises(maintenance.LedgerRefusal) as refused:
            maintenance.backup_database(
                askme_source(health_db, postgres_server), backup_key=BACKUP_KEY, root=root,
                kind="manual", stamp=T0,
                askme_ledger_snapshot=lambda p=path, m=missing_ok: askme_ledger.snapshot(
                    p, [STORE_KEY], missing_ok=m))
        assert refused.value.code == "ledger_unreadable"
        assert list(root.iterdir()) == []  # no file and no manifest with a count of 0
    with pytest.raises(ValueError):
        maintenance.backup_database(
            maintenance.DumpSource("research", "phi_research", lambda: None, ("x",)),
            backup_key=BACKUP_KEY, root=root, kind="manual", stamp=T0,
            askme_ledger_snapshot=lambda: None)


@postgres
def test_askme_restore_applies_the_ledger_as_the_migrator_before_phi_app_returns(
    postgres_server, health_db, empty_db, tmp_path, book
):
    book.ensure()
    with health_db.connect("phi_app") as conn:
        ids = seed_conversations(conn, 4)
    result = maintenance.backup_database(
        askme_source(health_db, postgres_server), backup_key=BACKUP_KEY, root=tmp_path,
        kind="manual", stamp=T0,
        askme_ledger_snapshot=lambda: askme_ledger.snapshot(book.path, [STORE_KEY]))
    assert result.manifest["askme_ledger"]["count"] == 0
    with health_db.connect("phi_app") as conn:  # deleted after the set was taken
        for conversation in ids[1:3]:
            book.record_delete(conversation)
            conn.execute("DELETE FROM health.askme_conversation WHERE conversation_id = %s",
                         (conversation,))

    set_door(empty_db, open_=False)
    expected = maintenance.restore_backup(
        result.path, BACKUP_KEY, exec_prefix=docker_prefix(postgres_server),
        database=empty_db.name, askme=askme_restore(empty_db, book))
    applied = expected["askme_ledger_applied"]
    assert applied == {"applied": True, "delete_all": False, "reason": "ledger_applied",
                       "conversations_deleted": 2, "turns_deleted": 4, "staged": 2,
                       "skipped_sets": 0}
    with pytest.raises(psycopg.OperationalError):
        empty_db.connect("phi_app")  # still locked out until the re-grant
    with empty_db.connect("phi_migrator") as conn:
        lines = maintenance.check_restored(conn, expected, root_key=STORE_KEY,
                                           migrations_dir=MIGRATIONS)
        assert any("all equal" in line for line in lines)
    set_door(empty_db, open_=True)
    assert conversations(empty_db) == {ids[0], ids[3]}
    with empty_db.connect("phi_app") as conn:
        assert conn.execute("SELECT count(*) FROM health.askme_turn").fetchone()[0] == 4
        assert conn.execute("SELECT count(*) FROM health.ai_share_log").fetchone()[0] == 1
        # The dashboard's re-seed at start: read the staged chain, fold it in, delete the rows.
        staged = [askme_ledger.StagedRow(*row) for row in conn.execute(
            "SELECT ordinal, entry, mac, key_generation FROM health.askme_ledger_staging")]
        assert book.reseed(staged) == "unchanged"  # the live chain already holds it
        assert conn.execute("DELETE FROM health.askme_ledger_staging").rowcount == 2


@postgres
def test_askme_reset_then_restore_of_an_older_set_finds_no_conversations(
    postgres_server, health_db, empty_db, tmp_path, book
):
    """N2 (AM22): ALL <time> is written before the reset, so an older set cannot bring the
    conversations back; a failed append refuses the reset."""
    book.ensure()
    with health_db.connect("phi_app") as conn:
        ids = seed_conversations(conn, 3)
    result = maintenance.backup_database(
        askme_source(health_db, postgres_server), backup_key=BACKUP_KEY, root=tmp_path,
        kind="scheduled", stamp=T0,
        askme_ledger_snapshot=lambda: askme_ledger.snapshot(book.path, [STORE_KEY]))

    def fails(_scopes):
        raise askme_ledger.LedgerError("ledger_unreadable")

    with health_db.connect("phi_migrator") as conn:
        with pytest.raises(maintenance.LedgerRefusal):
            maintenance.clear_scopes(conn, {"askme"}, record_reset=fails)
        assert len(conversations(health_db)) == 3
        maintenance.clear_scopes(conn, {"askme"}, record_reset=book.record_reset)
    assert conversations(health_db) == set()
    assert [entry.target for entry in book.read().entries] == [None]

    set_door(empty_db, open_=False)
    expected = maintenance.restore_backup(
        result.path, BACKUP_KEY, exec_prefix=docker_prefix(postgres_server),
        database=empty_db.name, askme=askme_restore(empty_db, book))
    assert expected["askme_ledger_applied"]["conversations_deleted"] == 3
    assert not expected["askme_ledger_applied"]["delete_all"]
    with empty_db.connect("phi_migrator") as conn:
        maintenance.check_restored(conn, expected, root_key=STORE_KEY,
                                   migrations_dir=MIGRATIONS)
        assert conn.execute("SELECT count(*) FROM health.askme_turn").fetchone()[0] == 0
    set_door(empty_db, open_=True)
    assert conversations(empty_db) == set() and ids


@postgres
def test_askme_an_unverifiable_or_short_ledger_deletes_every_restored_conversation(
    postgres_server, health_db, empty_db, tmp_path, book
):
    with health_db.connect("phi_app") as conn:
        seed_conversations(conn, 3)
    book.record_delete(uuid.uuid4())  # a conversation deleted earlier
    result = maintenance.backup_database(
        askme_source(health_db, postgres_server), backup_key=BACKUP_KEY, root=tmp_path,
        kind="manual", stamp=T0,
        askme_ledger_snapshot=lambda: askme_ledger.snapshot(book.path, [STORE_KEY]))

    # A set whose manifest promises more entries than its copy holds (truncated copy).
    set_door(health_db, open_=False)
    short = {**result.manifest,
             "askme_ledger": {**result.manifest["askme_ledger"], "count": 5}}
    applied = maintenance.apply_askme_ledger(short, BACKUP_KEY, askme_restore(health_db, book))
    assert (applied.delete_all, applied.reason, applied.conversations_deleted) == (
        True, "restored_copy_unverifiable", 3)
    assert conversations(health_db) == set()

    # A live ledger that no longer verifies.
    lines = book.path.read_text("ascii").split("\n")
    lines[1] = lines[1][:-1] + ("0" if lines[1][-1] != "0" else "1")
    book.path.write_text("\n".join(lines), "ascii")
    set_door(empty_db, open_=False)
    expected = maintenance.restore_backup(
        result.path, BACKUP_KEY, exec_prefix=docker_prefix(postgres_server),
        database=empty_db.name, askme=askme_restore(empty_db, book))
    assert expected["askme_ledger_applied"]["reason"] == "live_unverifiable"
    assert expected["askme_ledger_applied"]["conversations_deleted"] == 3
    with empty_db.connect("phi_migrator") as conn:
        maintenance.check_restored(conn, expected, root_key=STORE_KEY,
                                   migrations_dir=MIGRATIONS)
        last = conn.execute("SELECT entry FROM health.askme_ledger_staging ORDER BY ordinal"
                            " DESC LIMIT 1").fetchone()[0]
    assert last.endswith(" ALL")  # a later restore of another older set removes them too
    assert conversations(empty_db) == set()
    assert maintenance.ASKME_REMOVED_TEXT.startswith("Saved Ask me conversations")


@postgres
def test_askme_restore_keeps_the_deletions_of_both_forks(
    postgres_server, health_db, tmp_path, book
):
    """M-5: live and another set share a prefix and then diverge; both forks' deletions apply,
    and the live chain stays a prefix of the staged chain."""
    with health_db.connect("phi_app") as conn:
        ids = seed_conversations(conn, 4)
    book.record_delete(uuid.uuid4())  # common prefix
    result = maintenance.backup_database(
        askme_source(health_db, postgres_server), backup_key=BACKUP_KEY, root=tmp_path,
        kind="manual", stamp=T0,
        askme_ledger_snapshot=lambda: askme_ledger.snapshot(book.path, [STORE_KEY]))
    fork_dir = tmp_path / "fork"
    fork_dir.mkdir()
    shutil.copyfile(book.path, fork_dir / askme_ledger.FILE_NAME)
    fork = askme_ledger.AskMeLedger(fork_dir / askme_ledger.FILE_NAME, STORE_KEY)
    book.record_delete(ids[0])  # live fork
    fork.record_delete(ids[1])  # the other timeline, as carried by another backup set
    other_snapshot = askme_ledger.snapshot(fork.path, [STORE_KEY])
    other = askme_ledger.check_copy(other_snapshot.data, keys=askme_ledger.keyring(STORE_KEY),
                                    **other_snapshot.manifest_fields())
    assert other.status == "ok"

    set_door(health_db, open_=False)
    applied = maintenance.apply_askme_ledger(
        result.manifest, BACKUP_KEY, askme_restore(health_db, book, others=(other,),
                                                   skipped_sets=1))
    assert (applied.delete_all, applied.conversations_deleted, applied.skipped_sets) == (
        False, 2, 1)
    assert conversations(health_db) == {ids[2], ids[3]}
    with health_db.connect("phi_migrator") as conn:
        staged = [row[0] for row in conn.execute(
            "SELECT entry FROM health.askme_ledger_staging ORDER BY ordinal")]
    live = [entry.text for entry in book.read().entries]
    assert staged[:len(live)] == live and len(staged) == 3
    assert staged[-1].endswith(str(ids[1]))


@postgres
def test_askme_the_ledger_is_never_applied_while_phi_app_can_connect(health_db, book,
                                                                     postgres_server):
    with health_db.connect("phi_app") as conn:
        ids = seed_conversations(conn, 2)
    book.record_delete(ids[0])
    plan = askme_ledger.plan_restore(
        live=askme_ledger.read(book.path, askme_ledger.keyring(STORE_KEY)),
        restored=askme_ledger.Reading("absent"))
    with health_db.connect("phi_migrator") as conn:
        with pytest.raises(maintenance.LedgerRefusal) as refused:
            maintenance.apply_askme_plan(conn, plan, root_key=STORE_KEY)  # door open
        assert refused.value.code == "askme_door_open"
    assert conversations(health_db) == set(ids)  # nothing changed
    set_door(health_db, open_=False)
    with pytest.raises(psycopg.OperationalError):
        health_db.connect("phi_app")
    with health_db.connect("phi_migrator") as conn:
        applied = maintenance.apply_askme_plan(conn, plan, root_key=STORE_KEY)
    assert applied.applied and applied.conversations_deleted == 1
    set_door(health_db, open_=True)
    with health_db.connect("phi_app") as conn:
        assert conn.execute("SELECT conversation_id FROM health.askme_conversation"
                            ).fetchall() == [(ids[1],)]


@postgres
def test_askme_a_session_left_open_also_keeps_the_ledger_out(health_db, book):
    with health_db.connect("phi_app") as conn:
        ids = seed_conversations(conn, 2)
    book.record_delete(ids[0])
    plan = askme_ledger.plan_restore(
        live=askme_ledger.read(book.path, askme_ledger.keyring(STORE_KEY)),
        restored=askme_ledger.Reading("absent"))
    with health_db.connect("phi_app") as lingering:
        set_door(health_db, open_=False)  # CONNECT revoked, but a session is still there
        with health_db.connect("phi_migrator") as conn, pytest.raises(
            maintenance.LedgerRefusal
        ) as refused:
            maintenance.apply_askme_plan(conn, plan, root_key=STORE_KEY)
        assert refused.value.code == "askme_door_open"
        assert lingering.execute("SELECT 1").fetchone() == (1,)
    assert conversations(health_db) == set(ids)  # nothing changed
    with health_db.connect("phi_migrator") as conn:
        assert maintenance.apply_askme_plan(conn, plan, root_key=STORE_KEY).applied
    assert conversations(health_db) == {ids[1]}


@postgres
def test_askme_a_set_older_than_0013_has_nothing_to_apply(empty_db, book):
    with empty_db.connect("phi_migrator") as conn:
        out = io.StringIO()
        assert migrate.apply(
            conn, MIGRATIONS, expect_class="test", target=12, no_backup=True, out=out,
            initialize=migrate.InitializeIdentity(
                "test", lambda instance: make_key_check(STORE_KEY, instance))) == 0
    set_door(empty_db, open_=False)
    plan = askme_ledger.plan_restore(live=askme_ledger.Reading("missing"),
                                     restored=askme_ledger.Reading("absent"),
                                     live_must_exist=False)
    with empty_db.connect("phi_migrator") as conn:
        applied = maintenance.apply_askme_plan(conn, plan, root_key=STORE_KEY)
    assert not applied.applied and applied.reason == "no_askme_tables"


# --------------------------------------------------------------------------- end to end (Compose)


def free_port() -> int:
    for _ in range(200):
        port = secrets.randbelow(20000) + 20000
        with socket.socket() as probe:
            try:
                probe.bind(("127.0.0.1", port))
            except OSError:
                continue
        return port
    raise RuntimeError("no free port")


def run_cli(capsys, *argv) -> tuple[int, str]:
    from scripts import local_storage

    code = local_storage.main([str(a) for a in argv])
    captured = capsys.readouterr()
    return code, captured.out + captured.err


def leftovers(docker: str, project: str) -> list[str]:
    label = f"label=com.docker.compose.project={project}"
    found = []
    for command in (["ps", "-aq", "--filter", label], ["volume", "ls", "-q", "--filter", label]):
        result = subprocess.run([docker, *command], capture_output=True, text=True, check=False)
        found += result.stdout.split()
    return found


def compose_diagnostics(docker: str, env_file: Path, project: str) -> str:
    """`docker compose ps` and the qdrant log, so a failed start explains itself in CI."""
    base = [docker, "compose", "--env-file", str(env_file), "-p", project, "-f",
            str(REPO_ROOT / "compose.local-health.yaml")]
    parts = []
    for args in (["ps", "--all"], ["logs", "--no-color", "--tail", "100", "qdrant"]):
        try:
            result = subprocess.run([*base, *args], capture_output=True, text=True,
                                    check=False, timeout=60)
            parts.append(f"$ docker compose {' '.join(args)} (exit {result.returncode})\n"
                         f"{result.stdout}{result.stderr}")
        except (OSError, subprocess.TimeoutExpired) as error:
            parts.append(f"$ docker compose {' '.join(args)} failed: {error}")
    return "\n".join(parts)


@postgres
def test_end_to_end_through_compose(tmp_path, capsys, monkeypatch):
    """init, start (L5), migrate, backup with research, verify, status, drill, reset."""
    from scripts import local_storage, research_storage

    docker = shutil.which("docker")
    if docker is None:
        pytest.fail("the end-to-end test needs the Docker CLI")
    tag = secrets.token_hex(3)
    project, scratch = f"phi-test-maint-{tag}", f"phi-test-maint-{tag}-restore"
    home, research_home = tmp_path / "profile", tmp_path / "research"
    home.mkdir()
    (home / "store-key").write_bytes(os.urandom(32))
    receiver_port = free_port()
    (home / "profile.json").write_text(json.dumps({"bind": "127.0.0.1", "port": receiver_port}))
    pg_port, qdrant_port, scratch_port = free_port(), free_port(), free_port()
    outputs = []

    def cli(*argv) -> int:
        code, text = run_cli(capsys, "--home", home, *argv)
        outputs.append(text)
        return code

    env_file = home / "storage" / "compose.env"
    try:
        assert cli("init", "--pg-port", pg_port, "--qdrant-port", qdrant_port) == 0
        settings_file = home / "storage" / "storage.json"
        settings = json.loads(settings_file.read_text())
        settings["data_class"] = "test"
        settings_file.write_text(json.dumps(settings))
        # The retired stack targets Docker Desktop, which mounts file secrets from a Windows
        # path as root-owned 0777. On Linux, Compose bind-mounts them with the host owner and
        # mode, so the unprivileged Qdrant (uid 1000) cannot read init's 0600 keys unless the
        # host user is uid 1000 (the GitHub runner is 1001): `cat` fails in start-qdrant.sh and
        # the container never turns healthy. Make the two Qdrant keys world-readable; the
        # 0700 secrets directory still keeps other host users out.
        for name in ("qdrant-api-key", "qdrant-read-key"):
            (home / "storage" / "secrets" / name).chmod(0o644)
        assert cli("start", "--project", project, "--wait-seconds", 30) == 0, (
            outputs[-1] + "\n" + compose_diagnostics(docker, env_file, project))
        assert migrate.main(["apply", "--home", str(home), "--initialize-class", "test",
                             "--store-key-file", str(home / "store-key")],
                            out=io.StringIO(), err=io.StringIO()) == 0
        migrator = (home / "storage" / "secrets" / "migrator-password").read_text()
        conninfo = make_conninfo(host="127.0.0.1", port=pg_port, dbname="phi_local",
                                 user="phi_migrator", password=migrator)
        with psycopg.connect(conninfo, autocommit=True) as conn:
            seed_health(conn, (home / "store-key").read_bytes())

        container = subprocess.run(
            [docker, "ps", "-q", "--filter", f"label=com.docker.compose.project={project}",
             "--filter", "label=com.docker.compose.service=postgres"],
            capture_output=True, text=True, check=True).stdout.split()[0]
        assert research_storage.main(["init", "--home", str(research_home), "--profile",
                                      str(home), "--container", container]) == 0
        url_file = research_home / "secrets" / "research-migrator-url"
        assert migrate.main(["apply", "--schema", "research", "--database-url-file",
                             str(url_file), "--initialize-class", "test", "--expect-class",
                             "test"], out=io.StringIO(), err=io.StringIO()) == 0
        with psycopg.connect(url_file.read_text().strip(), autocommit=True) as conn:
            seed_research(conn)

        assert cli("backup", "--project", project, "--research-home", research_home) == 0
        assert "phi-research-" in outputs[-1] and "phi-local-" in outputs[-1]
        assert cli("verify") == 0
        assert outputs[-1].count("verified (") == 2
        assert cli("status") in (0, 2), outputs[-1]
        assert "key check passed" in outputs[-1]
        assert cli("restore", "--drill", "--project", project, "--scratch-project", scratch,
                   "--port", scratch_port) == 0, outputs[-1]
        assert "Restore drill passed." in outputs[-1]
        assert outputs[-1].count("row counts:") == 2 and "key check: passed" in outputs[-1]
        assert leftovers(docker, scratch) == []

        monkeypatch.setattr(local_storage, "_listening", lambda address, port: False)
        assert cli("reset", "--project", project) == 0
        assert "Would be removed from the database:" in outputs[-1]
        assert "permanently" not in outputs[-1].lower()
        assert cli("reset", "--project", project, "--apply", "--confirm", "wrong") == 1
        assert cli("reset", "--project", project, "--only", "clinical", "--apply", "--confirm",
                   local_storage.PHRASE) == 0, outputs[-1]
        assert "blanked 1 document titles" in outputs[-1]
        with psycopg.connect(conninfo, autocommit=True) as conn:
            assert conn.execute("SELECT count(*), count(document_title) FROM health.egress_log"
                                ).fetchone() == (1, 0)
            assert conn.execute("SELECT count(*) FROM health.clinical_document").fetchone()[0] == 0
            assert conn.execute("SELECT count(*) FROM health.apple_archive_record"
                                ).fetchone()[0] == 1
        root = home / "backups"
        assert any(item.kind == "reset" for item in maintenance.list_backups(root))
        assert cli("reset", "--purge-backups", "--apply", "--confirm",
                   local_storage.PHRASE) == 0
        assert not any(item.kind == "reset" for item in maintenance.list_backups(root))
        assert cli("backup", "--project", project, "--kind", "scheduled", "--research-home",
                   research_home) == 0
        assert "Retention:" in outputs[-1] and "Research retention:" in outputs[-1]
        assert cli("retention") == 0

        # L5: a container that does not match the pinned image is stopped (volumes kept).
        monkeypatch.setitem(local_storage.EXPECTED_IMAGES, "qdrant", "qdrant/qdrant:other")
        assert cli("start", "--project", project, "--wait-seconds", 30) == 1
        assert "qdrant does not run the pinned image digest" in outputs[-1]
        running = subprocess.run(
            [docker, "ps", "-q", "--filter", f"label=com.docker.compose.project={project}"],
            capture_output=True, text=True, check=False).stdout.split()
        assert running == []
        volumes = subprocess.run(
            [docker, "volume", "ls", "-q", "--filter",
             f"label=com.docker.compose.project={project}"],
            capture_output=True, text=True, check=False).stdout.split()
        assert len(volumes) == 3

        secrets_seen = [path.read_bytes() for path in (home / "storage" / "secrets").iterdir()]
        secrets_seen += [path.read_bytes() for path in (research_home / "secrets").iterdir()]
        secrets_seen += [(home / "store-key").read_bytes()]
        text = "\n".join(outputs)
        for value in secrets_seen:
            for form in (value.decode("latin-1").strip(), value.hex()):
                if len(form) >= 16:
                    assert form not in text
        assert CANARY not in text
    finally:
        if env_file.is_file():
            subprocess.run([docker, "compose", "--env-file", str(env_file), "-p", project, "-f",
                            str(REPO_ROOT / "compose.local-health.yaml"), "down", "--volumes",
                            "--remove-orphans"], capture_output=True, check=False, timeout=300)
        assert leftovers(docker, project) == []
        assert leftovers(docker, scratch) == []


# --------------------------------------------------------------------------- CONT-07 additions
# Container mode (CONTAINER_PLATFORM 7.1): the ops store and pre-update names, the TCP login's
# private passfile, the set ID and key check in manifests. The set-level tests (dumps over TCP,
# drill, restore into an empty system) are in tests/integration/platform/test_backup_jobs.py.


def test_ops_and_pre_update_names_parse_and_legacy_files_never_match(tmp_path):
    name = maintenance.backup_name("pre-update", "ops", T0, 4)
    assert name == "pre-update-phi-ops-20261201T143000Z-v0004.pgdump.enc"
    parsed = maintenance.parse_backup_name(tmp_path / name)
    assert (parsed.kind, parsed.store, parsed.version) == ("pre-update", "ops", 4)
    for other in ("legacy-profile-20261201T143000Z.zip",
                  "legacy-profile-phi-local-20261201T143000Z-v0001.pgdump.enc",
                  "pre-update-phi-other-20261201T143000Z-v0001.pgdump.enc"):
        assert maintenance.parse_backup_name(tmp_path / other) is None


def test_the_tcp_login_passfile_is_private_and_removed(tmp_path):
    secret = tmp_path / "migrator-password"
    secret.write_text("synthetic:pass\\word\n", encoding="ascii")
    login = maintenance.TcpLogin("postgres", 5432, "phi_migrator", secret, tmp_path)
    assert "synthetic" not in repr(login)
    with maintenance.tcp_environment(login, "phi_local") as env:
        path = Path(env["PGPASSFILE"])
        assert path.parent.parent == tmp_path
        assert path.read_text(encoding="ascii") == (
            "postgres:5432:phi_local:phi_migrator:synthetic\\:pass\\\\word\n")
        if os.name != "nt":
            assert path.stat().st_mode & 0o777 == 0o600
        assert env["PGREQUIREAUTH"] == "scram-sha-256"
        assert all("synthetic" not in value for key, value in env.items() if key != "PGPASSFILE")
    assert not path.exists() and not path.parent.exists()
    with pytest.raises(RuntimeError), maintenance.tcp_environment(login, "phi_local") as env:
        path = Path(env["PGPASSFILE"])
        raise RuntimeError("synthetic")
    assert not path.parent.exists()  # removed on every exit path
    assert maintenance._tcp_arguments(login) == [
        "--host", "postgres", "--port", "5432", "--username", "phi_migrator", "--no-password"]
    for bad in ({"host": "bad host"}, {"port": 0}, {"user": "Robert'); --"}):
        with pytest.raises(ValueError):
            maintenance.TcpLogin(**{"host": "postgres", "port": 5432, "user": "phi_migrator",
                                    "password_file": secret, **bad})
    with pytest.raises(ValueError), maintenance.tcp_environment(login, "phi local"):
        pass
    for content in (b"", b"two\nlines\n", b"\xff\xfe", b"x" * 2000):
        secret.write_bytes(content)
        with pytest.raises(maintenance.MaintenanceError):
            maintenance.read_password_file(secret)


def test_the_manifest_key_check_needs_the_matching_store_key():
    instance = uuid.uuid4()
    manifest = {"instance_id": str(instance),
                "key_check": make_key_check(STORE_KEY, instance).hex()}
    assert maintenance.manifest_key_check(manifest, STORE_KEY) is True
    assert maintenance.manifest_key_check(manifest, BACKUP_KEY) is False
    assert maintenance.manifest_key_check({**manifest, "instance_id": str(uuid.uuid4())},
                                          STORE_KEY) is False
    assert maintenance.manifest_key_check({**manifest, "key_check": "zz"}, STORE_KEY) is False
    assert maintenance.manifest_key_check({"instance_id": str(instance)}, STORE_KEY) is None


@postgres
def test_a_health_manifest_records_the_set_id_and_the_key_check(postgres_server, health_db,
                                                                tmp_path):
    set_id = str(uuid.uuid4())
    result = maintenance.backup_database(
        askme_source(health_db, postgres_server), backup_key=BACKUP_KEY, root=tmp_path,
        kind="pre-update", stamp=T0, set_id=set_id)
    manifest = maintenance.verify_backup(result.path, BACKUP_KEY)
    assert manifest["set_id"] == set_id and result.path.name.startswith("pre-update-phi-local-")
    assert maintenance.manifest_key_check(manifest, STORE_KEY) is True
    with pytest.raises(ValueError):
        maintenance.backup_database(
            askme_source(health_db, postgres_server), backup_key=BACKUP_KEY, root=tmp_path,
            kind="manual", stamp=T0, set_id="not-a-uuid")
