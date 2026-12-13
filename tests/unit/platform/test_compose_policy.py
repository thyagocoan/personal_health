"""CONT-14: policy test of the platform Compose files (CONTAINER_PLATFORM.md 2.1 to 2.7, 3.3,
16 CONT-14 rows rev. 3 and 4; OCR_AGREEMENT.md C1 and C2).

Two layers:

* **Raw files.** ``compose.platform.yaml`` and its overlays are parsed with PyYAML (anchors and
  merge keys resolved; Compose's ``!override`` and ``!reset`` tags read as plain values) and
  checked without Docker, so the policy holds on any machine.
* **Effective configuration.** When the Docker CLI is present, ``docker compose config`` renders
  every file combination with a synthetic env file in a temporary project directory (so no
  ``.env`` of the checkout is ever read) and the same policy runs on the result. Skipped
  without Docker.

Synthetic values only; nothing is started.

PyYAML is not a direct dependency of the repository: it arrives transitively (through
``huggingface-hub`` in ``uv.lock``). If a lock update ever drops it, this module skips with a
clear reason instead of failing on import; the effective-configuration layer then needs it
back (or a direct dev dependency) to run again.
"""

from __future__ import annotations

import hashlib
import importlib.util
import ipaddress
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from urllib.parse import urlsplit

import pytest

yaml = pytest.importorskip(
    "yaml",
    reason="PyYAML missing: it is only a transitive dependency (huggingface-hub); "
    "the Compose policy tests need it",
)

ROOT = Path(__file__).resolve().parents[3]
BASE = ROOT / "compose.platform.yaml"
MIGRATE = ROOT / "compose.platform.migrate.yaml"
TEST = ROOT / "compose.platform.test.yaml"
MOBILE = ROOT / "compose.platform.mobile.yaml"
ENV_EXAMPLE = ROOT / "containers" / "platform" / "platform.env.example"
WORKFLOW = ROOT / ".github" / "workflows" / "platform.yml"
TREE_HASH_SCRIPT = ROOT / "containers" / "platform" / "source_tree_sha256.py"
DOCKERFILE = ROOT / "containers" / "platform" / "Dockerfile"

PHI_SERVICES = {
    "init-secrets", "init", "egress-proxy", "receiver-relay", "dashboard", "ocr", "ocr-render",
    "receiver", "research-worker", "health-worker",
}  # fmt: skip
SERVICES = PHI_SERVICES | {"postgres", "qdrant", "pg-drill"}
ALLOWED_SERVICES = SERVICES | {"mobile-api"}  # mobile-api only from the mobile overlay
DEFAULT_PREFIX = "10.229.31"  # real stack (lead decision CONT-14b)
REHEARSAL_PREFIX = "10.250.31"  # recommended for the test overlay; never the real one
ONE_SHOT = {"init-secrets", "init"}
USERS = {
    "dashboard": "10001:10001",
    "receiver": "10002:10002",
    "research-worker": "10003:10003",
    "health-worker": "10004:10004",
    "init-secrets": "10005:10005",
    "init": "10005:10005",
    "egress-proxy": "10006:10006",
    "ocr": "10007:10007",
    "ocr-render": "10007:10007",
    "receiver-relay": "10008:10008",
    "postgres": "70:70",
    "pg-drill": "70:70",
    "qdrant": "1000:1000",
    "mobile-api": "10001:10001",
}
IMAGES = {"dashboard": "phi-web", "ocr": "phi-ocr", "ocr-render": "phi-ocr"}
ROUTED = {"edge-dashboard", "edge-receiver", "egress-out", "edge-mobile"}
MEMBERS = {
    "edge-dashboard": {"dashboard"},
    "edge-mobile": {"mobile-api"},
    "edge-receiver": {"receiver-relay"},
    "egress-out": {"egress-proxy"},
    "relay-net": {"receiver-relay", "receiver"},
    "proxy-research": {"research-worker", "egress-proxy"},
    "proxy-dashboard": {"dashboard", "egress-proxy"},
    "ocr-net": {"dashboard", "ocr"},
    "ocr-render-net": {"dashboard", "ocr-render"},
    "db": {"postgres", "init", "dashboard", "receiver", "research-worker", "health-worker"},
    "vector": {"qdrant", "init", "dashboard", "research-worker"},
    "drill": {"pg-drill", "health-worker"},
}
BIND_TARGETS = {
    "/var/lib/phi/backups": "PHI_BACKUP_ROOT",
    "/var/lib/phi/backup-copy": "PHI_BACKUP_COPY_ROOT",
    "/var/lib/phi/legacy/profile": "PHI_LEGACY_PROFILE",
    "/var/lib/phi/legacy/research-home": "PHI_LEGACY_RESEARCH_HOME",
}
MOBILE_BIND_TARGETS = {  # mobile-api only; its existing bind mounts (2.1)
    "/data": "PHI_MOBILE_DATA_ROOT",
    "/run/mobile-secrets": "PHI_MOBILE_SECRET_ROOT",
}
SECRET_VOLUMES_BY_INIT = (
    "secrets-postgres", "secrets-qdrant", "secrets-research", "secrets-health", "secrets-drill",
    "secrets-dashboard-gen", "secrets-receiver-gen",
)  # fmt: skip
INIT_RW = {
    *SECRET_VOLUMES_BY_INIT,
    "secrets-core",
    "config-system",
    "config-ui",
}
INIT_RO = {"recovery", "askme-ledger"}
INIT_FORBIDDEN = {
    "keyin", "handoff", "secrets-receiver", "secrets-dashboard", "keys-dashboard",
    "keys-research-job", "research-home", "spool",
}  # fmt: skip
NO_PROXY_REQUIRED = {"postgres", "qdrant", "ocr", "ocr-render", "127.0.0.1"}
# The scanned-PDF agreement switch (OCR_AGREEMENT 3.1, 12; OCR-AGREE-11): read by the dashboard
# only. PHI_OCR_ENGINE comes from platform.env; the two URLs are fixed in compose.platform.yaml.
OCR_SWITCH = ("PHI_OCR_ENGINE", "PHI_OCR_URL", "PHI_OCR_RENDER_URL")
# RC19/C2: `ocr` serves at most N = 50 requests per process (CONTAINER_PLATFORM 17); the
# platform.env value may only lower it. `ocr-render` is single-use (C1).
OCR_MAX_REQUESTS = range(1, 51)
OCR_MAX_REQUESTS_RAW = "${PHI_OCR_MAX_REQUESTS:-50}"
LIVE_PORTS = {"3110", "8743", "8745"}

SYNTHETIC_ENV = {
    "PHI_REV": "0123456789ab",
    "PHI_CHECKOUT": "C:/synthetic/checkout",
    "PHI_RECEIVER_IP": "192.0.2.10",
    "PHI_TZ": "Etc/UTC",
    "PHI_DATA_CLASS": "test",
    "PHI_NET_PREFIX": REHEARSAL_PREFIX,
    "PHI_TEST_DASHBOARD_PORT": "13110",
    "PHI_TEST_RECEIVER_PORT": "18743",
    "PHI_MOBILE_HTTP_PORT": "18745",
}


# --------------------------------------------------------------------------- loading


class _ComposeLoader(yaml.SafeLoader):
    """SafeLoader that reads Compose's merge tags as the value they carry."""


def _tagged(loader: yaml.SafeLoader, _suffix: str, node: yaml.Node) -> object:
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node, deep=True)
    if isinstance(node, yaml.MappingNode):
        return loader.construct_mapping(node, deep=True)
    return loader.construct_scalar(node)


