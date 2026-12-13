"""Acceptance tests for the disposable PostgreSQL harness in tests/conftest.py (STORAGE-02).

Criteria (docs/architecture/LOCAL_STORAGE.md, sections 7 and 9): ``--postgres`` starts or reuses
a database, isolates each test, fails when none is available, refuses a ``real`` database, refuses
port 5442 and only creates and drops ``phi_test_*`` databases. Without ``--postgres`` nothing is
started and postgres tests skip.

Some cases run a nested pytest session on the ``test_inner_*`` scenarios at the bottom of this
file; those scenarios skip unless the nested run selects them. All data is synthetic.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import subprocess
import sys
from pathlib import Path

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

THIS_FILE = Path(__file__).resolve()
REPO_ROOT = THIS_FILE.parents[3]
SCENARIO_ENV = "PHI_HARNESS_SELFTEST"
SCENARIO_OUT_ENV = "PHI_HARNESS_SELFTEST_OUT"
URL_ENV = "PHI_TEST_DATABASE_URL"
DOCKER_ENV = "PHI_TEST_DOCKER"
TEST_NET_HOST = "192.0.2.1"  # RFC 5737: never routed, so a broken guard cannot reach a store


# --------------------------------------------------------------------------- helpers


def run_inner(
    tests: list[str], *, postgres: bool, scenario: str, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    child_env = {k: v for k, v in os.environ.items() if k not in {URL_ENV, SCENARIO_ENV}}
    child_env[SCENARIO_ENV] = scenario
    child_env.update(env or {})
    args = [sys.executable, "-m", "pytest", "-q", "-rA", "-p", "no:cacheprovider"]
    if postgres:
        args.append("--postgres")
    args += [f"{THIS_FILE}::{name}" for name in tests]
    return subprocess.run(
        args,
        cwd=REPO_ROOT,
        env=child_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=600,
        check=False,
    )


def output_of(result: subprocess.CompletedProcess[str]) -> str:
    return result.stdout + result.stderr


def harness_error(excinfo: pytest.ExceptionInfo[BaseException]) -> str:
    assert excinfo.type.__name__ == "PostgresHarnessError"
    return str(excinfo.value)


def docker_cli_for(server) -> str:
    cli = server.docker_cli or shutil.which(os.environ.get(DOCKER_ENV) or "docker")
    if cli is None:
        pytest.skip("this case needs a Docker CLI; the session reuses PHI_TEST_DATABASE_URL")
    return cli


def container_listed(cli: str, container_id: str) -> bool:
    listed = subprocess.run(
        [cli, "ps", "--all", "--quiet", "--no-trunc", "--filter", f"id={container_id}"],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    return bool(listed.stdout.strip())


def listed_test_databases(server) -> set[str]:
    with server.connect(autocommit=True) as conn:
        rows = conn.execute(
            "SELECT datname FROM pg_database WHERE datname LIKE 'phi\\_test\\_%'"
        ).fetchall()
    return {row[0] for row in rows}


def write_identity(data_class: str):
    def init(database) -> None:
        with database.connect(autocommit=True) as conn:
            conn.execute("CREATE SCHEMA health")
            conn.execute("CREATE TABLE health.local_store_identity (data_class text NOT NULL)")
            conn.execute(
                "INSERT INTO health.local_store_identity (data_class) VALUES (%s)", (data_class,)
            )

    return init


def compose_postgres_image() -> str:
    compose = (REPO_ROOT / "compose.yaml").read_text(encoding="utf-8")
    match = re.search(r"image:\s*(postgres:17-alpine@sha256:[0-9a-f]{64})", compose)
    assert match, "compose.yaml no longer pins postgres:17-alpine by digest"
    return match.group(1)


# --------------------------------------------------------------------------- Docker-free


def test_without_the_option_postgres_tests_skip_and_nothing_starts():
    result = run_inner(
        ["test_inner_marked_without_fixture", "test_inner_unmarked_requests_database"],
        postgres=False,
        scenario="skip",
        # A Docker CLI that cannot exist: if the harness tried to start anything it would fail.
        env={DOCKER_ENV: str(REPO_ROOT / "no-such-docker-cli"), URL_ENV: ""},
    )
    out = output_of(result)
    assert result.returncode == 0, out
    assert "2 skipped" in out and "passed" not in out and "error" not in out.lower(), out
    assert out.count("needs --postgres") == 2, out


def test_the_option_fails_rather_than_skips_when_no_server_is_available():
    result = run_inner(
        ["test_inner_unmarked_requests_database"],
        postgres=True,
        scenario="unavailable",
        env={DOCKER_ENV: str(REPO_ROOT / "no-such-docker-cli")},
    )
    out = output_of(result)
    assert result.returncode == 1, out
    assert "1 error" in out and "skipped" not in out, out
    assert "needs PHI_TEST_DATABASE_URL or a Docker CLI" in out, out


@pytest.mark.parametrize(
    ("url_template", "message"),
    [
        ("postgresql://phi_app:{secret}@{host}:5442/phi_test_x", "refusing port 5442"),
        ("host={host} port=5442 user=phi_app password={secret} dbname=x", "refusing port 5442"),
        ("host={host} port=5432,5442 user=phi_app password={secret}", "refusing port 5442"),
        ("postgresql://phi_app:{secret}@{host}:5999/phi_local", "on 'phi_local'"),
        ("postgresql://phi_app:{secret}@{host}:not-a-port/x?bad", "is not a valid conninfo"),
    ],
    ids=["url-5442", "keywords-5442", "multi-port-5442", "real-database-name", "malformed"],
)
def test_a_url_aimed_at_the_real_store_is_refused_before_connecting(url_template, message):
    secret = f"synthetic-{secrets.token_hex(8)}"
    url = url_template.format(secret=secret, host=TEST_NET_HOST)
    result = run_inner(
        ["test_inner_unmarked_requests_database"],
        postgres=True,
        scenario="refuse-url",
        env={URL_ENV: url},
    )
    out = output_of(result)
    assert result.returncode == 1, out
    assert "1 error" in out and message in out, out
    assert secret not in out, "the harness echoed a password from PHI_TEST_DATABASE_URL"


# --------------------------------------------------------------------------- with a server


@pytest.mark.postgres
def test_the_server_is_the_pinned_postgres_17_on_loopback(postgres_server):
    assert postgres_server.port != 5442
    with postgres_server.connect(autocommit=True) as conn:
        version = conn.execute("SHOW server_version").fetchone()[0]
        assert version.startswith("17."), version
        assert conn.execute("SELECT current_database()").fetchone()[0] != "phi_local"
    if postgres_server.mode != "docker":
        pytest.skip("container checks apply to the Docker-started server only")

    assert postgres_server.host == "127.0.0.1"
    cli = docker_cli_for(postgres_server)
    inspected = json.loads(
        subprocess.run(
            [cli, "inspect", postgres_server.container_id],
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        ).stdout
    )[0]
    assert inspected["Config"]["Image"] == compose_postgres_image()
    assert inspected["Config"]["Labels"].get("phi.test-harness") == "storage-02"
    assert inspected["HostConfig"]["AutoRemove"] is True
    assert "/var/lib/postgresql/data" in (inspected["HostConfig"].get("Tmpfs") or {})
    assert [m for m in inspected["Mounts"] if m.get("Type") in {"volume", "bind"}] == []
    bindings = inspected["NetworkSettings"]["Ports"]["5432/tcp"]
    assert bindings and {b["HostIp"] for b in bindings} == {"127.0.0.1"}
    assert {int(b["HostPort"]) for b in bindings} == {postgres_server.port}


@pytest.mark.postgres
def test_the_random_password_is_required(postgres_server):
    if postgres_server.mode != "docker":
        pytest.skip("the password is chosen by the harness only for the Docker-started server")
    wrong = make_conninfo(postgres_server.conninfo, password=f"wrong-{secrets.token_hex(8)}")
    with pytest.raises(psycopg.OperationalError):
        psycopg.connect(wrong, connect_timeout=10).close()
    assert "password=" in postgres_server.conninfo
    assert "password" not in repr(postgres_server) and "conninfo" not in repr(postgres_server)


_SEEN_DATABASES: list[str] = []


@pytest.mark.postgres
@pytest.mark.parametrize("round_", [1, 2, 3])
def test_each_test_gets_a_fresh_empty_database(round_, postgres_server, postgres_database):
    assert re.fullmatch(r"phi_test_[0-9a-f]{12}", postgres_database.name)
    assert postgres_database.name not in _SEEN_DATABASES
    existing = listed_test_databases(postgres_server)
    assert existing.isdisjoint(_SEEN_DATABASES), "a previous test database was not dropped"
    with postgres_database.connect(autocommit=True) as conn:
        assert conn.execute("SELECT current_database()").fetchone()[0] == postgres_database.name
        user_tables = conn.execute(
            "SELECT count(*) FROM pg_tables WHERE schemaname NOT IN "
            "('pg_catalog', 'information_schema')"
        ).fetchone()[0]
        assert user_tables == 0
        conn.execute("CREATE TABLE synthetic_marker (round integer PRIMARY KEY)")
        conn.execute("INSERT INTO synthetic_marker VALUES (%s)", (round_,))
    _SEEN_DATABASES.append(postgres_database.name)


@pytest.mark.postgres
def test_test_databases_are_cloned_from_the_session_template(postgres_server, postgres_template):
    assert re.fullmatch(r"phi_test_tpl_[0-9a-f]{8}_[0-9a-f]{6}", postgres_template)
    assert postgres_server.database_exists(postgres_template)
    with postgres_server.connect(autocommit=True) as conn:
        open_sessions = conn.execute(
            "SELECT count(*) FROM pg_stat_activity WHERE datname = %s", (postgres_template,)
        ).fetchone()[0]
    assert open_sessions == 0, "a connection to the template would block CREATE ... TEMPLATE"


@pytest.mark.postgres
def test_a_template_built_by_an_init_hook_reaches_every_clone_independently(postgres_server):
    def init(database) -> None:
        with database.connect(autocommit=True) as conn:
            conn.execute("CREATE TABLE synthetic_reading (id integer PRIMARY KEY, value numeric)")
            conn.execute("INSERT INTO synthetic_reading VALUES (1, 4.25), (2, 0)")
            conn.execute("INSERT INTO synthetic_reading VALUES (3, NULL)")

    template = postgres_server.create_template(init)
    first = second = None
    try:
        first = postgres_server.create_database(template=template)
        second = postgres_server.create_database(template=template)
        with first.connect(autocommit=True) as conn:
            conn.execute("DELETE FROM synthetic_reading WHERE id = 1")
        with second.connect(autocommit=True) as conn:
            rows = conn.execute("SELECT id, value FROM synthetic_reading ORDER BY id").fetchall()
        assert [(r[0], None if r[1] is None else str(r[1])) for r in rows] == [
            (1, "4.25"),
            (2, "0"),
            (3, None),
        ]
    finally:
        for database in (first, second):
            if database is not None:
                postgres_server.drop_database(database.name)
        postgres_server.drop_database(template)
    names = {template, first.name, second.name}
    assert names.isdisjoint(listed_test_databases(postgres_server))


@pytest.mark.postgres
def test_a_template_whose_identity_says_real_is_refused_and_dropped(postgres_server):
    before = listed_test_databases(postgres_server)
    with pytest.raises(RuntimeError, match="identity row says 'real'") as excinfo:
        postgres_server.create_template(write_identity("real"))
    harness_error(excinfo)
    assert listed_test_databases(postgres_server) == before


@pytest.mark.postgres
def test_a_clone_of_a_database_marked_real_is_refused_and_dropped(postgres_server):
    source = postgres_server.create_database()
    try:
        write_identity("real")(source)
        before = listed_test_databases(postgres_server)
        with pytest.raises(RuntimeError, match="identity row says 'real'") as excinfo:
            postgres_server.create_database(template=source.name)
        harness_error(excinfo)
        assert listed_test_databases(postgres_server) == before
    finally:
        postgres_server.drop_database(source.name)


@pytest.mark.postgres
def test_a_test_identity_is_accepted(postgres_server):
    template = postgres_server.create_template(write_identity("test"))
    try:
        clone = postgres_server.create_database(template=template)
        with clone.connect(autocommit=True) as conn:
            assert conn.execute(
                "SELECT data_class FROM health.local_store_identity"
            ).fetchall() == [("test",)]
        postgres_server.drop_database(clone.name)
    finally:
        postgres_server.drop_database(template)


@pytest.mark.postgres
def test_an_unreadable_identity_table_fails_closed(postgres_server):
    def init(database) -> None:
        with database.connect(autocommit=True) as conn:
            conn.execute("CREATE SCHEMA health")
            conn.execute("CREATE TABLE health.local_store_identity (store_name text)")

    before = listed_test_databases(postgres_server)
    with pytest.raises(RuntimeError, match="cannot verify the database identity") as excinfo:
        postgres_server.create_template(init)
    harness_error(excinfo)
    assert listed_test_databases(postgres_server) == before


@pytest.mark.postgres
@pytest.mark.parametrize(
    "name",
    ["postgres", "template1", "phi_local", "phi_test_", "phi_test_UPPER", 'phi_test_x"; --'],
)
def test_names_outside_phi_test_are_never_created_dropped_or_cloned(postgres_server, name):
    with postgres_server.connect(autocommit=True) as conn:
        catalogue = {r[0] for r in conn.execute("SELECT datname FROM pg_database").fetchall()}
    with pytest.raises(RuntimeError, match="only uses phi_test_") as excinfo:
        postgres_server.drop_database(name)
    harness_error(excinfo)
    with pytest.raises(RuntimeError, match="only uses phi_test_"):
        postgres_server.create_database(name=name)
    with pytest.raises(RuntimeError, match="only uses phi_test_"):
        postgres_server.create_database(template=name)
    with postgres_server.connect(autocommit=True) as conn:
        after = {r[0] for r in conn.execute("SELECT datname FROM pg_database").fetchall()}
    assert after == catalogue


@pytest.mark.postgres
def test_a_phi_test_database_this_session_did_not_create_is_not_dropped(postgres_server):
    with pytest.raises(RuntimeError, match="did not create it") as excinfo:
        postgres_server.drop_database(f"phi_test_{secrets.token_hex(6)}")
    harness_error(excinfo)
    with pytest.raises(RuntimeError, match="only uses phi_test_"):
        postgres_server.drop_database(None)


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("scenario", "exit_code", "summary"),
    [("fail", 1, "1 failed"), ("interrupt", 2, "KeyboardInterrupt")],
)
def test_the_container_is_removed_after_a_failure_or_interrupt(
    postgres_server, tmp_path, scenario, exit_code, summary
):
    cli = docker_cli_for(postgres_server)
    report = tmp_path / "inner.json"
    env = {SCENARIO_OUT_ENV: str(report)}
    if cli != shutil.which("docker"):
        env[DOCKER_ENV] = cli
    result = run_inner(
        [f"test_inner_{scenario}_after_start"], postgres=True, scenario=scenario, env=env
    )
    out = output_of(result)
    assert result.returncode == exit_code, out
    assert summary in out, out
    inner = json.loads(report.read_text(encoding="utf-8"))
    assert inner["mode"] == "docker" and inner["label"] == "storage-02"
    assert inner["container_id"] and inner["container_id"] != postgres_server.container_id
    assert not container_listed(cli, inner["container_id"]), "the inner container was left behind"


@pytest.mark.postgres
def test_closing_a_server_removes_its_container_without_the_exit_hook(postgres_server):
    # The atexit hook is only a fallback; this proves the fixture teardown path on its own.
    cli = docker_cli_for(postgres_server)
    harness = sys.modules[type(postgres_server).__module__]
    environ = {k: v for k, v in os.environ.items() if k != URL_ENV}
    environ[DOCKER_ENV] = cli
    server = harness.provision_postgres_server(environ)
    try:
        assert server.mode == "docker" and server.container_id != postgres_server.container_id
        assert container_listed(cli, server.container_id)
        assert server.container_id in harness._LIVE_CONTAINERS
        database = server.create_database()
        with database.connect() as conn:
            assert conn.execute("SELECT 1").fetchone() == (1,)
    finally:
        server.close()
    assert not container_listed(cli, server.container_id)
    assert server.container_id not in harness._LIVE_CONTAINERS
    server.close()  # idempotent


@pytest.mark.postgres
def test_a_url_reuses_an_existing_server_without_starting_a_container(postgres_server, tmp_path):
    report = tmp_path / "inner.json"
    result = run_inner(
        ["test_inner_reports_its_server"],
        postgres=True,
        scenario="reuse",
        env={
            URL_ENV: postgres_server.conninfo,
            SCENARIO_OUT_ENV: str(report),
            DOCKER_ENV: str(REPO_ROOT / "no-such-docker-cli"),
        },
    )
    out = output_of(result)
    assert result.returncode == 0 and "1 passed" in out, out
    inner = json.loads(report.read_text(encoding="utf-8"))
    assert inner["mode"] == "url" and inner["container_id"] is None
    assert inner["port"] == postgres_server.port
    assert inner["database"] != inner["template"]
    leftovers = {inner["database"], inner["template"]} & listed_test_databases(postgres_server)
    assert leftovers == set(), "the reusing session left databases behind"


@pytest.mark.postgres
def test_a_url_server_that_holds_the_real_database_is_refused(postgres_server):
    if postgres_server.mode != "docker":
        pytest.skip("creates phi_local, which is only acceptable on the harness's own container")
    with postgres_server.connect(autocommit=True) as conn:
        conn.execute("CREATE DATABASE phi_local")
    try:
        result = run_inner(
            ["test_inner_unmarked_requests_database"],
            postgres=True,
            scenario="refuse-server",
            env={URL_ENV: postgres_server.conninfo},
        )
    finally:
        with postgres_server.connect(autocommit=True) as conn:
            conn.execute("DROP DATABASE phi_local WITH (FORCE)")
    out = output_of(result)
    assert result.returncode == 1 and "1 error" in out, out
    assert "refusing a server that holds the real database 'phi_local'" in out, out


# --------------------------------------------------------------------------- inner scenarios


def inner(*scenarios: str):
    return pytest.mark.skipif(
        os.environ.get(SCENARIO_ENV) not in scenarios,
        reason="inner scenario for the harness self-tests",
    )


def write_report(server, **extra) -> None:
    payload = {
        "mode": server.mode,
        "container_id": server.container_id,
        "port": server.port,
        **extra,
    }
    Path(os.environ[SCENARIO_OUT_ENV]).write_text(json.dumps(payload), encoding="utf-8")


def container_label(server) -> str | None:
    if server.container_id is None:
        return None
    inspected = subprocess.run(
        [server.docker_cli, "inspect", "--format", "{{json .Config.Labels}}", server.container_id],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    return json.loads(inspected.stdout).get("phi.test-harness")


@inner("skip")
@pytest.mark.postgres
def test_inner_marked_without_fixture():
    raise AssertionError("a postgres-marked test ran without --postgres")


@inner("skip", "unavailable", "refuse-url", "refuse-server")
def test_inner_unmarked_requests_database(postgres_database):
    raise AssertionError("the harness handed out a database it should have refused")


@inner("fail")
def test_inner_fail_after_start(postgres_server):
    write_report(postgres_server, label=container_label(postgres_server))
    raise AssertionError("deliberate failure after the container started")


@inner("interrupt")
def test_inner_interrupt_after_start(postgres_server):
    write_report(postgres_server, label=container_label(postgres_server))
    raise KeyboardInterrupt


@inner("reuse")
def test_inner_reports_its_server(postgres_server, postgres_template, postgres_database):
    write_report(postgres_server, database=postgres_database.name, template=postgres_template)
