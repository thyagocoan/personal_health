"""Private HTTPS upload and a separate loopback owner interface."""

import asyncio
import ipaddress
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import threading
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile, mkdtemp
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from cryptography import x509
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from starlette.concurrency import run_in_threadpool
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import exam_reference, imedical_catalogue
from .apple_daily_totals import APPLE_DAILY_EXPORT_ROUTE, UploadQueue, receive_apple_export
from .apple_export_http import APPLE_EXPORT_ROUTE as ROUTE
from .calendar_feed import create_calendar_router
from .exam_plan_routes import create_exam_plan_router
from .food_library import FoodLibrary, FoodLibraryError, latest_library
from .goal_planning import create_goal_planning_router, day_goals_between, load_history
from .health_metrics_routes import create_health_metrics_router
from .health_overview import instant, reporting_zone
from .health_stats import create_health_stats_router
from .journal import JournalStore, create_journal_router
from .localdb.config import load_root_key
from .localdb.contracts import STARTING, LocalStorageError, LocalStorageUnavailable
from .localdb.spool import SpoolFull
from .medicines import MedicineStore, MedicineTerms, create_medicines_router
from .nutrition_routes import create_nutrition_router
from .owner_request import owner_only
from .personal_clinical import ClinicalStore, create_clinical_router
from .personal_profile import (
    ProfileStore,
    create_profile_router,
    daily_goals,
    reference_age_band,
)
from .planning_store import PlanningStore
from .platform import trust
from .record_timeline import create_timeline_router
from .sync_store import SyncStore
from .training_preferences import TrainingPreferenceStore
from .training_routes import TILE_HOST, create_training_router

LOGGER = logging.getLogger(__name__)
LOCAL_PORT = 3110
#: `--storage` values. SQLite stays the default until the owner's cutover (LOCAL_STORAGE.md 8).
STORAGE_BACKENDS = ("sqlite", "postgres")
DEFAULT_STORAGE = "sqlite"
#: Seconds a client should wait after a 503 for a database that is still starting (1.4).
STARTING_RETRY_AFTER = 5
#: The `storage` reason of a store this process could not open, or one not built yet for the
#: chosen backend. No Retry-After: the owner restarts the dashboard after fixing it.
STORE_UNAVAILABLE = "unavailable"
#: Seconds the iPad is told to wait while uploads are paused by a service command (4.7).
UPLOADS_PAUSED_RETRY_AFTER = 300
APPLE_SECTIONS = {
    "metrics",
    "workouts",
    "stateOfMind",
    "medications",
    "symptoms",
    "cycleTracking",
    "ecg",
    "heartRateNotifications",
}
# The two content security policies (ADR-017, design section 3.4). DEFAULT_CSP goes on every
# response except the workout detail page when the owner's map mode allows map tiles.
DEFAULT_CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
)
TILE_CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    f"connect-src 'self'; img-src https://{TILE_HOST}; frame-ancestors 'none'; "
    "base-uri 'none'; form-action 'none'"
)
WORKOUT_PAGE = re.compile(r"/training/workouts/[0-9a-f]{32}")
# Scripts served on the owner dashboard only; a missing file is a 404, not a server error.
WORKOUT_SCRIPTS = {
    "/workout-icons.js": "workout_icons.js",
    "/workout.js": "workout_ui.js",
    "/workout-map.js": "workout_map.js",
}
PRIVATE_NETWORKS = tuple(
    ipaddress.IPv4Network(value)
    for value in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8")
)


def local_path(path: Path, repo: Path) -> Path:
    path = path.resolve()
    if path.is_relative_to(repo):
        raise ValueError("Choose a private profile directory outside the checkout.")
    return path


def _private_file(path: Path, data: bytes) -> None:
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as target:
        target.write(data)


def _name(common_name):
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])


def _certificate(subject, issuer, key, before, after):
    return (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key)
        .serial_number(x509.random_serial_number())
        .not_valid_before(before)
        .not_valid_after(after)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key), critical=False)
    )


def _certificate_files(address: ipaddress.IPv4Address) -> dict[str, bytes]:
    """Issue a new authority and a server certificate. The authority's key is not kept."""
    now = datetime.now(UTC)
    before = now - timedelta(minutes=5)
    root_name = _name("Personal Health Local Sync CA")
    root_key = ec.generate_private_key(ec.SECP256R1())
    root = (
        _certificate(root_name, root_name, root_key.public_key(), before, now + timedelta(days=370))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=False,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .sign(root_key, hashes.SHA256())
    )
    server_key = ec.generate_private_key(ec.SECP256R1())
    server = (
        _certificate(
            _name(str(address)),
            root_name,
            server_key.public_key(),
            before,
            now + timedelta(days=365),
        )
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(address)]), critical=False)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(root_key.public_key()),
            critical=False,
        )
        .sign(root_key, hashes.SHA256())
    )
    return {
        "sync-ca.cer": root.public_bytes(serialization.Encoding.DER),
        "server-key.pem": server_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ),
        "server.pem": server.public_bytes(serialization.Encoding.PEM),
    }


