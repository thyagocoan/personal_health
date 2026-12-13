"""CONT-06: the one-shot ``init`` (``api.platform.init``), on synthetic temporary volumes.

Without options these tests use temporary folders for every volume and fake database, Qdrant
and backup seams. ``--postgres --qdrant`` adds the full runs against the disposable harness
server (only ``phi_test_*`` databases; role passwords and the maintenance database's grants are
put back afterwards) and the disposable Qdrant.

Every value here is synthetic: generated keys, certificates issued for a private test address
and a synthetic legacy profile. Nothing reads the owner's profile.
"""

from __future__ import annotations

import io
import ipaddress
import json
import os
import secrets
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from api.platform import init, legacy_secrets
from api.platform import secrets_registry as registry

CHECKOUT = Path(__file__).resolve().parents[3]
RECEIVER_IP = "192.168.50.20"
OTHER_IP = "192.168.60.30"
REVISION = "abc1234"
EXPECTED_STORAGE = {
    "version": 1,
    "data_class": "real",
    "postgres": {
        "host": "postgres",
        "port": 5432,
        "database": "phi_local",
        "migrator_role": "phi_migrator",
        "migrator_password_file": "migrator-password",
        "app_role": "phi_app",
        "app_password_file": "app-password",
    },
    "qdrant": {
        "url": "http://qdrant:6333",
        "api_key_file": "qdrant-api-key",
        "read_key_file": "qdrant-read-key",
    },
    "backup": {"root": "/var/lib/phi/backups", "key_file": "backup-key"},
}
ALL_VOLUMES = (*registry.INIT_VOLUMES, "core", *registry.SEEDED_VOLUMES)


# --------------------------------------------------------------------------- helpers


def make_layout(root: Path, **overrides) -> init.Layout:
    for volume in ALL_VOLUMES:
        (root / "secrets" / volume).mkdir(parents=True)
    for name in ("config-system", "config-ui", "recovery"):
        (root / name).mkdir()
    return init.Layout(
        secrets=root / "secrets",
        config_system=root / "config-system",
        config_ui=root / "config-ui",
        recovery=root / "recovery",
        legacy_profile=root / "legacy" / "profile",
        legacy_research_home=root / "legacy" / "research-home",
        config_ui_owners=overrides.pop("config_ui_owners", None),
    )


def environ(**extra: str) -> dict[str, str]:
    base = {
        "PHI_DATA_CLASS": "test",
        "PHI_RECEIVER_IP": RECEIVER_IP,
        "PHI_REV": REVISION,
        "PHI_BACKUP_ROOT": "C:/Users/x/AppData/Local/PersonalHealth/backups",
        "PHI_CHECKOUT": "C:\\GitHub\\personal_health",
        "USERPROFILE": "C:\\Users\\x",
    }
    base.update(extra)
    return {k: v for k, v in base.items() if v is not None}


class Clock:
    """A fake monotonic clock: every reading advances by ``step`` seconds."""

    def __init__(self, step: float = 61.0) -> None:
        self.now = 0.0
        self.step = step
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        self.now += self.step
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)


def fake_deps(layout: init.Layout, **kwargs) -> init.Deps:
    kwargs.setdefault("out", io.StringIO())
    kwargs.setdefault("backup", lambda kind: pytest.fail("no backup expected"))
    kwargs.setdefault("newest_set_age", lambda now: None)
    return init.Deps(layout=layout, **kwargs)


def lines(deps: init.Deps) -> list[dict]:
    return [json.loads(line) for line in deps.out.getvalue().splitlines()]


def codes(deps: init.Deps) -> list[str]:
    return [line["code"] for line in lines(deps)]