_ComposeLoader.add_multi_constructor("!override", _tagged)
_ComposeLoader.add_multi_constructor("!reset", _tagged)


def load(path: Path) -> dict:
    with path.open(encoding="utf-8") as handle:
        return yaml.load(handle, Loader=_ComposeLoader)


@pytest.fixture(scope="module")
def raw() -> dict:
    return load(BASE)


# --------------------------------------------------------------------------- normalising


_SHORT_VOLUME = re.compile(r"^(?P<source>.+):(?P<target>/[^:]+)(?::(?P<mode>ro|rw))?$")


def mounts(service: dict) -> list[dict]:
    """Volumes as long-syntax dicts (the one short-syntax entry is parsed)."""
    out = []
    for item in service.get("volumes") or []:
        if isinstance(item, str):
            match = _SHORT_VOLUME.match(item)
            assert match, item
            out.append(
                {
                    "type": "short",
                    "source": match["source"],
                    "target": match["target"],
                    "read_only": match["mode"] == "ro",
                }
            )
        else:
            out.append(item)
    return out


def networks_of(service: dict) -> dict:
    value = service.get("networks") or {}
    if isinstance(value, list):
        return {name: {} for name in value}
    return {name: (spec or {}) for name, spec in value.items()}


def address(service: dict, network: str) -> str:
    return str(networks_of(service)[network]["ipv4_address"])


def env(service: dict) -> dict:
    value = service.get("environment") or {}
    assert isinstance(value, dict), "environment must be a mapping"
    return {k: ("" if v is None else str(v)) for k, v in value.items()}


def depends(service: dict) -> dict:
    value = service.get("depends_on") or {}
    if isinstance(value, list):
        return {name: "service_started" for name in value}
    return {name: (spec or {}).get("condition", "service_started") for name, spec in value.items()}


def readers_writers(config: dict, volume: str) -> tuple[set[str], set[str]]:
    readers, writers = set(), set()
    for name, service in config["services"].items():
        for mount in mounts(service):
            if mount.get("type") in ("volume", "short") and mount.get("source") == volume:
                (readers if mount.get("read_only") else writers).add(name)
    return readers, writers


def dockerfile_arg(name: str) -> str:
    match = re.search(rf"^ARG {name}=(\S+)$", DOCKERFILE.read_text(encoding="utf-8"), re.MULTILINE)
    assert match, name
    return match.group(1)


# --------------------------------------------------------------------------- the policy


def policy_violations(config: dict, *, effective: bool) -> list[str]:
    """Every rule of 2.6 and the CONT-14 rows that one rendered or raw configuration breaks."""
    bad: list[str] = []
    services = config["services"]
    present = set(services)

    def fail(service: str, rule: str) -> None:
        bad.append(f"{service}: {rule}")

    if not present <= ALLOWED_SERVICES:
        bad.append(f"unexpected services {sorted(present - ALLOWED_SERVICES)}")
    if "secrets" in config:
        bad.append("top-level secrets are not used (2.5)")

    for name, s in services.items():
        # 2.6 baseline
        if s.get("privileged"):
            fail(name, "privileged")
        if s.get("network_mode") not in (None, "none"):
            fail(name, f"network_mode {s.get('network_mode')}")
        for key in ("pid", "ipc", "userns_mode", "uts", "cgroup"):
            if str(s.get(key) or "").lower() == "host":
                fail(name, f"{key}: host")
        for key in ("devices", "extra_hosts", "cap_add", "device_cgroup_rules", "secrets"):
            if s.get(key):
                fail(name, f"has {key}")
        if s.get("read_only") is not True:
            fail(name, "read_only")
        if s.get("cap_drop") != ["ALL"]:
            fail(name, "cap_drop [ALL]")
        opts = [str(o).replace("=", ":") for o in s.get("security_opt") or []]
        if "no-new-privileges:true" not in opts:
            fail(name, "no-new-privileges")
        if any("unconfined" in o for o in opts):
            fail(name, "unconfined profile")
        if s.get("init") is not True:
            fail(name, "init: true")
        pids = s.get("pids_limit")
        if not isinstance(pids, int) or not 0 < pids <= 256:
            fail(name, "pids_limit")
        if not s.get("mem_limit"):
            fail(name, "mem_limit")
        logging = s.get("logging") or {}
        options = logging.get("options") or {}
        if logging.get("driver") != "local" or not {"max-size", "max-file"} <= set(options):
            fail(name, "logging local with rotation")
        if not s.get("stop_grace_period"):
            fail(name, "stop_grace_period")
        expected_restart = "no" if name in ONE_SHOT else "unless-stopped"
        if str(s.get("restart")) != expected_restart:
            fail(name, f"restart {expected_restart}")
        if name not in ONE_SHOT:
            check = s.get("healthcheck") or {}
            if check.get("disable") or not check.get("test") or not check.get("interval"):
                fail(name, "healthcheck")
        if str(s.get("user")) != USERS.get(name):
            fail(name, f"user {USERS.get(name)}")
        if (s.get("deploy") or {}).get("replicas", 1) != 1 or s.get("scale", 1) != 1:
            fail(name, "one replica")

        # mounts: no socket, host paths only from 2.4
        for mount in mounts(s):
            text = f"{mount.get('source')} {mount.get('target')}".lower()
            if "docker.sock" in text or "docker_engine" in text or "/var/run/docker" in text:
                fail(name, "docker socket mount")
            kind = mount.get("type")
            source = str(mount.get("source") or "")
            if kind == "bind" or (kind == "short" and not source.startswith("${")):
                target = mount.get("target")
                allowed = MOBILE_BIND_TARGETS if name == "mobile-api" else BIND_TARGETS
                if target not in allowed:
                    fail(name, f"host path at {target}")
                elif not effective and allowed[target] not in source:
                    fail(name, f"bind source of {target} must be {allowed[target]}")
                bind_options = mount.get("bind") or {}
                if (
                    name == "mobile-api"
                    and not effective
                    and bind_options != {"create_host_path": False}
                ):
                    fail(name, "mobile binds never create host paths")
                if "legacy" in str(target) and not mount.get("read_only"):
                    fail(name, "legacy mounts are read-only")
            short_variable = kind == "short" and source.startswith("${")
            if short_variable and not source.startswith("${PHI_BACKUP_COPY_ROOT:-"):
                fail(name, "only the backup copy uses short syntax")
            if kind not in ("volume", "bind", "short", "tmpfs"):
                fail(name, f"mount type {kind}")

        # egress: only the two proxy clients, never HTTP_PROXY
        variables = env(s)
        lowered = {k.lower() for k in variables}
        if {"http_proxy", "all_proxy"} & lowered:
            fail(name, "HTTP_PROXY or ALL_PROXY set")
        proxy = variables.get("HTTPS_PROXY")
        wanted = {
            "dashboard": "http://egress-proxy:3129",
            "research-worker": "http://egress-proxy:3128",
        }.get(name)
        if proxy != wanted or ("https_proxy" in lowered and "HTTPS_PROXY" not in variables):
            fail(name, f"HTTPS_PROXY must be {wanted}")
        if wanted and not NO_PROXY_REQUIRED <= set(variables.get("NO_PROXY", "").split(",")):
            fail(name, "NO_PROXY")
        for key, value in variables.items():
            if "sk-or-" in value or (
                re.search(r"(PASSWORD|TOKEN|SECRET|KEY)$", key) and value and "FILE" not in key
            ):
                fail(name, f"secret-like variable {key}")
        if name not in ("egress-proxy", "init-secrets") and s.get("dns") != ["127.0.0.1"]:
            fail(name, "dns [127.0.0.1]")

        # RC19 request limits: ocr 1 to 50 (C2), ocr-render exactly 1 (C1)
        if name in ("ocr", "ocr-render"):
            command = [str(part) for part in s.get("command") or []]
            flag = "--limit-max-requests"
            at = command.index(flag) + 1 if command.count(flag) == 1 else len(command)
            limit = command[at] if at < len(command) else ""
            if not limit:
                fail(name, f"exactly one {flag} with a value")
            elif name == "ocr-render" and limit != "1":
                fail(name, f"{flag} 1 (C1)")
            elif name == "ocr" and not effective and limit != OCR_MAX_REQUESTS_RAW:
                fail(name, f"{flag} {OCR_MAX_REQUESTS_RAW}")
            elif (
                name == "ocr"
                and effective
                and not (re.fullmatch(r"[0-9]{1,3}", limit) and int(limit) in OCR_MAX_REQUESTS)
            ):
                fail(name, f"{flag} {limit!r} outside 1 to 50 (RC19 N = 50)")

        # images
        image = str(s.get("image") or "")
        if name in PHI_SERVICES:
            repo, _, tag = image.partition(":")
            if repo != IMAGES.get(name, "phi-core"):
                fail(name, f"image {IMAGES.get(name, 'phi-core')}")
            if effective:
                if not re.fullmatch(r"[0-9a-f]{7,40}", tag):
                    fail(name, "image tag is PHI_REV")
            elif not tag.startswith("${PHI_REV:?"):
                fail(name, "image tag ${PHI_REV:?}")
            build = s.get("build")
            if build and build.get("target") != repo:
                fail(name, "build target equals the image")
            if not build and s.get("pull_policy") != "never":
                fail(name, "pull_policy never without build")
        elif name == "mobile-api":
            repo, _, tag = image.partition(":")
            if repo != "phi-mobile" or not (
                re.fullmatch(r"[0-9a-f]{7,40}", tag) if effective else tag.startswith("${PHI_REV:?")
            ):
                fail(name, "image phi-mobile:${PHI_REV}")
            build = s.get("build") or {}
            if build.get("dockerfile") != "containers/mobile-health/Dockerfile" or build.get(
                "target"
            ):
                fail(name, "built from the existing mobile Dockerfile")
        elif "@sha256:" not in image:
            fail(name, "third-party image pinned by digest")

    # images built once each, phi-ocr only for the OCR services, phi-web only for the dashboard
    builds = {
        n: s["build"]["target"] for n, s in services.items() if s.get("build") and n != "mobile-api"
    }
    if effective and sorted(builds.values()) != sorted({"phi-core", "phi-web", "phi-ocr"}):
        bad.append(f"one build per image: {builds}")

    # networks
    nets = config.get("networks") or {}
    if "default" in nets:
        bad.append("a service is on the default network")
    for net, spec in nets.items():
        spec = spec or {}
        if spec.get("enable_ipv6") is not False:
            bad.append(f"{net}: enable_ipv6 false")
        if bool(spec.get("internal")) == (net in ROUTED):
            bad.append(f"{net}: internal must be {net not in ROUTED}")
        if spec.get("external") or spec.get("driver") not in (None, "bridge"):
            bad.append(f"{net}: bridge networks of this project only")
    if not set(nets) <= set(MEMBERS):
        bad.append(f"unexpected networks {sorted(set(nets) - set(MEMBERS))}")
    expected_nets = set(MEMBERS) - (set() if "mobile-api" in present else {"edge-mobile"})
    if not effective and set(nets) != expected_nets:
        bad.append(f"networks {sorted(nets)}")
    for net, expected in MEMBERS.items():
        actual = {n for n, s in services.items() if net in networks_of(s)}
        if actual != expected & present:
            bad.append(f"{net}: members {sorted(actual)}, expected {sorted(expected & present)}")
    routed = {n for n, s in services.items() if set(networks_of(s)) & ROUTED}
    if not routed <= {"dashboard", "egress-proxy", "receiver-relay", "mobile-api"}:
        bad.append(f"routed services {sorted(routed)}")

    # published ports: the dashboard on loopback, the relay; nothing else
    for name, s in services.items():
        ports = s.get("ports") or []
        if name not in ("dashboard", "receiver-relay", "mobile-api"):
            if ports or s.get("expose"):
                fail(name, "publishes a port")
            continue
        if len(ports) != 1 or not isinstance(ports[0], dict):
            fail(name, "exactly one long-syntax port")
            continue
        port = ports[0]
        published = str(port.get("published"))
        if not effective and "${" not in published:
            fail(name, "published port is a variable")
        if name in ("dashboard", "mobile-api") and str(port.get("host_ip")) != "127.0.0.1":
            fail(name, "published on 127.0.0.1 only")
        if name == "receiver-relay" and not str(port.get("host_ip") or ""):
            fail(name, "relay bound to one host address")
        if str(port.get("host_ip")) in ("", "0.0.0.0", "::"):
            fail(name, "no wildcard host address")
    return bad