def _replace_private_file(path: Path, data: bytes) -> None:
    with NamedTemporaryFile(dir=path.parent, prefix=".replace-", delete=False) as output:
        temporary = Path(output.name)
        output.write(data)
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def renew_certificates(home: Path) -> str | None:
    """Replace the authority and server certificate of an existing profile.

    The store key, upload token, profile settings and databases are not touched. Each
    replaced file is kept beside the new one with a `.previous` suffix. Returns the new
    expiry. The receiver serves the new certificate after a restart, and devices must
    trust the new authority.
    """
    try:
        config = json.loads((home / "profile.json").read_text(encoding="utf-8"))
        address = ipaddress.IPv4Address(config["bind"])
    except (OSError, KeyError, TypeError, ValueError):
        raise ValueError("Initialize a sync profile before renewing its certificate.") from None
    files = _certificate_files(address)
    for name in files:
        if (home / name).is_file():
            _replace_private_file(home / (name + ".previous"), (home / name).read_bytes())
    for name, data in files.items():
        _replace_private_file(home / name, data)
    return certificate_expires(home)


def certificate_expires(home: Path) -> str | None:
    """Return when the receiver's certificate expires, as ISO-8601 UTC, if it is readable."""
    try:
        certificate = x509.load_pem_x509_certificate((home / "server.pem").read_bytes())
    except (OSError, ValueError):
        return None
    return certificate.not_valid_after_utc.isoformat()


def create_profile(home: Path, bind: str, port: int) -> dict:
    interface = ipaddress.IPv4Interface(bind)
    if (
        not any(interface.network.subnet_of(block) for block in PRIVATE_NETWORKS)
        or interface.ip.is_unspecified
        or (
            interface.network.prefixlen < 31
            and interface.ip
            in {interface.network.network_address, interface.network.broadcast_address}
        )
        or not 1024 <= port <= 65535
        or port == LOCAL_PORT
    ):
        raise ValueError("Use a private IPv4 address and subnet, and a dedicated non-system port.")
    if home.exists():
        raise FileExistsError(f"The profile directory already exists: {home}")
    home.parent.mkdir(parents=True, exist_ok=True)
    config = {"bind": str(interface.ip), "network": str(interface.network), "port": port}
    # Build beside the destination and rename on success, so a failure leaves no partial
    # profile for the next run to refuse.
    staging = Path(mkdtemp(prefix=f".{home.name}-", dir=home.parent))
    try:
        for name, data in _certificate_files(interface.ip).items():
            _private_file(staging / name, data)
        _private_file(staging / "upload-token", secrets.token_urlsafe(36).encode() + b"\n")
        _private_file(staging / "store-key", secrets.token_bytes(32))
        SyncStore(staging).initialize()
        _private_file(staging / "profile.json", json.dumps(config).encode())
        os.rename(staging, home)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return config


def replace_token(home: Path, name: str) -> None:
    token_path = home / name
    if not token_path.is_file():
        raise ValueError("Initialize a sync profile before rotating a token.")
    with NamedTemporaryFile(dir=home, prefix=".token-", delete=False) as output:
        temporary = Path(output.name)
        output.write(secrets.token_urlsafe(36).encode() + b"\n")
    try:
        os.replace(temporary, token_path)
    finally:
        temporary.unlink(missing_ok=True)


def upload_url(config: dict) -> str:
    return f"https://{config['bind']}:{config['port']}{ROUTE}"


def merge_profile_measurements(status: dict, profile: dict | None, zone: ZoneInfo) -> None:
    """Prefer a saved weight or height that is newer than the Apple Health measurement."""
    if not profile:
        return
    body = status["body"]
    for field, target, timestamp_key, divisor in (
        ("weight_kg", "weight_kg", "weight_at", 1),
        ("height_cm", "height_m", "height_at", 100),
    ):
        manual_at = profile[timestamp_key]
        recorded_at = body[timestamp_key]
        if profile[field] is None or not (
            body[target] is None
            or (
                manual_at
                and recorded_at
                and datetime.fromisoformat(manual_at) > datetime.fromisoformat(recorded_at)
            )
        ):
            continue
        body[target] = profile[field] / divisor
        body[timestamp_key] = manual_at
        if target == "weight_kg" and manual_at:
            # The weight card, weight history and weekly trend describe the same reading.
            recorded = instant(manual_at)
            local_day = recorded.astimezone(zone).date()
            weight = round(body[target], 3)
            earlier = [
                point
                for point in body["history"]
                if instant(point["start"]).astimezone(zone).date() != local_day
            ]
            body["history"] = [*earlier, {"start": recorded.isoformat(), "weight_kg": weight}][-30:]
            trend_day = status.get("metric_trend", {}).get(local_day.isoformat())
            if trend_day is not None:
                trend_day["weight_kg"] = {"value": weight, "unit": "kg"}
    if body["height_m"] and body["weight_kg"]:
        body["bmi"] = round(body["weight_kg"] / body["height_m"] ** 2, 2)


def _authorized(request: Request, token_path: Path) -> None:
    values = request.headers.getlist("authorization")
    expected = b"Bearer " + token_path.read_bytes().strip()
    if len(values) != 1 or not secrets.compare_digest(values[0].encode("latin-1"), expected):
        raise HTTPException(401, "Invalid token", headers={"WWW-Authenticate": "Bearer"})


class StoreUnavailable(LocalStorageUnavailable):
    """Raised by every call to a store that could not be opened (reason ``unavailable``).

    The app's LocalStorageError handler, and the routers that answer storage errors themselves,
    turn it into ``503 {"detail": "Local storage unavailable", "storage": "unavailable"}``.
    """

    def __init__(self) -> None:
        # No database was asked; the pages show their own text for this reason (STORAGE-11).
        self.reason = STORE_UNAVAILABLE
        LocalStorageError.__init__(self)


