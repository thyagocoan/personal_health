"""Configuration of the daily research job (RESEARCH_LAYER §3.1, §3.2 step 1, §6.6 and §8).

Two files in `<research-home>` (default `%LOCALAPPDATA%\\PersonalHealthResearch`):

- `research-storage.json`, written once by `scripts/research_storage.py init`: PostgreSQL host,
  port, database and the job role's password file. Required.
- `research.json`, written by the owner: everything else. Optional; every key has a default.

```json
{"version": 1,
 "qdrant": {"url": "http://127.0.0.1:6343", "api_key_file": "secrets/qdrant-api-key"},
 "topics": {"disabled_groups": []},
 "backfill": {"years": 5, "preprint_months": 12},
 "run": {"max_minutes": 85, "fetch_minutes": 45},
 "ai": {"enabled": true, "daily_usd": "2.00", "monthly_usd": "20.00", "ask_daily_usd": "3.00",
        "ask_monthly_usd": "15.00", "concurrency": 4, "hosted_embedding": "auto",
        "intervals": {"enabled": false, "daily_usd": "0.50"},
        "models": {"summary": "anthropic/claude-haiku-5.5",
                   "embed_bulk": "intfloat/multilingual-e5-large",
                   "interval_extract": "anthropic/claude-haiku-5.5"}}}
```

Unknown keys are refused, so a typo cannot silently fall back to a default. File paths are
relative to `<research-home>` and must stay inside it.

`ai.intervals` is the AI interval extraction of the daily job (PANEL_EXAM_PLANNING §5.8, step
10b): off unless the owner turns it on, with its own daily sub-cap inside the job's daily cap.
`research-ui.json` takes neither `ai.intervals` nor `ai.models.interval_extract`.

Refusals (RT3): the research home may not be inside the checkout, the private profile directory
or a cloud-sync folder, and the database must be `phi_research` (or a disposable `phi_test_*`),
never `phi_local`. Nothing here reads the profile directory: its path is only compared.

Keys. The job reads `<research-home>\\secrets\\openrouter-job-key` when it exists. Otherwise it
falls back to the lab cross-check key (`api.openrouter_client.config_status`: the process
environment, then the checkout's `.env`) and says so once in its output (lead decision,
RESEARCH-11). The key itself never appears in any output, record or exception.

Container mode (`PHI_RUNTIME=container`; CONTAINER_PLATFORM §2.4, §4.10, §4.11, §5.3; CONT-08).
`load()` with no home reads the fixed container layout (`ContainerLayout`) instead:

- the research home is the `research-home` volume, `/var/lib/phi/research-home`; an explicit
  home is refused (`home-fixed-in-container`);
- PostgreSQL `postgres:5432`, database `phi_research`, role `phi_research_job`, and Qdrant
  `http://qdrant:6333` are code constants (M2). `research-storage.json` is not read, and a
  `qdrant` object in `config-ui/research.json` is ignored: that file sets caps and switches,
  never hosts, roles or paths;
- `research.json` is read from the `config-ui` volume, `/var/lib/phi/config-ui`;
- credential files come from the worker's `PHI_SECRET_<NAME>` variables (`research-job-password`,
  `qdrant-api-key`, `openrouter-job-key`), else their fixed places in
  `/run/phi/secrets/research/<name>` and `/run/phi/keys/keys-research-job/<name>/key`;
- the job uses `openrouter-job-key` only: no lab key, environment or `.env` fallback (§4.10);
- the expected identity is `test` when `PHI_DATA_CLASS=test`, else `research`;
- `HTTPS_PROXY` must name the egress proxy (H1; `api.openrouter_client.https_proxy`), else
  `proxy-missing` or `proxy-invalid`.

`load_ui()` in container mode reads `config-ui/research-ui.json` with the same constants, the
dashboard's generated secrets in `/run/phi/secrets/dashboard-gen`, its keys in
`/run/phi/keys/keys-dashboard/<name>/key`, and its **own** price table in `config-ui` (M1): it
never points at the worker-written `ai/model-prices.json`.
"""

import dataclasses
import json
import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any

from .. import openrouter_client
from . import model_client, spend
from .interval_extract import IntervalInputError, IntervalSettings

CHECKOUT = Path(__file__).resolve().parents[3]
_LOCAL = Path(os.environ.get("LOCALAPPDATA") or Path.home())
DEFAULT_HOME = _LOCAL / "PersonalHealthResearch"
DEFAULT_PROFILE = _LOCAL / "PersonalHealthSync"

