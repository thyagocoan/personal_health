"""RESEARCH-11 boundaries without services: RT3 imports, configuration refusals, key choice,
the command line's exit codes and output, windows and PubMed notice parsing.

Everything is synthetic. No test reads the real research home, the private profile or `.env`:
every key source is injected, and every home is a temporary directory.
"""

from __future__ import annotations

import ast
import io
import itertools
import json
import re
import subprocess
import sys
from contextlib import redirect_stdout
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import psycopg
import pytest

from api.research import config, job, topics
from api.research.sources import Window

REPO = Path(__file__).resolve().parents[3]
RESEARCH = REPO / "src" / "api" / "research"
CANARY = "sk-or-v1-CANARY0123456789abcdefCANARY0123456789abcdef"
# RT3: the research package may import itself and only these pure lab modules (lead decision,
# RESEARCH-11): the exam catalogue for query expansion and the lab key's configuration status.
#
# OCR helpers pulled in by clinical_exams; stdlib only, no owner data (lead decision, EXAMS-08,
# 12 Dec 2026). They are only imported by the job, never called, so the research job's image
# needs no OCR tools.
OCR_HELPERS = ("api.ocr_service", "api.ocr_tesseract", "api.pdf_render_poppler")
ALLOWED_API = ("api.research", "api.clinical_exams", "api.openrouter_client", *OCR_HELPERS)

if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from scripts import research_daily

# ---------------------------------------------------------------------- RT3 import boundary


def _allowed(module: str) -> bool:
    return any(module == name or module.startswith(name + ".") for name in ALLOWED_API)


