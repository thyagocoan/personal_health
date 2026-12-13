"""CONT-08: research configuration, keys and egress in container mode (CONTAINER_PLATFORM §2.4,
§4.10, §4.11, §5.3, H1, M1, M2).

Synthetic only: every layout is a temporary directory, every key a canary, and every network
call goes to a fake connection. Nothing reads `.env`, the private profile or a real volume.
"""

from __future__ import annotations

import io
import json
import sys
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar

import pytest

from api import openrouter_client
from api.research import config, embedding, job, model_client

CANARY = "sk-or-v1-CANARY0123456789abcdefCANARY0123456789abcdef"
LAB_CANARY = "sk-or-v1-LABCANARY456789abcdefLABCANARY456789abcdef"
PROXY = "http://egress-proxy:3128"


def _layout(tmp_path: Path) -> config.ContainerLayout:
    layout = config.ContainerLayout(
        home=tmp_path / "research-home",
        ui_config=tmp_path / "config-ui",
        job_secrets=tmp_path / "secrets-research",
        job_keys=tmp_path / "keys-research-job",
        ui_secrets=tmp_path / "secrets-dashboard-gen",
        ui_keys=tmp_path / "keys-dashboard",
    )
    for path in (layout.home, layout.ui_config, layout.job_secrets, layout.job_keys):
        path.mkdir(parents=True)
    return layout


def _env(**extra: str) -> dict[str, str]:
    return {"PHI_RUNTIME": "container", "HTTPS_PROXY": PROXY, **extra}


def _never_called():
    raise AssertionError("the lab key must not be consulted in container mode")


def _write_key(path: Path, value: str = CANARY) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value + "\n", encoding="utf-8")
    return path


# ---------------------------------------------------------------------- job configuration


def test_container_load_uses_code_constant_hosts_and_the_fixed_layout(tmp_path):
    layout = _layout(tmp_path)
    research = {
        "version": 1,
        # A tampered or migrated host value in config-ui is ignored, never used (M2).
        "qdrant": {"url": "http://198.51.100.7:6333", "api_key_file": "../../etc/x"},
        "ai": {"daily_usd": "1.50", "concurrency": 2},
        "run": {"max_minutes": 60, "fetch_minutes": 30},
    }
    (layout.ui_config / config.CONFIG_FILE).write_text(json.dumps(research), encoding="utf-8")
    cfg = config.load(environ=_env(), layout=layout, checkout=tmp_path / "checkout")
    assert cfg.container is True and cfg.config_file_present is True
    assert cfg.home == layout.home.resolve()
    database = cfg.database
    assert (database.host, database.port, database.name, database.role) == (
        "postgres", 5432, "phi_research", "phi_research_job",
    )  # fmt: skip
    assert database.password_file == layout.job_secrets / "research-job-password"
    assert cfg.qdrant_url == "http://qdrant:6333"
    assert cfg.qdrant_key_file == layout.job_secrets / "qdrant-api-key"
    assert cfg.job_key_file == layout.job_keys / "openrouter-job-key" / "key"
    assert cfg.ai.caps.daily_usd == Decimal("1.50") and cfg.ai.concurrency == 2
    assert (cfg.max_minutes, cfg.fetch_minutes) == (60, 30)
    assert cfg.expect_class == "research"
    # The price table and ledger the worker writes stay in its own research home.
    assert cfg.price_file == cfg.home / "ai" / "model-prices.json"


def test_container_defaults_apply_without_research_json_and_no_storage_file_is_read(tmp_path):
    layout = _layout(tmp_path)
    cfg = config.load(environ=_env(), layout=layout, checkout=tmp_path / "checkout")
    assert cfg.config_file_present is False
    assert not (layout.home / config.STORAGE_FILE).exists()
    assert cfg.database.name == "phi_research"


def test_container_never_accepts_phi_local_from_config_ui(tmp_path):
    # The job's database is a constant; nothing in config-ui can name phi_local (4.1).
    layout = _layout(tmp_path)
    data = {"postgres": {"database": "phi_local"}}
    (layout.ui_config / config.CONFIG_FILE).write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(config.ConfigError) as caught:
        config.load(environ=_env(), layout=layout, checkout=tmp_path / "checkout")
    assert caught.value.code == "config-unknown-key:root"


def test_container_refuses_an_explicit_home(tmp_path):
    layout = _layout(tmp_path)
    with pytest.raises(config.ConfigError) as caught:
        config.load(layout.home, environ=_env(), layout=layout)
    assert caught.value.code == "home-fixed-in-container"


