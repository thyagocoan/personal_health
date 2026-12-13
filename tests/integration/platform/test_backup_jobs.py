"""CONT-07 against PostgreSQL: backup sets, the drill on a second server, restore into empty.

CONTAINER_PLATFORM.md 2.5, 7.1 to 7.5 and the CONT-07 row of section 16 (rev. 3 and 4): sets
of the three stores taken over TCP as each store's migrator with a private passfile; the
key envelope (A-M8); the drill against a second, disposable server; restore into an empty
system in the L-8 order (door closed, emptiness re-checked, then secrets; the read-only key and
set checks come first, review H1); test (a)
secret parity after an ``init`` re-run; test (c) and N-2 ledger continuity across sets; the
sharing latch stopped; one-shot acknowledgements and service commands under the ``phi_ops``
row-level security as ``phi_ops_health``; resume after a failure.

``pg_dump`` and ``pg_restore`` run inside the harness containers (``docker exec``), connecting
over TCP to the container's own network address with SCRAM, so the passfile path the module
builds is exercised end to end. The symbolic hosts ``postgres`` and ``pg-drill`` map to the
session server and a second server this module starts and removes. Needs ``pytest --postgres``
in Docker mode. Synthetic data only; the temp directories stand in for the volumes.
"""

from __future__ import annotations

import io
import json
import os
import secrets
import shutil
import subprocess
import sys
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from api.askme import ledger as askme_ledger
from api.localdb import maintenance, migrate
from api.localdb.identity import make_key_check
from api.platform import backup_jobs as bj
from api.platform import ops_store

REPO_ROOT = Path(__file__).resolve().parents[3]
HEALTH_MIGRATIONS = REPO_ROOT / "src" / "api" / "localdb" / "migrations"
RESEARCH_MIGRATIONS = REPO_ROOT / "src" / "api" / "research" / "migrations"
OPS_MIGRATIONS = REPO_ROOT / "src" / "api" / "platform" / "migrations"
UPLOAD_COMMANDS_MIGRATION = any(
    "pause_uploads" in path.read_text(encoding="utf-8")
    and "phi_ops_health" in path.read_text(encoding="utf-8")
    for path in OPS_MIGRATIONS.glob("0*.sql")
    if path.name[:4] > "0004"
)
STORE_KEY = bytes(range(50, 82))
T0 = datetime(2026, 12, 6, 13, 0, tzinfo=UTC)
postgres = pytest.mark.postgres


def need_container(server) -> None:
    if server.container_id is None:
        pytest.skip("pg_dump and pg_restore run inside the harness's own container")


# --------------------------------------------------------------------------- servers and tools


class DockerPopen:
    """Runs ``pg_dump``/``pg_restore`` inside the container of the server a symbolic host names.

    The module wrote the passfile on this side; it is copied into the container (host field
    widened to ``*``) and named by ``PGPASSFILE``. Every call is recorded for the assertions.
    """

    def __init__(self, servers: dict) -> None:
        self.servers = servers
        self.calls: list[SimpleNamespace] = []
        self._ips: dict[str, str] = {}

    def _ip(self, server) -> str:
        if server.container_id not in self._ips:
            done = subprocess.run(
                [
                    server.docker_cli or "docker",
                    "inspect",
                    "-f",
                    "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}",
                    server.container_id,
                ],
                capture_output=True,
                text=True,
                check=True,
                timeout=60,
            )
            self._ips[server.container_id] = done.stdout.strip().split()[0]
        return self._ips[server.container_id]

    def __call__(self, command, **kwargs):
        env = kwargs.pop("env")
        at = command.index("--host")
        host = command[at + 1]
        server = self.servers[host]
        passfile = Path(env["PGPASSFILE"])
        line = passfile.read_text(encoding="ascii")
        self.calls.append(
            SimpleNamespace(
                command=list(command),
                env={k: v for k, v in env.items() if k.startswith("PG")},
                passfile=passfile,
                mode=passfile.stat().st_mode & 0o777,
                line_fields=line.count(":"),
            )
        )
        inside = f"/tmp/phi-test-pgpass-{secrets.token_hex(6)}"
        docker = server.docker_cli or "docker"
        subprocess.run(
            [docker, "exec", "-i", server.container_id, "sh", "-c", f"umask 077 && cat > {inside}"],
            input=("*" + line[line.index(":") :]).encode("ascii"),
            check=True,
            timeout=60,
        )
        args = list(command)
        args[at + 1] = self._ip(server)
        extra = [
            f"{k}={env[k]}"
            for k in (
                "PGREQUIREAUTH",
                "PGSSLMODE",
                "PGGSSENCMODE",
                "PGCONNECT_TIMEOUT",
                "PGAPPNAME",
            )
        ]
        argv = [docker, "exec", "-i", "-e", f"PGPASSFILE={inside}"]
        for item in extra:
            argv += ["-e", item]
        return subprocess.Popen([*argv, server.container_id, *args], **kwargs)