CONFIG_FILE = "research.json"
STORAGE_FILE = "research-storage.json"
CONFIG_VERSION = 1
STORAGE_VERSION = 1
PRIVATE_DIR = "secrets"
JOB_KEY_FILE = "openrouter-job-key"
AI_DIRECTORY = "ai"
PRICE_FILE = "model-prices.json"
LEDGER_FILE = "model-requests.jsonl"
DEFAULT_QDRANT_URL = "http://127.0.0.1:6343"
DEFAULT_QDRANT_KEY_FILE = f"{PRIVATE_DIR}/qdrant-api-key"
JOB_ROLE = "phi_research_job"
UI_ROLE = "phi_research_ui"
UI_CONFIG_FILE = "research-ui.json"
UI_CONFIG_VERSION = 1
UI_PASSWORD_FILE = f"{PRIVATE_DIR}/research-ui-password"
UI_QDRANT_KEY_FILE = f"{PRIVATE_DIR}/qdrant-read-key"
ASK_KEY_FILE = "openrouter-ask-key"
UI_CONNECT_TIMEOUT = 3
MAX_CONFIG_BYTES = 64 * 1024
MAX_SECRET_BYTES = 4096
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
DATA_CLASSES = ("research", "test")
HOSTED_EMBEDDING = ("auto", "never")
# RESEARCH-BATCH per-run caps (research.json `run`; the platform's `research.daily` params use
# the same bounds, pinned by a test). The download budget may only be lowered (§3.3).
MAX_NEW_ITEMS_PER_RUN = 100_000
MAX_VECTORISE_PER_RUN = 1_000_000
MAX_DOWNLOAD_MB = 512
MAX_ENRICH_PER_RUN = 100_000
LAB_KEY_NOTICE = "using the lab cross-check key; create a dedicated job key to separate them"
_DATABASE = re.compile(r"phi_research|phi_test_[a-z0-9_]{1,54}")
_CLOUD_SYNC = ("onedrive", "dropbox", "google drive", "googledrive", "icloud", "box sync")
_KEYS = {
    "": {"version", "qdrant", "topics", "backfill", "run", "ai"},
    "qdrant": {"url", "api_key_file"},
    "topics": {"disabled_groups"},
    "backfill": {"years", "preprint_months"},
    "run": {
        "max_minutes",
        "fetch_minutes",
        "max_new_items_per_run",
        "max_vectorise_per_run",
        "max_download_mb",
        "max_enrich_per_run",
    },
    "ai": {
        "enabled",
        "daily_usd",
        "monthly_usd",
        "ask_daily_usd",
        "ask_monthly_usd",
        "concurrency",
        "hosted_embedding",
        "intervals",
        "models",
    },
}
_UI_KEYS = {
    "": {
        "version", "enabled", "data_class", "postgres", "qdrant", "research_home", "ai", "chat",
        "askme",
    },
    "postgres": {"host", "port", "database", "role", "password_file"},
    "qdrant": {"url", "read_key_file"},
    "ai": {"enabled", "daily_usd", "monthly_usd", "ask_daily_usd", "ask_monthly_usd", "models"},
    "chat": {"enabled", "max_turns", "owner_data_enabled"},
    # ASK_ME C8: the Ask me switches, written only by `PUT /v1/askme/switches`.
    "askme": {"enabled", "owner_data_enabled", "revision"},
}  # fmt: skip
# The `askme.revision` counter of the switches (C8, M2b); a stale one is a 409 on write.
ASKME_MAX_REVISION = 2**31 - 1
# Container mode (M2): service hosts are constants, never read from a file or the environment.
CONTAINER_POSTGRES_HOST = "postgres"
CONTAINER_POSTGRES_PORT = 5432
CONTAINER_DATABASE = "phi_research"
CONTAINER_QDRANT_URL = "http://qdrant:6333"
DATA_CLASS_VARIABLE = "PHI_DATA_CLASS"
# Registry names of the credential files (CONTAINER_PLATFORM §2.5).
JOB_PASSWORD_SECRET = "research-job-password"  # noqa: S105, RUF100 - a file name
QDRANT_KEY_SECRET = "qdrant-api-key"  # noqa: S105, RUF100 - a file name
JOB_KEY_SECRET = JOB_KEY_FILE
UI_PASSWORD_SECRET = "research-ui-password"  # noqa: S105, RUF100 - a file name
QDRANT_READ_KEY_SECRET = "qdrant-read-key"  # noqa: S105, RUF100 - a file name
ASK_KEY_SECRET = ASK_KEY_FILE
ASKME_KEY_SECRET = "openrouter-askme-key"  # noqa: S105, RUF100 - a file name
UI_PRICE_FILE = "dashboard-model-prices.json"
# The research chat's own turn limit (chat.MAX_TURNS, HD7); `chat.max_turns` may only lower it.
# Not imported from chat.py, which would pull the whole answer pipeline into the job's config.
CHAT_MAX_TURNS = 8
_MODEL_FEATURES = ("summary", "embed_bulk", "expand", "rerank", "answer", "interval_extract")
# research-ui.json configures the dashboard's own models only (no change there, §12).
_UI_MODEL_FEATURES = ("summary", "embed_bulk", "expand", "rerank", "answer")