def _imports_of(source: str, package: list[str]) -> list[str]:
    """Absolute names of every `api` module the source imports, at any depth of the file."""
    found: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found += [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = package[: len(package) - node.level + 1]
                module = ".".join(base + ([node.module] if node.module else []))
            else:
                module = node.module or ""
            found.append(module)
            # `from api import x` and `from .. import x` name modules in the import list.
            found += [f"{module}.{alias.name}" for alias in node.names]
    return [name for name in found if name == "api" or name.startswith("api.")]


def _imports(path: Path) -> list[str]:
    package = list(path.relative_to(REPO / "src").parts[:-1])
    return _imports_of(path.read_text(encoding="utf-8"), package)


def test_research_package_imports_only_itself_and_the_allowed_lab_modules():
    files = sorted(RESEARCH.rglob("*.py"))
    assert len(files) > 20
    offending = {
        str(path.relative_to(REPO)): name
        for path in files
        for name in _imports(path)
        if name != "api" and not _allowed(name)
    }
    assert offending == {}


def test_the_boundary_covers_the_interval_modules():
    # EXAMS-08: the job now imports the interval extractor; both new modules are scanned.
    scanned = {path.name for path in RESEARCH.rglob("*.py")}
    assert {"interval_extract.py", "interval_phrases.py"} <= scanned
    for name in ("interval_extract.py", "interval_phrases.py", "job.py", "config.py"):
        assert all(_allowed(module) for module in _imports(RESEARCH / name) if module != "api")


def test_the_ocr_helpers_import_nothing_from_api_but_each_other():
    # ocr_service also reads clinical_exams' extraction caps back through a function-level
    # import (`_caps`); clinical_exams is the allowed module that imports the helpers.
    for module in OCR_HELPERS:
        path = REPO / "src" / Path(*module.split(".")).with_suffix(".py")
        imported = {name for name in _imports(path) if name != "api"}
        assert imported <= (set(OCR_HELPERS) | {"api.clinical_exams"}) - {module}, (
            module,
            imported,
        )
    owner = ("api.local_sync", "api.localdb", "api.personal_clinical", "api.sync_store")
    for module in OCR_HELPERS:
        path = REPO / "src" / Path(*module.split(".")).with_suffix(".py")
        assert not [name for name in _imports(path) if name.startswith(owner)]


def test_relative_import_resolution_catches_an_escape():
    source = "from ... import local_sync\nfrom ..job import Job\nfrom api import localdb\n"
    names = _imports_of(source, ["api", "research", "sources"])
    assert "api.local_sync" in names and "api.localdb" in names
    assert not _allowed("api.local_sync") and _allowed("api.research.job")


def test_the_job_and_its_script_load_no_owner_module():
    code = (
        "import sys; sys.path[:0] = [sys.argv[1], sys.argv[2]];"
        "import api.research.job, scripts.research_daily;"
        "print('\\n'.join(sorted(m for m in sys.modules if m == 'api' or m.startswith('api.'))))"
    )
    result = subprocess.run(
        [sys.executable, "-I", "-c", code, str(REPO / "src"), str(REPO)],
        capture_output=True,
        text=True,
        timeout=120,
        check=True,
    )
    loaded = [name for name in result.stdout.split() if name != "api"]
    assert "api.research.job" in loaded
    assert {"api.research.interval_extract", "api.research.interval_phrases"} <= set(loaded)
    assert [name for name in loaded if not _allowed(name)] == []
    for forbidden in ("api.local_sync", "api.localdb", "api.personal_clinical", "api.sync_store"):
        assert forbidden not in loaded


# ---------------------------------------------------------------------- configuration


def _home(tmp_path: Path, storage: dict | None = None, research: dict | None = None) -> Path:
    home = tmp_path / "research-home"
    (home / "secrets").mkdir(parents=True)
    (home / "secrets" / "job-password").write_text("synthetic-password\n", encoding="utf-8")
    data = storage or {
        "version": 1,
        "postgres": {
            "host": "127.0.0.1",
            "port": 5442,
            "database": "phi_research",
            "job_role": "phi_research_job",
            "job_password_file": "secrets/job-password",
        },
    }
    (home / config.STORAGE_FILE).write_text(json.dumps(data), encoding="utf-8")
    if research is not None:
        (home / config.CONFIG_FILE).write_text(json.dumps(research), encoding="utf-8")
    return home


def _load(home: Path, tmp_path: Path) -> config.JobConfig:
    return config.load(home, profile=tmp_path / "profile", checkout=tmp_path / "checkout")


def test_defaults_apply_when_research_json_is_missing(tmp_path):
    cfg = _load(_home(tmp_path), tmp_path)
    assert cfg.config_file_present is False
    assert (cfg.backfill_years, cfg.preprint_backfill_months) == (5, 12)
    assert (cfg.max_minutes, cfg.fetch_minutes) == (85, 45)
    assert cfg.ai.enabled and cfg.ai.concurrency == 4 and cfg.ai.hosted_embedding == "auto"
    assert cfg.ai.caps.daily_usd == Decimal(2) and cfg.ai.caps.monthly_usd == Decimal(20)
    assert cfg.qdrant_url == config.DEFAULT_QDRANT_URL
    assert cfg.qdrant_key_file == cfg.home / "secrets" / "qdrant-api-key"
    assert cfg.job_key_file == cfg.home / "secrets" / "openrouter-job-key"
    assert cfg.ledger_file == cfg.home / "ai" / "model-requests.jsonl"
    assert cfg.expect_class == "research"
    assert "synthetic-password" not in repr(cfg)
    assert "password=synthetic-password" in cfg.database.conninfo()


def test_a_full_research_json_is_read(tmp_path):
    research = {
        "version": 1,
        "qdrant": {"url": "http://127.0.0.1:6343", "api_key_file": "secrets/q"},
        "topics": {"disabled_groups": ["sleep"]},
        "backfill": {"years": 2, "preprint_months": 3},
        "run": {"max_minutes": 60, "fetch_minutes": 30},
        "ai": {
            "enabled": False,
            "daily_usd": "1.50",
            "monthly_usd": "10",
            "concurrency": 2,
            "hosted_embedding": "never",
            "models": {"summary": "google/gemini-3-flash-preview"},
        },
    }
    cfg = _load(_home(tmp_path, research=research), tmp_path)
    assert cfg.config_file_present and cfg.disabled_groups == ("sleep",)
    assert (cfg.backfill_years, cfg.preprint_backfill_months) == (2, 3)
    assert cfg.ai.enabled is False and cfg.ai.models["summary"] == "google/gemini-3-flash-preview"
    assert cfg.ai.models["embed_bulk"] == "intfloat/multilingual-e5-large"
    assert cfg.ai.caps.daily_usd == Decimal("1.5") and cfg.ai.caps.monthly_usd == Decimal(10)


@pytest.mark.parametrize(
    ("research", "code"),
    [
        ({"surprise": 1}, "config-unknown-key:root"),
        ({"ai": {"daily_usd": "1", "typo": True}}, "config-unknown-key:ai"),
        ({"version": 2}, "config-version-unsupported"),
        ({"qdrant": {"url": "http://10.0.0.5:6343"}}, "config-invalid:qdrant.url"),
        ({"qdrant": {"api_key_file": "../outside"}}, "config-invalid:qdrant"),
        ({"qdrant": {"api_key_file": "C:/elsewhere/key"}}, "config-invalid:qdrant"),
        ({"ai": {"concurrency": 5}}, "config-invalid:ai.concurrency"),
        ({"ai": {"enabled": "yes"}}, "config-invalid:ai.enabled"),
        ({"ai": {"models": {"summary": "not a model"}}}, "config-invalid:ai.models"),
        ({"backfill": {"years": 7}}, "config-invalid:backfill.years"),
        ({"run": {"max_minutes": 30, "fetch_minutes": 45}}, "config-invalid:run"),
        ({"topics": {"disabled_groups": ["Bad Group"]}}, "config-invalid:topics.disabled_groups"),
    ],
)
def test_bad_research_json_is_refused_with_a_code(tmp_path, research, code):
    with pytest.raises(config.ConfigError) as raised:
        _load(_home(tmp_path, research=research), tmp_path)
    assert raised.value.code == code


def test_interval_extraction_is_off_by_default_with_a_half_dollar_sub_cap(tmp_path):
    cfg = _load(_home(tmp_path), tmp_path)
    assert cfg.ai.intervals.enabled is False
    assert cfg.ai.caps.intervals_daily_usd == Decimal("0.50")
    assert cfg.ai.models["interval_extract"] == "anthropic/claude-haiku-5.5"
    assert config.AiSettings().intervals.enabled is False


def test_ai_intervals_is_read_from_research_json(tmp_path):
    research = {
        "ai": {
            "intervals": {"enabled": True, "daily_usd": "0.25"},
            "models": {"interval_extract": "google/gemini-3-flash-preview"},
        }
    }
    cfg = _load(_home(tmp_path, research=research), tmp_path)
    assert cfg.ai.intervals.enabled is True
    assert cfg.ai.intervals.daily_usd == cfg.ai.caps.intervals_daily_usd == Decimal("0.25")
    assert cfg.ai.models["interval_extract"] == "google/gemini-3-flash-preview"
    null = _load(_home(tmp_path / "null", research={"ai": {"intervals": None}}), tmp_path)
    assert null.ai.intervals.enabled is False


@pytest.mark.parametrize(
    ("ai", "code"),
    [
        ({"intervals": {"enabled": "yes"}}, "config-invalid:ai.intervals.enabled"),
        ({"intervals": {"typo": 1}}, "config-invalid:ai.intervals"),
        ({"intervals": []}, "config-invalid:ai.intervals"),
        ({"intervals": {"daily_usd": "-1"}}, "config-invalid:ai.intervals.daily_usd"),
        ({"daily_usd": "-1", "intervals": {"enabled": True}}, "config-invalid:ai.caps"),
        ({"models": {"interval_extract": "not a model"}}, "config-invalid:ai.models"),
    ],
)
def test_bad_ai_intervals_is_refused_with_a_code(tmp_path, ai, code):
    with pytest.raises(config.ConfigError) as raised:
        _load(_home(tmp_path, research={"ai": ai}), tmp_path)
    assert raised.value.code == code


def test_research_ui_json_takes_no_interval_settings(tmp_path):
    base = {"postgres": {"host": "127.0.0.1", "port": 5442, "database": "phi_research"}}
    storage = tmp_path / "profile" / "storage"
    for ai, code in (
        ({"intervals": {"enabled": True}}, "ui-config-unknown-key:ai"),
        (
            {"models": {"interval_extract": "anthropic/claude-haiku-5.5"}},
            "ui-config-invalid:ai.models",
        ),
    ):
        with pytest.raises(config.ConfigError) as raised:
            config.parse_ui(storage, {**base, "ai": ai}, checkout=tmp_path / "checkout")
        assert raised.value.code == code


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"host": "192.168.1.10"}, "storage-host-not-loopback"),
        ({"database": "phi_local"}, "storage-database-refused"),
        ({"database": "postgres"}, "storage-database-refused"),
        ({"job_role": "phi_app"}, "storage-role-refused"),
        ({"job_password_file": "../pw"}, "storage-config-invalid"),
        ({"port": "5442"}, "storage-config-invalid"),
    ],
)
def test_bad_storage_file_is_refused(tmp_path, change, code):
    postgres = {
        "host": "127.0.0.1",
        "port": 5442,
        "database": "phi_research",
        "job_role": "phi_research_job",
        "job_password_file": "secrets/job-password",
    }
    postgres.update(change)
    home = _home(tmp_path, storage={"version": 1, "postgres": postgres})
    with pytest.raises(config.ConfigError) as raised:
        _load(home, tmp_path)
    assert raised.value.code == code


