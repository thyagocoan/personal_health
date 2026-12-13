# Platform images for the local Personal Health system (CONT-01).
# Design: docs/architecture/CONTAINER_PLATFORM.md 2.2 (images), 2.5 (secrets), 2.6
# (hardening), 8 and 8.1 (OCR service) and 10 (updates). Decision record:
# docs/adr/021-container-platform.md.
#
# Targets (lead decision D3, security review M5: only phi-ocr carries the PDF tools)
#   phi-core  init, receiver, research-worker, health-worker, egress-proxy, receiver-relay.
#             Python venv from uv.lock, PostgreSQL 17 client (pg_dump, pg_restore), tini,
#             the secret and data mount points. No poppler, no Tesseract.
#   phi-web   dashboard. Exactly phi-core's file system plus metadata only (default user
#             10001, EXPOSE 3110, labels), so the two share every layer. Its
#             /app/VERSIONS.json therefore says "target": "phi-core".
#   phi-ocr   the secret-less `ocr` service (8.1). Shared base and venv, plus poppler-utils
#             and tesseract-ocr with por, eng and osd. No PostgreSQL client and no secret,
#             key or data mount points. Default user 10007, command
#             `uvicorn --factory api.ocr_service:create_app` on port 8080.
#   util-linux (prlimit, setsid) is in the shared base, so every target has it.
#   Build-time checks: phi-core (and so phi-web) fails to build if pdftotext, pdftoppm,
#   pdfinfo or tesseract is present; phi-ocr fails without them, prlimit, setsid and the
#   por and eng data, or with pg_dump present.
#   Layer sharing: base -> apt upgrade + tini -> users -> venv (265 MB) are one chain used
#   by all three targets; the PostgreSQL client and the OCR packages are separate layers on
#   top, and the per-revision source layers (about 9 MB) come last.
#
# Build from the checkout root; the context allowlist is Dockerfile.dockerignore next to
# this file:
#   docker build -f containers/platform/Dockerfile --target phi-core \
#     --build-arg REVISION=<git sha> -t phi-core:<rev> .
#
# Build arguments
#   REVISION            git revision (7 to 40 lowercase hex). Label
#                       org.opencontainers.image.revision. Default "unset".
#   SOURCE_TREE_SHA256  the source-tree hash of a clean checkout of REVISION, computed on
#                       the host (algorithm below). Stored as a label and compared with the
#                       hash computed here; the result is /app/VERSIONS.json
#                       "source_tree.matches_declared". Lead decision: the update command
#                       passes it from the host (CONT-21 runbook, CONT-14 build args).
#   APT_REFRESH         any new value re-runs the apt layers, so a rebuild picks up current
#                       trixie and trixie-security packages even when the base digest and
#                       uv.lock are unchanged; with the same value the cached layers stay.
#                       Lead decision: the update command passes APT_REFRESH=<PHI_REV>-<yyyymmdd>
#                       (CONT-14 build args, CONT-21 runbook).
#   DEBIAN_SNAPSHOT     optional, e.g. 20261212T000000Z: install from that dated
#                       https://snapshot.debian.org state of trixie and trixie-security instead of
#                       the live archives (reproducible rebuild, security review L3).
#                       Empty (default): current live trixie and trixie-security; the
#                       snapshot is NOT the default. With a snapshot, each deb822 stanza
#                       gets "Check-Valid-Until: no" (the deb822 form of
#                       [check-valid-until=no]); Acquire::Retries is 5 in both modes. The
#                       timestamp is recorded in VERSIONS.json "debian.snapshot".
#   POSTGRES_IMAGE, QDRANT_IMAGE
#                       the companion images Compose runs. Recorded in VERSIONS.json for
#                       the weekly update check, which cannot read the Compose file. Pass
#                       the same references as compose.platform.yaml. compose.platform.yaml
#                       MUST pin the same PostgreSQL digest as the default here (17.12,
#                       sha256:69bacad2...cd67, lead decision D2), for postgres and pg-drill.
#
# Source-tree hash: SHA-256 over the `sha256sum` lines ("<hex>  <path>\n") of every file
# copied from the context (pyproject.toml, uv.lock, src/, scripts/), paths relative to the
# context root, sorted bytewise. All three targets carry the same source and hash. The same
# value from a clean checkout, in Git Bash:
#   git archive "$REV" -- pyproject.toml uv.lock src/api scripts/research_daily.py \
#     scripts/research_model.py scripts/food_library.py | tar -xf - -C "$TMP" && cd "$TMP" &&
#   find pyproject.toml uv.lock src scripts -type f -print0 | LC_ALL=C sort -z |
#     xargs -0 sha256sum | sed 's/ \*/  /' | sha256sum | cut -d' ' -f1
# (The sed turns Git Bash's binary-mode " *" separator into the two spaces Linux prints.)
#
# Users (all targets; no logins, no home directory on disk, shell /usr/sbin/nologin).
# Numbers follow CONTAINER_PLATFORM 2.1 rev. 3.
#   10001 phi-dashboard  dashboard (default user of phi-web)
#   10002 phi-receiver   receiver
#   10003 phi-research   research-worker
#   10004 phi-health     health-worker; owns the rotated secret volumes (see below)
#   10005 phi-init       init (one-shot); owns every other secret directory. Separate from
#                        health-worker (security review L2). Child processes of a worker
#                        run as the worker's UID and are not a privilege boundary.
#   10006 phi-proxy      egress-proxy (no secrets, no volumes)
#   10007 phi-ocr        ocr service (default user of phi-ocr; no secrets, no volumes)
#   10008 phi-relay      receiver-relay (no secrets, no volumes)
#   Groups 70 (phi-postgres) and 1000 (phi-qdrant) exist only so the secret directories
#   can carry the group of the PostgreSQL (uid/gid 70) and Qdrant (1000) containers.
#   phi-core defaults to 65534 (nobody), which can read no secret: a Compose service
#   without an explicit `user:` fails closed.
#
# Mount points in phi-core and phi-web, created with their final owner and mode. Docker
# copies owner and mode into each empty named volume on first mount by a container of
# these images (tested with a tmpfs on /run/phi; a volume first mounted by another image,
# e.g. postgres, would get that image's ownership instead).
#   /run/phi/secrets/<consumer>   10005:<consumer gid> 2750 (setgid). Files are 0440.
#       postgres 70, qdrant 1000, research 10003, health 10004, drill 70
#   /run/phi/secrets/core         10004:10004 2770  restorable keys; single writer volume
#                                                   (security re-check CONT-00S2). init gets
#                                                   group 10004 through Compose group_add
#                                                   and must be the only other mounter.
#   /run/phi/secrets/receiver     10004:10002 2750  rotated volumes (lead decision D1 (b)):
#   /run/phi/secrets/dashboard    10004:10001 2750  health-worker owns and rotates them
#   /run/phi/secrets/dashboard-gen  10005:10001 2750  init-generated role passwords and the
#   /run/phi/secrets/receiver-gen   10005:10002 2750  Qdrant read key (design rev. 4)
#   /run/phi/keys/keys-dashboard      10001:10001 2750  owner-entered keys (5.3)
#   /run/phi/keys/keys-research-job   10001:10003 2750  job key, read by research-worker
#   /run/phi/handoff                  10004:10001 2750  recovery-key reveal file (M7a): writer
#                                                       health-worker, dashboard reads only
#   /run/phi/keyin                    10001:10004 2750  typed recovery key (M7b): writer
#                                                       dashboard, health-worker reads only
#     Both are tmpfs-backed volumes in Compose (CONT-14). The reader cannot delete: the
#     writer removes the file (CONT-00S2). CONT-14 sets `volume: {nocopy: true}` on both
#     mounts, so the owner and mode come from the tmpfs volume options (uid, gid, mode),
#     not from these image directories; keep the two in step.
#   /var/lib/phi/recovery             10004:10005 2750  recovery public keys (M7); init reads
#   /var/lib/phi/askme-ledger         10001:10004 2750  Ask me deletion ledger; health-worker
#                                                       and init (read-only) read it
#   /var/lib/phi/config-system        10005:10005 0755  storage.json, research-storage.json;
#                                                       init only (security review M2)
#   /var/lib/phi/config-ui            10001:10005 2775  research.json, research-ui.json;
#                                                       dashboard edits, init seeds defaults
#   /var/lib/phi/research-home        10003:10003 0755  models, ai, foods
#   /var/lib/phi/spool                10002:10002 0700
#   /var/lib/phi/migration-scratch    10004:10004 0700
#   /var/lib/phi/backups, /var/lib/phi/backup-copy  10004:10004 0700 (host binds)
#   /var/lib/phi/legacy/profile, /var/lib/phi/legacy/research-home  root 0755
#       (read-only binds, migration overlay only)
#   /run/phi is a tmpfs at run time (2.6); the volume mounts sit on top of it.
#   phi-ocr has only /run/phi/transient (10007, 0700), normally hidden by its tmpfs.
#
# Secret flow for CONT-06, CONT-07 and CONT-14 (lead decision D1 (b), CONT-00S2):
#   - init (10005) owns and writes the per-consumer secret volumes postgres, qdrant,
#     research, health, drill, dashboard-gen and receiver-gen. secrets-health stays as in CONTAINER_PLATFORM 2.5; there
#     is no copy of other secrets into it.
#   - secrets-core holds the restorable keys. health-worker (10004) owns it; init writes
#     through group 10004, which Compose grants with group_add. Group membership applies to
#     the whole init container, not one volume. init DOES mount askme-ledger read-only and
#     reads it through group 10004 (design rev. 4, M-5). init must NEVER mount keyin, which
#     group 10004 could also read. secrets-health is init-owned anyway.
#   - secrets-receiver and secrets-dashboard belong to health-worker (10004). init cannot
#     write a 2750 directory it does not own, so whatever fills them on first start runs as
#     10004.
#
# No HEALTHCHECK or ENTRYPOINT here: each Compose service sets its own `user`, health
# check and `init: true` (Docker's tini). phi-core and phi-web have no default command;
# Compose sets it. tini is also installed at /usr/bin/tini for runs outside Compose.