class UnavailableStore:
    """Stands in for a store that failed to open, so the dashboard still starts (EXT-23)."""

    def __getattr__(self, name: str):
        if name.startswith("_"):
            raise AttributeError(name)

        def unavailable(*_args, **_kwargs):
            raise StoreUnavailable()

        return unavailable


def _open_or_unavailable(name: str, factory):
    """The store `factory()` builds, or an UnavailableStore if it cannot be opened.

    Only the exception's type is logged: its text could name a path in the private profile.
    """
    try:
        return factory()
    except Exception as error:  # noqa: BLE001 - a failure leaves only its own routes at 503
        LOGGER.warning("The %s store could not be opened (%s)", name, type(error).__name__)
        return UnavailableStore()


def _postgres_medicines(pool, root_key: bytes):
    # Imported on use, so a PostgreSQL medicine store that fails to load stays a 503 (EXT-11).
    from .localdb.medicine_store import MedicineStore as PostgresMedicineStore

    return PostgresMedicineStore(pool, root_key=root_key)


def _postgres_journal(pool, root_key: bytes):
    from .localdb.journal_store import JournalStore as PostgresJournalStore

    return PostgresJournalStore(pool, root_key=root_key)


def _postgres_planning(pool, root_key: bytes):
    # Imported on use, as the medicine and journal stores are (CAL-02).
    from .localdb.planning_store import PlanningStore as PostgresPlanningStore

    return PostgresPlanningStore(pool, root_key)


def _food_library_provider(home: Path):
    """The zero-argument food library provider of the nutrition routes (NUT-08, CAL-02).

    The library is the newest build in `<research-home>\\foods` (NUTRITION_AND_CALENDAR 2.2),
    and the dashboard knows the research home only from `research_home` in
    `<home>\\storage\\research-ui.json`. No file, or no `research_home` in it, or no build
    there, is None ("not built"). An invalid file is a FoodLibraryError ("unavailable"), as is
    a build that fails its checks on open. An opened build is kept until a newer one appears
    or the file changes, so its SHA-256 is checked once, not on every request.
    """
    from .research.config import ConfigError, load_ui

    lock = threading.Lock()
    opened: dict[str, object] = {}

    def provide() -> FoodLibrary | None:
        try:
            research_home = load_ui(home).research_home
        except ConfigError as error:
            if error.code == "ui-config-missing":
                return None
            raise FoodLibraryError("research-config-invalid") from None
        except OSError:
            raise FoodLibraryError("research-config-unreadable") from None
        if research_home is None:
            return None
        try:
            path = latest_library(research_home)
            if path is None:
                return None
            stat = path.stat()
        except OSError:
            # A folder or file this process cannot list or read: never a 500.
            raise FoodLibraryError("food-library-unreadable") from None
        key = (str(path), stat.st_size, stat.st_mtime_ns)
        with lock:
            if opened.get("key") != key:
                # The earlier build is dropped, not closed: a request may still be reading it.
                try:
                    opened.update(key=key, library=FoodLibrary.open(path), error=None)
                except FoodLibraryError as error:
                    # Remembered for this file state, so a damaged build is hashed once.
                    opened.update(key=key, library=None, error=error.code)
            if opened["error"] is not None:
                raise FoodLibraryError(opened["error"])
            return opened["library"]

    return provide


@dataclass
class StorageBackend:
    """The stores one app serves. ``None`` clinical and profile stores mean SQLite in ``home``.

    `medicines`, `journal` and `planning` are an UnavailableStore when they could not be opened.
    """

    kind: str
    sync: object
    clinical: object | None = None
    profile: object | None = None
    preferences: object | None = None
    pool: object | None = None
    owns_pool: bool = False
    queue: UploadQueue | None = None
    medicines: object | None = None
    journal: object | None = None
    planning: object | None = None