# --------------------------------------------------------------------------- raw base file


def test_base_file_passes_the_policy(raw):
    assert policy_violations(raw, effective=False) == []


def test_project_and_adopted_volumes(raw):
    assert raw["name"] == "personal-health-local"
    assert set(raw["services"]) == SERVICES
    for key in ("pgdata", "qdrant", "qdrant-snapshots"):
        assert key in raw["volumes"]
    for key, spec in raw["volumes"].items():
        assert "name" not in (spec or {}), f"{key}: a fixed name would be shared across projects"
    assert "migration-scratch" not in raw["volumes"]
    for service in raw["services"].values():
        assert env(service).get("PHI_IMPORT_LEGACY", "0") == "0"


def test_postgres_digest_matches_the_dockerfile_and_qdrant_is_recent(raw):
    services = raw["services"]
    assert services["postgres"]["image"] == services["pg-drill"]["image"]
    assert services["postgres"]["image"] == dockerfile_arg("POSTGRES_IMAGE")
    assert services["qdrant"]["image"] == dockerfile_arg("QDRANT_IMAGE")
    version = re.search(r":v(\d+)\.(\d+)\.(\d+)", services["qdrant"]["image"])
    assert version and tuple(map(int, version.groups())) >= (1, 20, 3)


def test_postgres_authentication_and_user(raw):
    for name, secret in (("postgres", "postgres"), ("pg-drill", "drill")):
        service = raw["services"][name]
        variables = env(service)
        assert "--auth-host=scram-sha-256" in variables["POSTGRES_INITDB_ARGS"]
        assert variables["POSTGRES_HOST_AUTH_METHOD"] == "scram-sha-256"
        assert variables["POSTGRES_PASSWORD_FILE"].startswith(f"/run/phi/secrets/{secret}/")
        assert "POSTGRES_PASSWORD" not in variables
        assert "POSTGRES_DB" not in variables  # init creates phi_local owned by phi_migrator
        assert any(
            m["source"] == f"secrets-{secret}" and m.get("read_only") for m in mounts(service)
        )
        tmpfs = " ".join(service["tmpfs"])
        assert "/var/run/postgresql:" in tmpfs and "uid=70" in tmpfs


def test_qdrant_reads_keys_from_its_secret_volume(raw):
    service = raw["services"]["qdrant"]
    script = service["entrypoint"][-1]
    assert "/run/phi/secrets/qdrant/qdrant-api-key" in script
    assert "/run/phi/secrets/qdrant/qdrant-read-key" in script
    assert "API_KEY" not in json.dumps(env(service))
    assert set(networks_of(service)) == {"vector"}