ARG PYTHON_BASE=python:3.12-slim-trixie@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.12.14@sha256:1946145b8706ad9e5c0e79a513f9e324b58d5e38126bb2c8b7dbfca61febeb45
ARG POSTGRES_IMAGE=postgres:17-alpine@sha256:69bacad2d537e24ac7f3e54cf875c3f0c2e8a985a40db3f63d27ab777748cd67
ARG QDRANT_IMAGE=qdrant/qdrant:v1.20.3-unprivileged@sha256:0a1e0b01002a7d5d4f5f4d8a6e04ab2df7ae42f796ff1483e2dfc4b8c2aa0dc3

FROM ${UV_IMAGE} AS uv

# ---------------------------------------------------------------------------------------
# Build-only helper. Bind-mounted into the final stages, never copied into an image.
FROM scratch AS build-tools
COPY <<'EOF' /write_versions.py
"""Write /app/VERSIONS.json for a platform image. Runs at build time only."""

import json
import os
import re
import shutil
import subprocess
from importlib import metadata


def run(*argv: str) -> str | None:
    exe = shutil.which(argv[0])
    if exe is None:
        return None
    done = subprocess.run(  # noqa: S603 - fixed argv, build time
        [exe, *argv[1:]], capture_output=True, text=True, timeout=120, check=False
    )
    return (done.stdout or done.stderr).strip() or None