class ConfigError(ValueError):
    """The configuration cannot be used; carries a fixed code safe to print."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Database:
    host: str
    port: int
    name: str
    role: str
    password_file: Path = field(repr=False)
    application_name: str = "phi-research-job"
    connect_timeout: int = 10

    def conninfo(self) -> str:
        """libpq conninfo for the role. Built on demand; never printed or stored."""
        from psycopg.conninfo import make_conninfo

        return make_conninfo(
            host=self.host,
            port=self.port,
            dbname=self.name,
            user=self.role,
            password=read_secret(self.password_file),
            sslmode="disable",
            require_auth="scram-sha-256",
            connect_timeout=self.connect_timeout,
            application_name=self.application_name,
        )


@dataclass(frozen=True)
class AiSettings:
    enabled: bool = True
    caps: spend.Caps = field(default_factory=spend.Caps)
    models: Mapping[str, str] = field(
        default_factory=lambda: MappingProxyType(dict(spend.DEFAULT_MODELS))
    )
    concurrency: int = 4
    hosted_embedding: str = "auto"
    # `ai.intervals`: off by default (§5.8). Its sub-cap is `caps.intervals_daily_usd`.
    intervals: IntervalSettings = field(default_factory=IntervalSettings)


@dataclass(frozen=True)
class JobConfig:
    home: Path
    database: Database
    qdrant_url: str = DEFAULT_QDRANT_URL
    qdrant_key_file: Path | None = None
    disabled_groups: tuple[str, ...] = ()
    backfill_years: int = 5
    preprint_backfill_months: int = 12
    max_minutes: int = 85
    fetch_minutes: int = 45
    # RESEARCH-BATCH, research.json `run`: new papers stored and chunks vectorised per run
    # (None: no cap), and the download budget in MiB (§3.3: at most 512, the default).
    max_new_items_per_run: int | None = None
    max_vectorise_per_run: int | None = None
    max_download_mb: int = MAX_DOWNLOAD_MB
    # RESEARCH-BATCH-2: papers each enricher checks per run (None: new papers plus a backlog
    # slice when `max_new_items_per_run` is set, else the built-in maximum).
    max_enrich_per_run: int | None = None
    ai: AiSettings = field(default_factory=AiSettings)
    expect_class: str = "research"
    config_file_present: bool = False
    # Container mode: the job key's file (else `<home>\\secrets\\openrouter-job-key`), and
    # whether the lab key fallback is barred (§4.10).
    key_file: Path | None = None
    container: bool = False

    @property
    def max_download_bytes(self) -> int:
        return self.max_download_mb * 1024 * 1024

    @property
    def ai_directory(self) -> Path:
        return self.home / AI_DIRECTORY

    @property
    def price_file(self) -> Path:
        return self.ai_directory / PRICE_FILE

    @property
    def ledger_file(self) -> Path:
        return self.ai_directory / LEDGER_FILE

    @property
    def job_key_file(self) -> Path:
        if self.key_file is not None:
            return self.key_file
        return self.home / PRIVATE_DIR / JOB_KEY_FILE


@dataclass(frozen=True)
class ChatSettings:
    """The `chat` object of research-ui.json (HEALTH_PAGE_AND_CHAT §7, §9.7; CHAT-04).

    Everything is off unless the file turns it on. The chat runs only when `ai.enabled` is also
    true (HD9). `owner_data_enabled` is the Phase B switch; Phase B is not built, so it changes
    nothing yet, and the routes read it per request through `share_switch` (M4).
    """

    enabled: bool = False
    max_turns: int = CHAT_MAX_TURNS
    owner_data_enabled: bool = False


@dataclass(frozen=True)
class AskMeSettings:
    """The `askme` object of research-ui.json (ASK_ME C8, §8.1 switches).

    Both switches are off unless the file turns them on; `revision` counts the writes of the
    switch route (0 before the first). Ask me re-reads them on every request, and a file that
    cannot be read or parsed means off (`askme.settings`).
    """

    enabled: bool = False
    owner_data_enabled: bool = False
    revision: int = 0


@dataclass(frozen=True)
class UiConfig:
    """`<profile>\\storage\\research-ui.json`: what the dashboard's research page may use.

    `enabled` switches the whole page off. `ai.enabled` is Ask AI (RD11), off unless the file
    turns it on. `chat` is the research chat (`ChatSettings`), also off by default.
    `research_home`, when set, locates the pinned local query model and the job's price table;
    without it search runs sparse-only and Ask AI has no prices.
    """

    storage: Path
    database: Database
    enabled: bool = True
    data_class: str = "research"
    qdrant_url: str | None = None
    qdrant_read_key_file: Path | None = None
    research_home: Path | None = None
    ai: AiSettings = field(default_factory=lambda: AiSettings(enabled=False))
    chat: ChatSettings = field(default_factory=ChatSettings)
    askme: AskMeSettings = field(default_factory=AskMeSettings)
    # Container mode: the dashboard's key directory (`keys-dashboard`) and its own price table.
    key_directory: Path | None = None
    own_price_file: Path | None = None
    container: bool = False

    @property
    def ask_key_file(self) -> Path:
        if self.key_directory is not None:
            return self.key_directory / ASK_KEY_SECRET / "key"
        return self.storage / PRIVATE_DIR / ASK_KEY_FILE

    @property
    def askme_key_file(self) -> Path | None:
        """The dedicated Ask me key file in container mode (§4.10); None on the host."""
        if self.key_directory is None:
            return None
        return self.key_directory / ASKME_KEY_SECRET / "key"

    @property
    def price_file(self) -> Path | None:
        if self.container:
            # M1: never the worker-written table in `research-home`.
            return self.own_price_file
        if self.research_home is None:
            return None
        return self.research_home / AI_DIRECTORY / PRICE_FILE


# ---------------------------------------------------------------------- paths


def _inside(path: Path, other: Path) -> bool:
    return path == other or path.is_relative_to(other)


def _cloud_synced(path: Path) -> bool:
    lowered = [part.lower() for part in path.parts]
    if any(marker in part for part in lowered for marker in _CLOUD_SYNC):
        return True
    for variable in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial"):
        root = os.environ.get(variable)
        if root and _inside(path, Path(root).resolve()):
            return True
    return False


def check_home(home: Path, *, profile: Path | None = None, checkout: Path = CHECKOUT) -> Path:
    """The resolved research home, or ConfigError when it is in a refused place (RT3)."""
    home = Path(home).expanduser().resolve()
    profile = Path(profile if profile is not None else DEFAULT_PROFILE).expanduser().resolve()
    checkout = Path(checkout).resolve()
    if _inside(home, checkout) or _inside(checkout, home):
        raise ConfigError("home-inside-checkout")
    if _inside(home, profile) or _inside(profile, home):
        raise ConfigError("home-inside-profile")
    if _cloud_synced(home):
        raise ConfigError("home-in-cloud-sync")
    if not home.is_dir():
        raise ConfigError("home-missing")
    return home


def _home_file(home: Path, value: object, code: str) -> Path:
    """A path relative to the research home that stays inside it."""
    if not isinstance(value, str) or not value or len(value) > 255:
        raise ConfigError(code)
    if value.startswith(("/", "\\", "<")) or re.match(r"[A-Za-z]:", value) or ".." in value:
        raise ConfigError(code)
    path = (home / value).resolve()
    if not _inside(path, home) or path == home:
        raise ConfigError(code)
    return path


def read_secret(path: Path) -> str:
    """A one-line secret file; errors name the failure, never the content."""
    try:
        with Path(path).open("rb") as handle:
            raw = handle.read(MAX_SECRET_BYTES + 1)
    except FileNotFoundError:
        raise ConfigError("secret-missing") from None
    except OSError:
        raise ConfigError("secret-unreadable") from None
    if len(raw) > MAX_SECRET_BYTES:
        raise ConfigError("secret-invalid")
    try:
        value = raw.decode("utf-8-sig").strip()
    except UnicodeDecodeError:
        raise ConfigError("secret-unreadable") from None
    if not value or not value.isprintable():
        raise ConfigError("secret-invalid")
    return value


def _read_json(path: Path, code: str) -> Any:
    try:
        with path.open("rb") as handle:
            raw = handle.read(MAX_CONFIG_BYTES + 1)
    except FileNotFoundError:
        raise ConfigError(f"{code}-missing") from None
    except OSError:
        raise ConfigError(f"{code}-unreadable") from None
    if len(raw) > MAX_CONFIG_BYTES:
        raise ConfigError(f"{code}-invalid")
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise ConfigError(f"{code}-invalid") from None
    if not isinstance(data, dict):
        raise ConfigError(f"{code}-invalid")
    return data


# ---------------------------------------------------------------------- files


def parse_storage(home: Path, data: Mapping[str, Any]) -> Database:
    """`research-storage.json` as `research_storage init` writes it."""
    postgres = data.get("postgres")
    if data.get("version") != STORAGE_VERSION or not isinstance(postgres, Mapping):
        raise ConfigError("storage-config-invalid")
    host, port, name = postgres.get("host"), postgres.get("port"), postgres.get("database")
    if not isinstance(host, str) or host not in LOOPBACK_HOSTS:
        raise ConfigError("storage-host-not-loopback")
    if type(port) is not int or not 0 < port < 65536:
        raise ConfigError("storage-config-invalid")
    if not isinstance(name, str) or _DATABASE.fullmatch(name) is None:
        # Never phi_local or any other database: the job has no business there (RT3).
        raise ConfigError("storage-database-refused")
    if postgres.get("job_role") != JOB_ROLE:
        raise ConfigError("storage-role-refused")
    password = _home_file(home, postgres.get("job_password_file"), "storage-config-invalid")
    return Database(host, port, name, JOB_ROLE, password)


def _check_keys(data: Mapping[str, Any], section: str) -> None:
    unknown = set(data) - _KEYS[section]
    if unknown:
        raise ConfigError(f"config-unknown-key:{section or 'root'}")


def _section(data: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    value = data.get(name, {})
    if not isinstance(value, Mapping):
        raise ConfigError(f"config-invalid:{name}")
    _check_keys(value, name)
    return value


def _integer(value: object, low: int, high: int, code: str) -> int:
    if type(value) is not int or not low <= value <= high:
        raise ConfigError(code)
    return value


DOWNLOAD_CODE = "config-invalid:run.max_download_mb"


def _cap(value: object, high: int, name: str) -> int | None:
    """A per-run cap of research.json `run` (RESEARCH-BATCH): null (no cap) or 1 to `high`."""
    return None if value is None else _integer(value, 1, high, f"config-invalid:run.{name}")


def _intervals(data: Mapping[str, Any]) -> IntervalSettings:
    """`ai.intervals` through `IntervalSettings.from_config`, with the codes it gives. A bad cap
    elsewhere in `ai` keeps the general `config-invalid:ai.caps` code."""
    try:
        return IntervalSettings.from_config(data)
    except IntervalInputError as error:
        if error.code == "config-invalid:ai.intervals.daily_usd":
            try:
                spend.Caps.from_config({key: data[key] for key in data if key != "intervals"})
            except spend.SpendError:
                raise ConfigError("config-invalid:ai.caps") from None
        raise ConfigError(error.code) from None


def parse_ai(
    data: Mapping[str, Any],
    *,
    default_enabled: bool = True,
    model_features: tuple[str, ...] = _MODEL_FEATURES,
) -> AiSettings:
    enabled = data.get("enabled", default_enabled)
    if not isinstance(enabled, bool):
        raise ConfigError("config-invalid:ai.enabled")
    intervals = _intervals(data)
    try:
        caps = spend.Caps.from_config(data)
    except spend.SpendError:
        raise ConfigError("config-invalid:ai.caps") from None
    models = dict(spend.DEFAULT_MODELS)
    configured = data.get("models", {})
    if not isinstance(configured, Mapping) or not set(configured) <= set(model_features):
        raise ConfigError("config-invalid:ai.models")
    for feature, model in configured.items():
        if not isinstance(model, str) or spend.MODEL_ID.fullmatch(model) is None:
            raise ConfigError("config-invalid:ai.models")
        models[feature] = model
    hosted = data.get("hosted_embedding", "auto")
    if hosted not in HOSTED_EMBEDDING:
        raise ConfigError("config-invalid:ai.hosted_embedding")
    return AiSettings(
        enabled=enabled,
        caps=caps,
        models=MappingProxyType(models),
        concurrency=_integer(data.get("concurrency", 4), 1, 4, "config-invalid:ai.concurrency"),
        hosted_embedding=hosted,
        intervals=intervals,
    )


def parse_config(
    home: Path, data: Mapping[str, Any], database: Database, *, present: bool = True
) -> JobConfig:
    _check_keys(data, "")
    if data.get("version", CONFIG_VERSION) != CONFIG_VERSION:
        raise ConfigError("config-version-unsupported")
    qdrant = _section(data, "qdrant")
    url = qdrant.get("url", DEFAULT_QDRANT_URL)
    if (
        not isinstance(url, str)
        or re.fullmatch(r"http://(127\.0\.0\.1|\[::1\]):[0-9]{1,5}/?", url) is None
    ):
        raise ConfigError("config-invalid:qdrant.url")
    key_file = _home_file(
        home, qdrant.get("api_key_file", DEFAULT_QDRANT_KEY_FILE), "config-invalid:qdrant"
    )
    topics = _section(data, "topics")
    groups = topics.get("disabled_groups", [])
    if not isinstance(groups, list) or not all(
        isinstance(group, str) and re.fullmatch(r"[a-z0-9_]{1,64}", group) for group in groups
    ):
        raise ConfigError("config-invalid:topics.disabled_groups")
    backfill = _section(data, "backfill")
    run = _section(data, "run")
    max_minutes = _integer(run.get("max_minutes", 85), 5, 24 * 60, "config-invalid:run")
    fetch_minutes = _integer(run.get("fetch_minutes", 45), 1, max_minutes, "config-invalid:run")
    max_new = run.get("max_new_items_per_run")
    max_vectorise = run.get("max_vectorise_per_run")
    return JobConfig(
        home=home,
        database=database,
        qdrant_url=url.rstrip("/"),
        qdrant_key_file=key_file,
        disabled_groups=tuple(sorted(set(groups))),
        backfill_years=_integer(backfill.get("years", 5), 0, 6, "config-invalid:backfill.years"),
        preprint_backfill_months=_integer(
            backfill.get("preprint_months", 12), 0, 24, "config-invalid:backfill"
        ),
        max_minutes=max_minutes,
        fetch_minutes=fetch_minutes,
        max_new_items_per_run=_cap(max_new, MAX_NEW_ITEMS_PER_RUN, "max_new_items_per_run"),
        max_vectorise_per_run=_cap(max_vectorise, MAX_VECTORISE_PER_RUN, "max_vectorise_per_run"),
        max_enrich_per_run=_cap(
            run.get("max_enrich_per_run"), MAX_ENRICH_PER_RUN, "max_enrich_per_run"
        ),
        max_download_mb=_integer(
            run.get("max_download_mb", MAX_DOWNLOAD_MB), 1, MAX_DOWNLOAD_MB, DOWNLOAD_CODE
        ),
        ai=parse_ai(_section(data, "ai")),
        config_file_present=present,
    )


# ---------------------------------------------------------------------- container mode


@dataclass(frozen=True)
class ContainerLayout:
    """Where the volumes are mounted in the platform's containers (§2.4). Paths only: the
    service hosts are the `CONTAINER_*` constants. Tests pass their own temporary layout."""

    home: Path = Path("/var/lib/phi/research-home")
    ui_config: Path = Path("/var/lib/phi/config-ui")
    job_secrets: Path = Path("/run/phi/secrets/research")
    job_keys: Path = Path("/run/phi/keys/keys-research-job")
    ui_secrets: Path = Path("/run/phi/secrets/dashboard-gen")
    ui_keys: Path = Path("/run/phi/keys/keys-dashboard")

    @property
    def ui_price_file(self) -> Path:
        return self.ui_config / AI_DIRECTORY / UI_PRICE_FILE


CONTAINER = ContainerLayout()


def container_mode(environ: Mapping[str, str] | None = None) -> bool:
    """`PHI_RUNTIME=container` (the platform image sets it)."""
    return openrouter_client.container_mode(environ)


def secret_env_name(name: str) -> str:
    """`research-job-password` -> `PHI_SECRET_RESEARCH_JOB_PASSWORD`, the variable the platform
    worker sets for a credential file it hands to a job (the same rule as
    `api.platform.jobs.secret_env_name`; a platform test keeps them equal)."""
    if re.fullmatch(r"[a-z0-9][a-z0-9.-]{2,47}", name) is None:
        raise ValueError("bad secret name")
    return "PHI_SECRET_" + re.sub(r"[^A-Z0-9]", "_", name.upper())


def secret_file(
    name: str, root: Path, *, owner_key: bool, environ: Mapping[str, str] | None = None
) -> Path:
    """A credential file: the absolute path in `PHI_SECRET_<NAME>` when set, else its fixed
    place, `<root>/<name>/key` for an owner-entered key (§5.3) or `<root>/<name>`."""
    environ = os.environ if environ is None else environ
    value = (environ.get(secret_env_name(name)) or "").strip()
    if value:
        path = Path(value)
        if not path.is_absolute():
            raise ConfigError("secret-path-invalid")
        return path
    return Path(root) / name / "key" if owner_key else Path(root) / name


def https_proxy(environ: Mapping[str, str] | None = None) -> tuple[str, int] | None:
    """The egress proxy in container mode (H1), None outside it; ConfigError when unusable."""
    try:
        return openrouter_client.https_proxy(environ)
    except ValueError as error:
        raise ConfigError(str(error)) from None


def container_data_class(environ: Mapping[str, str] | None = None) -> str:
    """The research identity the job expects: `test` in the rehearsal stack, else `research`."""
    environ = os.environ if environ is None else environ
    value = (environ.get(DATA_CLASS_VARIABLE) or "").strip().lower()
    if value in ("", "real", "research"):
        return "research"
    if value == "test":
        return "test"
    raise ConfigError("data-class-invalid")


def research_home(
    environ: Mapping[str, str] | None = None, *, layout: ContainerLayout | None = None
) -> Path:
    """The research home: the container volume in container mode, else the host default."""
    return Path((layout or CONTAINER).home) if container_mode(environ) else DEFAULT_HOME


def load_container(
    *,
    environ: Mapping[str, str] | None = None,
    layout: ContainerLayout | None = None,
    checkout: Path = CHECKOUT,
) -> JobConfig:
    """The job's configuration in container mode (see the module doc)."""
    environ = os.environ if environ is None else environ
    layout = layout or CONTAINER
    home = Path(layout.home)
    if not home.is_dir():
        raise ConfigError("home-missing")
    home = home.resolve()
    if _inside(home, Path(checkout).resolve()):
        raise ConfigError("home-inside-checkout")
    https_proxy(environ)  # refuse a missing or malformed proxy before anything is sent
    expect_class = container_data_class(environ)
    database = Database(
        CONTAINER_POSTGRES_HOST,
        CONTAINER_POSTGRES_PORT,
        CONTAINER_DATABASE,
        JOB_ROLE,
        secret_file(JOB_PASSWORD_SECRET, layout.job_secrets, owner_key=False, environ=environ),
    )
    try:
        data = _read_json(Path(layout.ui_config) / CONFIG_FILE, "config")
        present = True
    except ConfigError as error:
        if error.code != "config-missing":
            raise
        data, present = {}, False
    # Hosts and paths never come from config-ui (M2): its `qdrant` object is ignored.
    data = {key: value for key, value in data.items() if key != "qdrant"}
    config = parse_config(home, data, database, present=present)
    return dataclasses.replace(
        config,
        qdrant_url=CONTAINER_QDRANT_URL,
        qdrant_key_file=secret_file(
            QDRANT_KEY_SECRET, layout.job_secrets, owner_key=False, environ=environ
        ),
        key_file=secret_file(JOB_KEY_SECRET, layout.job_keys, owner_key=True, environ=environ),
        expect_class=expect_class,
        container=True,
    )


