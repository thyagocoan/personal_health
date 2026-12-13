"""CONT-08: research kinds on the platform worker (CONTAINER_PLATFORM.md 4.1, 4.5, 4.6, H1, M2).

Synthetic only. No database, no network: the reporter writes to a fake connection, transports
are fakes, the layout is a temporary directory and keys are canaries. The cancel test runs a
real child process and interrupts it as the worker does.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import signal
import subprocess
import sys
import textwrap
import time
import urllib.error
from datetime import time as clock_time
from pathlib import Path
from types import SimpleNamespace

import pytest

from api.platform import jobs, ops_store, progress, research_jobs, scheduler, worker
from api.research import config, embedding, job, model_client, spend

REPO = Path(__file__).resolve().parents[3]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from scripts import research_daily

CANARY = "sk-or-v1-CANARY0123456789abcdefCANARY0123456789abcdef"
PROXY_ENV = {"PHI_RUNTIME": "container", "HTTPS_PROXY": "http://egress-proxy:3128"}
OWNER_CREDENTIALS = {
    "app-password",
    "migrator-password",
    "store-key",
    "backup-key",
    "upload-token",
    "ops-migrator-password",
    "research-migrator-password",
}
SPECS = {spec.kind: spec for spec in research_jobs.JOBS}


# --------------------------------------------------------------------------- registry


def test_the_research_kinds_register_on_the_research_worker_only():
    registry = jobs.build_registry([research_jobs])
    assert set(registry.jobs) == {
        "research.daily", "research.resummarise", "research.verify", "research.model_fetch",
        "research.prices", "research.model_parity",
    }  # fmt: skip
    assert registry.for_worker("health") == []
    # EXAMS-08b registers the interval kind separately; it must not collide.
    assert "research.intervals" not in registry.jobs
    for spec in research_jobs.JOBS:
        assert spec.worker == "research"
        assert set(spec.db_roles) <= {"phi_research_job"}
        assert not set(spec.secret_names) & OWNER_CREDENTIALS, spec.kind
    daily = SPECS["research.daily"]
    assert daily.schedule == scheduler.Schedule(clock_time(14, 30))
    assert {SPECS[k].exclusive_group for k in ("research.daily", "research.resummarise",
                                               "research.model_parity", "research.prices")} == {
        "research.index"}  # fmt: skip
    assert daily.secret_names == ("qdrant-api-key", "openrouter-job-key", "research-job-password")


def test_registry_constants_are_pinned_to_the_research_values():
    assert research_jobs.RUN_PROGRESS_KEYS == job.RUN_PROGRESS_KEYS
    assert research_jobs.INTERVAL_PROGRESS_KEYS == job.INTERVAL_PROGRESS_KEYS
    assert set(job.RUN_PROGRESS_CODES) <= set(research_jobs.DAILY_STEP)
    assert set(job.BATCH_PROGRESS_CODES) <= set(research_jobs.DAILY_STEP)
    assert research_jobs.MAX_LIMIT == research_daily.MAX_INTERVAL_LIMIT
    assert research_jobs.JOB_KEY_SECRET == config.JOB_KEY_SECRET
    assert research_jobs.QDRANT_KEY_SECRET == config.QDRANT_KEY_SECRET
    assert research_jobs.DB_ROLE == config.JOB_ROLE
    years = research_daily.build_parser()._subparsers._group_actions[0].choices["run"]
    backfill = next(a for a in years._actions if a.dest == "backfill_years")
    assert max(backfill.choices) == research_jobs.MAX_BACKFILL_YEARS
    for name in ("research-job-password", "openrouter-job-key", "qdrant-api-key"):
        assert config.secret_env_name(name) == jobs.secret_env_name(name)


def test_every_progress_key_the_job_reports_is_allow_listed():
    daily = set(SPECS["research.daily"].progress_keys)
    assert set(job.RUN_PROGRESS_KEYS) <= daily
    assert {f"interval_{k}" for k in job.INTERVAL_PROGRESS_KEYS} <= daily
    assert set(SPECS["research.resummarise"].progress_keys) <= set(job.RUN_PROGRESS_KEYS)


def test_loading_the_registry_module_imports_nothing_from_the_research_package():
    code = (
        "import sys; sys.path.insert(0, sys.argv[1]);"
        "import api.platform.research_jobs as r; assert r.JOBS;"
        "bad = [m for m in sys.modules if m.startswith(('api.research', 'numpy', 'psycopg'))];"
        "print(','.join(bad))"
    )
    result = subprocess.run([sys.executable, "-I", "-c", code, str(REPO / "src")],
                            capture_output=True, text=True, timeout=120, check=True)  # fmt: skip
    assert result.stdout.strip() == ""


@pytest.mark.parametrize(
    ("kind", "params", "expected"),
    [
        ("research.daily", {}, ["run"]),
        ("research.daily", {"backfill_years": 5}, ["run", "--backfill-years", "5"]),
        ("research.resummarise", {"scope": "rejected", "limit": 20},
         ["resummarise", "--rejected-only", "--limit", "20"]),
        ("research.resummarise", {"scope": "all"}, ["resummarise"]),
        ("research.verify", {}, ["verify"]),
    ],
)  # fmt: skip
def test_argv_wraps_the_existing_command_and_parses(kind, params, expected):
    argv = jobs.build_argv(SPECS[kind], params, python="python")
    assert argv[:3] == ["python", "-m", "scripts.research_daily"]
    assert argv[3:] == expected
    args = research_daily.build_parser().parse_args(argv[3:])
    assert getattr(args, "home", None) is None  # no paths through argv (container layout)


def test_params_outside_the_allowlist_are_refused():
    with pytest.raises(jobs.ParamsError):
        jobs.build_argv(SPECS["research.daily"], {"backfill_years": 7})
    with pytest.raises(jobs.ParamsError):
        jobs.build_argv(SPECS["research.daily"], {"home": "/etc"})
    with pytest.raises(jobs.ParamsError):
        jobs.build_argv(SPECS["research.resummarise"], {"limit": 0})


# --------------------------------------------------------------------------- progress


class FakeConn:
    def __init__(self):
        self.statements: list[tuple] = []
        self.closed = False

    def execute(self, statement, params):
        self.statements.append((statement.split()[0], params))

    def close(self):
        self.closed = True


def _reporter(kind: str) -> tuple[progress.Reporter, FakeConn]:
    conn = FakeConn()
    reporter = progress.Reporter(7, SPECS[kind].counter_keys, lambda: conn, clock=lambda: 0.0,
                                 min_interval=0.0)  # fmt: skip
    return reporter, conn


def test_the_daily_progress_hook_writes_allow_listed_integer_counts():
    reporter, conn = _reporter("research.daily")
    hook = research_jobs.progress_hook(reporter, "research.daily")
    counts = dict.fromkeys(job.RUN_PROGRESS_KEYS, 3)
    hook("run.sources", counts)
    assert reporter._progress == {"phase": "run.sources", "step": 1, "steps": 4,
                                  "counts": counts}  # fmt: skip
    # The interval step's keys are prefixed, so its spend does not overwrite the run's.
    hook("intervals.item_batch", {**dict.fromkeys(job.INTERVAL_PROGRESS_KEYS, 1),
                                  "spend_microusd": 9})  # fmt: skip
    assert reporter._progress["counts"]["spend_microusd"] == 3
    assert reporter._progress["counts"]["interval_spend_microusd"] == 9
    assert reporter._progress["step"] == research_jobs.INTERVAL_STEP
    # Unknown keys and non-integers are dropped, never stored.
    hook("run.done", {"requests": 4, "title": 1, "fetched": 2.5})
    assert "title" not in reporter._progress["counts"]
    reporter.close()
    logs = [params for verb, params in conn.statements if verb == "INSERT"]
    assert [params[3] for params in logs] == ["run.done"]
    assert all(isinstance(v, int) for v in reporter._progress["counts"].values())


def test_the_hook_accepts_everything_the_job_itself_reports():
    # Feed the real job's progress values through the real reporter checks.
    cfg = config.JobConfig(home=Path("."), database=config.Database(
        "postgres", 5432, "phi_research", "phi_research_job", Path("pw")))  # fmt: skip
    reporter, _ = _reporter("research.daily")
    run = job.Job(cfg, job.Deps(progress=research_jobs.progress_hook(reporter, "research.daily")))
    run.counts["pubmed"]["items_new"] += 2
    run.counts["summaries"]["passed"] += 1
    run.summary_spend += spend.to_usd("0.00033")
    run._progress("run.summaries", run._run_progress())
    run._progress("intervals.done", run._interval_progress(5))
    assert run.notices == []  # nothing was refused by the reporter
    assert reporter._progress["counts"]["new_items"] == 2
    assert reporter._progress["counts"]["spend_microusd"] == 330
    assert reporter._progress["counts"]["interval_queued"] == 5
    assert "purged" not in run.counts  # reading progress adds no report sections


def test_hooks_fill_only_the_progress_hook_and_refuse_a_bad_proxy_first():
    reporter, _ = _reporter("research.daily")
    env = {**PROXY_ENV, progress.ENV_RUN_ID: "7", progress.ENV_KIND: "research.daily"}
    hooks = research_jobs.child_hooks(env, reporter=reporter)
    own = object()
    deps = hooks.apply(job.Deps(model_transport=own))
    assert deps.progress is hooks.progress and deps.model_transport is own
    # CONT-08b: the job's own transports and Qdrant client are used, never replaced.
    assert deps.egress_transport is None and deps.qdrant is None
    assert hooks.apply(deps) is deps  # nothing left to fill
    hooks.close()
    assert research_jobs.child_hooks({}) is None  # the host, outside a worker run
    container = research_jobs.child_hooks(PROXY_ENV)  # container mode, outside a worker run
    assert container is not None and container.progress is None
    assert container.apply(None) == job.Deps()
    for broken, code in (({"PHI_RUNTIME": "container"}, "proxy-missing"),
                         ({**PROXY_ENV, "HTTPS_PROXY": "http://u:p@egress-proxy:3128"},
                          "proxy-invalid")):  # fmt: skip
        with pytest.raises(config.ConfigError) as caught:
            research_jobs.child_hooks({**broken, progress.ENV_RUN_ID: "7"})
        assert caught.value.code == code


def test_the_container_bridges_are_gone():
    for name in ("service_qdrant", "egress_transport", "model_transport", "_proxy_connection"):
        assert not hasattr(research_jobs, name), name
    source = Path(research_jobs.__file__).read_text("utf-8")
    assert "._key" not in source and "HTTPSConnection" not in source


# --------------------------------------------------------------------------- owners and credentials


def _worker(tmp_path: Path, owner: str) -> worker.Worker:
    research_root = tmp_path / owner / "secrets-research"
    keys_root = tmp_path / owner / "keys-research-job"
    health_root = tmp_path / owner / "secrets-health"
    for root in (research_root, keys_root / "openrouter-job-key", health_root):
        root.mkdir(parents=True)
    (research_root / "research-job-password").write_text("synthetic\n", "utf-8")
    (research_root / "qdrant-api-key").write_text("synthetic\n", "utf-8")
    (keys_root / "openrouter-job-key" / "key").write_text(CANARY + "\n", "utf-8")
    # The owner's health credentials exist on the same machine, under another worker's root.
    for name in OWNER_CREDENTIALS:
        (health_root / name).write_text(f"{owner}-{name}\n", "utf-8")
    target = ops_store.OpsTarget(
        "postgres",
        5432,
        "phi_ops",
        "phi_ops_research",
        Path("/run/phi/secrets/research/ops-research-password"),
    )
    environ = {
        **PROXY_ENV,
        "PATH": "/usr/bin",
        "PHI_TZ": "UTC",
        "PHI_DATA_CLASS": "test",
        "OWNER_SYNTHETIC_NAME": owner,
        "PHI_LOCAL_DATABASE": f"phi_local_{owner}",
    }
    return worker.Worker("research", jobs.build_registry([research_jobs]), target=target,
                         zone=scheduler.load_zone("UTC"),
                         secret_roots=[research_root, keys_root], environ=environ)  # fmt: skip


def test_two_synthetic_owners_give_research_children_the_same_environment(tmp_path):
    a, b = _worker(tmp_path, "owner-a"), _worker(tmp_path, "owner-b")
    for spec in research_jobs.JOBS:
        env_a, env_b = a.child_env(spec, 11), b.child_env(spec, 11)
        normalised = [
            {k: v.replace(str(tmp_path / owner), "<root>") for k, v in env.items()}
            for env, owner in ((env_a, "owner-a"), (env_b, "owner-b"))
        ]
        assert normalised[0] == normalised[1], spec.kind
        text = json.dumps(normalised[0])
        assert "owner-a" not in text
        assert "phi_local" not in text
        assert not any(name in text for name in ("APP_PASSWORD", "STORE_KEY", "MIGRATOR"))
        assert env_a["HTTPS_PROXY"] == "http://egress-proxy:3128"


def test_two_synthetic_owners_produce_identical_egress(monkeypatch):
    """The bytes a research child sends depend on the request only, never on the owner.

    The job's own real transport (``research.egress.https_transport``) runs with
    ``http.client.HTTPSConnection`` replaced by a fake: no socket is opened.
    """
    from datetime import date

    from api.research import egress
    from api.research.sources import Window, pubmed

    captured: dict[str, list] = {}
    for owner in ("owner-a", "owner-b"):
        made: list = []

        class Conn:
            def __init__(self, host, port, *, timeout, context=None, _made=made):
                self.calls = [("connect", host, port)]
                _made.append(self)

            def set_tunnel(self, host, port=None, headers=None):
                self.calls.append(("tunnel", host, port, headers))

            def request(self, method, target, body=None, headers=None):
                self.calls.append(("request", method, target, body, sorted(headers.items())))

            def getresponse(self):
                stream = io.BytesIO(b'{"esearchresult": {"count": "0", "idlist": []}}')
                return SimpleNamespace(
                    status=200,
                    read=stream.read,
                    getheaders=lambda: [("Content-Type", "application/json")],
                )

            def close(self):
                pass

        monkeypatch.setattr(egress.http.client, "HTTPSConnection", Conn)
        for key, value in {**PROXY_ENV, "OWNER_SYNTHETIC_NAME": owner}.items():
            monkeypatch.setenv(key, value)
        monkeypatch.delenv(egress.OFFLINE_VARIABLE, raising=False)
        monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)  # this test body only
        client = egress.EgressClient(sleep=lambda _: None)  # the default, real transport
        window = Window(date(2026, 12, 1), date(2026, 12, 11))
        client.get(
            pubmed.HOST, pubmed.ESEARCH, pubmed.esearch_params("vitamin d[mh]", window), kind="json"
        )
        captured[owner] = [conn.calls for conn in made]
    assert captured["owner-a"] == captured["owner-b"]
    assert captured["owner-a"][0][0] == ("connect", "egress-proxy", 3128)
    assert captured["owner-a"][0][1][:3] == ("tunnel", "eutils.ncbi.nlm.nih.gov", 443)


def test_research_kinds_never_connect_to_phi_local(tmp_path):
    layout = config.ContainerLayout(
        home=tmp_path / "home",
        ui_config=tmp_path / "ui",
        job_secrets=tmp_path / "s",
        job_keys=tmp_path / "k",
    )
    layout.home.mkdir()
    cfg = config.load(environ=PROXY_ENV, layout=layout, checkout=tmp_path / "checkout")
    assert cfg.database.name == "phi_research" and cfg.database.role == "phi_research_job"
    assert config._DATABASE.fullmatch("phi_local") is None
    for spec in research_jobs.JOBS:
        assert "phi_app" not in spec.db_roles and "phi_migrator" not in spec.db_roles


# --------------------------------------------------------------------------- cancel (4.5)

CHILD = textwrap.dedent(
    """
    import sys, time
    from pathlib import Path
    root, home = sys.argv[1], Path(sys.argv[2])
    sys.path[:0] = [root + "/src", root]
    from api.research import config, job
    from scripts import research_daily

    config.CONTAINER = config.ContainerLayout(home=home, ui_config=home / "ui",
                                              job_secrets=home / "s", job_keys=home / "k")

    def connect(autocommit):
        print("ready", file=sys.stderr, flush=True)
        while True:
            time.sleep(0.05)

    sys.exit(research_daily.main(["run"], job.Deps(connect=connect, storage_wait_seconds=0)))
    """
)


def test_cancel_interrupts_the_daily_child_with_exit_2_and_maps_to_cancelled(tmp_path):
    home = tmp_path / "research-home"
    home.mkdir()
    env = {k: v for k, v in os.environ.items() if k not in {"PYTHONPATH", "PYTEST_CURRENT_TEST"}}
    env.update(PROXY_ENV)
    env[progress.ENV_RUN_ID] = "41"  # a worker run; no ops connection, so no reporter
    kwargs: dict = {}
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    child = subprocess.Popen(
        [sys.executable, "-c", CHILD, str(REPO), str(home)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, **kwargs,
    )  # fmt: skip
    try:
        deadline = time.monotonic() + 120
        line = b""
        while b"ready" not in line and time.monotonic() < deadline:
            line = child.stderr.readline()
            if not line and child.poll() is not None:
                break
        assert b"ready" in line, child.stderr.read().decode(errors="replace")[-2000:]
        if os.name == "nt":
            child.send_signal(signal.CTRL_BREAK_EVENT)
        else:
            os.killpg(child.pid, signal.SIGINT)
        out, _ = child.communicate(timeout=60)
    finally:
        if child.poll() is None:
            child.kill()
    assert child.returncode == jobs.EXIT_PARTIAL
    codes = jobs.child_error_codes(out)
    assert codes == ["interrupted"]
    state, stored = worker.run_outcome(child.returncode, reason="cancel", escalated=False,
                                       error_codes=codes)  # fmt: skip
    assert state == "cancelled" and stored == ["interrupted"]


def test_research_daily_refuses_a_home_in_container_mode(monkeypatch, capsys):
    for key, value in PROXY_ENV.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv(progress.ENV_RUN_ID, raising=False)
    assert research_daily.main(["status", "--home", "/var/lib/elsewhere"]) == 3
    assert json.loads(capsys.readouterr().out)["error_codes"] == ["home-fixed-in-container"]
    monkeypatch.setenv("HTTPS_PROXY", "")
    assert research_daily.main(["status"]) == 3
    assert json.loads(capsys.readouterr().out)["error_codes"] == ["proxy-missing"]


# --------------------------------------------------------------------------- model kinds


def _layout(tmp_path: Path) -> config.ContainerLayout:
    layout = config.ContainerLayout(
        home=tmp_path / "research-home",
        ui_config=tmp_path / "ui",
        job_secrets=tmp_path / "s",
        job_keys=tmp_path / "k",
    )
    layout.home.mkdir(exist_ok=True)
    return layout


def _files() -> tuple[tuple[embedding.PinnedFile, ...], dict[str, bytes]]:
    blobs = {"config.json": b'{"synthetic": true}', "model.onnx": b"\x07" * 300}
    pins = tuple(embedding.PinnedFile(name, len(data), hashlib.sha256(data).hexdigest())
                 for name, data in blobs.items())  # fmt: skip
    return pins, blobs


def _run(command: str, tmp_path: Path, **kwargs) -> tuple[int, dict]:
    out = io.StringIO()
    kwargs.setdefault("layout", _layout(tmp_path))
    code = research_jobs.main([command], environ=kwargs.pop("environ", PROXY_ENV), out=out,
                              **kwargs)  # fmt: skip
    return code, json.loads(out.getvalue())


def test_model_fetch_downloads_verifies_and_reports_counts(tmp_path):
    pins, blobs = _files()
    reporter, _conn = _reporter("research.model_fetch")
    asked = []

    def open_url(url):
        asked.append(url)
        return io.BytesIO(blobs[url.rsplit("/", 1)[1]])

    code, report = _run("model-fetch", tmp_path, open_url=open_url, files=pins, reporter=reporter)
    assert code == 0 and report["outcome"] == "done", report
    assert report["counts"] == {"files_total": 2, "files_done": 2, "files_downloaded": 2,
                                "bytes_total": 319, "bytes_done": 319}  # fmt: skip
    assert all(url.startswith("https://huggingface.co/") for url in asked)
    assert reporter._progress["counts"]["files_done"] == 2
    # A second run keeps the verified files and downloads nothing.
    code, report = _run("model-fetch", tmp_path, layout=config.ContainerLayout(
        home=tmp_path / "research-home"), open_url=open_url, files=pins)  # fmt: skip
    assert code == 0 and report["counts"]["files_downloaded"] == 0 and len(asked) == 2


def test_model_fetch_with_a_wrong_file_is_model_hash_mismatch(tmp_path):
    pins, blobs = _files()

    def open_url(url):
        name = url.rsplit("/", 1)[1]
        data = blobs[name]
        return io.BytesIO(data[:-1] + b"\x00" if name == "model.onnx" else data)

    code, report = _run("model-fetch", tmp_path, open_url=open_url, files=pins)
    assert (code, report["error_codes"]) == (3, ["model_hash_mismatch"])


def test_model_fetch_without_network_is_unavailable(tmp_path):
    pins, _ = _files()

    def open_url(url):
        raise urllib.error.URLError("synthetic")

    code, report = _run("model-fetch", tmp_path, open_url=open_url, files=pins)
    assert (code, report["error_codes"]) == (4, ["network-unavailable"])


def test_model_kinds_run_only_in_container_mode(tmp_path):
    code, report = _run("prices", tmp_path, environ={})
    assert (code, report["error_codes"]) == (3, ["container-only"])
    code, report = _run("bogus", tmp_path)
    assert (code, report["error_codes"]) == (3, ["usage"])


PRICE = {"prompt": "0.0000001", "completion": "0.0000005"}


def _lists_transport(compliant: bool = True):
    chat = sorted({m for f, m in spend.DEFAULT_MODELS.items() if f != "embed_bulk"})
    embed = spend.DEFAULT_MODELS["embed_bulk"]

    def send(request):
        if request.path == model_client.MODELS_PATH:
            data = [{"id": m, "canonical_slug": f"{m}-1", "pricing": PRICE} for m in chat]
        elif request.path == model_client.EMBEDDING_MODELS_PATH:
            data = [
                {
                    "id": embed,
                    "canonical_slug": f"{embed}-1",
                    "pricing": {"prompt": "0.00000001", "completion": "0"},
                }
            ]
        else:
            listed = chat if compliant else chat[1:]
            data = [
                {
                    "model_id": m,
                    "provider_name": "Google",
                    "tag": "google-vertex/global",
                    "pricing": PRICE,
                    "supported_parameters": ["response_format"],
                    "safety_retention": False,
                }
                for m in listed
            ]
            data.append(
                {
                    "model_id": embed,
                    "provider_name": "DeepInfra",
                    "tag": "deepinfra/fp32",
                    "pricing": {"prompt": "0.00000001", "completion": "0"},
                    "supported_parameters": [],
                    "safety_retention": False,
                }
            )
        return model_client.HttpResponse(
            200, json.dumps({"data": data}).encode(), {"Content-Type": "application/json"}
        )

    return send  # fmt: skip


def test_prices_refresh_writes_the_worker_table_and_reports_counts(tmp_path):
    code, report = _run("prices", tmp_path, transport=_lists_transport())
    assert code == 0, report
    total = len(set(spend.DEFAULT_MODELS.values()))
    assert report["counts"] == {"models_total": total, "models_compliant": total}
    assert (tmp_path / "research-home" / "ai" / "model-prices.json").is_file()


def test_prices_with_a_refused_model_fail_as_configuration(tmp_path):
    code, report = _run("prices", tmp_path, transport=_lists_transport(compliant=False))
    assert (code, report["error_codes"]) == (3, ["model-refused"])


def test_prices_without_network_are_unavailable(tmp_path):
    def down(request):
        raise OSError("synthetic")

    code, report = _run("prices", tmp_path, transport=down)
    assert (code, report["error_codes"]) == (4, ["network-unavailable"])


def test_prices_use_the_model_clients_own_transport_by_default(tmp_path, monkeypatch):
    # CONT-08b: no copied transport; `model_client.https_transport` is proxied in container mode.
    monkeypatch.setattr(model_client, "https_transport", _lists_transport())
    code, report = _run("prices", tmp_path)
    assert code == 0, report
    code, report = _run("prices", tmp_path, environ={"PHI_RUNTIME": "container"})
    assert (code, report["error_codes"]) == (3, ["proxy-missing"])


def test_parity_uses_only_the_job_key(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", CANARY)  # never read in container mode
    code, report = _run("model-parity", tmp_path, transport=_lists_transport())
    assert (code, report["error_codes"]) == (3, ["key-missing"])


def test_the_research_kinds_sit_beside_the_interval_kind_and_its_progress_is_unprefixed():
    from api.platform import intervals_jobspec

    registry = jobs.build_registry([research_jobs, intervals_jobspec])
    assert "research.intervals" in registry.jobs and "research.daily" in registry.jobs
    spec = registry.get("research.intervals")
    reporter = progress.Reporter(3, spec.counter_keys, FakeConn, clock=lambda: 0.0)
    hook = research_jobs.progress_hook(reporter, "research.intervals")
    hook("intervals.item_batch", dict.fromkeys(job.INTERVAL_PROGRESS_KEYS, 2))
    assert reporter._progress["counts"] == dict.fromkeys(job.INTERVAL_PROGRESS_KEYS, 2)
    assert "step" not in reporter._progress