def first_line(*argv: str) -> str | None:
    text = run(*argv)
    return text.splitlines()[0].strip() if text else None


def debian_packages() -> list[dict[str, str]]:
    fmt = (
        "${binary:Package}\t${Version}\t${source:Package}\t${source:Version}"
        "\t${db:Status-Abbrev}\n"
    )
    text = run("dpkg-query", "-W", "-f", fmt) or ""
    rows = []
    for line in text.splitlines():
        name, version, source, source_version, status = line.split("\t")
        if not status.startswith("ii"):
            continue
        rows.append(
            {"name": name, "version": version, "source": source, "source_version": source_version}
        )
    return sorted(rows, key=lambda row: row["name"])


def python_packages() -> list[dict[str, str]]:
    seen = {}
    for dist in metadata.distributions():
        name = re.sub(r"[-_.]+", "-", dist.metadata["Name"]).lower()
        seen[name] = dist.version
    return [{"name": name, "version": seen[name]} for name in sorted(seen)]


def system_python_packages() -> list[dict[str, str]]:
    code = (
        "import importlib.metadata as m, json;"
        "print(json.dumps(sorted([d.metadata['Name'], d.version] for d in m.distributions())))"
    )
    text = run("/usr/local/bin/python3", "-I", "-c", code)
    return [{"name": n, "version": v} for n, v in json.loads(text or "[]")]