def test_init_two_stages(raw):
    services = raw["services"]
    first, second = services["init-secrets"], services["init"]
    assert first["command"][-1] == "--secrets-only"
    assert first["network_mode"] == "none"
    assert second["command"] == ["python", "-m", "api.platform.init"]
    assert set(networks_of(second)) == {"db", "vector"}
    assert depends(second) == {
        "init-secrets": "service_completed_successfully",
        "postgres": "service_healthy",
        "qdrant": "service_healthy",
    }
    for name in ("postgres", "qdrant", "pg-drill"):
        assert depends(services[name]) == {"init-secrets": "service_completed_successfully"}
    for name in ("dashboard", "receiver", "research-worker", "health-worker"):
        assert depends(services[name])["init"] == "service_completed_successfully"
    for name in ("dashboard", "receiver"):
        assert depends(services[name])["health-worker"] == "service_healthy"


@pytest.mark.parametrize("name", ["init-secrets", "init"])
def test_init_mounts_and_environment(raw, name):
    service = raw["services"][name]
    assert [str(g) for g in service["group_add"]] == ["10004"]
    rw = {m["source"] for m in mounts(service) if m["type"] == "volume" and not m.get("read_only")}
    ro = {m["source"] for m in mounts(service) if m["type"] == "volume" and m.get("read_only")}
    assert rw == INIT_RW
    assert ro == INIT_RO
    assert not (rw | ro) & INIT_FORBIDDEN
    targets = {m["target"]: m for m in mounts(service)}
    for volume in SECRET_VOLUMES_BY_INIT:
        assert volume in {m["source"] for m in mounts(service)}
        key = volume.removeprefix("secrets-")
        assert targets[f"/run/phi/secrets/{key}"]["source"] == volume
    assert targets["/run/phi/secrets/core"]["source"] == "secrets-core"
    assert targets["/var/lib/phi/backups"]["type"] == "bind"
    variables = env(service)
    for key in (
        "PHI_RUNTIME", "PHI_DATA_CLASS", "PHI_RECEIVER_IP", "PHI_REV", "PHI_BACKUP_ROOT",
        "PHI_BACKUP_COPY_ROOT", "PHI_CHECKOUT", "PHI_USERPROFILE", "PHI_PLATFORM_SELFTEST",
    ):  # fmt: skip
        assert key in variables, key
    assert variables["PHI_RUNTIME"] == "container"
    assert variables["PHI_CHECKOUT"].startswith("${PHI_CHECKOUT:?")


def test_secret_volume_writers(raw):
    for volume in SECRET_VOLUMES_BY_INIT:
        _readers, writers = readers_writers(raw, volume)
        assert writers == {"init-secrets", "init"}, volume
    readers, writers = readers_writers(raw, "secrets-core")
    assert (readers, writers) == (set(), {"init-secrets", "init", "health-worker"})
    for volume, consumer in (("secrets-receiver", "receiver"), ("secrets-dashboard", "dashboard")):
        assert readers_writers(raw, volume) == ({consumer}, {"health-worker"})
    assert readers_writers(raw, "keys-dashboard") == (set(), {"dashboard"})
    assert readers_writers(raw, "keys-research-job") == ({"research-worker"}, {"dashboard"})
    assert readers_writers(raw, "config-system") == (
        {"dashboard", "receiver", "health-worker"},
        {"init-secrets", "init"},
    )
    assert readers_writers(raw, "recovery") == ({"init-secrets", "init"}, {"health-worker"})
    assert readers_writers(raw, "research-home") == ({"dashboard"}, {"research-worker"})


def test_askme_ledger(raw):
    readers, writers = readers_writers(raw, "askme-ledger")
    assert writers == {"dashboard"}
    assert readers == {"health-worker", "init-secrets", "init"}
    for name in ("dashboard", "health-worker", "init"):
        assert env(raw["services"][name])["PHI_ASKME_LEDGER_DIR"] == "/var/lib/phi/askme-ledger"


@pytest.mark.parametrize(
    ("volume", "owner", "group", "writer", "reader"),
    [("handoff", 10004, 10001, "health-worker", "dashboard"),
     ("keyin", 10001, 10004, "dashboard", "health-worker")],
)  # fmt: skip
def test_one_shot_channels_are_writer_owned_tmpfs(raw, volume, owner, group, writer, reader):
    spec = raw["volumes"][volume]
    assert spec["driver"] == "local"
    opts = spec["driver_opts"]
    assert opts["type"] == "tmpfs" and opts["device"] == "tmpfs"
    options = dict(item.split("=", 1) for item in opts["o"].split(",") if "=" in item)
    assert options["uid"] == str(owner) and options["gid"] == str(group)
    assert options["mode"] == "2750"
    assert readers_writers(raw, volume) == ({reader}, {writer})
    for name in (writer, reader):
        (mount,) = [m for m in mounts(raw["services"][name]) if m["source"] == volume]
        assert mount["volume"] == {"nocopy": True}


def test_addresses_agree(raw):
    services = raw["services"]
    relay, receiver = services["receiver-relay"], services["receiver"]
    listen = env(relay)["PHI_RELAY_LISTEN"]
    assert listen == address(relay, "edge-receiver")
    assert "0.0.0.0" not in listen and "," not in listen
    assert env(relay)["PHI_RELAY_TARGET_HOST"] == "receiver"
    assert env(receiver)["PHI_TRUSTED_PEERS"] == address(relay, "relay-net")
    assert env(receiver)["PHI_SERVE_ADDRESS"] == address(receiver, "relay-net")
    assert env(receiver)["PHI_RELAY_SUBNET"].endswith(".16/29")
    dashboard = services["dashboard"]
    assert env(dashboard)["PHI_SERVE_ADDRESS"] == address(dashboard, "edge-dashboard")
    assert env(dashboard)["PHI_EDGE_DASHBOARD_SUBNET"].endswith(".0/29")
    assert env(dashboard)["PHI_PUBLIC_PORT"] == dashboard["ports"][0]["published"]
    proxy = services["egress-proxy"]
    assert env(proxy)["PHI_EGRESS_RESEARCH_ADDRESS"] == address(proxy, "proxy-research")
    assert env(proxy)["PHI_EGRESS_DASHBOARD_ADDRESS"] == address(proxy, "proxy-dashboard")
    assert (env(proxy)["PHI_EGRESS_RESEARCH_PORT"], env(proxy)["PHI_EGRESS_DASHBOARD_PORT"]) == (
        "3128",
        "3129",
    )
    for name, net in (("ocr", "ocr-net"), ("ocr-render", "ocr-render-net")):
        service = services[name]
        bind = address(service, net)
        command = service["command"]
        assert command[command.index("--host") + 1] == bind
        assert env(service)["PHI_OCR_BIND_HOST"] == bind
        assert env(service)["PHI_OCR_ALLOWED_PEER"] == "dashboard"