def load(
    home: Path | None = None,
    *,
    profile: Path | None = None,
    checkout: Path = CHECKOUT,
    expect_class: str = "research",
    environ: Mapping[str, str] | None = None,
    layout: ContainerLayout | None = None,
) -> JobConfig:
    """Read and check both files; ConfigError (exit 3) on anything unusable.

    In container mode the fixed layout is read instead (`load_container`), and `home` must be
    None: the platform passes no paths on a job's command line.
    """
    if container_mode(environ):
        if home is not None:
            raise ConfigError("home-fixed-in-container")
        return load_container(environ=environ, layout=layout, checkout=checkout)
    if expect_class not in DATA_CLASSES:
        raise ConfigError("expect-class-invalid")
    home = check_home(
        home if home is not None else DEFAULT_HOME, profile=profile, checkout=checkout
    )
    database = parse_storage(home, _read_json(home / STORAGE_FILE, "storage-config"))
    try:
        data = _read_json(home / CONFIG_FILE, "config")
        present = True
    except ConfigError as error:
        if error.code != "config-missing":
            raise
        data, present = {}, False
    config = parse_config(home, data, database, present=present)
    return dataclasses.replace(config, expect_class=expect_class)


# ---------------------------------------------------------------------- dashboard (research-ui)


def _ui_section(data: Mapping[str, Any], name: str) -> Mapping[str, Any] | None:
    if name not in data:
        return None
    value = data[name]
    if not isinstance(value, Mapping):
        raise ConfigError(f"ui-config-invalid:{name}")
    unknown = set(value) - _UI_KEYS[name]
    if unknown:
        raise ConfigError(f"ui-config-unknown-key:{name}")
    return value