def tesseract_languages() -> list[str] | None:
    text = run("tesseract", "--list-langs")
    if text is None:
        return None
    return sorted(line.strip() for line in text.splitlines()[1:] if line.strip())


def main() -> None:
    with open("/app/SOURCE_TREE_SHA256", encoding="ascii") as handle:
        computed = handle.read().strip()
    declared = os.environ.get("PHI_SOURCE_TREE_DECLARED") or None
    with open("/etc/debian_version", encoding="ascii") as handle:
        debian_version = handle.read().strip()
    with open("/etc/apt/phi-archive", encoding="ascii") as handle:
        archive = handle.read().strip()
    document = {
        "schema": 1,
        "target": os.environ["PHI_TARGET"],
        "revision": os.environ["PHI_REVISION"],
        "source_tree": {
            "sha256": computed,
            "declared": declared,
            "matches_declared": None if declared is None else declared == computed,
        },
        "images": {
            "base": os.environ["PHI_PYTHON_BASE"],
            "uv": os.environ["PHI_UV_IMAGE"],
            "postgres": os.environ["PHI_POSTGRES_IMAGE"],
            "qdrant": os.environ["PHI_QDRANT_IMAGE"],
        },
        "debian": {
            "ecosystem": "Debian:13",
            "release": debian_version,
            "archive": "https://snapshot.debian.org" if archive != "live" else "deb.debian.org (live)",
            "snapshot": None if archive == "live" else archive,
            "packages": debian_packages(),
        },
        "python": {
            "ecosystem": "PyPI",
            "version": first_line("python", "--version"),
            "source": "uv.lock (uv sync --locked --no-dev)",
            "packages": python_packages(),
            "system_packages": system_python_packages(),
        },
        "tools": {
            "pg_dump": first_line("pg_dump", "--version"),
            "pg_restore": first_line("pg_restore", "--version"),
            "tini": first_line("tini", "--version"),
            "tesseract": first_line("tesseract", "--version"),
            "tesseract_languages": tesseract_languages(),
            "pdftotext": first_line("pdftotext", "-v"),
            "pdftoppm": first_line("pdftoppm", "-v"),
        },
    }
    with open("/app/VERSIONS.json", "w", encoding="utf-8") as handle:
        json.dump(document, handle, indent=2, sort_keys=True)
        handle.write("\n")
    os.chmod("/app/VERSIONS.json", 0o444)


main()
EOF

# ---------------------------------------------------------------------------------------
# Python dependencies, exactly as locked, without the dev group.
FROM ${PYTHON_BASE} AS python-deps
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PYTHON=/usr/local/bin/python3.12 \
    UV_PROJECT_ENVIRONMENT=/app/.venv \
    UV_NO_CACHE=1
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project

# ---------------------------------------------------------------------------------------
# Application source: hashed as copied, then byte-compiled (the root filesystem is
# read-only at run time, so nothing can be compiled later).
FROM ${PYTHON_BASE} AS source
WORKDIR /app
COPY pyproject.toml uv.lock ./
COPY src/api/ ./src/api/
COPY scripts/research_daily.py scripts/research_model.py scripts/food_library.py ./scripts/
RUN set -eu; \
    find pyproject.toml uv.lock src scripts -type f -print0 | LC_ALL=C sort -z \
      | xargs -0 sha256sum | sha256sum | cut -d' ' -f1 > /app/SOURCE_TREE_SHA256; \
    grep -Eq '^[0-9a-f]{64}$' /app/SOURCE_TREE_SHA256; \
    python -m compileall -q --invalidation-mode checked-hash src scripts; \
    chmod -R a+rX,go-w /app