def test_research_home_refusals(tmp_path, monkeypatch):
    checkout, profile = tmp_path / "checkout", tmp_path / "profile"
    for path in (checkout / "home", profile / "home", tmp_path / "OneDrive - Org" / "home"):
        path.mkdir(parents=True)
    cases = [
        (checkout / "home", "home-inside-checkout"),
        (checkout, "home-inside-checkout"),
        (profile / "home", "home-inside-profile"),
        (tmp_path / "OneDrive - Org" / "home", "home-in-cloud-sync"),
        (tmp_path / "missing", "home-missing"),
    ]
    for home, code in cases:
        with pytest.raises(config.ConfigError) as raised:
            config.check_home(home, profile=profile, checkout=checkout)
        assert raised.value.code == code, home
    # The real checkout is refused by default.
    with pytest.raises(config.ConfigError) as raised:
        config.check_home(REPO / "src", profile=profile)
    assert raised.value.code == "home-inside-checkout"
    with pytest.raises(config.ConfigError) as raised:
        config.load(tmp_path, profile=profile, checkout=checkout, expect_class="other")
    assert raised.value.code == "expect-class-invalid"


# ---------------------------------------------------------------------- key choice


def _cfg(tmp_path: Path) -> config.JobConfig:
    return _load(_home(tmp_path), tmp_path)