@pytest.fixture(scope="module")
def drill_server(postgres_server) -> Iterator[object]:
    need_container(postgres_server)
    harness = sys.modules[type(postgres_server).__module__]
    server = harness.provision_postgres_server()
    try:
        yield server
    finally:
        server.close()


def give_to(server, name: str, owner: str) -> None:
    with server.connect(autocommit=True) as conn:
        conn.execute(
            sql.SQL("ALTER DATABASE {} OWNER TO {}").format(
                sql.Identifier(name), sql.Identifier(owner)
            )
        )


@pytest.fixture(scope="module")
def health_template(postgres_server, postgres_roles) -> Iterator[str]:
    def init(database) -> None:
        give_to(postgres_server, database.name, "phi_migrator")
        target = make_conninfo(
            database.conninfo,
            user="phi_migrator",
            password=postgres_roles.passwords["phi_migrator"],
        )
        with psycopg.connect(target, autocommit=True, connect_timeout=10) as conn:
            out = io.StringIO()
            code = migrate.apply(
                conn,
                HEALTH_MIGRATIONS,
                expect_class="test",
                out=out,
                initialize=migrate.InitializeIdentity(
                    "test", lambda i: make_key_check(STORE_KEY, i)
                ),
            )
        assert code == migrate.EXIT_OK, out.getvalue()

    name = postgres_server.create_template(init)
    yield name
    postgres_server.drop_database(name)


@dataclass
class Db:
    name: str
    server: object = field(repr=False)
    passwords: dict = field(repr=False)

    def connect(self, role: str, **kwargs):
        kwargs.setdefault("autocommit", True)
        return psycopg.connect(
            make_conninfo(
                self.server.conninfo_for(self.name), user=role, password=self.passwords[role]
            ),
            connect_timeout=10,
            **kwargs,
        )

    def can_connect(self, role: str = "phi_app") -> bool:
        try:
            with self.connect(role):
                return True
        except psycopg.OperationalError:
            return False


@dataclass
class System:
    rt: bj.Runtime
    health: Db
    research: Db
    ops: object
    root: Path
    popen: DockerPopen
    recovery_text: str | None = None

    @property
    def layout(self) -> bj.Layout:
        return self.rt.layout

    def book(self, key: bytes = STORE_KEY) -> askme_ledger.AskMeLedger:
        return askme_ledger.AskMeLedger.from_environment(
            key, {askme_ledger.ENV_DIR: str(self.layout.ledger_dir)}
        )

    def core(self) -> dict[str, bytes]:
        return {p.name: p.read_bytes() for p in self.layout.core.iterdir()}