def test_container_home_must_exist_and_stay_outside_the_checkout(tmp_path):
    layout = _layout(tmp_path)
    missing = config.ContainerLayout(home=tmp_path / "nowhere", ui_config=layout.ui_config)
    with pytest.raises(config.ConfigError) as caught:
        config.load(environ=_env(), layout=missing)
    assert caught.value.code == "home-missing"
    with pytest.raises(config.ConfigError) as caught:
        config.load(environ=_env(), layout=layout, checkout=tmp_path)
    assert caught.value.code == "home-inside-checkout"


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, "research"), ("real", "research"), ("test", "test"), ("TEST", "test")],
)
def test_container_identity_follows_the_data_class(tmp_path, value, expected):
    layout = _layout(tmp_path)
    env = _env() if value is None else _env(PHI_DATA_CLASS=value)
    cfg = config.load(environ=env, layout=layout, checkout=tmp_path / "checkout")
    assert cfg.expect_class == expected


def test_container_refuses_an_unknown_data_class(tmp_path):
    with pytest.raises(config.ConfigError) as caught:
        config.load(environ=_env(PHI_DATA_CLASS="other"), layout=_layout(tmp_path))
    assert caught.value.code == "data-class-invalid"


def test_host_mode_is_unchanged_by_the_container_variables(tmp_path):
    # Without PHI_RUNTIME=container, HTTPS_PROXY is ignored and the host loader runs.
    assert config.container_mode({"HTTPS_PROXY": PROXY}) is False
    assert config.https_proxy({"HTTPS_PROXY": PROXY}) is None
    with pytest.raises(config.ConfigError) as caught:
        config.load(tmp_path / "missing", environ={}, profile=tmp_path / "p",
                    checkout=tmp_path / "c")  # fmt: skip
    assert caught.value.code == "home-missing"


# ---------------------------------------------------------------------- keys


def test_container_job_key_is_the_only_key_and_the_lab_key_is_never_read(tmp_path):
    layout = _layout(tmp_path)
    cfg = config.load(environ=_env(), layout=layout, checkout=tmp_path / "checkout")
    choice = config.choose_key(cfg, lab_key=_never_called)
    assert (choice.key, choice.source, choice.reason, choice.notice) == (
        None, "none", "key-missing", None,
    )  # fmt: skip
    _write_key(layout.job_keys / "openrouter-job-key" / "key")
    choice = config.choose_key(cfg, lab_key=_never_called)
    assert choice.source == "job" and choice.key.same_as(model_client.ApiKey(CANARY))
    assert CANARY not in repr(choice) and CANARY not in repr(cfg)


def test_container_job_key_path_comes_from_the_platform_variable(tmp_path):
    layout = _layout(tmp_path)
    handed = _write_key(tmp_path / "handed" / "openrouter-job-key" / "key")
    env = _env(PHI_SECRET_OPENROUTER_JOB_KEY=str(handed),
               PHI_SECRET_RESEARCH_JOB_PASSWORD=str(tmp_path / "pw"),
               PHI_SECRET_QDRANT_API_KEY=str(tmp_path / "qk"))  # fmt: skip
    cfg = config.load(environ=env, layout=layout, checkout=tmp_path / "checkout")
    assert cfg.job_key_file == handed
    assert cfg.database.password_file == tmp_path / "pw"
    assert cfg.qdrant_key_file == tmp_path / "qk"
    assert config.choose_key(cfg, lab_key=_never_called).source == "job"


def test_container_unreadable_job_key_is_refused_not_replaced(tmp_path):
    layout = _layout(tmp_path)
    (layout.job_keys / "openrouter-job-key" / "key").mkdir(parents=True)  # present, unreadable
    cfg = config.load(environ=_env(), layout=layout, checkout=tmp_path / "checkout")
    choice = config.choose_key(cfg, lab_key=_never_called)
    assert choice.key is None and choice.reason.startswith("job-key-")


def test_a_relative_secret_path_is_refused(tmp_path):
    with pytest.raises(config.ConfigError) as caught:
        config.secret_file("openrouter-job-key", tmp_path, owner_key=True,
                           environ={"PHI_SECRET_OPENROUTER_JOB_KEY": "relative/key"})  # fmt: skip
    assert caught.value.code == "secret-path-invalid"