def _ui_research_home(value: object, storage: Path, checkout: Path) -> Path | None:
    """The research home, absolute, outside the checkout and the profile (RT3)."""
    if value is None:
        return None
    if not isinstance(value, str) or not value or len(value) > 400:
        raise ConfigError("ui-config-invalid:research_home")
    path = Path(value)
    if not path.is_absolute():
        raise ConfigError("ui-config-invalid:research_home")
    path = path.resolve()
    profile = storage.parent
    checkout = Path(checkout).resolve()
    if _inside(path, checkout) or _inside(checkout, path):
        raise ConfigError("ui-config-invalid:research_home")
    if _inside(path, profile) or _inside(profile, path):
        raise ConfigError("ui-config-invalid:research_home")
    return path


def parse_ui(
    storage: Path,
    data: Mapping[str, Any],
    *,
    checkout: Path = CHECKOUT,
    container: ContainerLayout | None = None,
    environ: Mapping[str, str] | None = None,
) -> UiConfig:
    """`research-ui.json` (see `UiConfig`); every key but `postgres` is optional.

    With `container` (a layout), the switches and caps are read as on the host, but the
    database and Qdrant hosts, the role's password file, the Qdrant read key, the research home
    and the key directory are the container constants and places: whatever the file says about
    them is ignored (M2).
    """
    if container is not None:
        return _parse_ui_container(storage, data, container, environ)
    unknown = set(data) - _UI_KEYS[""]
    if unknown:
        raise ConfigError("ui-config-unknown-key:root")
    if data.get("version", UI_CONFIG_VERSION) != UI_CONFIG_VERSION:
        raise ConfigError("ui-config-version-unsupported")
    enabled = data.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ConfigError("ui-config-invalid:enabled")
    data_class = data.get("data_class", "research")
    if data_class not in DATA_CLASSES:
        raise ConfigError("ui-config-invalid:data_class")
    postgres = _ui_section(data, "postgres")
    if postgres is None:
        raise ConfigError("ui-config-invalid:postgres")
    host, port, name = postgres.get("host"), postgres.get("port"), postgres.get("database")
    if not isinstance(host, str) or host not in LOOPBACK_HOSTS:
        raise ConfigError("ui-config-host-not-loopback")
    if type(port) is not int or not 0 < port < 65536:
        raise ConfigError("ui-config-invalid:postgres")
    if not isinstance(name, str) or _DATABASE.fullmatch(name) is None:
        # Never phi_local: the research page reads public literature only.
        raise ConfigError("ui-config-database-refused")
    if postgres.get("role", UI_ROLE) != UI_ROLE:
        # The least-privileged research role: reads, owner marks and the Ask AI ledger.
        raise ConfigError("ui-config-role-refused")
    password = _home_file(
        storage, postgres.get("password_file", UI_PASSWORD_FILE), "ui-config-invalid:postgres"
    )
    database = Database(
        host,
        port,
        name,
        UI_ROLE,
        password,
        application_name="phi-dashboard-research",
        connect_timeout=UI_CONNECT_TIMEOUT,
    )
    qdrant = _ui_section(data, "qdrant")
    url = key_file = None
    if qdrant is not None:
        url = qdrant.get("url", DEFAULT_QDRANT_URL)
        if (
            not isinstance(url, str)
            or re.fullmatch(r"http://(127\.0\.0\.1|\[::1\]):[0-9]{1,5}/?", url) is None
        ):
            raise ConfigError("ui-config-invalid:qdrant.url")
        url = url.rstrip("/")
        key_file = _home_file(
            storage, qdrant.get("read_key_file", UI_QDRANT_KEY_FILE), "ui-config-invalid:qdrant"
        )
    ai_section = _ui_section(data, "ai") or {}
    try:
        ai = parse_ai(ai_section, default_enabled=False, model_features=_UI_MODEL_FEATURES)
    except ConfigError as error:
        raise ConfigError("ui-" + error.code) from None
    chat = parse_chat(_ui_section(data, "chat") or {})
    askme = parse_askme(_ui_section(data, "askme") or {})
    return UiConfig(
        storage=storage,
        database=database,
        enabled=enabled,
        data_class=data_class,
        qdrant_url=url,
        qdrant_read_key_file=key_file,
        research_home=_ui_research_home(data.get("research_home"), storage, checkout),
        ai=ai,
        chat=chat,
        askme=askme,
    )