@pytest.mark.parametrize(
    ("name", "limit", "role"), [("ocr", None, "ocr"), ("ocr-render", "1", "render")]
)
def test_ocr_services_c1_c2(raw, name, limit, role):
    service = raw["services"][name]
    command = service["command"]
    assert command[:3] == ["uvicorn", "--factory", "api.ocr_service:create_app"]
    value = command[command.index("--limit-max-requests") + 1]
    if limit is None:
        # N=50 with a 300 s health check: an idle process recycles about every 4 h (CONT-14b).
        assert value == OCR_MAX_REQUESTS_RAW
        assert service["healthcheck"]["interval"] == "300s"
    else:
        assert value == limit
    assert "--workers" not in command
    assert service["init"] is True and service["restart"] == "unless-stopped"
    assert service["healthcheck"]["interval"]
    assert not service.get("volumes")
    tmpfs = [t for t in service["tmpfs"] if t.startswith("/run/phi/transient:")]
    assert tmpfs and "uid=10007" in tmpfs[0] and "mode=0700" in tmpfs[0]
    assert env(service)["PHI_OCR_ROLE"] == role
    assert set(networks_of(service)) == {f"{name}-net" if name == "ocr-render" else "ocr-net"}
    if name == "ocr-render":
        probe = " ".join(service["healthcheck"]["test"])
        assert "healthz" not in probe and "http" not in probe  # a request would use it up


def test_dashboard_wiring(raw):
    dashboard = raw["services"]["dashboard"]
    variables = env(dashboard)
    assert variables["PHI_OCR_URL"] == "http://ocr:8080"
    assert variables["PHI_OCR_RENDER_URL"] == "http://ocr-render:8080"
    assert variables["PHI_OCR_ENGINE"] == "${PHI_OCR_ENGINE:-none}"
    assert dashboard["command"] == ["python", "-m", "api.platform.serve", "dashboard"]
    assert raw["services"]["receiver"]["command"][-1] == "receiver"
    for name in ("research-worker", "health-worker", "dashboard"):
        assert env(raw["services"][name])["PHI_TZ"].startswith("${PHI_TZ:?")


def test_agreement_switch_is_off_by_default_and_dashboard_only(raw):
    """OCR-AGREE-11: `PHI_OCR_ENGINE=tesseract` in platform.env plus `PHI_OCR_RENDER_URL` (set
    here) is the switch. Off by default (L7); the render URL names a service apart from `ocr`
    (C1), so the AI's page images never come from the process that ran Tesseract."""
    services = raw["services"]
    variables = env(services["dashboard"])
    assert variables["PHI_OCR_ENGINE"] == "${PHI_OCR_ENGINE:-none}"
    ocr, render = urlsplit(variables["PHI_OCR_URL"]), urlsplit(variables["PHI_OCR_RENDER_URL"])
    assert (ocr.scheme, ocr.hostname) == ("http", "ocr")
    assert (render.scheme, render.hostname) == ("http", "ocr-render")
    assert render.path == ocr.path == ""
    for name, service in services.items():
        if name != "dashboard":
            assert not set(OCR_SWITCH) & set(env(service)), name
    assert depends(services["dashboard"])["ocr-render"] == "service_started"
    lines = ENV_EXAMPLE.read_text(encoding="utf-8").splitlines()
    assert "PHI_OCR_ENGINE=none" in lines  # the owner changes it to tesseract (runbook)
    # The URLs are not per-PC settings: an env-file value could route rendering back to `ocr`.
    assert not any(re.match(r"^#?\s*PHI_OCR_(RENDER_)?URL=", line) for line in lines)


def _without(command: list, *flags: str) -> list:
    out = list(command)
    for flag in flags:
        index = out.index(flag)
        del out[index : index + 2]
    return out


def test_ocr_render_is_a_single_use_copy_of_ocr(raw):
    """C1 (OCR_AGREEMENT 10.2): same image and hardening as `ocr`, its own address and network,
    one request per process, a process health check on its own port, no secrets or volumes."""
    services = raw["services"]
    ocr, render = services["ocr"], services["ocr-render"]
    assert render["image"] == ocr["image"]
    same = (
        "user", "read_only", "cap_drop", "security_opt", "init", "restart", "dns", "pids_limit",
        "cpus", "logging", "stop_grace_period", "tmpfs",
    )  # fmt: skip
    for key in same:
        assert render.get(key) == ocr.get(key), key
    assert _without(render["command"], "--host", "--limit-max-requests") == _without(
        ocr["command"], "--host", "--limit-max-requests"
    )
    assert render["mem_limit"] == "256m"
    for key in ("ports", "expose", "volumes", "secrets", "depends_on", "group_add", "env_file"):
        assert not render.get(key), key
    role_specific = {"PHI_OCR_ROLE", "PHI_OCR_BIND_HOST", "PHI_OCR_NET"}
    shared = {k: v for k, v in env(ocr).items() if k not in role_specific}
    assert {k: v for k, v in env(render).items() if k not in role_specific} == shared
    variables = env(render)
    assert variables["PHI_OCR_NET"].endswith(".48/29")
    port = int(variables["PHI_OCR_PORT"])
    assert render["command"][render["command"].index("--port") + 1] == str(port)
    # /proc/net/tcp lists ports in upper-case hex; state 0A is LISTEN.
    assert f":{port:04X} 00000000:0000 0A" in render["healthcheck"]["test"]


def test_health_worker_mounts(raw):
    service = raw["services"]["health-worker"]
    by_target = {m["target"]: m for m in mounts(service)}
    assert by_target["/var/lib/phi/backups"]["type"] == "bind"
    assert by_target["/var/lib/phi/backup-copy"]["source"].startswith("${PHI_BACKUP_COPY_ROOT:-")
    assert not by_target["/run/phi/secrets/core"].get("read_only")
    assert by_target["/run/phi/secrets/health"]["read_only"]
    assert "/var/run/docker.sock" not in by_target
    variables = env(service)
    for key in ("PHI_BACKUP_ROOT", "PHI_BACKUP_COPY_ROOT", "PHI_CHECKOUT", "PHI_USERPROFILE"):
        assert key in variables
    assert set(networks_of(service)) == {"db", "drill"}


def test_platform_env_example_holds_no_secret():
    text = ENV_EXAMPLE.read_text(encoding="utf-8")
    assert "sk-or-" not in text
    keys = {
        line.split("=", 1)[0].lstrip("# ").strip()
        for line in text.splitlines()
        if re.match(r"^#?\s*PHI_[A-Z0-9_]+=", line)
    }
    assert {"PHI_RECEIVER_IP", "PHI_TZ", "PHI_DATA_CLASS", "PHI_BACKUP_ROOT"} <= keys
    # Folder variables (``*_ROOT``) name where secrets live, they are not secrets.
    assert not any(
        re.search(r"PASSWORD|TOKEN|SECRET|_KEY$", k) for k in keys if not k.endswith("_ROOT")
    )
    assert f"PHI_NET_PREFIX={DEFAULT_PREFIX}" in text.splitlines()
    assert "PHI_REV" not in keys and "PHI_CHECKOUT" not in keys


# --------------------------------------------------------------------------- raw overlays


def test_migrate_overlay():
    overlay = load(MIGRATE)
    assert overlay["volumes"] == {"migration-scratch": {}}
    services = overlay["services"]
    for name in ("init-secrets", "init"):
        assert env(services[name])["PHI_IMPORT_LEGACY"] == "1"
        targets = {m["target"] for m in mounts(services[name])}
        assert targets == {"/var/lib/phi/legacy/profile", "/var/lib/phi/legacy/research-home"}
    worker = {m["target"]: m for m in mounts(services["health-worker"])}
    assert worker["/var/lib/phi/migration-scratch"]["source"] == "migration-scratch"
    assert "/var/lib/phi/legacy/research-home" not in worker
    for service in services.values():
        for mount in mounts(service):
            if mount["type"] == "bind":
                assert mount["read_only"] is True
                assert mount["bind"] == {"create_host_path": False}
    assert services["receiver"]["profiles"] == ["receiver"]
    assert services["receiver-relay"]["profiles"] == ["receiver"]


