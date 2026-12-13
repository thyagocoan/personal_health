"""Every secret file of the platform: its name, class, volumes and consumers (CONT-06).

Design: docs/architecture/CONTAINER_PLATFORM.md 2.4, 2.5, 4.9 and 5.3; ADR-021. This module is
data only (standard library), so the worker, ``init`` and the tests can import it cheaply.

Three classes (2.5, rev. 4 H-1):

* ``core``: the six restorable secrets, the only members of a key envelope. They live in
  ``secrets-core``; ``init`` creates a missing one (through its supplementary group 10004) and
  never replaces one; afterwards ``health-worker`` is their single writer and seeds the
  ``secrets-receiver`` and ``secrets-dashboard`` copies.
* ``generated``: role passwords, the Qdrant keys and the drill password. ``init`` owns their
  per-consumer volumes, creates any that is missing and resets the roles to them on every run.
  A secret held in several volumes has one value; the first volume listed is the primary copy
  (the one the server itself reads) and the others are rewritten from it when they differ.
* ``owner``: the OpenRouter keys the owner enters on ``/system`` (5.3). Neither ``init`` nor any
  worker writes them; ``api.platform.secrets_api`` owns that write path.

Legacy sources (5.1 step 1, 9.1): with ``PHI_IMPORT_LEGACY=1`` ``init`` imports each secret that
names a ``legacy`` source from the read-only legacy mounts instead of generating it, and refuses
with ``legacy_conflict`` when a copy already in a volume differs. ``legacy_required`` ones must be
present in the legacy profile (``legacy_missing``); the others are generated when absent.

Names are registry names (``[a-z0-9][a-z0-9.-]{2,47}``): job specs name them in ``secrets``,
envelope members carry them, and every reader finds the file under that name.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import PurePosixPath
from types import MappingProxyType

NAME = re.compile(r"[a-z0-9][a-z0-9.-]{2,47}")

CORE = "core"
GENERATED = "generated"
OWNER = "owner"
CLASSES = (CORE, GENERATED, OWNER)

#: Value formats. ``key32``: 32 random bytes. ``token``: printable ASCII, one line (an optional
#: final newline). ``password``: 20 to 256 printable ASCII characters without whitespace (the
#: SCRAM verifier's rule). ``pem_certificate``, ``pem_private_key``, ``der_certificate``: the
#: receiver's TLS files. ``openrouter``: an owner-entered key (``secrets_api`` validates it).
KINDS = (
    "key32",
    "token",
    "password",
    "pem_certificate",
    "pem_private_key",
    "der_certificate",
    "openrouter",
)

#: Mount root of the secret volumes in the platform image (Dockerfile; 2.5).
SECRETS_ROOT = PurePosixPath("/run/phi/secrets")
KEYS_ROOT = PurePosixPath("/run/phi/keys")

#: Legacy mounts of the migration overlay (``compose.platform.migrate.yaml``, read-only).
LEGACY_PROFILE = "profile"
LEGACY_RESEARCH_HOME = "research-home"
LEGACY_ROOTS = MappingProxyType(
    {
        LEGACY_PROFILE: PurePosixPath("/var/lib/phi/legacy/profile"),
        LEGACY_RESEARCH_HOME: PurePosixPath("/var/lib/phi/legacy/research-home"),
    }
)


@dataclass(frozen=True)
class Volume:
    """One secret volume: Compose name, mount path, owner, group, mode, writer and readers."""

    key: str
    compose_name: str
    mount: PurePosixPath
    owner: int
    group: int
    mode: int
    writer: str
    readers: tuple[str, ...]


def _secret_volume(
    key: str, owner: int, group: int, writer: str, readers: tuple[str, ...], mode: int = 0o2750
) -> Volume:
    return Volume(key, f"secrets-{key}", SECRETS_ROOT / key, owner, group, mode, writer, readers)


INIT_UID = 10005
HEALTH_UID = 10004

#: Volumes in Dockerfile order (``runtime-core``: owner, group and mode of each mount point).
VOLUMES: MappingProxyType[str, Volume] = MappingProxyType(
    {
        v.key: v
        for v in (
            _secret_volume("postgres", INIT_UID, 70, "init", ("postgres", "init")),
            _secret_volume("qdrant", INIT_UID, 1000, "init", ("qdrant", "init")),
            _secret_volume("research", INIT_UID, 10003, "init", ("research-worker", "init")),
            _secret_volume("health", INIT_UID, 10004, "init", ("health-worker", "init")),
            _secret_volume("drill", INIT_UID, 70, "init", ("pg-drill", "init")),
            _secret_volume("dashboard-gen", INIT_UID, 10001, "init", ("dashboard", "init")),
            _secret_volume("receiver-gen", INIT_UID, 10002, "init", ("receiver", "init")),
            # init creates missing files through group 10004 only (L-9); health-worker owns it.
            _secret_volume(
                "core", HEALTH_UID, 10004, "health-worker", ("health-worker", "init"), 0o2770
            ),
            _secret_volume("receiver", HEALTH_UID, 10002, "health-worker", ("receiver",)),
            _secret_volume("dashboard", HEALTH_UID, 10001, "health-worker", ("dashboard",)),
            Volume(
                "keys-dashboard",
                "keys-dashboard",
                KEYS_ROOT / "keys-dashboard",
                10001,
                10001,
                0o2750,
                "dashboard",
                ("dashboard",),
            ),
            Volume(
                "keys-research-job",
                "keys-research-job",
                KEYS_ROOT / "keys-research-job",
                10001,
                10003,
                0o2750,
                "dashboard",
                ("research-worker",),
            ),
        )
    }
)
#: The volumes ``init`` writes as their owner (2.5): it creates and resets their files.
INIT_VOLUMES = tuple(k for k, v in VOLUMES.items() if v.writer == "init")
#: Volumes ``init`` must never write (L-9): ``health-worker`` seeds them from ``secrets-core``.
SEEDED_VOLUMES = ("receiver", "dashboard")


@dataclass(frozen=True)
class Secret:
    """One registered secret file (see the module doc)."""

    name: str
    secret_class: str
    kind: str
    volumes: tuple[str, ...]
    consumers: tuple[str, ...]
    role: str | None = None
    legacy: tuple[str, str] | None = None
    legacy_required: bool = False

    def __post_init__(self) -> None:
        if not NAME.fullmatch(self.name):
            raise ValueError("bad secret name")
        if self.secret_class not in CLASSES or self.kind not in KINDS:
            raise ValueError(f"{self.name}: bad class or kind")
        if not self.volumes or any(v not in VOLUMES for v in self.volumes):
            raise ValueError(f"{self.name}: bad volume")
        if self.secret_class == CORE and self.volumes != ("core",):
            raise ValueError(f"{self.name}: core secrets live in secrets-core only")
        if self.secret_class == GENERATED and not set(self.volumes) <= set(INIT_VOLUMES):
            raise ValueError(f"{self.name}: generated secrets live in init's volumes")
        if self.legacy is not None:
            root, path = self.legacy
            relative = PurePosixPath(path)
            if root not in LEGACY_ROOTS or relative.is_absolute() or ".." in relative.parts:
                raise ValueError(f"{self.name}: bad legacy source")

    @property
    def primary(self) -> str:
        """The volume whose copy is authoritative when copies differ."""
        return self.volumes[0]

    def paths(self) -> tuple[PurePosixPath, ...]:
        """Where the file is in the containers that mount its volumes."""
        if self.secret_class == OWNER:
            return tuple(VOLUMES[v].mount / self.name / "key" for v in self.volumes)
        return tuple(VOLUMES[v].mount / self.name for v in self.volumes)


_PROFILE_SECRETS = "storage/secrets"
_RESEARCH_SECRETS = "secrets"

SECRETS: tuple[Secret, ...] = (
    # ---- core: the key envelope's six members, in backup_jobs.CORE_SECRETS order
    Secret(
        "store-key", CORE, "key32", ("core",), ("health-worker", "init", "dashboard", "receiver"),
        legacy=(LEGACY_PROFILE, "store-key"), legacy_required=True,
    ),
    Secret(
        "backup-key", CORE, "key32", ("core",), ("health-worker", "init"),
        legacy=(LEGACY_PROFILE, f"{_PROFILE_SECRETS}/backup-key"), legacy_required=True,
    ),
    Secret(
        "upload-token", CORE, "token", ("core",), ("health-worker", "dashboard", "receiver"),
        legacy=(LEGACY_PROFILE, "upload-token"), legacy_required=True,
    ),
    Secret(
        "server.pem", CORE, "pem_certificate", ("core",), ("health-worker", "receiver"),
        legacy=(LEGACY_PROFILE, "server.pem"), legacy_required=True,
    ),
    Secret(
        "server-key.pem", CORE, "pem_private_key", ("core",), ("health-worker", "receiver"),
        legacy=(LEGACY_PROFILE, "server-key.pem"), legacy_required=True,
    ),
    Secret(
        "sync-ca.cer", CORE, "der_certificate", ("core",), ("health-worker", "dashboard"),
        legacy=(LEGACY_PROFILE, "sync-ca.cer"), legacy_required=True,
    ),
    # ---- generated: role passwords, Qdrant keys, drill password
    Secret(
        "postgres-admin-password", GENERATED, "password", ("postgres",), ("postgres", "init"),
        role="postgres", legacy=(LEGACY_PROFILE, f"{_PROFILE_SECRETS}/postgres-admin-password"),
    ),
    Secret(
        "migrator-password", GENERATED, "password", ("health",), ("init", "health-worker"),
        role="phi_migrator", legacy=(LEGACY_PROFILE, f"{_PROFILE_SECRETS}/migrator-password"),
    ),
    Secret(
        "app-password", GENERATED, "password", ("health", "dashboard-gen", "receiver-gen"),
        ("dashboard", "receiver", "health-worker"),
        role="phi_app", legacy=(LEGACY_PROFILE, f"{_PROFILE_SECRETS}/app-password"),
    ),
    Secret(
        "research-migrator-password", GENERATED, "password", ("health",),
        ("init", "health-worker"), role="phi_research_migrator",
        legacy=(LEGACY_RESEARCH_HOME, f"{_RESEARCH_SECRETS}/research-migrator-password"),
    ),
    Secret(
        "research-job-password", GENERATED, "password", ("research",), ("research-worker",),
        role="phi_research_job",
        legacy=(LEGACY_RESEARCH_HOME, f"{_RESEARCH_SECRETS}/research-job-password"),
    ),
    Secret(
        "research-ui-password", GENERATED, "password", ("dashboard-gen",), ("dashboard",),
        role="phi_research_ui",
        legacy=(LEGACY_PROFILE, f"{_PROFILE_SECRETS}/research-ui-password"),
    ),
    Secret(
        "ops-migrator-password", GENERATED, "password", ("health",), ("init", "health-worker"),
        role="phi_ops_migrator",
    ),
    Secret(
        "ops-dashboard-password", GENERATED, "password", ("dashboard-gen",), ("dashboard",),
        role="phi_ops_dashboard",
    ),
    Secret(
        "ops-research-password", GENERATED, "password", ("research",), ("research-worker",),
        role="phi_ops_research",
    ),
    Secret(
        "ops-health-password", GENERATED, "password", ("health",), ("health-worker",),
        role="phi_ops_health",
    ),
    Secret(
        "ops-receiver-password", GENERATED, "password", ("receiver-gen",), ("receiver",),
        role="phi_ops_receiver",
    ),
    Secret(
        "qdrant-api-key", GENERATED, "password", ("qdrant", "research"),
        ("qdrant", "research-worker", "init"),
        legacy=(LEGACY_PROFILE, f"{_PROFILE_SECRETS}/qdrant-api-key"),
    ),
    Secret(
        "qdrant-read-key", GENERATED, "password", ("qdrant", "dashboard-gen"),
        ("qdrant", "dashboard"),
        legacy=(LEGACY_PROFILE, f"{_PROFILE_SECRETS}/qdrant-read-key"),
    ),
    Secret(
        "drill-admin-password", GENERATED, "password", ("drill", "health"),
        ("pg-drill", "health-worker"),
    ),
    # ---- owner-entered (5.3; secrets_api.OWNER_SECRETS holds the write path)
    Secret("openrouter-job-key", OWNER, "openrouter", ("keys-research-job",), ("research-worker",)),
    Secret("openrouter-ask-key", OWNER, "openrouter", ("keys-dashboard",), ("dashboard",)),
    Secret("openrouter-lab-key", OWNER, "openrouter", ("keys-dashboard",), ("dashboard",)),
    Secret("openrouter-askme-key", OWNER, "openrouter", ("keys-dashboard",), ("dashboard",)),
)  # fmt: skip

BY_NAME: MappingProxyType[str, Secret] = MappingProxyType({s.name: s for s in SECRETS})
if len(BY_NAME) != len(SECRETS):  # pragma: no cover - a defect in this table
    raise ValueError("a secret is registered twice")

CORE_NAMES = tuple(s.name for s in SECRETS if s.secret_class == CORE)
GENERATED_NAMES = tuple(s.name for s in SECRETS if s.secret_class == GENERATED)
OWNER_NAMES = tuple(s.name for s in SECRETS if s.secret_class == OWNER)
#: Database role -> its password file (``postgres`` is the server's superuser).
ROLE_SECRETS = MappingProxyType({s.role: s.name for s in SECRETS if s.role is not None})

#: Where each worker's job children find their credentials (``jobs`` and the worker, CONT-04).
WORKER_VOLUMES = MappingProxyType(
    {"research": ("research", "keys-research-job"), "health": ("health", "core")}
)


def get(name: object) -> Secret | None:
    """The registered secret ``name``, or ``None``."""
    return BY_NAME.get(name) if isinstance(name, str) else None


def in_volume(volume: str) -> tuple[str, ...]:
    """The registry names a volume holds."""
    if volume not in VOLUMES:
        raise ValueError("unknown volume")
    return tuple(s.name for s in SECRETS if volume in s.volumes)


def worker_can_read(worker: str, name: str) -> bool:
    """Whether a job child of ``worker`` can find secret ``name`` in its worker's mounts."""
    secret = get(name)
    return secret is not None and bool(set(secret.volumes) & set(WORKER_VOLUMES.get(worker, ())))


__all__ = [
    "BY_NAME",
    "CLASSES",
    "CORE",
    "CORE_NAMES",
    "GENERATED",
    "GENERATED_NAMES",
    "INIT_VOLUMES",
    "KINDS",
    "LEGACY_ROOTS",
    "OWNER",
    "OWNER_NAMES",
    "ROLE_SECRETS",
    "SECRETS",
    "SEEDED_VOLUMES",
    "VOLUMES",
    "WORKER_VOLUMES",
    "Secret",
    "Volume",
    "get",
    "in_volume",
    "worker_can_read",
]