def parse_askme(data: Mapping[str, Any]) -> AskMeSettings:
    """The `askme` object of research-ui.json; absent keys are off (and revision 0)."""
    values = {}
    for name in ("enabled", "owner_data_enabled"):
        value = data.get(name, False)
        if not isinstance(value, bool):
            raise ConfigError(f"ui-config-invalid:askme.{name}")
        values[name] = value
    revision = _integer(
        data.get("revision", 0), 0, ASKME_MAX_REVISION, "ui-config-invalid:askme.revision"
    )
    return AskMeSettings(revision=revision, **values)


def parse_chat(data: Mapping[str, Any]) -> ChatSettings:
    """The `chat` object of research-ui.json; absent keys are off (and 8 turns)."""
    enabled = data.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ConfigError("ui-config-invalid:chat.enabled")
    owner_data = data.get("owner_data_enabled", False)
    if not isinstance(owner_data, bool):
        raise ConfigError("ui-config-invalid:chat.owner_data_enabled")
    max_turns = _integer(
        data.get("max_turns", CHAT_MAX_TURNS), 1, CHAT_MAX_TURNS, "ui-config-invalid:chat.max_turns"
    )
    return ChatSettings(enabled=enabled, max_turns=max_turns, owner_data_enabled=owner_data)


def _parse_ui_container(
    storage: Path,
    data: Mapping[str, Any],
    layout: ContainerLayout,
    environ: Mapping[str, str] | None,
) -> UiConfig:
    unknown = set(data) - _UI_KEYS[""]
    if unknown:
        raise ConfigError("ui-config-unknown-key:root")
    # Validate everything the host path validates, against a stand-in loopback block, then
    # replace every host, role, path and key location with the container's (M2).
    sections = {key: value for key, value in data.items() if key not in ("postgres", "qdrant")}
    postgres = _ui_section(data, "postgres") or {}
    database_name = postgres.get("database", CONTAINER_DATABASE)
    if not isinstance(database_name, str) or _DATABASE.fullmatch(database_name) is None:
        raise ConfigError("ui-config-database-refused")
    if postgres.get("role", UI_ROLE) != UI_ROLE:
        raise ConfigError("ui-config-role-refused")
    _ui_section(data, "qdrant")
    stand_in = {
        **sections,
        "postgres": {"host": "127.0.0.1", "port": CONTAINER_POSTGRES_PORT,
                     "database": CONTAINER_DATABASE},
        "research_home": None,
    }  # fmt: skip
    host_view = parse_ui(storage, stand_in, checkout=Path(storage) / "no-checkout")
    database = Database(
        CONTAINER_POSTGRES_HOST,
        CONTAINER_POSTGRES_PORT,
        CONTAINER_DATABASE,
        UI_ROLE,
        secret_file(UI_PASSWORD_SECRET, layout.ui_secrets, owner_key=False, environ=environ),
        application_name="phi-dashboard-research",
        connect_timeout=UI_CONNECT_TIMEOUT,
    )
    return dataclasses.replace(
        host_view,
        database=database,
        qdrant_url=CONTAINER_QDRANT_URL,
        qdrant_read_key_file=secret_file(
            QDRANT_READ_KEY_SECRET, layout.ui_secrets, owner_key=False, environ=environ
        ),
        research_home=Path(layout.home),
        key_directory=Path(layout.ui_keys),
        own_price_file=layout.ui_price_file,
        container=True,
    )