@pytest.fixture
def systems(postgres_server, ops_cluster, ops_db, health_template, drill_server, tmp_path):
    """Builds stand-in systems: databases on the session server, volumes in ``tmp_path``."""
    need_container(postgres_server)
    ops_cluster.reset()
    created: list[str] = []
    servers = {"postgres": postgres_server, "pg-drill": drill_server}
    popen = DockerPopen(servers)
    passwords = dict(ops_cluster.passwords)
    drill_password = conninfo_to_dict(drill_server.conninfo)["password"]

    def connect(endpoint: bj.Endpoint, autocommit: bool):
        server = servers[endpoint.host]
        return psycopg.connect(
            make_conninfo(
                server.conninfo_for(endpoint.database),
                user=endpoint.user,
                password=maintenance.read_password_file(endpoint.password_file),
            ),
            autocommit=autocommit,
            connect_timeout=10,
            require_auth="scram-sha-256",
        )

    def build(
        label: str,
        *,
        core: dict[str, bytes] | None = None,
        backups: Path | None = None,
        seed: bool = True,
    ) -> System:
        home = tmp_path / label
        secrets_dir = home / "health-secrets"
        secrets_dir.mkdir(parents=True)
        files = {}
        for role in ("phi_migrator", "phi_research_migrator", "phi_ops_migrator"):
            files[role] = secrets_dir / role
            files[role].write_text(passwords[role] + "\n", encoding="ascii")
        (secrets_dir / "drill").write_text(drill_password + "\n", encoding="ascii")
        health = postgres_server.create_database(template=health_template)
        created.append(health.name)
        give_to(postgres_server, health.name, "phi_migrator")
        research = postgres_server.create_database()
        created.append(research.name)
        give_to(postgres_server, research.name, "phi_research_migrator")
        research_db = Db(research.name, postgres_server, passwords)
        with research_db.connect("phi_research_migrator") as conn:
            out = io.StringIO()
            assert (
                migrate.apply(
                    conn,
                    RESEARCH_MIGRATIONS,
                    schema="research",
                    expect_class="test",
                    out=out,
                    initialize=migrate.InitializeIdentity("test"),
                )
                == 0
            ), out.getvalue()
        folders = {}
        for name in (
            "core",
            "receiver",
            "dashboard",
            "recovery",
            "handoff",
            "keyin",
            "ledger",
            "backups",
            "copy",
            "scratch",
            "config-system",
            "config-ui",
        ):
            folders[name] = home / name
            folders[name].mkdir()
        (folders["config-system"] / "system.json").write_text('{"synthetic": true}')
        (folders["config-ui"] / "ui.json").write_text('{"theme": "synthetic"}')
        layout = bj.Layout(
            core=folders["core"],
            receiver=folders["receiver"],
            dashboard=folders["dashboard"],
            recovery=folders["recovery"],
            handoff=folders["handoff"],
            keyin=folders["keyin"],
            ledger_dir=folders["ledger"],
            backups=backups or folders["backups"],
            backup_copy=folders["copy"],
            migration_scratch=folders["scratch"],
            config_system=folders["config-system"],
            config_ui=folders["config-ui"],
            worker_uid=None,
            dashboard_uid=None,
        )
        members = core or {
            "store-key": secrets.token_bytes(32),
            "backup-key": secrets.token_bytes(32),
            "upload-token": secrets.token_urlsafe(24).encode(),
            "server.pem": b"synthetic cert",
            "server-key.pem": b"synthetic key",
            "sync-ca.cer": b"synthetic ca",
        }
        for name, value in members.items():
            (folders["core"] / name).write_bytes(value)
        stores = {
            "health": bj.Endpoint(
                "postgres", 5432, health.name, "phi_migrator", files["phi_migrator"]
            ),
            "research": bj.Endpoint(
                "postgres",
                5432,
                research.name,
                "phi_research_migrator",
                files["phi_research_migrator"],
            ),
            "ops": bj.Endpoint(
                "postgres", 5432, ops_db.name, "phi_ops_migrator", files["phi_ops_migrator"]
            ),
        }
        control = bj.OpsControl(lambda: ops_db.connect("phi_ops_health"))
        rt = bj.Runtime(
            layout=layout,
            stores=stores,
            control=control,
            data_class="test",
            drill=bj.Endpoint("pg-drill", 5432, "postgres", "postgres", secrets_dir / "drill"),
            connect=connect,
            popen=popen,
            clock=lambda: datetime.now(UTC),
            door_wait_seconds=10.0,
            service_wait_seconds=0.0,
        )
        bj.seed_secrets(layout)
        system = System(
            rt, Db(health.name, postgres_server, passwords), research_db, ops_db, home, popen
        )
        if seed:
            with system.research.connect("phi_research_migrator") as conn:
                seed_research(conn)
        return system

    try:
        yield SimpleNamespace(build=build, popen=popen, drill=drill_server)
    finally:
        for name in created:
            postgres_server.drop_database(name)


def seed_research(conn) -> None:
    conn.execute(
        "INSERT INTO research.source (source_id, host, terms_url, attribution,"
        " rights_reviewed_on) VALUES ('pubmed', 'eutils.ncbi.nlm.nih.gov',"
        " 'https://example.org/terms', 'Synthetic attribution', DATE '2026-12-11')"
    )


def seed_conversations(db: Db, count: int) -> list[uuid.UUID]:
    ids = []
    with db.connect("phi_app") as conn:
        for _ in range(count):
            conversation = uuid.uuid4()
            conn.execute(
                "INSERT INTO health.askme_conversation (conversation_id, revision, turn_count,"
                " conversation_enc) VALUES (%s, 1, 1, %s)",
                (conversation, os.urandom(60)),
            )
            conn.execute(
                "INSERT INTO health.askme_turn (turn_id, conversation_id, ordinal, pending,"
                " seal_revision, turn_enc) VALUES (%s, %s, 1, false, 2, %s)",
                (uuid.uuid4(), conversation, os.urandom(80)),
            )
            ids.append(conversation)
    return ids


def delete_conversations(system: System, ids, book=None) -> None:
    book = book or system.book()
    with system.health.connect("phi_app") as conn:
        for conversation in ids:
            book.record_delete(conversation)
            conn.execute(
                "DELETE FROM health.askme_conversation WHERE conversation_id = %s", (conversation,)
            )


def conversations(db: Db) -> set[uuid.UUID]:
    with db.connect("phi_migrator") as conn:
        return {
            row[0] for row in conn.execute("SELECT conversation_id FROM health.askme_conversation")
        }


def with_recovery_key(system: System) -> str:
    raw = secrets.token_bytes(32)
    _, public = bj.recovery_keypair(raw)
    bj.RecoveryKeys(system.layout.recovery).write("active", public, datetime.now(UTC))
    system.recovery_text = bj.encode_recovery_key(raw)
    return system.recovery_text