def open_storage(home: Path, *, owner: bool, storage: str, pool=None) -> StorageBackend:
    """Build the stores for `--storage`. Opens no database connection.

    For PostgreSQL the pool comes from `<home>/storage/storage.json` unless one is given (the
    tests pass a pool for a disposable database). It connects in the background once the app
    starts, so a database that is not ready never blocks start-up (LOCAL_STORAGE.md 1.4).
    """
    if storage not in STORAGE_BACKENDS:
        raise ValueError("Choose --storage sqlite or postgres.")
    if storage == "sqlite":
        store = SyncStore(home)
        store.initialize()
        if not owner:
            return StorageBackend("sqlite", store)
        return StorageBackend(
            "sqlite",
            store,
            # One clinical store for the records, Health page, Timeline and research routes.
            clinical=ClinicalStore(home),
            profile=ProfileStore(home),
            preferences=TrainingPreferenceStore(home),
            medicines=_open_or_unavailable("medicine", lambda: MedicineStore(home)),
            journal=_open_or_unavailable("journal", lambda: JournalStore(home)),
            # CAL-02: nutrition planning and calendar stamps in `<home>/planning.sqlite3`.
            planning=_open_or_unavailable("planning", lambda: PlanningStore(home)),
        )
    # Imported here so the SQLite path never loads the PostgreSQL driver.
    from .localdb.clinical_store import ClinicalStore as PostgresClinicalStore
    from .localdb.pool import DASHBOARD_SIZE, RECEIVER_SIZE, LocalPool
    from .localdb.profile_store import ProfileStore as PostgresProfileStore
    from .localdb.spool import UploadSpool
    from .localdb.sync_store import SyncStore as PostgresSyncStore
    from .localdb.training_store import TrainingPreferenceStore as PostgresPreferences

    root_key = load_root_key(home)
    owns_pool = pool is None
    if owns_pool:
        minimum, maximum = DASHBOARD_SIZE if owner else RECEIVER_SIZE
        pool = LocalPool.from_profile(
            home,
            application_name="phi-dashboard" if owner else "phi-receiver",
            min_size=minimum,
            max_size=maximum,
        )
    store = PostgresSyncStore(pool, root_key=root_key)
    if not owner:
        queue = UploadQueue(store, pool, UploadSpool(home, root_key))
        return StorageBackend("postgres", store, pool=pool, owns_pool=owns_pool, queue=queue)
    return StorageBackend(
        "postgres",
        store,
        clinical=PostgresClinicalStore(pool, home=home, root_key=root_key),
        profile=PostgresProfileStore(pool),
        preferences=PostgresPreferences(pool, root_key=root_key),
        pool=pool,
        owns_pool=owns_pool,
        # EXT-11 and EXT-13. Never a SQLite fallback beside the database.
        medicines=_open_or_unavailable("medicine", lambda: _postgres_medicines(pool, root_key)),
        journal=_open_or_unavailable("journal", lambda: _postgres_journal(pool, root_key)),
        planning=_open_or_unavailable("planning", lambda: _postgres_planning(pool, root_key)),
    )


def open_script_pool(home: Path, application_name: str):
    """An opened PostgreSQL pool for a command-line tool (`--storage postgres`).

    Reads `<home>/storage/storage.json` (a missing or invalid file is a ValueError). The pool
    connects in the background; the first store call waits for it up to the checkout timeout
    and raises LocalStorageUnavailable with the reason when it cannot. Close it when done.
    """
    from .localdb.pool import LocalPool

    return LocalPool.from_profile(
        home, application_name=application_name, min_size=1, max_size=2
    ).open()


def _research_router(home: Path, backend, terms, runtime=None):
    """The research page and `/v1/research/*` (RESEARCH-13). It reads its own database from
    `<home>/storage/research-ui.json` on each request, so a missing or stopped research store
    answers 503 on those routes only and never stops the dashboard from starting. `terms` is
    the listed medicine names snapshot for the pre-send check (EXT-18). `runtime` is the
    process's research runtime, shared with Ask me (one SpendGuard, ASKME-09)."""
    from .personal_clinical import ClinicalStore, _result_key_of
    from .research.routes import create_research_router

    clinical: list = []

    def owner_exam_keys() -> set[str]:
        # The `mine` flag of a topic, from the owner's own results, in this process only.
        if not clinical:
            store = backend.clinical
            clinical.append(store if store is not None else ClinicalStore(home))
        return {key for result in clinical[0].results() if (key := _result_key_of(result))}

    return create_research_router(
        home,
        owner_check=owner_only,
        owner_exam_keys=owner_exam_keys,
        runtime=runtime,
        medicine_terms=terms,
    )


def _system_zone(
    environ=None,
    localtime: Path = Path("/etc/localtime"),
    now=None,
) -> ZoneInfo:
    """The system's local zone, standard library only: a valid IANA `TZ`; else the zone the
    `/etc/localtime` link names (Linux); else the current UTC offset of the system's local time
    (`datetime.astimezone()`, as `apple_daily_totals` reads it; Windows has no IANA name in the
    standard library) as the fixed `Etc/GMT` zone of that offset. Read on each call, so a
    daylight-saving change is followed. UTC only for an offset that is not whole hours."""
    environ = os.environ if environ is None else environ
    name = str(environ.get("TZ") or "").strip().lstrip(":")
    if name:
        try:
            return reporting_zone(name)
        except ValueError:
            pass
    try:
        target = os.path.realpath(localtime).replace("\\", "/")
        if "/zoneinfo/" in target:
            return reporting_zone(target.split("/zoneinfo/", 1)[1])
    except (OSError, ValueError):
        pass
    offset = (now or datetime.now)().astimezone().utcoffset()
    seconds = int(offset.total_seconds()) if offset is not None else 0
    if seconds % 3600 == 0 and -12 <= seconds // 3600 <= 14:
        hours = seconds // 3600
        # The Etc/GMT names have POSIX signs: Etc/GMT+3 is three hours behind UTC.
        return ZoneInfo("UTC") if hours == 0 else ZoneInfo(f"Etc/GMT{-hours:+d}")
    return ZoneInfo("UTC")


def _askme_zone() -> ZoneInfo:
    """Ask me's planner zone: `PHI_TZ` (the owner's IANA zone; the container platform requires
    it), otherwise the system's local zone (`_system_zone`), never silently UTC (ASKME-13 M5)."""
    from .platform.scheduler import load_zone

    try:
        return load_zone(os.environ.get("PHI_TZ"))
    except Exception:  # noqa: BLE001 - unset or invalid: the system's zone
        return _system_zone()