def ui_config_path(profile: Path) -> Path:
    return Path(profile) / "storage" / UI_CONFIG_FILE


def load_ui(
    profile: Path,
    *,
    checkout: Path = CHECKOUT,
    environ: Mapping[str, str] | None = None,
    layout: ContainerLayout | None = None,
) -> UiConfig:
    """Read `<profile>\\storage\\research-ui.json`; ConfigError `ui-config-missing` when absent.

    In container mode `profile` is not used: the file is `config-ui/research-ui.json`.
    """
    if container_mode(environ):
        layout = layout or CONTAINER
        storage = Path(layout.ui_config)
        data = _read_json(storage / UI_CONFIG_FILE, "ui-config")
        return parse_ui(storage, data, checkout=checkout, container=layout, environ=environ)
    storage = Path(profile).expanduser().resolve() / "storage"
    data = _read_json(storage / UI_CONFIG_FILE, "ui-config")
    return parse_ui(storage, data, checkout=checkout)


# ---------------------------------------------------------------------- OpenRouter key


@dataclass(frozen=True)
class KeyChoice:
    """Which key the job uses. `key` is None when none is configured; `notice` is said once."""

    key: model_client.ApiKey | None = field(repr=False)
    source: str  # "job", "lab" or "none"
    reason: str | None = None
    notice: str | None = None