def _never_called():
    raise AssertionError("the lab key must not be read when a job key exists")


def test_the_job_key_file_wins_and_is_never_shown(tmp_path):
    cfg = _cfg(tmp_path)
    cfg.job_key_file.write_text(CANARY + "\n", encoding="utf-8")
    choice = config.choose_key(cfg, lab_key=_never_called)
    assert (choice.source, choice.reason, choice.notice) == ("job", None, None)
    assert choice.key.authorization() == f"Bearer {CANARY}"
    assert CANARY not in repr(choice) and CANARY not in str(choice.key)


def test_without_a_job_key_the_lab_key_is_used_with_a_notice(tmp_path):
    cfg = _cfg(tmp_path)
    choice = config.choose_key(cfg, lab_key=lambda: (SimpleNamespace(key=CANARY), None))
    assert choice.source == "lab" and choice.notice == config.LAB_KEY_NOTICE
    assert CANARY not in repr(choice)
    none = config.choose_key(cfg, lab_key=lambda: (None, "key-missing"))
    assert (none.key, none.source, none.reason) == (None, "none", "key-missing")
    bad = config.choose_key(cfg, lab_key=lambda: (SimpleNamespace(key="short"), None))
    assert (bad.source, bad.reason) == ("none", "lab-key-invalid")


def test_an_unusable_job_key_file_does_not_fall_back_to_the_lab_key(tmp_path):
    cfg = _cfg(tmp_path)
    cfg.job_key_file.write_text("\n", encoding="utf-8")
    choice = config.choose_key(cfg, lab_key=_never_called)
    assert (choice.key, choice.source, choice.reason) == (None, "none", "job-key-key-missing")
    cfg.job_key_file.write_text("has spaces inside the key value\n", encoding="utf-8")
    choice = config.choose_key(cfg, lab_key=_never_called)
    assert choice.reason == "job-key-key-invalid"


# ---------------------------------------------------------------------- command line


def _cli(argv: list[str], deps: job.Deps | None = None) -> tuple[int, str]:
    out = io.StringIO()
    with redirect_stdout(out):
        try:
            code = research_daily.main(argv, deps)
        except SystemExit as stop:
            code = stop.code
    return code, out.getvalue()


def _deps(connect) -> job.Deps:
    return job.Deps(
        connect=connect,
        lab_key=lambda: (SimpleNamespace(key=CANARY), None),
        storage_wait_seconds=0,
        clock=lambda: 0.0,
        sleep=lambda _: None,
    )