def source_system(systems, label: str = "a", *, conversations_: int = 3) -> System:
    system = systems.build(
        label,
        core={
            "store-key": STORE_KEY,
            "backup-key": secrets.token_bytes(32),
            "upload-token": b"synthetic-upload-token",
            "server.pem": b"synthetic cert",
            "server-key.pem": b"synthetic key",
            "sync-ca.cer": b"synthetic ca",
        },
    )
    with_recovery_key(system)
    system.book().ensure()
    if conversations_:
        system.ids = seed_conversations(system.health, conversations_)  # type: ignore[attr-defined]
    return system


_TICK = {"n": 0}


def take(system: System, kind: str = "manual") -> bj.SetResult:
    """A set with a stamp one second after the last (stamps are per second)."""
    _TICK["n"] += 1
    moment = datetime.now(UTC).replace(microsecond=0) + timedelta(seconds=_TICK["n"])
    system.rt.clock = lambda: moment
    return bj.take_backup_set(system.rt, kind)


def restore(target: System, text: str, ref: bj.SetRef | None = None, **kwargs) -> dict:
    file_id = secrets.token_hex(16)
    bj.write_oneshot(target.layout.keyin, file_id, bj.keyin_content("keyin_restore", text))
    return bj.restore_into_empty(
        target.rt,
        file_id=file_id,
        kind=ref.kind if ref else None,
        stamp=ref.stamp_param if ref else None,
        **kwargs,
    )


# --------------------------------------------------------------------------- sets


@postgres
def test_a_set_holds_three_stores_over_tcp_logins_and_the_envelope(systems):
    a = source_system(systems)
    result = take(a)
    names = sorted(p.name for p in result.files)
    stamp = maintenance.stamp_text(result.ref.stamp)
    dumps = [
        maintenance.parse_backup_name(p) for p in result.files if p.name.endswith(".pgdump.enc")
    ]
    assert sorted(d.store for d in dumps) == ["health", "ops", "research"]
    assert {(d.kind, d.stamp) for d in dumps} == {("manual", result.ref.stamp)}
    assert {
        f"manual-set-{stamp}.manifest.json",
        f"manual-keys-{stamp}.env.enc",
        f"manual-config-{stamp}.json.enc",
    } <= set(names)
    backup_key = (a.layout.core / "backup-key").read_bytes()
    verified = bj.open_set(result.ref, backup_key)
    assert verified.set_id == result.set_id and set(verified.manifests) == {
        "health",
        "research",
        "ops",
    }
    for manifest in verified.manifests.values():
        assert manifest["set_id"] == result.set_id  # L5: inside each file's own MAC
    health = verified.manifests["health"]
    assert maintenance.manifest_key_check(health, STORE_KEY) is True
    assert maintenance.manifest_key_check(health, secrets.token_bytes(32)) is False
    assert health["askme_ledger"]["count"] == 0 and result.ledger_count == 0
    # TCP logins as each store's migrator; the password only ever in the private passfile.
    dumps = [c for c in a.popen.calls if "pg_dump" in c.command]
    assert {c.command[c.command.index("--username") + 1] for c in dumps} == {
        "phi_migrator",
        "phi_research_migrator",
        "phi_ops_migrator",
    }
    for call in dumps:
        assert call.command[call.command.index("--host") + 1] == "postgres"
        assert "--no-password" in call.command
        assert call.env["PGREQUIREAUTH"] == "scram-sha-256"
        assert not call.passfile.exists() and not call.passfile.parent.exists()
        if os.name != "nt":
            assert call.mode == 0o600
        assert not any(
            a.ops.cluster.passwords[role] in " ".join(call.command)
            for role in ("phi_migrator", "phi_ops_migrator")
        )
    # A-M8: the set and backup-key open every dump and the configuration, never store-key.
    for path in result.files:
        if path.name.endswith(".enc") and "-keys-" not in path.name:
            with open(path, "rb") as handle:
                plain = b"".join(maintenance.decrypt_chunks(backup_key, handle))
            assert STORE_KEY not in plain and STORE_KEY.hex().encode() not in plain
        elif path.name.endswith(".json"):
            assert STORE_KEY.hex() not in path.read_text()
    envelope = result.ref.part("keys").read_bytes()
    aad = bj.envelope_aad(result.set_id, verified.document["stores"])
    with pytest.raises(bj.BackupJobError) as refused:
        bj.open_envelope(envelope, backup_key, aad)
    assert refused.value.code == "envelope_unopenable"
    members = bj.open_envelope(envelope, bj.decode_recovery_key(a.recovery_text), aad)
    assert members == a.core()
    config = bj.open_config_archive(result.ref.part("config"), backup_key)
    assert set(config) == {"config-system/system.json", "config-ui/ui.json"}
    # The set manifest is signed with backup-key; an edit is refused.
    document = json.loads(result.ref.manifest.read_text())
    document["data_class"] = "real"
    result.ref.manifest.write_text(json.dumps(document))
    with pytest.raises(bj.BackupJobError) as refused:
        bj.open_set(result.ref, backup_key)
    assert refused.value.code == "set_unverified"