def _sharing_latch(runtime):
    """The research runtime's stop latch: `share_switch.LATCH` unless the runtime was given
    another (tests); a runtime without one (a test stand-in) means the process latch."""
    from .research import share_switch

    latch = getattr(getattr(runtime, "share_switch", None), "latch", None)
    return latch if isinstance(latch, share_switch.StopLatch) else share_switch.LATCH


def _askme(home: Path, backend, runtime, terms):
    """Ask me (ASKME-09): `(router, lifecycle, store)`, on the owner app only.

    The router serves the page in every storage state. Without PostgreSQL it gets no store, so
    every `/v1/askme/*` route answers 503 `askme_requires_postgresql`, and there is no
    lifecycle. With PostgreSQL: one `AskMeStore` over the dashboard pool (its deletion ledger
    from `PHI_ASKME_LEDGER_DIR`; without it deletions answer 503 `ledger_unavailable`), the
    owner index and its thread (passes only while `askme.enabled`, yielding to interactive OCR
    calls), the single-process guard on its own connection outside the pool, the process's stop
    latch (`share_switch.LATCH`, the one research and nutrition check) and `runtime`, the
    research runtime the research router uses. Hosted calls use the default transport, which
    in container mode tunnels through `HTTPS_PROXY` (egress proxy, `openrouter.ai` only); there
    is no key fallback. Nothing here opens a connection: the lifecycle starts in the lifespan.
    """
    from .askme import routes as askme_routes
    from .askme import settings as askme_settings

    latch = _sharing_latch(runtime)
    switches = askme_settings.SwitchFile(home)
    prices = askme_routes.AskMePrices()
    options = {"owner_check": owner_only, "runtime": runtime, "latch": latch,
               "medicine_terms": terms, "switches": switches, "prices": prices}  # fmt: skip
    if backend.kind != "postgres" or backend.pool is None:
        return askme_routes.create_askme_router(home, store=None, **options), None, None
    from . import ocr_service
    from .askme import context, owner_index
    from .askme.ledger import AskMeLedger, LedgerError
    from .localdb.askme_store import AskMeStore

    root_key = load_root_key(home)
    try:
        ledger = AskMeLedger.from_environment(root_key)
    except LedgerError:
        ledger = None
    store = AskMeStore(backend.pool, root_key=root_key, ledger=ledger)

    def embedder():
        # The research runtime's one e5 copy (ASKME-09b), loaded on the first use by either.
        try:
            return runtime.embedder()
        except Exception:  # noqa: BLE001 - the index retries the load later
            raise RuntimeError("askme-embedder-unavailable") from None

    index = owner_index.OwnerIndex(
        owner_index.PgIndexRepository(backend.pool, root_key=root_key),
        root_key=root_key,
        embedder=embedder,
        interactive_in_flight=ocr_service.interactive_in_flight,
    )
    thread = owner_index.IndexThread(index, enabled=lambda: switches.read().enabled)
    # M4: the process lock lives on its own verified connection outside the pool, so it never
    # takes a pooled connection from the routes (`LocalPool.dedicated`).
    process = askme_settings.ProcessGuard(backend.pool.dedicated)

    def sources():
        return context.Sources(
            askme=store,
            clinical=backend.clinical,
            sync=backend.sync,
            profile=backend.profile,
            planning=backend.planning,
            medicines=backend.medicines,
            owner_index=index,
        )

    router = askme_routes.create_askme_router(
        home,
        store=store,
        sources=sources,
        process=process,
        index=index,
        index_thread=thread,
        timezone=_askme_zone,
        key_fallback=None,
        **options,
    )

    def refresh_prices():
        if switches.read().enabled:
            prices.refresh(lambda: askme_routes.askme_model(runtime.config()))

    lifecycle = askme_settings.AskMeLifecycle(
        latch=latch,
        store=store,
        process=process,
        index_thread=thread,
        ledger=ledger,
        refresh_prices=refresh_prices,
    )
    return router, lifecycle, store


def _exam_plan_lookups(home: Path):
    """`mention_lookup` and `item_status` for the exam-plan routes (PANEL_EXAM_PLANNING 8).

    Read through the research UI store as `phi_research_ui` (`ui_store.mention_snapshot(conn,
    mention_id: UUID)` and `ui_store.item_status(conn, canonical_key)`, EXAMS-09), one short
    connection a call, so the clinical code never opens `phi_research`; the runtime is built on
    first use. Whenever research is not set up or cannot be read, a lookup raises: a PUT with a
    mention answers 503 and no choice reads retracted.
    """
    from uuid import UUID

    from .research import routes, ui_store

    runtime: list = []

    def read(name: str, argument):
        found = getattr(ui_store, name, None)
        if found is None:
            raise LookupError(name)
        if not runtime:
            runtime.append(routes.RUNTIME_FACTORY(home))
        runtime[0].ready()
        with runtime[0].connect() as conn:
            return found(conn, argument)

    return (
        lambda mention_id: read("mention_snapshot", UUID(mention_id)),
        lambda canonical_key: read("item_status", canonical_key),
    )


def _unavailable(error: LocalStorageUnavailable) -> JSONResponse:
    """The 503 of LOCAL_STORAGE.md 1.4: `detail` unchanged, plus the additive `storage` code.

    Retry-After is sent while the database is starting, as the design states; the other
    reasons need the owner to act, so a client is not told when to retry.
    """
    headers = {"Retry-After": str(STARTING_RETRY_AFTER)} if error.reason == STARTING else None
    return JSONResponse(error.public_body(), status_code=503, headers=headers)