def test_usage_errors_exit_3_not_2():
    for argv in (
        [],
        ["fly"],
        ["run", "--backfill-years", "9"],
        ["resummarise", "--limit", "0"],
        ["intervals", "--backfill", "--reextract"],
        ["intervals", "--dry-run", "--backfill"],
        ["intervals", "--limit", "0"],
        ["intervals", "--limit", "100001"],
        ["intervals", "--confirm"],
        ["purge-intervals", "--backfill"],
    ):
        code, out = _cli(argv)
        assert code == job.EXIT_CONFIG, argv
        assert '"usage"' in out


def test_a_refused_home_exits_3_with_its_code(tmp_path):
    code, out = _cli(["status", "--home", str(REPO)])
    assert code == job.EXIT_CONFIG
    assert json.loads(out)["error_codes"] == ["home-inside-checkout"]
    code, out = _cli(["run", "--home", str(tmp_path / "missing")])
    assert code == job.EXIT_CONFIG and json.loads(out)["error_codes"] == ["home-missing"]


@pytest.mark.parametrize(
    "command",
    [
        ["status"],
        ["run"],
        ["run", "--dry-run"],
        ["resummarise"],
        ["intervals", "--dry-run"],
        ["intervals", "--backfill"],
        ["purge-intervals", "--confirm"],
    ],
)
def test_storage_down_exits_4_and_prints_no_secret(tmp_path, monkeypatch, command):
    monkeypatch.setattr(config, "DEFAULT_PROFILE", tmp_path / "profile")
    home = _home(tmp_path, research={"ai": {"intervals": {"enabled": True}}})

    def down(autocommit):
        raise psycopg.OperationalError(f"server refused {CANARY} synthetic-password")

    deps = _deps(down)
    deps.topic_set = topics.parse_topics(
        {
            "version": "t.1",
            "scope": {"languages": ["eng"]},
            "topics": {"exam:ferritin": {"label": "Ferritin", "group": "iron",
                                         "pubmed": "ferritin[tiab]",
                                         "ctgov": {"query.term": "ferritin"},
                                         "local_match": ["ferritin"]}},
        }
    )  # fmt: skip
    code, out = _cli([*command, "--home", str(home)], deps)
    assert code == job.EXIT_UNAVAILABLE, out
    data = json.loads(out)
    assert data["outcome"] == "failed" and "storage-unavailable" in data["error_codes"]
    assert CANARY not in out and "synthetic-password" not in out