@postgres
def test_pre_update_and_scheduled_sets_with_retention_and_a_ledger_refusal(systems):
    a = source_system(systems)
    pre = take(a, "pre-update")
    assert all(p.name.startswith("pre-update-") for p in pre.files)
    assert bj.newest_set_age(a.layout.backups, pre.ref.stamp + timedelta(minutes=5)) == (
        timedelta(minutes=5)
    )
    args = SimpleNamespace(stamp=None, set_kind=None)
    a.rt.clock = lambda: datetime.now(UTC).replace(microsecond=0) + timedelta(seconds=30)
    assert bj.run_command(a.rt, "scheduled", args) == (0, [])
    assert {r.kind for r in bj.list_sets(a.layout.backups)} == {"pre-update", "scheduled"}
    # A store with conversations and no readable ledger: no set, nothing written (never 0).
    (a.layout.ledger_dir / "ledger").unlink()
    before = sorted(a.layout.backups.iterdir())
    with pytest.raises(maintenance.LedgerRefusal) as refused:
        take(a)
    assert refused.value.code == "ledger_unreadable"
    assert sorted(a.layout.backups.iterdir()) == before
    # No envelope without a confirmed recovery key: the set is taken and the code reported.
    b = source_system(systems, "b", conversations_=0)
    bj.RecoveryKeys(b.layout.recovery).remove("active")
    result = take(b)
    assert not result.envelope and not result.ref.part("keys").exists()


# --------------------------------------------------------------------------- drill


@postgres
def test_the_drill_restores_every_store_on_the_second_server_and_drops_its_scratch(systems):
    a = source_system(systems)
    delete_conversations(a, a.ids[:1])
    result = take(a)
    outcome = bj.run_drill(a.rt, result.ref)
    assert outcome["codes"] == [], outcome
    assert outcome["counts"]["databases"] == 3 and outcome["set_id"] == result.set_id
    restores = [c for c in a.popen.calls if "pg_restore" in c.command]
    assert {c.command[c.command.index("--host") + 1] for c in restores} == {"pg-drill"}
    assert all("--no-owner" in c.command for c in restores)
    with systems.drill.connect(autocommit=True) as conn:
        left = conn.execute(
            "SELECT datname FROM pg_database WHERE datname LIKE 'phi_drill%%'"
        ).fetchall()
    assert left == []
    # A new recovery key not yet in this set's envelope is reported (partial), not hidden.
    with_recovery_key(a)
    assert bj.run_drill(a.rt, result.ref)["codes"] == ["envelope_recipient_stale"]
    # The drill never runs against the live server.
    a.rt.drill = bj.Endpoint("postgres", 5432, "postgres", "postgres", a.rt.drill.password_file)
    with pytest.raises(bj.BackupJobError) as refused:
        bj.run_drill(a.rt, result.ref)
    assert refused.value.code == "drill_server_is_live"


# --------------------------------------------------------------------------- restore into empty


def phi_app_out(target: System) -> bool:
    return not target.health.can_connect("phi_app")