def snapshot(root: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def secrets_only(layout: init.Layout, env: dict[str, str] | None = None, **kwargs) -> tuple:
    deps = fake_deps(layout, **kwargs)
    code = init.run(deps, env or environ(), secrets_only=True)
    return code, deps


def write_legacy(layout: init.Layout, address: str = RECEIVER_IP) -> dict[str, bytes]:
    """A synthetic legacy profile and research home, shaped as the host scripts leave them."""
    from api import local_sync

    profile = Path(layout.legacy_profile)
    research = Path(layout.legacy_research_home)
    (profile / "storage" / "secrets").mkdir(parents=True)
    (research / "secrets").mkdir(parents=True)
    values = dict(local_sync._certificate_files(ipaddress.IPv4Address(address)))
    values["store-key"] = secrets.token_bytes(32)
    values["backup-key"] = secrets.token_bytes(32)
    values["upload-token"] = secrets.token_urlsafe(36).encode() + b"\n"
    for name in (
        "postgres-admin-password",
        "migrator-password",
        "app-password",
        "qdrant-api-key",
        "qdrant-read-key",
        "research-ui-password",
        "research-migrator-password",
        "research-job-password",
    ):
        values[name] = secrets.token_urlsafe(24).encode() + b"\n"
    for name, value in values.items():
        root, relative = registry.BY_NAME[name].legacy
        base = profile if root == registry.LEGACY_PROFILE else research
        target = base.joinpath(*relative.split("/"))
        target.write_bytes(value)
    network = str(ipaddress.IPv4Interface(f"{address}/16").network)
    (profile / "profile.json").write_text(
        json.dumps({"bind": address, "network": network, "port": 8743}), "utf-8"
    )
    return values


def remove(path: Path) -> None:
    os.chmod(path, 0o600)  # secret files are read-only (0440)
    path.unlink()


def read_secret(layout: init.Layout, volume: str, name: str) -> bytes:
    return (Path(layout.secrets) / volume / name).read_bytes()


# --------------------------------------------------------------------------- steps 1 to 3


def test_first_run_creates_every_secret_config_and_nothing_else(tmp_path):
    layout = make_layout(tmp_path)
    (tmp_path / "recovery" / "recovery-public-key.json").write_text("{}", "utf-8")
    recovery_before = snapshot(tmp_path / "recovery")

    code, deps = secrets_only(layout, environ(PHI_DATA_CLASS="real"))

    assert code == init.EXIT_OK, deps.out.getvalue()
    for secret in registry.SECRETS:
        if secret.secret_class == registry.OWNER:
            continue
        copies = {read_secret(layout, v, secret.name) for v in secret.volumes}
        assert len(copies) == 1, secret.name
        value = copies.pop()
        assert legacy_secrets.valid_value(secret.kind, value), secret.name
        for volume in secret.volumes:
            mode = stat.S_IMODE(os.stat(Path(layout.secrets) / volume / secret.name).st_mode)
            if os.name != "nt":
                assert mode == init.SECRET_MODE
    # L-9: the seeded volumes are health-worker's; owner keys are the dashboard's.
    for volume in registry.SEEDED_VOLUMES:
        assert list((Path(layout.secrets) / volume).iterdir()) == []
    assert not any(
        (Path(layout.secrets) / v / n).exists()
        for n in registry.OWNER_NAMES
        for v in registry.INIT_VOLUMES
    )
    assert sorted(p.name for p in (Path(layout.secrets) / "core").iterdir()) == sorted(
        registry.CORE_NAMES
    )
    # M7: the recovery folder is only looked at.
    assert snapshot(tmp_path / "recovery") == recovery_before
    # M2: config-system exactly as CONT-05 reads it.
    system = tmp_path / "config-system"
    assert json.loads((system / "storage.json").read_text("utf-8")) == EXPECTED_STORAGE
    assert json.loads((system / "profile.json").read_text("utf-8")) == {
        "bind": RECEIVER_IP,
        "network": "192.168.50.0/24",
        "port": 8743,
    }
    research = json.loads((system / "research-storage.json").read_text("utf-8"))
    assert research["data_class"] == "research"
    assert research["postgres"]["host"] == "postgres"
    ui = json.loads((tmp_path / "config-ui" / "research-ui.json").read_text("utf-8"))
    assert ui["data_class"] == "research"
    assert ui["ai"]["enabled"] is False and ui["chat"]["enabled"] is False
    assert ui["chat"]["owner_data_enabled"] is False
    job = json.loads((tmp_path / "config-ui" / "research.json").read_text("utf-8"))
    assert job["ai"]["daily_usd"] == "2.00" and job["ai"]["monthly_usd"] == "20.00"
    assert init._validate_ui_file("research.json", job, layout)
    assert init._validate_ui_file("research-ui.json", ui, layout)
    assert "config_ui_invalid" not in codes(deps)
    # The certificate names the receiver address.
    assert init._san_matches(
        read_secret(layout, "core", "server.pem"), ipaddress.IPv4Address(RECEIVER_IP)
    )


def test_test_class_storage_and_research_classes(tmp_path):
    layout = make_layout(tmp_path)
    code, deps = secrets_only(layout)
    assert code == init.EXIT_OK, deps.out.getvalue()
    storage = json.loads((tmp_path / "config-system" / "storage.json").read_text("utf-8"))
    assert storage == {**EXPECTED_STORAGE, "data_class": "test"}
    research = json.loads((tmp_path / "config-system" / "research-storage.json").read_text())
    assert research["data_class"] == "test"


def test_a_second_run_changes_nothing(tmp_path):
    layout = make_layout(tmp_path)
    assert secrets_only(layout)[0] == init.EXIT_OK
    before = snapshot(tmp_path)
    code, deps = secrets_only(layout)
    assert code == init.EXIT_OK
    assert snapshot(tmp_path) == before
    ready = next(line for line in lines(deps) if line["code"] == "secrets_ready")
    assert ready["counts"] == {"created": 0, "imported": 0, "rewritten": 0}
    assert next(x for x in lines(deps) if x["code"] == "configuration_ready")["counts"] == {
        "written": 0
    }


def test_a_divergent_copy_is_rewritten_from_the_primary(tmp_path):
    layout = make_layout(tmp_path)
    assert secrets_only(layout)[0] == init.EXIT_OK
    primary = read_secret(layout, "health", "app-password")
    copy = Path(layout.secrets) / "receiver-gen" / "app-password"
    os.chmod(copy, 0o600)
    copy.write_bytes(secrets.token_urlsafe(30).encode())
    remove(Path(layout.secrets) / "dashboard-gen" / "app-password")
    code, _deps = secrets_only(layout)
    assert code == init.EXIT_OK
    assert read_secret(layout, "receiver-gen", "app-password") == primary
    assert read_secret(layout, "dashboard-gen", "app-password") == primary
    assert read_secret(layout, "health", "app-password") == primary


def test_a_lost_generated_secret_is_created_again(tmp_path):
    layout = make_layout(tmp_path)
    assert secrets_only(layout)[0] == init.EXIT_OK
    target = Path(layout.secrets) / "research" / "ops-research-password"
    remove(target)
    code, _deps = secrets_only(layout)
    assert code == init.EXIT_OK
    assert legacy_secrets.valid_value("password", target.read_bytes())


def test_core_secrets_are_never_replaced(tmp_path):
    layout = make_layout(tmp_path)
    store_key = secrets.token_bytes(32)
    (Path(layout.secrets) / "core" / "store-key").write_bytes(store_key)
    assert secrets_only(layout)[0] == init.EXIT_OK
    assert read_secret(layout, "core", "store-key") == store_key


def test_an_invalid_core_secret_is_refused_before_anything_is_written(tmp_path):
    layout = make_layout(tmp_path)
    (Path(layout.secrets) / "core" / "backup-key").write_bytes(b"short")
    before = snapshot(tmp_path)
    code, deps = secrets_only(layout)
    assert code == init.EXIT_REFUSED
    assert lines(deps)[-1] == {"service": "init", "code": "core_secret_invalid",
                               "name": "backup-key"}  # fmt: skip
    assert snapshot(tmp_path) == before


def test_tls_checks(tmp_path):
    layout = make_layout(tmp_path)
    assert secrets_only(layout)[0] == init.EXIT_OK
    code, deps = secrets_only(layout, environ(PHI_RECEIVER_IP=OTHER_IP))
    assert (code, codes(deps)[-1]) == (init.EXIT_REFUSED, "cert_ip_mismatch")
    server = Path(layout.secrets) / "core" / "server.pem"
    remove(server)
    before = snapshot(tmp_path)
    code, deps = secrets_only(layout)
    assert (code, codes(deps)[-1]) == (init.EXIT_REFUSED, "tls_incomplete")
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize(
    ("variable", "value", "expected"),
    [
        ("PHI_RECEIVER_IP", "8.8.8.8", "receiver_ip_invalid"),
        ("PHI_RECEIVER_IP", str(ipaddress.IPv4Address(0)), "receiver_ip_invalid"),
        ("PHI_RECEIVER_IP", "", "receiver_ip_invalid"),
        ("PHI_DATA_CLASS", "research", "data_class_invalid"),
        ("PHI_IMPORT_LEGACY", "yes", "import_legacy_invalid"),
        ("PHI_BACKUP_ROOT", "C:\\GitHub\\personal_health\\backups", "backup_root_refused"),
        ("PHI_BACKUP_ROOT", "C:\\Users\\x\\OneDrive\\backups", "backup_root_refused"),
        ("PHI_BACKUP_COPY_ROOT", "relative\\copy", "backup_root_refused"),
        ("PHI_CHECKOUT", None, "backup_root_refused"),
    ],
)
def test_environment_refusals_write_nothing(tmp_path, variable, value, expected):
    layout = make_layout(tmp_path)
    before = snapshot(tmp_path)
    code, deps = secrets_only(layout, environ(**{variable: value}))
    assert (code, codes(deps)) == (init.EXIT_REFUSED, [expected])
    assert snapshot(tmp_path) == before


def test_a_missing_volume_is_refused(tmp_path):
    layout = make_layout(tmp_path)
    (Path(layout.secrets) / "drill").rmdir()
    code, deps = secrets_only(layout)
    assert (code, codes(deps)[-1]) == (init.EXIT_REFUSED, "secret_volume_missing")


# --------------------------------------------------------------------------- legacy import


def test_legacy_import_takes_every_registered_value(tmp_path):
    layout = make_layout(tmp_path)
    legacy = write_legacy(layout)
    code, deps = secrets_only(layout, environ(PHI_IMPORT_LEGACY="1"))
    assert code == init.EXIT_OK, deps.out.getvalue()
    for name, value in legacy.items():
        secret = registry.BY_NAME[name]
        for volume in secret.volumes:
            assert legacy_secrets.same_value(
                secret.kind, read_secret(layout, volume, name), value
            ), name
    # Secrets without a legacy source are generated.
    assert legacy_secrets.valid_value(
        "password", read_secret(layout, "health", "ops-migrator-password")
    )
    profile = json.loads((tmp_path / "config-system" / "profile.json").read_text("utf-8"))
    assert profile == {"bind": RECEIVER_IP, "network": "192.168.0.0/16", "port": 8743}
    # Importing again is a no-op.
    before = snapshot(tmp_path)
    assert secrets_only(layout, environ(PHI_IMPORT_LEGACY="1"))[0] == init.EXIT_OK
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize(
    ("volume", "name"), [("core", "store-key"), ("research", "qdrant-api-key")]
)
def test_legacy_import_refuses_a_conflict_and_writes_nothing(tmp_path, volume, name):
    layout = make_layout(tmp_path)
    write_legacy(layout)
    kind = registry.BY_NAME[name].kind
    other = secrets.token_bytes(32) if kind == "key32" else secrets.token_urlsafe(30).encode()
    (Path(layout.secrets) / volume / name).write_bytes(other)
    before = snapshot(tmp_path / "secrets"), snapshot(tmp_path / "config-system")
    code, deps = secrets_only(layout, environ(PHI_IMPORT_LEGACY="1"))
    assert code == init.EXIT_REFUSED
    assert lines(deps)[-1] == {"service": "init", "code": "legacy_conflict", "name": name}
    assert (snapshot(tmp_path / "secrets"), snapshot(tmp_path / "config-system")) == before
    assert other.decode("latin-1") not in deps.out.getvalue()


def test_legacy_import_refusals(tmp_path):
    layout = make_layout(tmp_path)
    code, deps = secrets_only(layout, environ(PHI_IMPORT_LEGACY="1"))
    assert (code, codes(deps)[-1]) == (init.EXIT_REFUSED, "legacy_unavailable")
    write_legacy(layout)
    (Path(layout.legacy_profile) / "storage" / "secrets" / "backup-key").unlink()
    code, deps = secrets_only(layout, environ(PHI_IMPORT_LEGACY="1"))
    assert lines(deps)[-1] == {"service": "init", "code": "legacy_missing", "name": "backup-key"}
    (Path(layout.legacy_profile) / "storage" / "secrets" / "backup-key").write_bytes(b"x" * 31)
    code, deps = secrets_only(layout, environ(PHI_IMPORT_LEGACY="1"))
    assert lines(deps)[-1] == {"service": "init", "code": "legacy_invalid", "name": "backup-key"}
    assert all(not any(p.iterdir()) for p in (tmp_path / "secrets").iterdir())


def test_legacy_certificate_for_another_address_is_refused(tmp_path):
    layout = make_layout(tmp_path)
    write_legacy(layout, address=OTHER_IP)
    code, deps = secrets_only(layout, environ(PHI_IMPORT_LEGACY="1"))
    assert (code, codes(deps)[-1]) == (init.EXIT_REFUSED, "cert_ip_mismatch")
    assert all(not any(p.iterdir()) for p in (tmp_path / "secrets").iterdir())


# --------------------------------------------------------------------------- configuration


def test_config_system_is_rewritten_when_it_differs(tmp_path):
    layout = make_layout(tmp_path)
    assert secrets_only(layout)[0] == init.EXIT_OK
    storage = tmp_path / "config-system" / "storage.json"
    expected = storage.read_bytes()
    storage.write_text(json.dumps({**EXPECTED_STORAGE, "postgres": {"host": "evil"}}), "utf-8")
    (tmp_path / "config-system" / "profile.json").unlink()
    code, _deps = secrets_only(layout)
    assert code == init.EXIT_OK
    assert storage.read_bytes() == expected
    assert (tmp_path / "config-system" / "profile.json").is_file()


def test_profile_network_is_kept_when_it_holds_the_address(tmp_path):
    layout = make_layout(tmp_path)
    (tmp_path / "config-system" / "profile.json").write_text(
        json.dumps({"bind": RECEIVER_IP, "network": "192.168.48.0/21", "port": 9000}), "utf-8"
    )
    assert secrets_only(layout)[0] == init.EXIT_OK
    profile = json.loads((tmp_path / "config-system" / "profile.json").read_text("utf-8"))
    assert profile == {"bind": RECEIVER_IP, "network": "192.168.48.0/21", "port": 8743}


def test_existing_config_ui_is_never_overwritten_and_invalid_is_a_warning(tmp_path):
    layout = make_layout(tmp_path)
    ui = tmp_path / "config-ui" / "research-ui.json"
    ui.write_text(json.dumps({"version": 1, "chat": {"enabled": "yes"}}), "utf-8")
    owner_choice = json.dumps({"version": 1, "ai": {"daily_usd": "1.50"}})
    (tmp_path / "config-ui" / "research.json").write_text(owner_choice, "utf-8")
    code, deps = secrets_only(layout)
    assert code == init.EXIT_OK
    assert json.loads(ui.read_text("utf-8")) == {"version": 1, "chat": {"enabled": "yes"}}
    assert (tmp_path / "config-ui" / "research.json").read_text("utf-8") == owner_choice
    assert {"service": "init", "code": "config_ui_invalid", "name": "research-ui.json"} in lines(
        deps
    )
    assert {"service": "init", "code": "config_ui_invalid", "name": "research.json"} not in (
        lines(deps)
    )


def test_config_ui_owner_and_size_refusals(tmp_path):
    layout = make_layout(tmp_path, config_ui_owners=frozenset({99999}))
    (tmp_path / "config-ui" / "research.json").write_text("{}", "utf-8")
    code, deps = secrets_only(layout)
    assert code == init.EXIT_REFUSED
    assert lines(deps)[-2:] == [
        {"service": "init", "code": "refused_owner", "name": "research.json"},
        {"service": "init", "code": "config_ui_refused", "name": "research.json"},
    ]
    layout = make_layout(tmp_path / "big")
    (tmp_path / "big" / "config-ui" / "research-ui.json").write_bytes(
        b" " * (init.MAX_CONFIG_BYTES + 1)
    )
    code, deps = secrets_only(layout)
    assert code == init.EXIT_REFUSED
    assert "refused_size" in codes(deps)


def test_config_ui_link_and_folder_are_refused(tmp_path):
    layout = make_layout(tmp_path)
    (tmp_path / "config-ui" / "research.json").mkdir()
    code, deps = secrets_only(layout)
    assert (code, codes(deps)[-1]) == (init.EXIT_REFUSED, "config_ui_refused")
    (tmp_path / "config-ui" / "research.json").rmdir()
    target = tmp_path / "elsewhere.json"
    target.write_text("{}", "utf-8")
    try:
        (tmp_path / "config-ui" / "research.json").symlink_to(target)
    except OSError:
        pytest.skip("symbolic links are not available to this user")
    code, deps = secrets_only(layout)
    assert code == init.EXIT_REFUSED
    assert "refused_link" in codes(deps)
    assert target.read_text("utf-8") == "{}"


def test_folder_create_never_replaces(tmp_path):
    with init.Folder(tmp_path) as folder:
        assert folder.create("a.json", b"one", 0o644) is True
        assert folder.create("a.json", b"two", 0o644) is False
        assert folder.read("a.json", 10) == b"one"
        folder.replace("a.json", b"three", 0o644)
        assert folder.read("a.json", 10) == b"three"
        assert folder.read("missing.json", 10) is None
        with pytest.raises(ValueError):
            folder.read("../a.json", 10)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["a.json"]


# --------------------------------------------------------------------------- waits and seams


def test_postgres_unreachable_is_exit_4(tmp_path):
    import psycopg

    layout = make_layout(tmp_path)
    clock = Clock()

    def refused(database, role, password):
        raise psycopg.OperationalError("connection refused")

    deps = fake_deps(layout, connect=refused, monotonic=clock.monotonic, sleep=clock.sleep)
    assert init.run(deps, environ()) == init.EXIT_UNAVAILABLE
    assert codes(deps)[-1] == "postgres_unreachable"
    assert clock.sleeps  # it waited before giving up


def test_postgres_auth_failure_is_a_refusal(tmp_path):
    import psycopg

    layout = make_layout(tmp_path)

    def denied(database, role, password):
        raise psycopg.OperationalError('FATAL:  password authentication failed for user "x"')

    deps = fake_deps(layout, connect=denied)
    assert init.run(deps, environ()) == init.EXIT_REFUSED
    assert codes(deps)[-1] == "postgres_auth_failed"
    assert "FATAL" not in deps.out.getvalue()


class FakeResponse:
    def __init__(self, status: int, body: object) -> None:
        self.status = status
        self._body = body if isinstance(body, bytes) else json.dumps(body).encode()

    def read(self, limit: int) -> bytes:
        return self._body[:limit]


class FakeQdrant:
    """Answers per path; records the api-key header of each request."""

    def __init__(self, answers: dict[str, tuple[int, object]]) -> None:
        self.answers = answers
        self.keys: list[str | None] = []

    def __call__(self, host, port, timeout):
        assert (host, port) == ("qdrant", 6333)
        fake = self

        class Connection:
            def request(self, method, path, headers):
                assert method == "GET"
                fake.keys.append(headers.get("api-key"))
                self.path = path

            def getresponse(self):
                if self.path not in fake.answers:
                    raise ConnectionRefusedError
                return FakeResponse(*fake.answers[self.path])

            def close(self):
                pass

        return Connection()


GOOD_QDRANT = {
    "/readyz": (200, b"all shards are ready"),
    "/": (200, {"title": "qdrant", "version": "1.20.3"}),
    "/collections": (200, {"result": {"collections": [{"name": "public_literature__x__v1"}]}}),
    "/aliases": (
        200,
        {"result": {"aliases": [
            {"alias_name": "public_literature", "collection_name": "public_literature__x__v1"}
        ]}},
    ),
}  # fmt: skip
QDRANT_VALUES = {"qdrant-api-key": b"k" * 40}


def test_qdrant_checks_pass_and_send_the_key():
    fake = FakeQdrant(GOOD_QDRANT)
    report = init.Report(io.StringIO())
    init.check_qdrant(init.Deps(qdrant_connection=fake), QDRANT_VALUES, report)
    assert report.counters["qdrant_collections"] == 1
    assert fake.keys[0] is None and set(fake.keys[1:]) == {"k" * 40}


@pytest.mark.parametrize(
    ("path", "answer", "expected"),
    [
        ("/", (200, {"version": "1.20.2"}), "qdrant_version_unsupported"),
        ("/", (200, {"version": "dev"}), "qdrant_version_unsupported"),
        ("/", (401, {}), "qdrant_auth_failed"),
        ("/collections", (200, {"result": {"collections": [{"name": "owner_notes"}]}}),
         "qdrant_collection_unexpected"),
        ("/aliases", (200, {"result": {"aliases": [
            {"alias_name": "notes", "collection_name": "public_x"}]}}),
         "qdrant_alias_unexpected"),
        ("/collections", (200, b"not json"), "qdrant_invalid_response"),
    ],
)  # fmt: skip
def test_qdrant_refusals(path, answer, expected):
    fake = FakeQdrant({**GOOD_QDRANT, path: answer})
    with pytest.raises(init.InitRefused) as caught:
        init.check_qdrant(init.Deps(qdrant_connection=fake), QDRANT_VALUES, init.Report(None))
    assert caught.value.code == expected


def test_qdrant_unreachable_is_exit_4_code():
    clock = Clock()
    fake = FakeQdrant({})
    deps = init.Deps(qdrant_connection=fake, monotonic=clock.monotonic, sleep=clock.sleep)
    with pytest.raises(init.InitUnavailable) as caught:
        init.check_qdrant(deps, QDRANT_VALUES, init.Report(io.StringIO()))
    assert caught.value.code == "qdrant_unreachable"


def test_qdrant_url_is_a_constant_or_loopback():
    for url in ("http://qdrant:6333", "http://127.0.0.1:41234"):
        init.QdrantProbe(url, None, FakeQdrant({}))
    for url in ("https://qdrant:6333", "http://evil:6333", "http://10.0.0.5:6333"):
        with pytest.raises(ValueError):
            init.QdrantProbe(url, None, FakeQdrant({}))


def test_backup_is_skipped_when_a_recent_set_exists():
    taken: list[str] = []
    now = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
    report = init.Report(io.StringIO())
    recent = init.Deps(backup=taken.append, newest_set_age=lambda n: timedelta(minutes=59),
                       clock=lambda: now)  # fmt: skip
    assert init._backup(recent, "pre-update", report) is False
    old = init.Deps(backup=taken.append, newest_set_age=lambda n: timedelta(minutes=61),
                    clock=lambda: now)  # fmt: skip
    assert init._backup(old, "pre-update", report) is True
    none = init.Deps(backup=taken.append, newest_set_age=lambda n: None, clock=lambda: now)
    assert init._backup(none, "pre-migration", report) is True
    assert taken == ["pre-update", "pre-migration"]
    assert report.counters["backups_taken"] == 2


def test_a_failed_backup_is_a_refusal_with_its_code():
    from api.platform.backup_jobs import BackupJobError

    def failing(kind):
        raise BackupJobError("dump_failed", 1)

    deps = init.Deps(backup=failing, newest_set_age=lambda n: None)
    report = init.Report(io.StringIO())
    with pytest.raises(init.InitRefused) as caught:
        init._backup(deps, "pre-update", report)
    assert (caught.value.code, caught.value.name) == ("backup_failed", "pre-update")
    assert '"name":"dump_failed"' in report.out.getvalue()


def test_catalogue_count_keys_cover_receiver_init_and_migration():
    from api.platform import legacy_import, serve

    keys = init.count_keys()
    assert keys["counters:receiver"] == tuple(serve.COUNTER_KEYS["receiver"])
    assert keys["counters:init"] == init.INIT_COUNTER_KEYS
    for scope, values in legacy_import.MIGRATION_COUNT_KEYS.items():
        assert keys[scope] == tuple(values)
    assert all(scope.startswith(("counters:", "migration:")) for scope in keys)


def test_no_line_carries_a_secret(tmp_path):
    layout = make_layout(tmp_path)
    legacy = write_legacy(layout)
    code, deps = secrets_only(layout, environ(PHI_IMPORT_LEGACY="1"))
    assert code == init.EXIT_OK
    text = deps.out.getvalue()
    for value in legacy.values():
        assert value.decode("latin-1").strip() not in text
    assert str(tmp_path) not in text
    for line in lines(deps):
        assert set(line) <= {"service", "code", "name", "counts"}


def test_main_parses_the_secrets_only_option(tmp_path):
    layout = make_layout(tmp_path)
    deps = fake_deps(layout)
    assert init.main(["--secrets-only"], deps=deps, environ=environ()) == init.EXIT_OK
    assert codes(deps)[-1] == "done"
    with pytest.raises(SystemExit):
        init.main(["--unknown"], deps=deps, environ=environ())


# --------------------------------------------------------------------------- full runs


@pytest.fixture
def platform_server(postgres_server, ops_cluster, ops_schema, qdrant_server):
    """Three fresh ``phi_test_*`` names on the harness server; everything is put back after."""
    import psycopg
    from psycopg.conninfo import conninfo_to_dict

    admin = conninfo_to_dict(postgres_server.conninfo)
    if admin.get("user") != "postgres" or not admin.get("password"):
        pytest.skip("needs the disposable harness server's postgres superuser")
    token = secrets.token_hex(4)
    databases = init.Databases(
        health=f"phi_test_init_h_{token}",
        research=f"phi_test_init_r_{token}",
        ops=f"phi_test_init_o_{token}",
        admin=admin.get("dbname") or "postgres",
    )
    for name in (databases.health, databases.research, databases.ops):
        postgres_server._created.add(name)  # the harness drops them, also on failure

    def public_rights():
        with postgres_server.connect(autocommit=True) as conn:
            return conn.execute(
                "SELECT has_database_privilege('public', current_database(), 'CONNECT'), "
                "has_schema_privilege('public', 'public', 'USAGE')"
            ).fetchone()

    rights = public_rights()
    try:
        yield databases, admin["password"]
    finally:
        for name in (databases.health, databases.research, databases.ops):
            postgres_server.drop_database(name)
        ops_cluster.reset()
        with postgres_server.connect(autocommit=True) as conn:
            if rights[0]:
                conn.execute(
                    psycopg.sql.SQL("GRANT CONNECT ON DATABASE {} TO PUBLIC").format(
                        psycopg.sql.Identifier(databases.admin)
                    )
                )
            if rights[1]:
                conn.execute("GRANT USAGE ON SCHEMA public TO PUBLIC")
        assert public_rights() == rights


def harness_connect(server):
    import psycopg
    from psycopg.conninfo import make_conninfo

    def connect(database, role, password):
        return psycopg.connect(
            make_conninfo(
                server.conninfo_for(database),
                user=role,
                password=password,
                require_auth="scram-sha-256",
            ),
            autocommit=True,
            connect_timeout=10,
        )

    return connect


def seed_service_keys(layout: init.Layout, admin_password: str, qdrant_server) -> None:
    """The keys the disposable servers were started with, as Compose would provide them."""
    files = {
        ("postgres", "postgres-admin-password"): admin_password,
        ("qdrant", "qdrant-api-key"): qdrant_server.api_key,
        ("research", "qdrant-api-key"): qdrant_server.api_key,
        ("qdrant", "qdrant-read-key"): qdrant_server.read_key,
        ("dashboard-gen", "qdrant-read-key"): qdrant_server.read_key,
    }
    for (volume, name), value in files.items():
        (Path(layout.secrets) / volume / name).write_text(value, "ascii")


@pytest.mark.postgres
@pytest.mark.qdrant
def test_full_runs_against_disposable_servers(
    tmp_path, platform_server, postgres_server, qdrant_server
):
    from api.localdb.identity import read_identity
    from api.platform import jobs, serve

    databases, admin_password = platform_server
    layout = make_layout(tmp_path)
    seed_service_keys(layout, admin_password, qdrant_server)
    taken: list[str] = []
    ages: list[timedelta | None] = [None]

    def deps() -> init.Deps:
        return init.Deps(
            layout=layout,
            databases=databases,
            connect=harness_connect(postgres_server),
            qdrant_url=qdrant_server.url,
            backup=taken.append,
            newest_set_age=lambda now: ages[0],
            out=io.StringIO(),
        )

    def run(env=None) -> tuple[int, init.Deps]:
        d = deps()
        return init.run(d, env or environ()), d

    connect = harness_connect(postgres_server)

    def as_role(store: str, role: str, volume: str, name: str):
        return connect(databases.of(store), role, read_secret(layout, volume, name).decode())

    # 1. A fresh platform: everything is created; nothing holds data, so no backup.
    code, first = run()
    assert code == init.EXIT_OK, first.out.getvalue()
    assert taken == []
    with postgres_server.connect(autocommit=True) as conn:
        for name, owner in (
            (databases.health, "phi_migrator"),
            (databases.research, "phi_research_migrator"),
            (databases.ops, "phi_ops_migrator"),
        ):
            row = conn.execute(
                "SELECT datdba::regrole::text, has_database_privilege('public', datname, "
                "'CONNECT') FROM pg_database WHERE datname = %s",
                (name,),
            ).fetchone()
            assert row == (owner, False), name
        membership = conn.execute(
            "SELECT m.inherit_option, m.set_option, m.admin_option FROM pg_auth_members m "
            "WHERE m.member = 'phi_migrator'::regrole AND m.roleid = 'phi_app'::regrole"
        ).fetchone()
        assert membership == (True, False, False)
        assert not conn.execute(
            "SELECT pg_has_role('phi_migrator', 'pg_signal_backend', 'MEMBER')"
        ).fetchone()[0]
    # Every role logs in with its file (passwords were reset to the generated values).
    with as_role("health", "phi_app", "dashboard-gen", "app-password") as conn:
        assert conn.execute("SELECT current_user").fetchone()[0] == "phi_app"
    with as_role("health", "phi_migrator", "health", "migrator-password") as conn:
        identity = read_identity(conn, read_secret(layout, "core", "store-key"), "test")
        assert identity.data_class == "test"
    with as_role("research", "phi_research_job", "research", "research-job-password") as conn:
        assert conn.execute("SELECT data_class FROM research.store_identity").fetchone() == (
            "test",
        )
    with as_role("ops", "phi_ops_migrator", "health", "ops-migrator-password") as conn:
        heartbeat = conn.execute(
            "SELECT image_revision, state, reason_codes, counters FROM ops.service_heartbeat "
            "WHERE service = 'init'"
        ).fetchone()
        assert heartbeat[:3] == (REVISION, "ok", [])
        assert heartbeat[3]["migrations_applied"] > 0
        steps = dict(conn.execute("SELECT step, state FROM ops.setup_step").fetchall())
        assert set(steps) == set(init.setup_steps()) and set(steps.values()) == {"todo"}
        kinds = {row[0] for row in conn.execute("SELECT kind FROM ops.job_kind")}
        assert kinds == set(jobs.load_registry().jobs)
        receiver_keys = {
            row[0]
            for row in conn.execute(
                "SELECT key FROM ops.count_key WHERE scope = 'counters:receiver'"
            )
        }
        assert receiver_keys == set(serve.COUNTER_KEYS["receiver"])
        assert conn.execute(
            "SELECT count(*) FROM ops.count_key WHERE scope = 'migration:secrets'"
        ).fetchone()[0]
    with as_role("ops", "phi_ops_receiver", "receiver-gen", "ops-receiver-password") as conn:
        assert conn.execute("SELECT 1").fetchone() == (1,)

    # 2. Same revision again: idempotent, still no backup.
    files = snapshot(tmp_path)
    code, second = run()
    assert code == init.EXIT_OK, second.out.getvalue()
    assert taken == [] and snapshot(tmp_path) == files
    assert next(x for x in lines(second) if x["code"] == "migrations_ready")["counts"] == {
        "applied": 0
    }

    # 3. A new image revision: a pre-update set first, unless a set is under an hour old.
    ages[0] = timedelta(minutes=10)
    code, third = run(environ(PHI_REV="def5678"))
    assert code == init.EXIT_OK and taken == []
    assert "pre-update_skipped_recent" in codes(third)
    ages[0] = None
    code, fourth = run(environ(PHI_REV="0123abc"))
    assert code == init.EXIT_OK and taken == ["pre-update"]
    order = codes(fourth)
    assert order.index("pre-update_backup_taken") < order.index("migrations_ready")
    code, fifth = run(environ(PHI_REV="0123abc"))
    assert code == init.EXIT_OK and taken == ["pre-update"]

    # 4. A store key that does not open the health identity is refused, before any backup;
    #    the heartbeat shows it without recording a new revision.
    core_key = Path(layout.secrets) / "core" / "store-key"
    os.chmod(core_key, 0o600)
    core_key.write_bytes(secrets.token_bytes(32))
    code, refused = run(environ(PHI_REV="fedcba9"))
    assert code == init.EXIT_REFUSED
    assert lines(refused)[-1] == {"service": "init", "code": "key_mismatch", "name": "health"}
    assert taken == ["pre-update"]
    with as_role("ops", "phi_ops_migrator", "health", "ops-migrator-password") as conn:
        assert conn.execute(
            "SELECT image_revision, state, reason_codes FROM ops.service_heartbeat "
            "WHERE service = 'init'"
        ).fetchone() == ("0123abc", "degraded", ["key_mismatch"])
    out = "".join(d.out.getvalue() for d in (first, second, third, fourth, fifth, refused))
    for volume, name in (("postgres", "postgres-admin-password"), ("health", "app-password")):
        assert read_secret(layout, volume, name).decode() not in out


@pytest.mark.postgres
@pytest.mark.qdrant
def test_wrong_admin_password_is_a_refusal(tmp_path, platform_server, postgres_server):
    databases, _ = platform_server
    layout = make_layout(tmp_path)
    (Path(layout.secrets) / "postgres" / "postgres-admin-password").write_text(
        secrets.token_urlsafe(24), "ascii"
    )
    deps = init.Deps(
        layout=layout,
        databases=databases,
        connect=harness_connect(postgres_server),
        out=io.StringIO(),
    )
    assert init.run(deps, environ()) == init.EXIT_REFUSED
    assert codes(deps)[-1] == "postgres_auth_failed"
    with postgres_server.connect(autocommit=True) as conn:
        assert not conn.execute(
            "SELECT EXISTS (SELECT FROM pg_database WHERE datname = %s)", (databases.health,)
        ).fetchone()[0]


@pytest.mark.parametrize(
    ("held", "pending", "previous", "known", "expected", "drill"),
    [
        ((), (), None, True, [], False),  # a fresh platform holds nothing
        (("health",), (), REVISION, True, [], False),
        (("health",), (), "0000aaa", True, ["pre-update"], False),
        (("health",), (), REVISION, False, ["pre-update"], False),  # unknown revision
        (("health", "ops"), ("ops",), REVISION, True, ["pre-migration"], True),
        (("health", "ops"), ("ops",), "0000aaa", True, ["pre-update"], True),
    ],
)
def test_backup_and_migration_decisions(monkeypatch, held, pending, previous, known, expected,
                                        drill):  # fmt: skip
    from types import SimpleNamespace

    taken: list[str] = []
    applied: list[tuple[str, int]] = []

    def read_store(deps, store):
        holds = store.name in held
        store.state = SimpleNamespace(applied={1: object()} if holds else {})
        store.plan = SimpleNamespace(pending=(object(),) if store.name in pending or not holds
                                     else ())  # fmt: skip

    def apply(deps, store, key):
        applied.append((store.name, len(taken)))
        return len(store.plan.pending)

    monkeypatch.setattr(init, "_read_store", read_store)
    monkeypatch.setattr(init, "_check_health_key", lambda deps, store, key: None)
    monkeypatch.setattr(init, "_previous_revision", lambda deps, ops: previous)
    monkeypatch.setattr(init, "_apply", apply)
    settings = init.Settings.from_env(environ())
    settings = init.Settings(**{**settings.__dict__, "revision_known": known})
    values = {name: b"p" * 24 for name in registry.ROLE_SECRETS.values()}
    values["store-key"] = b"k" * 32
    deps = init.Deps(backup=taken.append, newest_set_age=lambda now: None, out=io.StringIO())
    assert init.migrate_stores(deps, settings, values, init.Report(io.StringIO())) is drill
    assert taken == expected
    fresh = [name for name in init.STORES if name not in held]
    # Fresh stores are initialised before any backup; held stores migrate after it.
    assert [(n, k) for n, k in applied if n in fresh] == [(n, 0) for n in fresh]
    assert [(n, k) for n, k in applied if n in held] == [(n, len(expected)) for n in pending]