def test_unexpected_errors_print_the_class_only(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DEFAULT_PROFILE", tmp_path / "profile")
    home = _home(tmp_path)

    def broken(autocommit):
        raise RuntimeError(f"text that quotes {CANARY}")

    def interrupted(autocommit):
        raise KeyboardInterrupt

    code, out = _cli(["status", "--home", str(home)], _deps(broken))
    assert code == job.EXIT_PARTIAL
    assert json.loads(out)["error_codes"] == ["internal-error:runtimeerror"]
    assert CANARY not in out
    code, out = _cli(["status", "--home", str(home)], _deps(interrupted))
    assert code == job.EXIT_PARTIAL and json.loads(out)["error_codes"] == ["interrupted"]


def test_the_script_documents_every_exit_code():
    text = research_daily.__doc__
    for code in ("0 done", "2 partial", "3 configuration", "4 storage"):
        assert code in text
    assert (job.EXIT_DONE, job.EXIT_PARTIAL, job.EXIT_CONFIG, job.EXIT_UNAVAILABLE) == (0, 2, 3, 4)
    for command in ("intervals", "purge-intervals", "--backfill", "--reextract", "--dry-run"):
        assert command in text


def test_intervals_without_the_switch_exits_3_before_touching_storage(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DEFAULT_PROFILE", tmp_path / "profile")
    home = _home(tmp_path)

    def never(autocommit):
        raise AssertionError("no connection while the feature is off")

    code, out = _cli(["intervals", "--backfill", "--home", str(home)], _deps(never))
    assert code == job.EXIT_CONFIG
    assert json.loads(out)["error_codes"] == ["intervals-disabled"]


# ---------------------------------------------------------------------- interval step wiring


class _RunStore:
    """Just enough store for `_run_steps`, recording the order of the steps."""

    def __init__(self, calls: list[str]):
        self.calls = calls

    def cursors(self):
        return {}

    def prior_today(self, now):
        return {}

    def enrich_cursors(self):  # RESEARCH-BATCH-2
        return {}

    def details_cursors(self):  # RESEARCH-LIBRARY-DETAILS
        return {}

    def purge_removed(self):
        self.calls.append("purge_removed")
        return {}

    def prune_outbound(self, now):
        self.calls.append("retention")
        return 0

    def prune_run_records(self):
        return {}


def _wired_job(tmp_path, calls: list[str], *, cancel: bool = False) -> job.Job:
    worker = job.Job(_cfg(tmp_path), _deps(lambda autocommit: None))
    worker.store = _RunStore(calls)
    for name in ("_pubmed", "_ctgov", "_preprints", "_corrections"):
        setattr(worker, name, lambda *args, **kwargs: None)
    for name in ("_enrich", "_details", "_link_versions", "_remove_hidden", "_chunk", "_index"):
        setattr(worker, name, lambda *args, step=name, **kwargs: calls.append(step))
    worker._summarise = lambda ai: calls.append("summaries")

    def intervals(ai, topic_set, **kwargs):
        calls.append(f"intervals:{kwargs or 'daily'}")
        if cancel:
            worker._cancel.set()

    worker._intervals = intervals
    return worker


def test_step_10b_runs_after_the_summaries_and_before_retention(tmp_path):
    calls: list[str] = []
    _wired_job(tmp_path, calls)._run_steps(None, None, job._Ai())
    assert calls.index("summaries") < calls.index("intervals:daily") < calls.index("retention")


def test_sigint_in_step_10b_skips_the_rest_of_the_run(tmp_path):
    calls: list[str] = []
    _wired_job(tmp_path, calls, cancel=True)._run_steps(None, None, job._Ai())
    assert calls[-1] == "intervals:daily" and "retention" not in calls


def test_the_step_does_nothing_while_the_switch_is_off(tmp_path):
    worker = job.Job(_cfg(tmp_path), _deps(lambda autocommit: None))
    worker._intervals(job._Ai(), None)  # no store, no topic set: nothing is touched
    assert "intervals" not in worker.counts and worker.errors == [] and worker.notices == []


def test_sigint_sets_the_cancel_flag_and_the_handler_is_restored(tmp_path):
    import signal

    worker = job.Job(_cfg(tmp_path), _deps(lambda autocommit: None))
    before = signal.getsignal(signal.SIGINT)
    with worker._sigint_cancels():
        signal.raise_signal(signal.SIGINT)
        for _ in range(100):  # the handler runs between bytecodes of the main thread
            if worker._cancel.is_set():
                break
    assert worker._cancel.is_set()
    assert signal.getsignal(signal.SIGINT) is before


def test_progress_values_are_integers_and_a_failing_reporter_never_stops_the_job(tmp_path):
    seen = []
    deps = _deps(lambda autocommit: None)
    deps.progress = lambda code, counts: seen.append((code, counts))
    worker = job.Job(_cfg(tmp_path), deps)
    worker.interval_spend = Decimal("0.0012345")
    worker.counts["intervals"].update({"candidates": 4, "prefilter:excluded-trial-record": 1,
                                       "prefilter:no-cue": 2, "sent": 1, "passed": 1})  # fmt: skip
    worker._progress("intervals.done", worker._interval_progress(3))
    code, counts = seen[0]
    assert code == "intervals.done" and tuple(counts) == job.INTERVAL_PROGRESS_KEYS
    assert counts == {"candidates": 4, "excluded": 1, "no_cue": 2, "sent": 1, "passed": 1,
                      "none_found": 0, "rejected": 0, "queued": 3,
                      "spend_microusd": 1235}  # fmt: skip
    assert all(type(value) is int for value in counts.values())

    def broken(code, counts):
        raise RuntimeError("reporter down")

    deps.progress = broken
    worker._progress("intervals.start", worker._interval_progress(0))
    assert worker.notices == ["progress report failed"]


# ---------------------------------------------------------------------- windows and notices


def test_pieces_cover_the_range_without_gaps_or_overlap():
    start, end = date(2021, 12, 11), date(2026, 12, 11)
    windows = job.pieces(start, end, job.YEAR_PIECE_DAYS)
    assert windows[0].start == start and windows[-1].end == end
    for before, after in itertools.pairwise(windows):
        assert after.start == before.end + timedelta(days=1)
    assert all((w.end - w.start).days < job.YEAR_PIECE_DAYS for w in windows)
    feed = job.pieces(date(2026, 1, 1), end, job.FEED_PIECE_DAYS)
    assert all((w.end - w.start).days < 31 for w in feed)  # bioRxiv and Crossref limits
    assert job.pieces(end, end, 31) == [Window(end, end)]
    assert job.pieces(end + timedelta(days=1), end, 31) == []


def test_window_start_uses_the_cursor_overlap_or_the_backfill():
    today = date(2026, 12, 11)
    assert job.window_start(None, today, date(2021, 12, 11)) == date(2021, 12, 11)
    assert job.window_start(date(2026, 12, 10), today, date(2021, 1, 1)) == date(2026, 12, 8)
    assert job.window_start(date(2027, 1, 1), today, date(2021, 1, 1)) == today
    assert job.months_before(date(2026, 3, 31), 1) == date(2026, 2, 28)
    assert job.months_before(date(2026, 12, 11), 12) == date(2025, 12, 11)


def test_notice_targets_are_parsed_from_comments_corrections():
    body = (
        b"<?xml version='1.0'?><PubmedArticleSet>"
        b"<PubmedArticle><MedlineCitation><PMID>99000901</PMID><CommentsCorrectionsList>"
        b"<CommentsCorrections RefType='RetractionOf'><PMID>99000001</PMID></CommentsCorrections>"
        b"<CommentsCorrections RefType='CommentOn'><PMID>99000002</PMID></CommentsCorrections>"
        b"</CommentsCorrectionsList></MedlineCitation></PubmedArticle>"
        b"<PubmedArticle><MedlineCitation><PMID>99000902</PMID><CommentsCorrectionsList>"
        b"<CommentsCorrections RefType='ErratumFor'><PMID>99000003</PMID></CommentsCorrections>"
        b"<CommentsCorrections RefType='ExpressionOfConcernFor'><PMID>99000004</PMID>"
        b"</CommentsCorrections><CommentsCorrections RefType='ErratumFor'><PMID>99000902</PMID>"
        b"</CommentsCorrections></CommentsCorrectionsList></MedlineCitation></PubmedArticle>"
        b"</PubmedArticleSet>"
    )
    assert job.parse_notice_targets(body) == [
        (99000001, 99000901, "retraction_in", "retracted"),
        (99000003, 99000902, "erratum_in", "corrected"),
        (99000004, 99000902, "concern_in", "concern"),
    ]


def test_flag_never_lowers_a_status():
    from api.research import normalise

    item = normalise.Item(
        kind="article", source_id="pubmed", title="Synthetic", record_revision="v1",
        pmid=99000001, status="retracted", status_sources=("pubmed",),
    )  # fmt: skip
    flagged = job._flag(item, "corrected", normalise.Link("erratum_in", "pmid:99000902"), "pubmed")
    assert flagged.status == "retracted"
    assert normalise.Link("erratum_in", "pmid:99000902") in flagged.links


# ---------------------------------------------------------------------- topics and sources


def test_the_repository_topic_file_loads_and_sources_match_the_schema():
    topic_set = topics.load_topics()
    assert len(topic_set.topics) > 100 and topic_set.servers() == ("medrxiv", "biorxiv")
    rows = topic_set.rows(["sleep"])
    assert {row["enabled"] for row in rows if row["group_key"] == "sleep"} <= {False}
    assert all(row["query_version"] == topic_set.version for row in rows)
    migration = (RESEARCH / "migrations" / "0002_corpus.sql").read_text(encoding="utf-8")
    listed = re.search(r"source_id IN \(([^)]*)\)", migration).group(1)
    assert {source.source_id for source in topics.SOURCES} == set(re.findall(r"'([a-z]+)'", listed))
    assert len({source.host for source in topics.SOURCES}) == len(topics.SOURCES)


def test_a_bad_topic_file_is_refused(tmp_path):
    path = tmp_path / "topics.json"
    for data, code in (
        ({"version": "1", "scope": {}, "topics": {"custom:x": {}}}, "topic-key-invalid"),
        ({"version": "bad version", "scope": {}, "topics": {}}, "topic-file-version-invalid"),
        ({"version": "1", "scope": {}}, "topic-file-invalid"),
    ):
        path.write_text(json.dumps(data), encoding="utf-8")
        with pytest.raises(topics.TopicFileError) as raised:
            topics.load_topics(path)
        assert raised.value.code == code