@postgres
def test_restore_into_empty_follows_the_l8_order_then_a_keeps_secret_parity(systems):
    a = source_system(systems)
    with a.health.connect("phi_app") as conn:
        rows = maintenance.table_counts(conn, "health")
    take(a)
    b = systems.build("b", backups=a.layout.backups, seed=False)
    with b.health.connect("phi_migrator") as conn:
        assert bj.health_data_rows(conn) == []  # a fresh store counts as empty
    fresh = b.core()
    seen: list[str] = []

    def on_step(code: str) -> None:
        seen.append(code)
        if code != "restore.door_opened":
            assert phi_app_out(b), code
        if RESTORE_INDEX[code] < RESTORE_INDEX["restore.secrets_replaced"]:
            assert b.core() == fresh, code  # no secret changes before the key check passed

    b.rt.on_step = on_step
    outcome = restore(b, a.recovery_text.lower().replace("-", " "))
    assert seen == list(bj.RESTORE_STEPS)
    assert b.core() == a.core()
    with b.health.connect("phi_migrator") as conn:
        restored = maintenance.table_counts(conn, "health")
        latch = conn.execute("SELECT stopped, revision FROM health.sharing_state").fetchone()
        public = conn.execute(
            "SELECT has_database_privilege('public', current_database(), 'CONNECT')"
        ).fetchone()[0]
    assert latch == (True, 2) and public is False
    assert {k: v for k, v in restored.items() if k != "health.askme_ledger_staging"} == {
        k: v for k, v in rows.items() if k != "health.askme_ledger_staging"
    }
    assert conversations(b.health) == set(a.ids)
    assert b.health.can_connect("phi_app")
    assert not (b.layout.recovery / bj.RESTORE_STATE_FILE).exists()
    assert bj.RecoveryKeys(b.layout.recovery).read("active").fingerprint == (
        bj.RecoveryKeys(a.layout.recovery).read("active").fingerprint
    )
    # N-5: pause and resume go through service commands; under the current phi_ops policies
    # the health worker may only queue restarts, so pause and resume are refused and reported.
    with b.ops.connect("phi_ops_migrator") as conn:
        queued = conn.execute(
            "SELECT service, action FROM ops.service_command WHERE source = 'worker' ORDER BY id"
        ).fetchall()
    assert ("dashboard", "restart") in queued
    assert "service.resume_uploads_not_permitted" in outcome["codes"] or (
        "service.resume_uploads_rate_limited" in outcome["codes"]
    )
    # Test (a): the containers start again; init creates only what is missing; the worker
    # owns and seeds; every core secret has one digest in the three volumes.
    for name in bj.CORE_SECRETS:
        path = b.layout.core / name
        if not path.exists():
            path.write_bytes(secrets.token_bytes(32))
    bj.seed_secrets(b.layout)
    for name in bj.CORE_SECRETS:
        digests = {bj.secret_digests(b.layout.core, [name])[name]}
        if name in bj.RECEIVER_SECRETS:
            digests.add(bj.secret_digests(b.layout.receiver, [name])[name])
        if name in bj.DASHBOARD_SECRETS:
            digests.add(bj.secret_digests(b.layout.dashboard, [name])[name])
        assert len(digests) == 1 and None not in digests, name


RESTORE_INDEX = {code: i for i, code in enumerate(bj.RESTORE_STEPS)}


@postgres
def test_restore_refusals_leave_the_secrets_alone(systems):
    a = source_system(systems)
    result = take(a)
    b = systems.build("b", backups=a.layout.backups, seed=False)
    fresh = b.core()
    wrong = bj.encode_recovery_key(secrets.token_bytes(32))
    with pytest.raises(bj.BackupJobError) as refused:
        restore(b, wrong, result.ref)
    assert refused.value.code == "recovery_key_mismatch"
    # Review H1 (this test pinned "the door stays closed" before): a wrong key is refused
    # before the door closes, so the store stays reachable and the web can retry.
    assert b.core() == fresh and not phi_app_out(b)
    # Not empty: a row in a data table is refused with the door still open.
    with b.health.connect("phi_migrator") as conn:
        conn.execute(
            "INSERT INTO health.ai_share_log (share_id, feature, step, model,"
            " provider_policy, field_classes, item_count, question_chars, turn)"
            " VALUES (gen_random_uuid(), 'askme', 'answer', 'synthetic/model', 'zdr',"
            " '{lab_result}', 1, 10, 1)"
        )
    with pytest.raises(bj.BackupJobError) as refused:
        restore(b, a.recovery_text, result.ref)
    assert refused.value.code == "not_empty"
    assert b.core() == fresh and not phi_app_out(b)
    # Key check: an envelope whose store-key does not match the set's key check is refused
    # before any secret is replaced.
    c = source_system(systems, "c", conversations_=0)
    (c.layout.core / "store-key").chmod(0o600)
    (c.layout.core / "store-key").write_bytes(secrets.token_bytes(32))
    shutil.rmtree(c.layout.ledger_dir)
    c.layout.ledger_dir.mkdir()
    bad = take(c)
    d = systems.build("d", backups=c.layout.backups, seed=False)
    fresh = d.core()
    with pytest.raises(bj.BackupJobError) as refused:
        restore(d, c.recovery_text, bad.ref)
    assert refused.value.code == "key_check_failed"
    assert d.core() == fresh and not phi_app_out(d)


@postgres
def test_h1_a_wrong_key_then_the_right_key_restores(systems):
    a = source_system(systems)
    result = take(a)
    b = systems.build("b", backups=a.layout.backups, seed=False)
    seen: list[str] = []
    b.rt.on_step = seen.append
    with pytest.raises(bj.BackupJobError) as refused:
        restore(b, bj.encode_recovery_key(secrets.token_bytes(32)), result.ref)
    assert refused.value.code == "recovery_key_mismatch"
    assert seen == [] and not phi_app_out(b)  # the door never closed
    assert not (b.layout.recovery / bj.RESTORE_STATE_FILE).exists()
    restore(b, a.recovery_text, result.ref)
    assert seen == list(bj.RESTORE_STEPS)
    assert conversations(b.health) == set(a.ids)
    assert b.health.can_connect("phi_app")