def test_lab_key_in_container_mode_comes_only_from_its_key_file(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text(f"OPENROUTER_API_KEY={LAB_CANARY}\n", encoding="utf-8")
    key_file = tmp_path / "keys-dashboard" / "openrouter-lab-key" / "key"
    environ = {"PHI_RUNTIME": "container", "OPENROUTER_API_KEY": LAB_CANARY,
               "PHI_SECRET_OPENROUTER_LAB_KEY": str(key_file)}  # fmt: skip
    # Neither the process variable nor `.env` counts in container mode.
    assert openrouter_client.config_status(env_file, environ) == (None, "key-missing")
    _write_key(key_file)
    found, problem = openrouter_client.config_status(env_file, environ)
    assert problem is None and found.key == CANARY
    key_file.write_bytes(b"\xff\xfe\x00bad")
    assert openrouter_client.config_status(env_file, environ)[1] in {
        "key-unreadable",
        "key-invalid",
    }
    # On the host the existing order applies (process variable, then `.env`).
    assert openrouter_client.config_status(env_file, {})[0].key == LAB_CANARY


def test_lab_key_default_path_is_the_dashboard_key_volume():
    assert openrouter_client.CONTAINER_LAB_KEY_FILE.as_posix() == (
        "/run/phi/keys/keys-dashboard/openrouter-lab-key/key"
    )


# ---------------------------------------------------------------------- proxy (H1)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("http://egress-proxy:3128", ("egress-proxy", 3128)),
        ("http://egress-proxy:3129/", ("egress-proxy", 3129)),
        ("http://172.29.31.10:3128", ("172.29.31.10", 3128)),
    ],
)
def test_proxy_setting_is_parsed_in_container_mode(value, expected):
    assert config.https_proxy({"PHI_RUNTIME": "container", "HTTPS_PROXY": value}) == expected


@pytest.mark.parametrize(
    ("value", "code"),
    [
        ("", "proxy-missing"),
        ("https://egress-proxy:3128", "proxy-invalid"),
        ("http://user:pw@egress-proxy:3128", "proxy-invalid"),
        ("http://egress-proxy", "proxy-invalid"),
        ("http://egress-proxy:3128/path", "proxy-invalid"),
        ("http://[::1]:3128", "proxy-invalid"),
        ("http://egress-proxy:99999", "proxy-invalid"),
    ],
)
def test_proxy_setting_that_is_missing_or_malformed_is_refused(tmp_path, value, code):
    env = {"PHI_RUNTIME": "container", "HTTPS_PROXY": value}
    with pytest.raises(config.ConfigError) as caught:
        config.https_proxy(env)
    assert caught.value.code == code
    with pytest.raises(config.ConfigError) as caught:
        config.load(environ=env, layout=_layout(tmp_path), checkout=tmp_path / "checkout")
    assert caught.value.code == code


class FakeConnection:
    """Records how an HTTPS connection is built and used; answers one canned response."""

    made: ClassVar[list[FakeConnection]] = []

    def __init__(self, host, port, *, timeout, context=None):
        self.host, self.port, self.timeout, self.context = host, port, timeout, context
        self.tunnel = None
        self.sent: list[tuple] = []
        self.closed = False
        self.sock = SimpleNamespace(settimeout=lambda value: None)
        FakeConnection.made.append(self)

    def set_tunnel(self, host, port=None, headers=None):
        self.tunnel = (host, port)

    def connect(self):
        pass

    def request(self, method, target, body=None, headers=None):
        self.sent.append((method, target, body, dict(headers or {})))

    def getresponse(self):
        payload = b'{"ok": true}'
        stream = io.BytesIO(payload)
        headers = [("Content-Type", "application/json"), ("Content-Length", str(len(payload))),
                   ("Set-Cookie", "tracking=1")]  # fmt: skip
        return SimpleNamespace(
            status=200,
            getheaders=lambda: headers,
            getheader=lambda name: dict(headers).get(name),
            read=stream.read,
            read1=stream.read,
        )

    def close(self):
        self.closed = True


@pytest.fixture
def fake_connection():
    FakeConnection.made = []
    return FakeConnection


def test_proxy_tunnel_for_the_lab_cross_check(fake_connection):
    import ssl

    environ = {"PHI_RUNTIME": "container", "HTTPS_PROXY": PROXY}
    conn = openrouter_client.https_connection(
        openrouter_client.HOST, timeout=5, context=ssl.create_default_context(),
        environ=environ, connection=fake_connection,
    )  # fmt: skip
    assert (conn.host, conn.port, conn.tunnel) == ("egress-proxy", 3128, ("openrouter.ai", 443))
    direct = openrouter_client.https_connection(
        openrouter_client.HOST, timeout=5, context=ssl.create_default_context(), environ={},
        connection=fake_connection,
    )  # fmt: skip
    assert (direct.host, direct.port, direct.tunnel) == ("openrouter.ai", 443, None)
    with pytest.raises(ValueError, match="proxy-missing"):
        openrouter_client.https_connection(
            openrouter_client.HOST, timeout=5, context=ssl.create_default_context(),
            environ={"PHI_RUNTIME": "container"}, connection=fake_connection,
        )  # fmt: skip


def _ui_data() -> dict:
    return {
        "version": 1,
        "postgres": {"host": "127.0.0.1", "port": 5442, "database": "phi_research",
                     "password_file": "secrets/research-ui-password"},
        "qdrant": {"url": "http://127.0.0.1:6343"},
        "research_home": "C:/Synthetic/ResearchHome",
        "ai": {"enabled": True},
        "chat": {"enabled": True},
    }  # fmt: skip