# ---------------------------------------------------------------------------------------
# Shared base of all three targets: security upgrade, tini, users and the venv.
FROM ${PYTHON_BASE} AS runtime-base
ARG APT_REFRESH=
ARG DEBIAN_SNAPSHOT=
SHELL ["/bin/sh", "-eu", "-c"]
RUN export DEBIAN_FRONTEND=noninteractive; \
    echo "apt refresh: ${APT_REFRESH:-none}"; \
    if [ -n "$DEBIAN_SNAPSHOT" ]; then \
      printf '%s\n' "$DEBIAN_SNAPSHOT" | grep -Eqx '[0-9]{8}T[0-9]{6}Z'; \
      sed -i \
        -e "s#^URIs: http://deb.debian.org/debian\$#URIs: https://snapshot.debian.org/archive/debian/${DEBIAN_SNAPSHOT}#" \
        -e "s#^URIs: http://deb.debian.org/debian-security\$#URIs: https://snapshot.debian.org/archive/debian-security/${DEBIAN_SNAPSHOT}#" \
        /etc/apt/sources.list.d/debian.sources; \
      sed -i -e '/^URIs: https:\/\/snapshot.debian.org\//a Check-Valid-Until: no' \
        /etc/apt/sources.list.d/debian.sources; \
      test "$(grep -c '^URIs: https://snapshot.debian.org/' /etc/apt/sources.list.d/debian.sources)" = 2; \
      test "$(grep -c '^Check-Valid-Until: no$' /etc/apt/sources.list.d/debian.sources)" = 2; \
    fi; \
    echo 'Acquire::Retries "5";' > /etc/apt/apt.conf.d/99phi-retries; \
    printf '%s\n' "${DEBIAN_SNAPSHOT:-live}" > /etc/apt/phi-archive; \
    apt-get update; \
    apt-get -y upgrade; \
    apt-get install -y --no-install-recommends tini util-linux; \
    apt-get clean; \
    rm -rf /var/lib/apt/lists/* /var/cache/apt/archives/*.deb /var/log/apt /var/log/dpkg.log; \
    python -m pip uninstall --yes --quiet --root-user-action=ignore pip; \
    rm -rf /root/.cache; \
    groupadd --gid 70 phi-postgres; \
    groupadd --gid 1000 phi-qdrant; \
    for entry in 10001:phi-dashboard 10002:phi-receiver 10003:phi-research 10004:phi-health \
                 10005:phi-init 10006:phi-proxy 10007:phi-ocr 10008:phi-relay; do \
      id_="${entry%%:*}"; name="${entry#*:}"; \
      groupadd --gid "$id_" "$name"; \
      useradd --uid "$id_" --gid "$id_" --no-create-home --no-log-init \
        --home-dir /run/phi/home --shell /usr/sbin/nologin "$name"; \
    done; \
    install -d -o root -g root -m 0755 /run/phi; \
    find / -xdev -type f -perm /6000 -exec chmod a-s {} +

COPY --from=python-deps /app/.venv /app/.venv

ENV PATH="/app/.venv/bin:${PATH}" \
    VIRTUAL_ENV=/app/.venv \
    PYTHONPATH=/app/src \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PHI_RUNTIME=container \
    HF_HUB_DISABLE_TELEMETRY=1 \
    HF_HUB_OFFLINE=1
WORKDIR /app

# ---------------------------------------------------------------------------------------
# init, workers, receiver, dashboard: PostgreSQL client and the mount points.
FROM runtime-base AS runtime-core
ARG APT_REFRESH=
RUN export DEBIAN_FRONTEND=noninteractive; \
    echo "apt refresh: ${APT_REFRESH:-none}"; \
    apt-get update; \
    apt-get install -y --no-install-recommends postgresql-client-17; \
    apt-get clean; \
    rm -rf /var/lib/apt/lists/* /var/cache/apt/archives/*.deb /var/log/apt /var/log/dpkg.log; \
    install -d -o root -g root -m 0755 /run/phi/secrets /run/phi/keys \
      /var/lib/phi /var/lib/phi/legacy /var/lib/phi/legacy/profile \
      /var/lib/phi/legacy/research-home; \
    for entry in postgres:70 qdrant:1000 research:10003 health:10004 drill:70; do \
      install -d -o 10005 -g "${entry#*:}" -m 2750 "/run/phi/secrets/${entry%%:*}"; \
    done; \
    install -d -o 10004 -g 10004 -m 2770 /run/phi/secrets/core; \
    install -d -o 10004 -g 10002 -m 2750 /run/phi/secrets/receiver; \
    install -d -o 10005 -g 10001 -m 2750 /run/phi/secrets/dashboard-gen; \
    install -d -o 10005 -g 10002 -m 2750 /run/phi/secrets/receiver-gen; \
    install -d -o 10004 -g 10001 -m 2750 /run/phi/secrets/dashboard; \
    install -d -o 10001 -g 10001 -m 2750 /run/phi/keys/keys-dashboard; \
    install -d -o 10001 -g 10003 -m 2750 /run/phi/keys/keys-research-job; \
    install -d -o 10004 -g 10001 -m 2750 /run/phi/handoff; \
    install -d -o 10001 -g 10004 -m 2750 /run/phi/keyin; \
    install -d -o 10004 -g 10005 -m 2750 /var/lib/phi/recovery; \
    install -d -o 10001 -g 10004 -m 2750 /var/lib/phi/askme-ledger; \
    install -d -o 10005 -g 10005 -m 0755 /var/lib/phi/config-system; \
    install -d -o 10001 -g 10005 -m 2775 /var/lib/phi/config-ui; \
    install -d -o 10003 -g 10003 -m 0755 /var/lib/phi/research-home; \
    install -d -o 10002 -g 10002 -m 0700 /var/lib/phi/spool; \
    install -d -o 10004 -g 10004 -m 0700 /var/lib/phi/migration-scratch \
      /var/lib/phi/backups /var/lib/phi/backup-copy; \
    find / -xdev -type f -perm /6000 -exec chmod a-s {} +
# The real binaries first, not Debian's perl pg_wrapper.
ENV PATH="/usr/lib/postgresql/17/bin:${PATH}"

# ---------------------------------------------------------------------------------------
# ocr service: PDF text, rendering and OCR tools only (8.1). No secrets, no data mounts.
FROM runtime-base AS runtime-ocr
ARG APT_REFRESH=
RUN export DEBIAN_FRONTEND=noninteractive; \
    echo "apt refresh: ${APT_REFRESH:-none}"; \
    apt-get update; \
    apt-get install -y --no-install-recommends poppler-utils \
      tesseract-ocr tesseract-ocr-por tesseract-ocr-eng tesseract-ocr-osd; \
    apt-get clean; \
    rm -rf /var/lib/apt/lists/* /var/cache/apt/archives/*.deb /var/log/apt /var/log/dpkg.log; \
    install -d -o 10007 -g 10007 -m 0700 /run/phi/transient; \
    find / -xdev -type f -perm /6000 -exec chmod a-s {} +
ENV PHI_OCR_TMPDIR=/run/phi/transient \
    OMP_THREAD_LIMIT=1

# ---------------------------------------------------------------------------------------
FROM runtime-core AS phi-core
ARG PYTHON_BASE
ARG UV_IMAGE
ARG POSTGRES_IMAGE
ARG QDRANT_IMAGE
ARG REVISION=unset
ARG SOURCE_TREE_SHA256=
COPY --from=source /app/pyproject.toml /app/uv.lock /app/SOURCE_TREE_SHA256 /app/
COPY --from=source /app/src /app/src
COPY --from=source /app/scripts /app/scripts
RUN --mount=type=bind,from=build-tools,source=/write_versions.py,target=/tmp/write_versions.py \
    for tool in pdftotext pdftoppm pdfinfo tesseract; do \
      if command -v "$tool" >/dev/null 2>&1; then \
        echo "PDF tool $tool must not be in phi-core or phi-web (M5)" >&2; exit 1; \
      fi; \
    done; \
    if dpkg-query -W -f '${binary:Package}\n' | grep -Eq '^(poppler-utils|tesseract-ocr)'; then \
      echo "poppler-utils or tesseract-ocr installed in phi-core (M5)" >&2; exit 1; \
    fi; \
    printf '%s\n' "$REVISION" | grep -Eqx 'unset|[0-9a-f]{7,40}'; \
    printf '%s\n' "$SOURCE_TREE_SHA256" | grep -Eqx '|[0-9a-f]{64}'; \
    PHI_TARGET=phi-core PHI_REVISION="$REVISION" PHI_SOURCE_TREE_DECLARED="$SOURCE_TREE_SHA256" \
    PHI_PYTHON_BASE="$PYTHON_BASE" PHI_UV_IMAGE="$UV_IMAGE" \
    PHI_POSTGRES_IMAGE="$POSTGRES_IMAGE" PHI_QDRANT_IMAGE="$QDRANT_IMAGE" \
      python -I /tmp/write_versions.py
LABEL org.opencontainers.image.title="phi-core" \
      org.opencontainers.image.description="Personal Health platform: init, receiver, workers" \
      org.opencontainers.image.revision="${REVISION}" \
      org.opencontainers.image.base.name="${PYTHON_BASE}" \
      io.phi.source-tree-sha256.declared="${SOURCE_TREE_SHA256}"
USER 65534:65534
CMD ["python", "-I", "-c", "raise SystemExit('phi-core: the Compose service sets the command')"]

# ---------------------------------------------------------------------------------------
# Dashboard: phi-core's file system with dashboard defaults. Metadata only, no new layer.
FROM phi-core AS phi-web
LABEL org.opencontainers.image.title="phi-web" \
      org.opencontainers.image.description="Personal Health platform: dashboard"
USER 10001:10001
EXPOSE 3110
CMD ["python", "-I", "-c", "raise SystemExit('phi-web: the Compose service sets the command')"]

# ---------------------------------------------------------------------------------------
FROM runtime-ocr AS phi-ocr
ARG PYTHON_BASE
ARG UV_IMAGE
ARG POSTGRES_IMAGE
ARG QDRANT_IMAGE
ARG REVISION=unset
ARG SOURCE_TREE_SHA256=
COPY --from=source /app/pyproject.toml /app/uv.lock /app/SOURCE_TREE_SHA256 /app/
COPY --from=source /app/src /app/src
COPY --from=source /app/scripts /app/scripts
RUN --mount=type=bind,from=build-tools,source=/write_versions.py,target=/tmp/write_versions.py \
    for tool in pdftotext pdftoppm pdfinfo tesseract prlimit setsid; do command -v "$tool" >/dev/null; done; \
    tesseract --list-langs 2>&1 | grep -qx por; tesseract --list-langs 2>&1 | grep -qx eng; \
    if command -v pg_dump >/dev/null 2>&1; then echo "pg_dump must not be in phi-ocr" >&2; exit 1; fi; \
    printf '%s\n' "$REVISION" | grep -Eqx 'unset|[0-9a-f]{7,40}'; \
    printf '%s\n' "$SOURCE_TREE_SHA256" | grep -Eqx '|[0-9a-f]{64}'; \
    PHI_TARGET=phi-ocr PHI_REVISION="$REVISION" PHI_SOURCE_TREE_DECLARED="$SOURCE_TREE_SHA256" \
    PHI_PYTHON_BASE="$PYTHON_BASE" PHI_UV_IMAGE="$UV_IMAGE" \
    PHI_POSTGRES_IMAGE="$POSTGRES_IMAGE" PHI_QDRANT_IMAGE="$QDRANT_IMAGE" \
      python -I /tmp/write_versions.py
LABEL org.opencontainers.image.title="phi-ocr" \
      org.opencontainers.image.description="Personal Health platform: secret-less PDF OCR service" \
      org.opencontainers.image.revision="${REVISION}" \
      org.opencontainers.image.base.name="${PYTHON_BASE}" \
      io.phi.source-tree-sha256.declared="${SOURCE_TREE_SHA256}"
USER 10007:10007
EXPOSE 8080
# 0.0.0.0 is only the image default: Compose (CONT-14) passes --host <ocr-net address> so the
# service listens on the internal ocr-net only. --limit-max-requests recycles the worker after
# 50 requests (lead decision; the client retries once; supported by uvicorn 0.56.0).
CMD ["uvicorn", "--factory", "api.ocr_service:create_app", "--host", "0.0.0.0", "--port", "8080", \
     "--no-access-log", "--no-server-header", "--no-proxy-headers", "--limit-max-requests", "50"]