@postgres
def test_h1_data_found_only_while_closed_reopens_the_door(systems):
    a = source_system(systems)
    result = take(a)
    b = systems.build("b", backups=a.layout.backups, seed=False)
    fresh = b.core()

    def write_while_closing(code: str) -> None:
        if code == "restore.door_closed":  # a write that raced the first, open-door look
            with b.health.connect("phi_migrator") as conn:
                conn.execute(
                    "INSERT INTO health.ai_share_log (share_id, feature, step, model,"
                    " provider_policy, field_classes, item_count, question_chars, turn)"
                    " VALUES (gen_random_uuid(), 'askme', 'answer', 'synthetic/model', 'zdr',"
                    " '{lab_result}', 1, 10, 1)"
                )

    b.rt.on_step = write_while_closing
    with pytest.raises(bj.BackupJobError) as refused:
        restore(b, a.recovery_text, result.ref)
    assert refused.value.code == "not_empty"
    assert b.core() == fresh and not phi_app_out(b)  # nothing changed: the door is open again


@postgres
def test_l3_a_restore_that_stops_during_pg_restore_resumes(systems, monkeypatch):
    a = source_system(systems)
    result = take(a)
    b = systems.build("b", backups=a.layout.backups, seed=False)
    real = maintenance.restore_backup
    calls = {"n": 0}

    def stop_after_the_health_store(*args, **kwargs):
        manifest = real(*args, **kwargs)
        calls["n"] += 1
        if kwargs.get("database") == b.health.name and calls["n"] <= 2:
            raise RuntimeError("synthetic interruption during pg_restore")
        return manifest

    monkeypatch.setattr(maintenance, "restore_backup", stop_after_the_health_store)
    with pytest.raises(RuntimeError):
        restore(b, a.recovery_text, result.ref)
    state = json.loads((b.layout.recovery / bj.RESTORE_STATE_FILE).read_text())
    assert state == {"set_id": result.set_id, "step": "restoring"}
    assert phi_app_out(b)
    with b.health.connect("phi_migrator") as conn:
        assert bj.health_data_rows(conn)  # half-restored: no longer "empty"
    monkeypatch.setattr(maintenance, "restore_backup", real)
    restore(b, a.recovery_text, result.ref)  # resumed: the databases are restored again
    assert conversations(b.health) == set(a.ids)
    assert b.health.can_connect("phi_app")
    assert not (b.layout.recovery / bj.RESTORE_STATE_FILE).exists()


@postgres
def test_a_failed_restore_resumes_where_it_stopped(systems):
    a = source_system(systems)
    result = take(a)
    b = systems.build("b", backups=a.layout.backups, seed=False)

    def fail(code: str) -> None:
        if code == "restore.databases_restored":
            raise RuntimeError("synthetic interruption")

    b.rt.on_step = fail
    with pytest.raises(RuntimeError):
        restore(b, a.recovery_text, result.ref)
    state = json.loads((b.layout.recovery / bj.RESTORE_STATE_FILE).read_text())
    assert state["step"] == "databases_restored" and state["set_id"] == result.set_id
    assert phi_app_out(b)
    b.rt.on_step = None
    restore(b, a.recovery_text, result.ref)  # the store is no longer empty: resumed, not refused
    assert conversations(b.health) == set(a.ids)
    assert b.health.can_connect("phi_app")


# --------------------------------------------------------------------------- ledger continuity


@postgres
def test_c_conversations_deleted_before_a_later_set_stay_deleted(systems):
    a = source_system(systems, conversations_=4)
    set_a = take(a)
    delete_conversations(a, a.ids[:2])
    take(a)  # set B records the two deletions
    b = systems.build("b", backups=a.layout.backups, seed=False)
    outcome = restore(b, a.recovery_text, set_a.ref)
    assert conversations(b.health) == set(a.ids[2:])
    assert outcome["counts"]["conversations_deleted"] == 2


@postgres
def test_c_reverse_a_reset_after_the_set_removes_its_conversations(systems):
    a = source_system(systems, conversations_=3)
    set_a = take(a)
    with a.health.connect("phi_migrator") as conn:
        maintenance.clear_scopes(conn, {"askme"}, record_reset=a.book().record_reset)
    take(a)
    b = systems.build("b", backups=a.layout.backups, seed=False)
    restore(b, a.recovery_text, set_a.ref)
    assert conversations(b.health) == set()


@postgres
def test_n2_forked_ledgers_in_two_sets_apply_the_union_of_deletions(systems):
    a = source_system(systems, conversations_=4)
    delete_conversations(a, a.ids[:1])
    set_a = take(a)
    fork_base = (a.layout.ledger_dir / "ledger").read_bytes()
    delete_conversations(a, a.ids[1:2])
    take(a)  # fork 1: deletions 0 and 1
    (a.layout.ledger_dir / "ledger").write_bytes(fork_base)
    delete_conversations(a, a.ids[2:3], book=a.book())
    take(a)  # fork 2: deletions 0 and 2
    b = systems.build("b", backups=a.layout.backups, seed=False)
    restore(b, a.recovery_text, set_a.ref)
    assert conversations(b.health) == {a.ids[3]}