def test_test_overlay():
    overlay = load(TEST)
    assert overlay["name"] != "personal-health-local"
    services = overlay["services"]
    for name in PHI_SERVICES - {"ocr", "ocr-render"}:
        assert env(services[name])["PHI_DATA_CLASS"] == "test", name
        assert env(services[name])["PHI_PLATFORM_SELFTEST"] == "1", name
    for name in ("init-secrets", "init"):
        assert env(services[name])["PHI_RECEIVER_IP"] == "127.0.0.1"
    for name, variable in (
        ("dashboard", "PHI_TEST_DASHBOARD_PORT"),
        ("receiver-relay", "PHI_TEST_RECEIVER_PORT"),
    ):
        (port,) = services[name]["ports"]
        assert port["host_ip"] == "127.0.0.1"
        assert port["published"].startswith("${" + variable + ":?")


# --------------------------------------------------------------------------- effective config


def _docker_compose_available() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        done = subprocess.run(
            ["docker", "compose", "version"], capture_output=True, timeout=30, check=False
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return done.returncode == 0


needs_docker = pytest.mark.skipif(not _docker_compose_available(), reason="Docker CLI missing")

_KEEP = (
    "PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "USERPROFILE", "HOME", "APPDATA",
    "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES", "TEMP", "TMP", "DOCKER_HOST",
    "DOCKER_CONFIG", "DOCKER_CONTEXT", "DOCKER_CERT_PATH", "DOCKER_TLS_VERIFY",
)  # fmt: skip

COMBOS = {
    "base": [BASE],
    "migrate": [BASE, MIGRATE],
    "test": [BASE, TEST],
    "migrate+test": [BASE, MIGRATE, TEST],
    "mobile": [BASE, MOBILE],
    "mobile+test": [BASE, MOBILE, TEST],
}


def effective_config(
    tmp_path: Path,
    files: list[Path],
    extra: dict | None = None,
    *,
    profiles: tuple[str, ...] = (),
    drop: tuple[str, ...] = (),
) -> dict:
    """``docker compose config`` with a synthetic env file in an empty project directory."""
    backups = tmp_path / "backups"
    legacy = tmp_path / "legacy"
    mobile = tmp_path / "mobile"
    for folder in (
        backups, legacy / "profile", legacy / "research-home", mobile / "data", mobile / "secrets"
    ):  # fmt: skip
        folder.mkdir(parents=True, exist_ok=True)
    values = {
        **SYNTHETIC_ENV,
        "PHI_BACKUP_ROOT": backups.as_posix(),
        "PHI_LEGACY_PROFILE": (legacy / "profile").as_posix(),
        "PHI_LEGACY_RESEARCH_HOME": (legacy / "research-home").as_posix(),
        "PHI_MOBILE_DATA_ROOT": (mobile / "data").as_posix(),
        "PHI_MOBILE_SECRET_ROOT": (mobile / "secrets").as_posix(),
        **(extra or {}),
    }
    for key in drop:
        values.pop(key, None)
    env_file = tmp_path / "synthetic.env"
    env_file.write_text("".join(f"{k}={v}\n" for k, v in values.items()), encoding="utf-8")
    argv = ["docker", "compose", "--project-directory", str(tmp_path), "--env-file", str(env_file)]
    for path in files:
        argv += ["-f", str(path)]
    for profile in profiles:
        argv += ["--profile", profile]
    argv += ["config", "--format", "json"]
    environ = {k: v for k, v in os.environ.items() if k.upper() in _KEEP}
    done = subprocess.run(
        argv, capture_output=True, text=True, timeout=120, check=False, env=environ
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


@needs_docker
@pytest.mark.parametrize("combo", sorted(COMBOS))
def test_effective_configuration_passes_the_policy(tmp_path, combo):
    profiles = ("mobile",) if "mobile" in combo else ()
    config = effective_config(tmp_path, COMBOS[combo], profiles=profiles)
    assert policy_violations(config, effective=True) == []
    services = config["services"]
    if "mobile" in combo:
        mobile = services["mobile-api"]
        (port,) = mobile["ports"]
        assert (port["host_ip"], str(port["published"])) == ("127.0.0.1", "18745")
        assert {m["target"] for m in mobile["volumes"] if m["type"] == "bind"} == set(
            MOBILE_BIND_TARGETS
        )
        subnet = config["networks"]["edge-mobile"]["ipam"]["config"][0]["subnet"]
        assert subnet == REHEARSAL_PREFIX + ".104/29"
    else:
        assert "mobile-api" not in services
        assert "edge-mobile" not in config["networks"]
    if "test" in combo:
        assert config["name"] == "phi-cont-check"
        for name in {"dashboard", "receiver-relay"} & set(services):
            (port,) = services[name]["ports"]
            assert str(port["published"]) not in LIVE_PORTS
            assert port["host_ip"] == "127.0.0.1"
        assert services["dashboard"]["environment"]["PHI_PUBLIC_PORT"] == "13110"
        for name in (PHI_SERVICES - {"ocr", "ocr-render"}) & set(services):
            assert services[name]["environment"]["PHI_DATA_CLASS"] == "test"
    else:
        assert config["name"] == "personal-health-local"
    if "migrate" in combo:
        assert "migration-scratch" in config["volumes"]
        assert {"receiver", "receiver-relay"}.isdisjoint(services)
        assert services["init"]["environment"]["PHI_IMPORT_LEGACY"] == "1"
    else:
        assert "migration-scratch" not in config["volumes"]
        assert services["init"]["environment"]["PHI_IMPORT_LEGACY"] == "0"
    ocr = services["ocr"]["command"]
    assert ocr[ocr.index("--limit-max-requests") + 1] == "50"  # default N (RC19)
    render = services["ocr-render"]["command"]
    assert render[render.index("--limit-max-requests") + 1] == "1"


@needs_docker
@pytest.mark.parametrize(
    ("value", "allowed"),
    [("1", True), ("3", True), ("50", True), ("0", False), ("51", False), ("-1", False),
     ("500", False), ("abc", False), ("5O", False)],
)  # fmt: skip
def test_effective_ocr_request_limit_is_bounded(tmp_path, value, allowed):
    """L-A (OCR-AGREE-12): PHI_OCR_MAX_REQUESTS may lower N, never raise it above 50 (RC19)."""
    config = effective_config(tmp_path, [BASE], {"PHI_OCR_MAX_REQUESTS": value})
    command = config["services"]["ocr"]["command"]
    assert command[command.index("--limit-max-requests") + 1] == value
    violations = policy_violations(config, effective=True)
    if allowed:
        assert violations == []
    else:
        assert violations == [f"ocr: --limit-max-requests {value!r} outside 1 to 50 (RC19 N = 50)"]


def test_raw_request_limits_are_pinned(raw):
    """The raw file keeps the bounded default; a changed template or render limit is caught."""
    changed = json.loads(json.dumps(raw))
    ocr = changed["services"]["ocr"]["command"]
    ocr[ocr.index("--limit-max-requests") + 1] = "${PHI_OCR_MAX_REQUESTS:-500}"
    render = changed["services"]["ocr-render"]["command"]
    render[render.index("--limit-max-requests") + 1] = "2"
    assert set(policy_violations(changed, effective=False)) == {
        f"ocr: --limit-max-requests {OCR_MAX_REQUESTS_RAW}",
        "ocr-render: --limit-max-requests 1 (C1)",
    }


@needs_docker
@pytest.mark.parametrize(("value", "expected"), [(None, "none"), ("tesseract", "tesseract")])
@pytest.mark.parametrize("combo", ["base", "test"])
def test_effective_agreement_switch(tmp_path, combo, value, expected):
    """OCR-AGREE-11: the platform.env value reaches the dashboard only; off when unset."""
    extra = {} if value is None else {"PHI_OCR_ENGINE": value}
    config = effective_config(tmp_path, COMBOS[combo], extra)
    assert policy_violations(config, effective=True) == []
    services = config["services"]
    variables = services["dashboard"]["environment"]
    assert variables["PHI_OCR_ENGINE"] == expected
    assert variables["PHI_OCR_URL"] == "http://ocr:8080"
    assert variables["PHI_OCR_RENDER_URL"] == "http://ocr-render:8080"
    for name, service in services.items():
        if name != "dashboard":
            assert not set(OCR_SWITCH) & set(service.get("environment") or {}), name
    render = services["ocr-render"]
    command = render["command"]
    assert command[command.index("--limit-max-requests") + 1] == "1"
    assert command[command.index("--host") + 1] == f"{REHEARSAL_PREFIX}.50"
    assert render["networks"]["ocr-render-net"]["ipv4_address"] == f"{REHEARSAL_PREFIX}.50"
    assert render["restart"] == "unless-stopped" and render["init"] is True


@needs_docker
def test_effective_backup_copy_root_is_optional(tmp_path):
    copy = (tmp_path / "copy").as_posix()
    config = effective_config(tmp_path, [BASE], {"PHI_BACKUP_COPY_ROOT": copy})
    mounts_ = {m["target"]: m for m in config["services"]["health-worker"]["volumes"]}
    assert mounts_["/var/lib/phi/backup-copy"]["type"] == "bind"
    assert mounts_["/var/lib/phi/backup-copy"]["source"] == copy
    assert policy_violations(config, effective=True) == []
    unset = effective_config(tmp_path, [BASE])
    mounts_ = {m["target"]: m for m in unset["services"]["health-worker"]["volumes"]}
    assert mounts_["/var/lib/phi/backup-copy"]["type"] == "volume"
    assert unset["services"]["health-worker"]["environment"]["PHI_BACKUP_COPY_ROOT"] == ""


@needs_docker
def test_effective_mobile_profile_is_off_by_default(tmp_path):
    config = effective_config(tmp_path, [BASE, MOBILE])
    assert "mobile-api" not in config["services"]
    assert policy_violations(config, effective=True) == []


@needs_docker
def test_effective_base_ignores_mobile_variables(tmp_path):
    drop = ("PHI_MOBILE_DATA_ROOT", "PHI_MOBILE_SECRET_ROOT", "PHI_MOBILE_HTTP_PORT")
    config = effective_config(tmp_path, [BASE], drop=drop)
    assert "mobile-api" not in config["services"]


@needs_docker
@pytest.mark.parametrize("missing", ["PHI_MOBILE_DATA_ROOT", "PHI_MOBILE_SECRET_ROOT"])
def test_effective_mobile_overlay_requires_its_folders(tmp_path, missing):
    with pytest.raises(AssertionError, match=missing):
        effective_config(tmp_path, [BASE, MOBILE], profiles=("mobile",), drop=(missing,))


@needs_docker
@pytest.mark.parametrize("missing", ["PHI_REV", "PHI_CHECKOUT", "PHI_DATA_CLASS", "PHI_TZ"])
def test_required_variables_refuse(tmp_path, missing):
    values = {**SYNTHETIC_ENV, "PHI_BACKUP_ROOT": tmp_path.as_posix()}
    del values[missing]
    env_file = tmp_path / "partial.env"
    env_file.write_text("".join(f"{k}={v}\n" for k, v in values.items()), encoding="utf-8")
    argv = [
        "docker", "compose", "--project-directory", str(tmp_path), "--env-file", str(env_file),
        "-f", str(BASE), "config", "-q",
    ]  # fmt: skip
    environ = {k: v for k, v in os.environ.items() if k.upper() in _KEEP}
    done = subprocess.run(
        argv, capture_output=True, text=True, timeout=120, check=False, env=environ
    )
    assert done.returncode != 0
    assert missing in done.stderr


def _with_mobile(raw: dict) -> dict:
    overlay = load(MOBILE)
    return {
        **raw,
        "services": {**raw["services"], **overlay["services"]},
        "networks": {**raw["networks"], **overlay["networks"]},
    }


def test_every_network_is_pinned_inside_one_prefix(raw):
    placeholder = "${PHI_NET_PREFIX:-" + DEFAULT_PREFIX + "}"
    merged = _with_mobile(raw)
    subnets = []
    for name, spec in merged["networks"].items():
        (entry,) = spec["ipam"]["config"]
        assert entry["subnet"].startswith(placeholder + "."), name
        subnets.append(ipaddress.ip_network(entry["subnet"].replace(placeholder, DEFAULT_PREFIX)))
    for i, first in enumerate(subnets):
        assert first.subnet_of(ipaddress.ip_network(DEFAULT_PREFIX + ".0/24"))
        for second in subnets[i + 1 :]:
            assert not first.overlaps(second)
    for name, service in merged["services"].items():
        for net, spec in networks_of(service).items():
            if spec.get("ipv4_address"):
                (entry,) = merged["networks"][net]["ipam"]["config"]
                subnet = ipaddress.ip_network(entry["subnet"].replace(placeholder, DEFAULT_PREFIX))
                host = ipaddress.ip_address(
                    spec["ipv4_address"].replace(placeholder, DEFAULT_PREFIX)
                )
                assert host in subnet and host not in (subnet[0], subnet[1], subnet[-1]), name


def test_prefix_defaults_keep_rehearsals_apart(raw):
    text = BASE.read_text(encoding="utf-8")
    assert text.count("${PHI_NET_PREFIX:-") == text.count(
        "${PHI_NET_PREFIX:-" + DEFAULT_PREFIX + "}"
    )
    assert REHEARSAL_PREFIX != DEFAULT_PREFIX
    assert f"PHI_NET_PREFIX={REHEARSAL_PREFIX}" in TEST.read_text(encoding="utf-8")
    assert "${PHI_NET_PREFIX:-" + DEFAULT_PREFIX + "}" in MOBILE.read_text(encoding="utf-8")


# --------------------------------------------------------------------------- mobile overlay


def test_base_file_needs_nothing_from_the_mobile_overlay(raw):
    assert "mobile-api" not in raw["services"]
    assert "edge-mobile" not in raw["networks"]
    assert "PHI_MOBILE" not in BASE.read_text(encoding="utf-8")


def test_mobile_overlay_raw(raw):
    overlay = load(MOBILE)
    assert "name" not in overlay  # never renames the project it is added to
    assert set(overlay) <= {"services", "networks", "x-logging"}
    assert set(overlay["services"]) == {"mobile-api"}
    assert set(overlay["networks"]) == {"edge-mobile"}
    service = overlay["services"]["mobile-api"]
    assert service["profiles"] == ["mobile"]
    assert not service.get("depends_on")
    assert set(networks_of(service)) == {"edge-mobile"}
    assert not overlay["networks"]["edge-mobile"].get("internal")
    by_target = {m["target"]: m for m in mounts(service)}
    assert set(by_target) == set(MOBILE_BIND_TARGETS)
    assert by_target["/run/mobile-secrets"]["read_only"] is True
    for target, variable in MOBILE_BIND_TARGETS.items():
        assert by_target[target]["source"].startswith("${" + variable + ":?")
    (port,) = service["ports"]
    assert (port["target"], port["host_ip"]) == (8000, "127.0.0.1")
    assert port["published"] == "${PHI_MOBILE_HTTP_PORT:-8745}"
    assert not {"HTTPS_PROXY", "HTTP_PROXY", "PHI_RUNTIME"} & set(env(service))
    assert policy_violations(_with_mobile(raw), effective=False) == []


# --------------------------------------------------------------------------- CI workflow (CONT-15)


@pytest.fixture(scope="module")
def workflow() -> dict:
    return load(WORKFLOW)


def _steps(workflow: dict) -> list[dict]:
    return [step for job in workflow["jobs"].values() for step in job["steps"]]


def test_workflow_is_read_only_and_pinned(workflow):
    text = WORKFLOW.read_text(encoding="utf-8")
    assert workflow["permissions"] == {"contents": "read"}
    for name, job in workflow["jobs"].items():
        assert "permissions" not in job, name
    triggers = workflow.get("on", workflow.get(True))  # YAML 1.1 reads `on` as true
    assert set(triggers) == {"pull_request", "push", "workflow_dispatch"}
    uses = [step["uses"] for step in _steps(workflow) if "uses" in step]
    assert uses
    for ref in uses:
        assert re.fullmatch(r"[\w.-]+/[\w.-]+(/[\w./-]+)?@[0-9a-f]{40}", ref), ref
    for step in _steps(workflow):
        if step.get("uses", "").startswith("actions/checkout@"):
            assert step["with"]["persist-credentials"] is False
    for forbidden in (
        "secrets.", "GITHUB_TOKEN", "id-token", "pull_request_target", "docker push",
        "docker login", "buildx push", "--push", "registry",
    ):  # fmt: skip
        assert forbidden not in text, forbidden


def test_workflow_installs_uv_pinned_by_commit_and_checksum(workflow):
    # Security review L-3: no unhashed `pip install uv==...`; setup-uv by full commit SHA with the
    # uv version of the Dockerfile and the archive's SHA-256, and no cache restore.
    runs = "\n".join(step.get("run", "") for step in _steps(workflow))
    for line in runs.splitlines():
        if "pip install" in line:
            assert "--require-hashes" in line, line
    (step,) = [s for s in _steps(workflow) if s.get("uses", "").startswith("astral-sh/setup-uv@")]
    assert re.fullmatch(r"astral-sh/setup-uv@[0-9a-f]{40}", step["uses"])
    dockerfile_uv = re.search(r"ghcr\.io/astral-sh/uv:([0-9.]+)@sha256:", DOCKERFILE.read_text())
    assert dockerfile_uv is not None
    assert str(step["with"]["version"]) == dockerfile_uv.group(1)
    assert re.fullmatch(r"[0-9a-f]{64}", str(step["with"]["checksum"]))
    assert str(step["with"]["require-checksums"]) == "true"
    assert str(step["with"]["enable-cache"]) == "false"
    jobs = workflow["jobs"]["platform-tests"]["steps"]
    uses = [s.get("uses", "") for s in jobs]
    sync = next(i for i, s in enumerate(jobs) if "uv sync --locked" in s.get("run", ""))
    assert uses.index(step["uses"]) < sync


def test_workflow_runs_suites_builds_and_rehearsal(workflow):
    runs = "\n".join(step.get("run", "") for step in _steps(workflow))
    assert "uv run --locked pytest -q tests/unit/platform" in runs
    rehearsal = workflow["jobs"]["rehearsal"]
    assert rehearsal["env"]["COMPOSE_FILE"] == "compose.platform.yaml:compose.platform.test.yaml"
    assert rehearsal["env"]["COMPOSE_PROJECT_NAME"].startswith("phi-ci-")
    assert "source_tree_sha256.py --rev HEAD" in runs
    assert "PHI_SOURCE_TREE_SHA256=$tree" in runs
    assert "PHI_NET_PREFIX=10.250.31" in runs
    assert f"PHI_NET_PREFIX={DEFAULT_PREFIX}" not in runs
    assert "PHI_DATA_CLASS=test" in runs and "PHI_RECEIVER_IP=127.0.0.1" in runs
    ports = re.findall(r"PHI_TEST_(?:DASHBOARD|RECEIVER)_PORT=(\d+)", runs)
    assert len(ports) == 2 and not set(ports) & LIVE_PORTS
    assert re.search(r"compose .*\bbuild\b", runs)
    assert "matches_declared" in runs
    assert re.search(r"up -d --wait", runs)
    assert "curl -fsS" in runs and "http://127.0.0.1:" in runs
    (teardown,) = [s for s in rehearsal["steps"] if "down -v" in s.get("run", "")]
    assert teardown["if"] == "always()"
    for port in LIVE_PORTS:
        assert f"127.0.0.1:{port}" not in runs


# --------------------------------------------------------------------------- source-tree hash


def _tree_hash_module():
    spec = importlib.util.spec_from_file_location("source_tree_sha256", TREE_HASH_SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_tree_hash_rules_match_the_dockerfile_source_stage():
    files, directories, excluded = _tree_hash_module().read_rules()
    text = DOCKERFILE.read_text(encoding="utf-8")
    stage = text.split(" AS source\n", 1)[1].split("\nFROM ", 1)[0]
    copied: list[str] = []
    for line in stage.splitlines():
        if line.startswith("COPY ") and "--from" not in line:
            copied.extend(part.rstrip("/") for part in line.split()[1:-1])
    assert sorted(copied) == sorted(files + directories)
    assert "find pyproject.toml uv.lock src scripts -type f -print0 | LC_ALL=C sort -z" in stage
    assert "xargs -0 sha256sum | sha256sum" in stage
    assert {"__pycache__", "*.py[cod]", ".env", ".env.*"} <= set(excluded)


def test_tree_hash_selects_like_the_build_context(tmp_path):
    module = _tree_hash_module()
    tree = {
        "pyproject.toml": b"[project]\n",
        "uv.lock": b"version = 1\n",
        "src/api/a.py": b"A = 1\n",
        "src/api/sub/b.py": b"B = 2\n",
        "scripts/research_daily.py": b"pass\n",
        "scripts/research_model.py": b"pass  # model\n",
        "scripts/food_library.py": b"pass  # food\n",
    }
    ignored = {
        "src/api/__pycache__/a.cpython-312.pyc": b"x",
        "src/api/.env": b"SYNTHETIC=1\n",
        "src/api/sub/c.pyc": b"x",
        "src/web/page.js": b"x",
        "scripts/other.py": b"x",
        "tests/t.py": b"x",
    }
    for name, content in {**tree, **ignored}.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    contents = module.files_in_worktree(tmp_path, module.read_rules())
    assert contents == tree
    lines = "".join(
        f"{hashlib.sha256(tree[name]).hexdigest()}  {name}\n"
        for name in sorted(tree, key=lambda n: n.encode())
    )
    expected = hashlib.sha256(lines.encode()).hexdigest()
    assert module.tree_hash(module.sha256sum_lines(contents)) == expected
    if shutil.which("git") is None:
        return
    git = ["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    # The script keeps the checkout's line-ending conversion (the build hashes checked-out
    # files); this synthetic repo was not checked out, so it turns conversion off.
    steps = (
        ["init", "-q"],
        ["config", "core.autocrlf", "false"],
        ["add", "-A", "-f", "--", *tree],
        ["commit", "-q", "-m", "t"],
    )
    for argv in steps:
        subprocess.run([*git, *argv], check=True, capture_output=True)
    committed = module.files_at_revision(tmp_path, "HEAD", module.read_rules())
    assert module.tree_hash(module.sha256sum_lines(committed)) == expected