def test_dashboard_prices_come_from_its_own_table_never_the_worker_file(tmp_path):
    layout = _layout(tmp_path)
    (layout.ui_config / config.UI_CONFIG_FILE).write_text(json.dumps(_ui_data()), "utf-8")
    ui = config.load_ui(tmp_path / "ignored-profile", environ=_env(), layout=layout)
    assert ui.container and ui.ai.enabled and ui.chat.enabled
    worker_file = layout.home / "ai" / "model-prices.json"
    assert ui.price_file == layout.ui_config / "ai" / "dashboard-model-prices.json"
    assert ui.price_file != worker_file and not ui.price_file.is_relative_to(layout.home)
    # Hosts are constants; the file's loopback values are ignored (M2).
    assert (ui.database.host, ui.database.port, ui.database.role) == (
        "postgres", 5432, "phi_research_ui",
    )  # fmt: skip
    assert ui.database.password_file == layout.ui_secrets / "research-ui-password"
    assert ui.qdrant_url == "http://qdrant:6333"
    assert ui.qdrant_read_key_file == layout.ui_secrets / "qdrant-read-key"
    assert ui.research_home == layout.home  # models, mounted read-only
    assert ui.ask_key_file == layout.ui_keys / "openrouter-ask-key" / "key"
    assert ui.askme_key_file == layout.ui_keys / "openrouter-askme-key" / "key"


def test_dashboard_prices_on_the_host_are_unchanged(tmp_path):
    storage = tmp_path / "profile" / "storage"
    storage.mkdir(parents=True)
    data = _ui_data()
    data["research_home"] = str(tmp_path / "research-home")
    ui = config.parse_ui(storage, data, checkout=tmp_path / "checkout")
    assert not ui.container and ui.askme_key_file is None
    assert ui.price_file == tmp_path / "research-home" / "ai" / "model-prices.json"


def test_dashboard_container_config_refuses_phi_local_and_other_roles(tmp_path):
    layout = _layout(tmp_path)
    for patch, code in (
        ({"database": "phi_local"}, "ui-config-database-refused"),
        ({"role": "phi_app"}, "ui-config-role-refused"),
    ):
        data = _ui_data()
        data["postgres"].update(patch)
        (layout.ui_config / config.UI_CONFIG_FILE).write_text(json.dumps(data), "utf-8")
        with pytest.raises(config.ConfigError) as caught:
            config.load_ui(tmp_path, environ=_env(), layout=layout)
        assert caught.value.code == code


# ---------------------------------------------------------------------- model files (M1)


def _pinned(directory: Path) -> tuple[embedding.PinnedFile, ...]:
    import hashlib

    directory.mkdir(parents=True, exist_ok=True)
    pins = []
    for name, data in (("config.json", b'{"synthetic": 1}'), ("model.onnx", b"\x00" * 64)):
        (directory / name).write_bytes(data)
        pins.append(embedding.PinnedFile(name, len(data), hashlib.sha256(data).hexdigest()))
    return tuple(pins)


def test_model_hash_mismatch_is_refused_on_every_load_before_the_model_loads(tmp_path, monkeypatch):
    from api.platform import research_jobs

    directory = tmp_path / "models" / "e5"
    pins = _pinned(directory)
    embedding.verify_model_files(directory, pins)  # as fetched
    # Same size, one byte changed after the fetch: refused, and fastembed is never imported.
    (directory / "model.onnx").write_bytes(b"\x01" + b"\x00" * 63)
    monkeypatch.setitem(sys.modules, "fastembed", None)
    with pytest.raises(embedding.ModelIntegrityError) as caught:
        embedding.load_local_embedder(directory, files=pins)
    assert caught.value.code == "hash-mismatch"
    assert research_jobs._integrity(caught.value).code == "model_hash_mismatch"
    (directory / "model.onnx").write_bytes(b"\x00" * 65)
    with pytest.raises(embedding.ModelIntegrityError) as caught:
        embedding.verify_model_files(directory, pins)
    assert caught.value.code == "size-mismatch"
    assert research_jobs._integrity(caught.value).code == "model_hash_mismatch"


def test_model_hash_mismatch_stops_the_research_job_with_exit_3(tmp_path):
    def tampered():
        raise embedding.ModelIntegrityError("hash-mismatch", "model.onnx")

    cfg = config.JobConfig(
        home=tmp_path,
        database=config.Database("postgres", 5432, "phi_research", "phi_research_job",
                                 tmp_path / "pw"),
    )  # fmt: skip
    worker = job.Job(cfg, job.Deps(verify_model=tampered))
    with pytest.raises(job.JobError) as caught:
        worker._verify_model()
    assert (caught.value.code, caught.value.exit_code) == ("model-hash-mismatch", 3)