_END = object()


def _stream(first: object, rest: Iterator[bytes]) -> Iterator[bytes]:
    if first is not _END:
        yield first
        yield from rest


def create_app(
    home: Path,
    config: dict,
    *,
    owner: bool = False,
    storage: str = DEFAULT_STORAGE,
    pool=None,
    peer_rule: trust.PeerRule | None = None,
) -> FastAPI:
    """The owner dashboard (`owner=True`) or the LAN receiver.

    `peer_rule` says which peer may talk to it (`api.platform.trust`). Without one it is built
    here: today's loopback and profile-network rule on the Windows host, or the container rule
    when `PHI_RUNTIME=container` (which refuses with `trust.TrustError` when misconfigured).
    The serve entrypoint (`api.platform.serve`) builds it once and passes it in.
    """
    if peer_rule is None:
        peer_rule = trust.peer_rule(
            "dashboard" if owner else "receiver", network=None if owner else config["network"]
        )
    if peer_rule.service != ("dashboard" if owner else "receiver"):
        raise ValueError("the peer rule belongs to the other service")
    backend = open_storage(home, owner=owner, storage=storage, pool=pool)
    store = backend.sync
    # The listed names for the research pre-send check (3.6, L3), handed to the research
    # router (EXT-18): while it is not loaded, Ask AI and chat refuse with 503.
    terms = MedicineTerms(backend.medicines) if owner else None
    # Ask me's start-up and shutdown (ASKME-09); set below on the owner app with PostgreSQL.
    askme_life = None

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        if backend.owns_pool:
            backend.pool.open()
        if backend.queue is not None:
            backend.queue.start()
        if askme_life is not None:
            # No database call here: the latch binding retries in its own thread.
            askme_life.start()
        # `reload` never raises: a failure leaves the snapshot unloaded, never stops start-up.
        # PostgreSQL loads it in the background, so a database that is not ready yet cannot
        # hold start-up for the pool's checkout timeout.
        loading = None
        if terms is not None:
            if backend.kind == "sqlite":
                await run_in_threadpool(terms.reload)
            else:
                loading = asyncio.ensure_future(run_in_threadpool(terms.reload))
        try:
            yield
        finally:
            if loading is not None:
                await loading
            if askme_life is not None:
                # The index thread and the process lock, before the pool closes.
                await run_in_threadpool(askme_life.stop)
            if backend.queue is not None:
                await run_in_threadpool(backend.queue.stop)
            if backend.owns_pool:
                await run_in_threadpool(backend.pool.close)

    app = FastAPI(
        docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False, lifespan=lifespan
    )
    app.state.storage = backend
    # Read by `owner_request.owner_only` and the platform routes (CONT-05, CONT-09).
    app.state.peer_rule = peer_rule
    # Set by the receiver's service agent on `pause_uploads` / `resume_uploads` (4.7).
    app.state.uploads_paused = False
    # Never a service name here (L6): the Host stays 127.0.0.1 or the profile's LAN address.
    app.add_middleware(
        TrustedHostMiddleware, allowed_hosts=["127.0.0.1"] if owner else [config["bind"]]
    )

    @app.middleware("http")
    async def response_headers(request: Request, call_next):
        client = request.client.host if request.client else None
        if peer_rule.allows_health(client, request.method, request.url.path):
            # Container mode only: the container's own health check, and nothing else.
            response = JSONResponse({"ok": True})
        elif owner and not peer_rule.allows(client):
            response = JSONResponse({"detail": "Dashboard requires this computer"}, status_code=403)
        elif not owner and peer_rule.container and not peer_rule.allows(client):
            response = JSONResponse(
                {"detail": "Upload requires the configured local network"}, status_code=403
            )
        elif (
            owner
            and request.url.path.startswith("/v1/")
            and (
                request.headers.get("origin") not in {None, peer_rule.owner_origin(LOCAL_PORT)}
                or request.headers.get("sec-fetch-site") not in {None, "none", "same-origin"}
            )
        ):
            response = JSONResponse(
                {"detail": "Dashboard requires a same-origin request"}, status_code=403
            )
        else:
            response = await call_next(request)
        # The middleware always decides the policy and assigns it, replacing whatever a handler
        # set (M1). The single exception is the workout page asking for the tile policy on a
        # 200, which its handler does only when the owner's map mode allows tiles.
        csp = DEFAULT_CSP
        if (
            owner
            and WORKOUT_PAGE.fullmatch(request.url.path)
            and response.status_code == 200
            and response.headers.get("content-security-policy") == TILE_CSP
        ):
            csp = TILE_CSP
        # Assignment replaces every earlier value, so each header is sent exactly once.
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = csp
        return response

    @app.exception_handler(sqlite3.Error)
    @app.exception_handler(InvalidTag)
    async def store_error(_request: Request, _error: Exception):
        return JSONResponse({"detail": "Local storage unavailable"}, status_code=503)

    @app.exception_handler(LocalStorageError)
    async def local_storage_error(_request: Request, error: LocalStorageError):
        # Generic text and the SQLSTATE only, never the driver's message (9.1 M1).
        if isinstance(error, LocalStorageUnavailable):
            return _unavailable(error)
        return JSONResponse(error.public_body(), status_code=error.status_code)

    @app.exception_handler(SpoolFull)
    async def spool_full(_request: Request, error: SpoolFull):
        return JSONResponse(
            {"detail": "Upload spool is full"}, status_code=503, headers=error.headers()
        )

    if backend.kind == "postgres":
        import psycopg

        from .localdb.contracts import map_error

        @app.exception_handler(psycopg.Error)
        async def database_error(request: Request, error: psycopg.Error):
            # A driver error that escaped a store; mapped so no value reaches the client (M1).
            return await local_storage_error(request, map_error(error))

    if not owner:

        @app.post(ROUTE)
        @app.post(APPLE_DAILY_EXPORT_ROUTE)
        async def apple_export(request: Request):
            # Host mode: the profile network. Container mode: the relay (or edge gateway) only.
            if not request.client or not peer_rule.allows(request.client.host):
                raise HTTPException(403, "Upload requires the configured local network")
            _authorized(request, home / "upload-token")
            if request.app.state.uploads_paused:
                # A `pause_uploads` service command: refused before the body is read (4.7).
                raise HTTPException(
                    503,
                    "Uploads are paused",
                    headers={"Retry-After": str(UPLOADS_PAUSED_RETRY_AFTER)},
                )
            return await receive_apple_export(request, store, queue=backend.queue)

        return app

    # CONT-09 mounts the `/system` page and `/v1/system/*` routes below this line, on the
    # owner app only. They read `app.state.peer_rule` (`.container` says which runtime) and
    # reach `phi_ops` as `phi_ops_dashboard` through `api.platform.ops_store`.
    directory = Path(__file__).resolve().parent
    # On the Windows host every `/v1/system/*` route answers 404 `container_only`; the page is
    # served in both runtimes and shows that. `/v1/askme/velocity` works in both (PostgreSQL).
    from .platform.system_routes import create_system_router, default_context
    from .research import routes as research_routes

    # One research runtime for the research and Ask me routers (one SpendGuard, ASKME-09).
    research_runtime = research_routes.RUNTIME_FACTORY(home)
    askme_router, askme_life, askme_store = _askme(home, backend, research_runtime, terms)
    system_context = default_context(
        home,
        backend,
        local_port=lambda: LOCAL_PORT,
        root_key=lambda: load_root_key(home),
    )
    # The System page stops and resumes sharing through the same latch and store as Ask me.
    system_context.sharing_latch = _sharing_latch(research_runtime)
    if askme_store is not None:
        system_context.askme_store = lambda: askme_store
    app.include_router(create_system_router(system_context))

    @app.get("/system")
    async def system_page():
        return FileResponse(directory / "system_ui.html", media_type="text/html")

    @app.get("/system.js")
    async def system_script():
        return FileResponse(directory / "system_ui.js", media_type="text/javascript")

    @app.get("/system.css")
    async def system_styles():
        return FileResponse(directory / "system_ui.css", media_type="text/css")

    app.include_router(create_clinical_router(home, store=backend.clinical))
    # Plan next exams (EXAMS-06); research is reached only through the two lookups.
    mention_lookup, item_status = _exam_plan_lookups(home)
    app.include_router(
        create_exam_plan_router(
            backend.clinical, mention_lookup=mention_lookup, item_status=item_status
        )
    )
    app.include_router(create_profile_router(home, store=backend.profile))
    # load_history reads either store: PostgreSQL answers through its own activity_history.
    app.include_router(
        create_goal_planning_router(
            home,
            lambda zone, through: load_history(store, zone, through),
            store=backend.profile,
        )
    )
    profile = backend.profile
    app.include_router(
        create_training_router(store, backend.preferences, tile_csp=TILE_CSP, profile=profile)
    )
    app.include_router(_research_router(home, backend, terms, research_runtime))
    # Ask me (ASKME-09): the page and `/v1/askme/*`, owner app only (no nav link yet, ASKME-11).
    app.include_router(askme_router)
    # Health page data (HEALTH-07) and the record extensions (EXT-23). Every router carries
    # `owner_only`, and the middleware above checks the Origin of every `/v1/` request.
    app.include_router(
        create_health_stats_router(
            store,
            backend.clinical,
            backend.preferences,
            medicines=backend.medicines,
            journal=backend.journal,
            vitals=store,
        )
    )
    app.include_router(create_health_metrics_router(store))
    app.state.medicine_terms = terms
    app.include_router(create_medicines_router(backend.medicines, terms))
    app.include_router(create_journal_router(backend.journal))
    app.include_router(
        create_timeline_router(
            clinical=backend.clinical,
            sync=store,
            medicines=backend.medicines,
            journal=backend.journal,
        )
    )
    # Nutrition (NUT-08) and the calendar feed (CAL-01), mounted by CAL-02 on the owner app
    # only: there is no LAN calendar route (M8). The feed is a read, so a calendar app on this
    # computer may fetch it without an Origin header; `owner_only` needs one only for writes.
    app.include_router(
        create_nutrition_router(
            backend.planning,
            _food_library_provider(home),
            store,
            backend.medicines,
            profile,
        )
    )
    app.include_router(
        create_calendar_router(
            clinical_store=backend.clinical,
            planning_store=backend.planning,
            profile_store=profile,
            sync_store=store,
            root_key=load_root_key(home),
        )
    )

    @app.get("/nutrition")
    async def nutrition_page():
        return FileResponse(directory / "nutrition_ui.html", media_type="text/html")

    @app.get("/nutrition.js")
    async def nutrition_script():
        return FileResponse(directory / "nutrition_ui.js", media_type="text/javascript")

    @app.get("/nutrition.css")
    async def nutrition_styles():
        return FileResponse(directory / "nutrition_ui.css", media_type="text/css")

    @app.get("/health")
    async def health_page():
        return FileResponse(directory / "health_page.html", media_type="text/html")

    @app.get("/health-page.js")
    async def health_page_script():
        return FileResponse(directory / "health_page.js", media_type="text/javascript")

    @app.get("/health-page.css")
    async def health_page_styles():
        return FileResponse(directory / "health_page.css", media_type="text/css")

    @app.get("/")
    async def dashboard():
        return FileResponse(directory / "sync_ui.html", media_type="text/html")

    @app.get("/sync.js")
    async def dashboard_script():
        return FileResponse(directory / "sync_ui.js", media_type="text/javascript")

    @app.get("/vitals.js")
    async def vitals_script():
        return FileResponse(directory / "vitals_ui.js", media_type="text/javascript")

    @app.get("/body-explorer.js")
    async def body_explorer_script():
        return FileResponse(directory / "body_explorer.js", media_type="text/javascript")

    @app.get("/health-ui.css")
    async def dashboard_styles():
        return FileResponse(directory / "health_ui.css", media_type="text/css")

    @app.get("/workout.css")
    async def workout_styles():
        return FileResponse(directory / "workout_ui.css", media_type="text/css")

    @app.get("/theme.js")
    async def theme_script():
        return FileResponse(directory / "theme_ui.js", media_type="text/javascript")

    def workout_script(path: Path):
        # A closure, not a parameter: nothing in the request can choose the file.
        async def serve():
            if not path.is_file():
                raise HTTPException(404, "Not Found")
            return FileResponse(path, media_type="text/javascript")

        return serve

    for route, name in WORKOUT_SCRIPTS.items():
        app.add_api_route(route, workout_script(directory / name), methods=["GET"])

    @app.get("/sync-ca.cer")
    async def certificate():
        return FileResponse(
            home / "sync-ca.cer", filename="sync-ca.cer", media_type="application/pkix-cert"
        )

    @app.get("/v1/sync/status")
    async def status(timezone: str = "UTC", day: str | None = None):
        try:
            if day and len(day) != 10:
                raise ValueError
            zone = reporting_zone(timezone)
            selected = date.fromisoformat(day) if day else None
            if selected in {date.min, date.max}:
                raise ValueError
            status = await run_in_threadpool(
                store.status, zone, selected,
                require_interval_consistency=True, include_metric_trend=True,
            )
            stored_profile = await run_in_threadpool(profile.get)
            status["reference_age_band"] = reference_age_band(
                (stored_profile or {}).get("dob"), datetime.now(zone).date()
            )
            status["goals"] = daily_goals(stored_profile)
            # Accepted per-date goals for the overview's seven days and the week after them.
            shown = selected or datetime.now(zone).date()
            status["day_goals"] = day_goals_between(
                stored_profile, shown - timedelta(days=6), shown + timedelta(days=7)
            )
            merge_profile_measurements(status, stored_profile, zone)
            status["certificate_expires"] = await run_in_threadpool(certificate_expires, home)
        except (ValueError, ZoneInfoNotFoundError, OverflowError):
            raise HTTPException(422, "Invalid reporting day or timezone") from None
        return {"upload_url": upload_url(config), **status}

    @app.get("/v1/sync/details")
    async def details(section: str):
        if section not in APPLE_SECTIONS:
            raise HTTPException(404, "Unknown Apple Health section")
        chunks = store.export_details(section)
        # The first chunk is read before answering, so a storage error is a 503 rather than a
        # response cut off after its headers.
        first = await run_in_threadpool(next, chunks, _END)
        return StreamingResponse(
            _stream(first, chunks),
            media_type="application/x-ndjson",
            headers={"Content-Disposition": f'attachment; filename="apple-health-{section}.jsonl"'},
        )

    @app.get("/records")
    async def clinical_page():
        return FileResponse(directory / "clinical_ui.html", media_type="text/html")

    @app.get("/clinical.js")
    async def clinical_script():
        return FileResponse(directory / "clinical_ui.js", media_type="text/javascript")

    @app.get("/profile")
    async def profile_page():
        return FileResponse(directory / "profile_ui.html", media_type="text/html")

    @app.get("/profile.js")
    async def profile_script():
        return FileResponse(directory / "profile_ui.js", media_type="text/javascript")

    @app.get("/panels")
    async def panels_page():
        return FileResponse(directory / "panels_ui.html", media_type="text/html")

    @app.get("/panels.js")
    async def panels_script():
        return FileResponse(directory / "panels_ui.js", media_type="text/javascript")

    @app.get("/exam-plan.js")
    async def exam_plan_script():
        return FileResponse(directory / "exam_plan_ui.js", media_type="text/javascript")

    @app.get("/v1/panels/explanations", dependencies=[Depends(owner_only)])
    async def panel_explanations():
        return {
            "version": exam_reference.EXPLANATIONS_VERSION,
            "review": exam_reference.EXPLANATIONS_REVIEW,
            "explanations": exam_reference.EXPLANATIONS,
        }

    @app.get("/v1/panels/booking", dependencies=[Depends(owner_only)])
    async def panel_booking():
        return imedical_catalogue.catalogue()

    return app