LabKeySource = Callable[[], tuple[Any, str | None]]


def _lab_key_status() -> tuple[Any, str | None]:
    from .. import openrouter_client  # the lab key: process environment, then .env

    return openrouter_client.config_status()


def choose_key(config: JobConfig, *, lab_key: LabKeySource = _lab_key_status) -> KeyChoice:
    """The dedicated job key when present; otherwise the lab key, with a notice.

    In container mode only the job key counts: no lab key, environment or `.env` (§4.10).
    """
    path = config.job_key_file
    try:
        present = path.exists() or path.is_symlink()
    except OSError:
        present = True  # cannot even be looked at: refused below rather than skipped
    if present:
        try:
            return KeyChoice(model_client.read_key_file(path), "job")
        except model_client.ModelClientError as error:
            # A job key that exists but cannot be read is not silently replaced by another.
            return KeyChoice(None, "none", f"job-key-{error.code}")
    if config.container:
        return KeyChoice(None, "none", "key-missing")
    try:
        lab, reason = lab_key()
    except (OSError, ValueError):
        return KeyChoice(None, "none", "lab-key-unreadable")
    if lab is None:
        return KeyChoice(None, "none", reason or "key-missing")
    try:
        key = model_client.ApiKey(getattr(lab, "key", None))
    except model_client.ModelClientError as error:
        return KeyChoice(None, "none", f"lab-{error.code}")
    return KeyChoice(key, "lab", None, LAB_KEY_NOTICE)