# --------------------------------------------------------------------------- recovery and ops


@postgres
def test_recovery_issue_and_confirm_with_acknowledgements_in_phi_ops(systems):
    a = systems.build("a", seed=False)
    bj.issue_recovery_key(a.rt, handoff_id="a" * 32)
    # The dashboard reveals once (its own acknowledgement), then the worker sweeps the file.
    with a.ops.connect("phi_ops_dashboard") as conn:
        data = bj.consume_oneshot(
            a.layout.handoff,
            "a" * 32,
            "handoff_reveal",
            expected_uid=None,
            ack=lambda *args: ops_store.ack_oneshot(conn, *args),
        )
    text = bj.parse_handoff(data)
    assert bj.sweep_handoff(a.rt)["oneshot_removed"] == 1
    bj.write_oneshot(a.layout.keyin, "b" * 32, bj.keyin_content("keyin_confirm", text))
    assert bj.confirm_recovery_key(a.rt, file_id="b" * 32)["replaced"] is False
    with a.ops.connect("phi_ops_migrator") as conn:
        acks = conn.execute(
            "SELECT channel, file_id, code FROM ops.oneshot_ack ORDER BY 1"
        ).fetchall()
    assert acks == [
        ("handoff_reveal", "a" * 32, "consumed"),
        ("keyin_confirm", "b" * 32, "consumed"),
    ]
    # Rotation without the current key is refused; with it a new key is pending.
    with pytest.raises(bj.BackupJobError) as refused:
        bj.issue_recovery_key(a.rt, handoff_id="c" * 32)
    assert refused.value.code == "current_key_required"
    bj.write_oneshot(a.layout.keyin, "d" * 32, bj.keyin_content("keyin_rotate", text))
    bj.issue_recovery_key(a.rt, handoff_id="c" * 32, current_id="d" * 32)
    assert bj.RecoveryKeys(a.layout.recovery).read("pending") is not None
    # Service commands as phi_ops_health: restarts are allowed, at most one per 60 seconds.
    a.rt.control.service("dashboard", "restart", wait_seconds=0)
    with pytest.raises(bj.ServiceRefused) as refused:
        a.rt.control.service("dashboard", "restart", wait_seconds=0)
    assert refused.value.code == "rate_limited"


@postgres
def test_n5_the_health_worker_pauses_and_resumes_the_receiver_only(systems):
    """Restore steps 4.1 and 4.9 (N-5). Needs the ops migration that widens the health
    worker's insert policy (``0005``); before it, pause is refused, which this records."""
    a = systems.build("a", seed=False)
    control = a.rt.control
    if not UPLOAD_COMMANDS_MIGRATION:
        with pytest.raises(bj.ServiceRefused) as refused:
            control.service("receiver", "pause_uploads", wait_seconds=0)
        assert refused.value.code == "not_permitted"
        pytest.skip("ops migration 0005 (health worker pause and resume) not applied yet")

    def clear() -> None:
        with a.ops.connect("phi_ops_migrator") as conn:
            conn.execute("DELETE FROM ops.service_command")

    for action in ("pause_uploads", "resume_uploads", "restart"):
        clear()
        control.service("receiver", action, wait_seconds=0)
    for service, action in (
        ("dashboard", "pause_uploads"),
        ("dashboard", "resume_uploads"),
        ("research-worker", "restart"),
        ("health-worker", "restart"),
    ):
        clear()
        with pytest.raises((bj.ServiceRefused, ops_store.InvalidRequest, psycopg.Error)):
            control.service(service, action, wait_seconds=0)
    clear()
    with a.ops.connect("phi_ops_health") as conn, pytest.raises(psycopg.Error) as refused:
        conn.execute(
            "INSERT INTO ops.service_command (service, action, source)"
            " VALUES ('receiver', 'pause_uploads', 'web')"
        )
    assert refused.value.sqlstate == "42501"  # only as 'worker'
    control.service("receiver", "pause_uploads", wait_seconds=0)
    with pytest.raises(bj.ServiceRefused) as refused:
        control.service("receiver", "resume_uploads", wait_seconds=0)
    assert refused.value.code == "rate_limited"  # 4.9 waits out the 60 s after 4.1


@postgres
def test_offsite_copy_copies_set_files_only_and_verifies_them(systems):
    a = source_system(systems, conversations_=0)
    result = take(a)
    (a.layout.backups / "legacy-profile-20261101T000000Z.zip").write_bytes(b"synthetic")
    assert bj.offsite_copy(a.rt)["files_copied"] == len(result.files)
    assert sorted(p.name for p in a.layout.backup_copy.iterdir()) == sorted(
        p.name for p in result.files
    )
    assert bj.offsite_copy(a.rt)["files_copied"] == 0
