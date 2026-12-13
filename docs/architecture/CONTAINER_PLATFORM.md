# Container platform: every service in Docker, run from the web

**Status** Proposed · 12 December 2026, revision 4 (CONT-D4). Decision record: [ADR-021](../adr/021-container-platform.md).

- **G1.** The lead accepted C2–C5 as recommended and the five departures in section 1. The owner decided C1.
- **Revision 2** applies security review findings H2, M1 (display), M2(a), M6, M8, L1, L3 and L5.
- **Revision 3** applies every finding of the platform security review (H1, M1–M8, L1–L7), with the lead's decisions: build the egress proxy (H1), a separate secret-less `ocr` service (M5), and the receiver relay if rehearsal shows it works (M8).
- **Revision 4** applies the security re-check CONT-00S2 with the lead's decisions (single core-secret volume, writer-owned one-shot channels, rotation needs the current key, ledger across all sets, proxy address rules, restore order), the CONT-01 as-built images, and the ASKME-D4 alignment. Section 20 lists the changes of every revision.

**Base** `1e09e0e` on `local/dashboard-overview` (re-baselined from `bdd9f22`, which the history rewrite replaced with `1bf0ca7`). The two later commits change only medicines test fixtures and docs, none of the code read here.
**Scope** Runtime of the whole local system: dashboard, Apple Health receiver, research job, PostgreSQL, Qdrant, the optional mobile backend, backups, scanned-PDF OCR, set-up and monitoring from the web, and the one-time move of the owner's SQLite data into PostgreSQL. The synthetic workspace (`compose.yaml`, `src/web/`) is not changed.

Conventions:

- `<profile>` is the legacy profile `%LOCALAPPDATA%\PersonalHealthSync`. `<research-home>` is `%LOCALAPPDATA%\PersonalHealthResearch`.
- `<platform-home>` is the new host folder `%LOCALAPPDATA%\PersonalHealth`, outside the checkout.
- Sizes and timings are estimates until the rehearsals in section 14 measure them.
- DDL and Compose snippets are illustrative. The files written in BUILD are authoritative.

## 0. Summary

- **One Compose project.** `personal-health-local` (the existing name, so the PostgreSQL and Qdrant volumes are adopted) runs twelve services from one file, `compose.platform.yaml`:
  - `postgres`, `qdrant`, `pg-drill`;
  - `init` (one-shot);
  - `dashboard`, `ocr` (PDF tools, no secrets), `receiver`, `receiver-relay`;
  - `egress-proxy` (the only way out to the internet);
  - `research-worker`, `health-worker`;
  - `mobile-api` (Compose profile, off by default).
- **Hardening.** Every service:
  - starts with `restart: unless-stopped`, except `init`;
  - has a read-only root filesystem, `cap_drop: [ALL]` and `no-new-privileges`;
  - runs as a non-root user, PostgreSQL included (70:70, rev. 3), unless rehearsal shows its entrypoint needs root.
- **Published ports.** Only two: the dashboard on `127.0.0.1:3110` and the receiver relay on `<LAN IPv4>:8743`. PostgreSQL and Qdrant are no longer published at all.
- **Internal by default (rev. 3).** Only the dashboard, `egress-proxy` and `receiver-relay` sit on networks with a route out. Every container that parses untrusted input (`research-worker`, `ocr`, `receiver`) is internal-only, because the platform review showed any routed container reaches the dashboard as the owner.
- **No Docker control from the web.** No container mounts the Docker socket.
  - The web controls jobs and services through a small control database, `phi_ops`: commands, schedules, runs, progress, logs and heartbeats.
  - A service is "restarted" from the web by asking it to exit. Docker's restart policy brings it back.
  - A stopped container cannot be started from the web, and code cannot be rebuilt from the web. Both need Docker Desktop or one documented command (section 10).
- **Two workers, not one.**
  - `research-worker` reaches the internet only through `egress-proxy` and holds the research credentials only. It never holds `phi_local` credentials, so ADR-016's separation is enforced by what is mounted, not by code discipline.
  - `health-worker` holds the owner-data credentials. It has no internet route. It runs backups, the restore drill, the SQLite import and the owner-data background jobs of ADR-022 and ADR-023.
- **Set-up.** `init` generates secrets, creates databases and roles, applies migrations after a backup, checks Qdrant and queues the model download. The owner does the rest on a `/system` page: recovery key, OpenRouter keys (write-only), spend caps, model parity, first run, schedules and backups.
- **OCR.** Tesseract (`por`, `eng`) and poppler run inside the secret-less `ocr` service (8.1, image `phi-ocr`), which the dashboard calls over an internal network. They replace the Windows OCR and renderer scripts. The OpenRouter vision cross-check (ADR-014) stays. A comparison on synthetic scans gates the switch.
- **Live data move.** The legacy profile is mounted read-only into `health-worker` only, during the migration. The sequence:
  1. Encrypted backup of the profile.
  2. Copy into a private scratch area.
  3. Dry run.
  4. Store-by-store import.
  5. Verification by counts, payload digests and document and archive digests.
  6. First backup and restore drill, then the receiver starts.

  The Windows tasks are disabled, not deleted, until the owner closes the rollback window.
- **Updates.** A weekly check inside `research-worker` (`platform.update_check`) feeds an **Updates available** panel on `/system`. It covers new base-image digests, security advisories for the Python and Debian packages in the running images, and new Qdrant releases.
  - The lead or devops makes and tests the change: pins, lock file and digests in the checkout.
  - The owner applies it with **one documented command**. This is unavoidable without a Docker socket.
  - `init` then backs up before anything changes, and applies migrations.
  - The previous image tag stays available for rollback.

## 1. Inputs, constraints and departures

| Owner input (12 Dec 2026) | Where it is met |
|---|---|
| Everything in containers: dashboard, receiver, research job, PostgreSQL, Qdrant, optional mobile backend | Section 2 |
| No local script to run things. Start, stop and monitor from the web | Sections 4 to 6, 11. Limits are stated below |
| No Docker socket. Control through the database and health endpoints. `restart: unless-stopped`. Docker Desktop starts at sign-in | Sections 2.6 and 4 |
| Tesseract `por` and `eng` replaces Windows OCR. The vision cross-check stays. Compare first | Section 8 |
| Migrate the real SQLite data, documents, certificates and tokens. Encrypted backup first, counts checked, rollback to the Windows tasks | Section 9 |
| "No necessary login now, running on my computer only and do not need login/auth" | Section 3.1. No token and no login. The published-port boundary plus the Host, Origin and Sec-Fetch-Site checks stay; they are not a login. **The owner accepted** residual risk RC1 |
| "Follow the best recommendation to keep everything updated" | Section 10. The lead decides from the recommendation there |
| Ask me has no spending cap ("no limit") | Section 4.9 and section 6. Spend is still logged and shown |
| Local commits only | Unchanged |

**Departures from the brief, for the lead.** Each has a reason, and none changes an owner decision:

1. **Two workers instead of one.** The research job parses untrusted XML and JSON from seven hosts, which is the largest attack surface in the system. If the same container held `phi_app` or `phi_migrator` passwords, a parser flaw would reach every health record. Both workers share one image, one framework and one control table.
2. **PostgreSQL and Qdrant are unpublished.** Nothing on the host needs them once the applications are in containers. This removes LOCAL_STORAGE risk R9. Host tools such as `scripts/local_storage.py` and `research_daily.py` stay usable only with `docker compose exec` during the rollback window, then retire.
3. **Some actions cannot be done from the web:**
   - starting a container that is stopped;
   - rebuilding images after a code change;
   - the one-time Windows Firewall rule for the receiver (it needs an administrator);
   - starting the migration overlay.

   Section 10.1 lists the exact one-line commands. They are pasted commands, not script files.
4. **The SQLite data is copied.** ADR-015 settled "no data migration; the owner re-imports". The owner has now asked for a copy. ADR-021 amends ADR-015 accordingly, and this is the STORAGE-14 "data copy" item.

## 2. Topology

### 2.1 Services

| Service | Image | User | Networks | Published | Writable mounts | Restart | Memory limit | Health |
|---|---|---|---|---|---|---|---|---|
| `postgres` | `postgres:17-alpine@sha256:69bacad2d537e24ac7f3e54cf875c3f0c2e8a985a40db3f63d27ab777748cd67` (PostgreSQL 17.12; rev. 4, the one digest used by Compose and by the Dockerfile's `POSTGRES_IMAGE`) | **70:70, no `cap_add`** (L1, rev. 3). Falls back to the root entrypoint with today's capabilities only if rehearsal shows it is needed | `db` | none | volume `pgdata` | unless-stopped | 1.5 GB | `pg_isready -h 127.0.0.1` |
| `qdrant` | `qdrant/qdrant:v1.20.3-unprivileged@sha256:0a1e0b01…0dc3` (existing pin) | 1000 | `vector` | none | `qdrant`, `qdrant-snapshots` | unless-stopped | 1 GB | `/readyz` over bash TCP, as today |
| `pg-drill` | same PostgreSQL digest | 70:70, no `cap_add` | `drill` | none | `drill-data` | unless-stopped | 1 GB | `pg_isready` |
| `init` | `phi-core:<rev>` | **10005** (own UID, L2). `group_add: [10004]` only, for `secrets-core` (rev. 4, L-9) | `db`, `vector` | none | the generated-secret volumes it owns (2.5), `secrets-core` (create missing only), `config-system`, `config-ui` (first write only), host backups. Read-only: `askme-ledger` (rev. 4, M-5, so pre-update sets include it) | `"no"` | 1 GB | exit code |
| `egress-proxy` | `phi-core:<rev>` | 10006 | `egress-out` (non-internal, only member), `proxy-research`, `proxy-dashboard` | none | none (no secrets, no volumes) | unless-stopped | 128 MB | TCP self-check |
| `dashboard` | `phi-web:<rev>` (a metadata-only tag of `phi-core`: same file system, default user 10001, `EXPOSE 3110`; no PDF tools) | 10001 | `edge-dashboard`, `db`, `vector`, `proxy-dashboard`, `ocr-net` | `127.0.0.1:3110:3110` | `keys-dashboard`, `keys-research-job`, `config-ui`, `askme-ledger`, `keyin` (writer); tmpfs home. Read-only: `secrets-dashboard`, `secrets-dashboard-gen`, `handoff` (group read). `depends_on: health-worker: service_healthy` (rev. 4) | unless-stopped | 4 GB (e5-large loads lazily). **One uvicorn process** (L3) | `GET /healthz` from 127.0.0.1 inside the container |
| `ocr` | `phi-ocr:<rev>` (the only image with poppler and Tesseract; no PostgreSQL client, no secret mount points) | 10007 | `ocr-net` (internal, with the dashboard only) | none | none (one tmpfs, 10007 0700, no secrets) | unless-stopped | 768 MB | `GET /healthz` on its own `ocr-net` address (8.1) |
| `receiver-relay` | `phi-core:<rev>` | 10008 | `edge-receiver` (non-internal), `relay-net` (internal) | `${PHI_RECEIVER_IP}:8743:8743` | none (no secrets) | unless-stopped | 64 MB | TCP self-check |
| `receiver` | `phi-core:<rev>` | 10002 | `relay-net`, `db` (both internal) | none (published through the relay, 3.2) | `spool`. Read-only: `secrets-receiver`, `secrets-receiver-gen`. `depends_on: health-worker: service_healthy` (rev. 4) | unless-stopped | 512 MB | `GET /healthz` over TLS from 127.0.0.1 |
| `research-worker` | `phi-core:<rev>` | 10003 | `db`, `vector`, `proxy-research` (**all internal**, H1) | none | `research-home` (models, prices, foods) | unless-stopped | 4 GB | local heartbeat file younger than 45 s |
| `health-worker` | `phi-core:<rev>` | 10004 | `db`, `drill` | none | host backups; **`secrets-core`** (owner); `secrets-receiver` and `secrets-dashboard` (**single writer**, rev. 4); `recovery`; `handoff` (writer); `migration-scratch` (overlay only). Read-only: `askme-ledger`, `keyin` (group read) | unless-stopped | 2 GB | heartbeat file, written only after the consumer secret volumes are seeded (2.5) |
| `mobile-api` | existing `containers/mobile-health/Dockerfile` | 10001 | `edge-mobile` | `127.0.0.1:8745:8000` | its existing bind mounts | unless-stopped | 512 MB | existing `/healthz` |

**`mobile-api`.** It sits behind the Compose profile `mobile`. It is created only by `up --profile mobile`, and it keeps its own SQLite store under ADR-013.

The probe in the platform security review shows that any container on a non-internal network can reach the dashboard as the owner (3.4). So `mobile-api` stays off unless the lead accepts that residual risk for it, or it moves behind a relay as the receiver does.

### 2.2 Images

One Dockerfile, `containers/platform/Dockerfile`, has three targets built from the checkout (rev. 4: as built by CONT-01).

| Target | Base | Adds | Used by |
|---|---|---|---|
| `phi-core` | `python:3.12-slim-trixie@sha256:5b5fe805…6015` (pinned in the Dockerfile) | shared base: security upgrade, `tini`, `util-linux` (`prlimit`, `setsid`), users 10001–10008, the `uv sync --locked --no-dev` venv; then `postgresql-client-17` (17.12: `pg_dump`, `pg_restore`) and the secret and data mount points. The build fails if `pdftotext`, `pdftoppm`, `pdfinfo` or `tesseract` is present | `init`, `receiver`, `receiver-relay`, `egress-proxy`, both workers |
| `phi-web` | `phi-core` | **metadata only**: default user 10001, `EXPOSE 3110`, labels. Same layers and file system, so its `VERSIONS.json` says `phi-core` | `dashboard` |
| `phi-ocr` | the shared base and venv (not `phi-core`) | `poppler-utils` (`pdftotext`, `pdftoppm`, `pdfinfo`); `tesseract-ocr` 5.5.0 with `por`, `eng` and `osd`; `/run/phi/transient` 10007 0700; `OMP_THREAD_LIMIT=1`. No PostgreSQL client (the build fails if `pg_dump` is present) and no secret, key or data mount points. Default user 10007; command `uvicorn --factory api.ocr_service:create_app`, port 8080 | **`ocr` only** (M5, N1) |

**Base image.** The base is named `-trixie` explicitly. The Docker Hub `3.12-slim` tag now points at trixie, but naming it keeps the apt package names stable.

**Contents.**

- **Apt: live archive plus `APT_REFRESH` by default (rev. 4, re-check L-5, lead decision).** Apt reads the live `trixie` and `trixie-security` archives. The update command passes `APT_REFRESH=<PHI_REV>-<yyyymmdd>`; any new value re-runs the apt layers, so each update picks up current security fixes even when the base digest and `uv.lock` are unchanged. The same value keeps the cached layers. Apt lists are removed afterwards, and the installed versions are recorded in `/app/VERSIONS.json`.
  - **Snapshot (optional).** `DEBIAN_SNAPSHOT=<timestamp>` installs from that dated snapshot.debian.org state instead, for a reproducible rebuild. It must use **`https://`** URLs (the as-built Dockerfile writes `http://`; CONT-01 follow-up). Each deb822 stanza gets `Check-Valid-Until: no`, because a snapshot older than about twelve days has an expired `Valid-Until`. Integrity comes from the signed `Release` files in both modes.
  - `Acquire::Retries=5` in both modes.
  - The update check flags advisories against the installed versions, so a stale build is visible.
- **uv pinned by digest (L3).** uv comes from `COPY --from=ghcr.io/astral-sh/uv:0.12.14@sha256:<pinned>`, not from `pip install uv`.
- The build writes `/app/VERSIONS.json`: the base digests, the Debian package names and versions (`dpkg-query`), the Python package names and versions from `uv.lock`, and the Tesseract, poppler and `pg_dump` versions. The update check (section 10) reads it.
- `COPY` names `pyproject.toml`, `uv.lock` and `src/api/`, and the `scripts/` modules that jobs import (`research_daily.py`, `research_model.py`, `food_library.py`). Nothing else.
- `containers/platform/Dockerfile.dockerignore` is an allowlist: `*`, then `!` entries. The root `.env` holds a real key, and `Launch-Claude.ps1`, `.venv`, `.git`, `node_modules`, `tests` and `docs` must never enter the build context.

**Labels and tags.** Each image carries labels set at build time, and the services report them.

- `org.opencontainers.image.revision=<git rev>`, from the `REVISION` build argument.
- A source-tree hash.

Images are tagged `phi-core:<rev>`, `phi-web:<rev>` and `phi-ocr:<rev>`, where `<rev>` is `PHI_REV` given on the command line (section 10.1). The previous revision's images therefore stay available for rollback.

**Directories.** The `phi-core` image creates the secret mount points with their final owner, group and mode (section 2.5). Docker copies this into each empty named volume on first mount. The tmpfs-backed one-shot volumes (`handoff`, `keyin`) take owner and mode from their `driver_opts` instead (2.4).

### 2.3 Networks

Revision 3 (platform review H1, M5 and M8). Only three containers sit on a non-internal network:

- `dashboard`, which must, to be published;
- `egress-proxy`, the single way out;
- `receiver-relay`, which carries the LAN port.

Every container that parses untrusted input is internal-only: `research-worker`, `ocr` and `receiver`.

```
 Windows host                                                         internet
 127.0.0.1:3110 ─► edge-dashboard ─► dashboard ─► proxy-dashboard ─┐      ▲
                                      │  │  │                      ├─► egress-proxy ─► egress-out
                                      │  │  └─► ocr-net ─► ocr     │
 <LAN IP>:8743 ─► edge-receiver ─► receiver-relay ─► relay-net ─► receiver
                                      │  │                         │
                     db (internal) ◄──┘  └─► vector (internal)     │
                       ▲  ▲  ▲  ▲               ▲  ▲               │
          receiver ────┘  │  │  └ init ─────────┘  │               │
          health-worker ──┘  └ research-worker ────┘─► proxy-research ┘
          health-worker ─► drill (internal) ─► pg-drill
```

| Network | `internal` | Members | Purpose |
|---|---|---|---|
| `edge-dashboard` | no | `dashboard` only | Published port only. `dns: [127.0.0.1]` on the dashboard, so no outbound name resolves; outbound HTTPS goes through the proxy (H1). Subnet `${PHI_EDGE_DASHBOARD_SUBNET:-172.29.31.0/29}`, address `.2` |
| `edge-receiver` | no | `receiver-relay` only | Published LAN port. Subnet `${PHI_EDGE_RECEIVER_SUBNET:-172.29.31.8/29}`, address `.10`. `dns: [127.0.0.1]` |
| `egress-out` | no | `egress-proxy` only | The single route out |
| `proxy-research` | yes | `research-worker`, `egress-proxy` | Proxy listener 3128 (research allowlist) |
| `proxy-dashboard` | yes | `dashboard`, `egress-proxy` | Proxy listener 3129 (dashboard allowlist: `openrouter.ai` only) |
| `relay-net` | yes | `receiver-relay`, `receiver` | TLS pass-through to the receiver |
| `ocr-net` | yes | `dashboard`, `ocr` | PDF bytes in, text and images out (8.1) |
| `db` | yes | postgres, init, dashboard, receiver, both workers | PostgreSQL |
| `vector` | yes | qdrant, init, dashboard, research-worker | Qdrant |
| `drill` | yes | pg-drill, health-worker | Restore drill |
| `edge-mobile` | no | `mobile-api` only | Paused mobile backend (see 2.1) |

Rules:

- **Container egress.** Containers on internal networks have no route out. Today's controls (`dns: 127.0.0.1`, telemetry off) stay on top. ADR-015 R8 becomes a firewall-grade control.
- **Proxy listeners.** The two proxy listeners are on separate networks, so `research-worker` and the dashboard cannot reach each other through the proxy. Each listener binds only its own network's address and has its own allowlist (3.4).
- **Never `extra_hosts`.** No defence relies on `extra_hosts` or DNS overrides: the review showed the raw `192.168.65.254` bypasses them. Only internal networks and the proxy's resolved-address refusal count.
- **Edge networks.** Each edge network has exactly one member.
- **Bindings.** The dashboard and receiver bind their edge or relay address and `127.0.0.1` (health check) only. Uvicorn takes several pre-bound sockets through `Server.run(sockets=…)`. `ocr` binds **only** its `ocr-net` address and accepts only the dashboard's address as peer, failing closed (8.1, L-1). `receiver-relay` binds **only** its `edge-receiver` static address. Proxy clients set `HTTPS_PROXY` only (never `HTTP_PROXY`) and `NO_PROXY=postgres,qdrant,ocr,127.0.0.1`, so internal traffic never goes to the proxy.
- **One dashboard process (L3).** The dashboard runs exactly one uvicorn process: no `--workers` and no second replica.
  - In-process state is therefore authoritative: Ask me turn locks, single-use preview IDs and concurrency limits, the velocity bound of 4.10, and the 5-minute key-status cache.
  - A future change to more than one process must first move that state to `phi_local` advisory locks or rows.
  - A test asserts the serve configuration.
- **IPv6.** Off on every network (`enable_ipv6: false`).
- **Subnets.** The edge subnets are configurable in case they collide with the owner's LAN.

### 2.4 Volumes and host paths

| Name | Kind | Holds | Writer | Readers |
|---|---|---|---|---|
| `pgdata`, `qdrant`, `qdrant-snapshots` | named (existing, adopted) | databases | their service | — |
| `drill-data` | named | scratch restore; emptied after every drill | `pg-drill` | — |
| `secrets-postgres`, `secrets-qdrant`, `secrets-research`, `secrets-health`, `secrets-drill`, `secrets-dashboard-gen`, `secrets-receiver-gen` | named, one per consumer, `2750` owned by `init` (10005) with the consumer's group | generated secrets that are **not** restorable: role passwords, Qdrant keys, drill password (2.5). `init` regenerates them | `init` | the named consumer |
| **`secrets-core`** (rev. 4, H-1) | named, `10004:10004`, `2770` | the six restorable secrets: `store-key`, `backup-key`, `upload-token`, `server.pem`, `server-key.pem`, `sync-ca.cer` | `init` creates missing ones (through `group_add: [10004]`); afterwards **`health-worker` only** (restore, rotation) | `health-worker`, `init` |
| `secrets-receiver`, `secrets-dashboard` (rev. 4) | named, `10004:<consumer>`, `2750` | the consumer's copy of the core secrets it needs (2.5) | **`health-worker` only** (single writer) | `receiver`; `dashboard` |
| `keys-dashboard` | named | owner-entered keys used by the dashboard (Ask, lab cross-check, Ask me) | `dashboard` | `dashboard` |
| `keys-research-job` | named | owner-entered OpenRouter job key | `dashboard` | `research-worker` |
| `askme-ledger` | named (revision 2, M6) | Ask me deletion ledger (7.5) | `dashboard` (append; re-seed at start, 7.5) | `health-worker`, `init` (both read-only, rev. 4 M-5) |
| `config-system` (rev. 3, M2) | named | `storage.json`, `research-storage.json`, `profile.json`. No secrets | **`init` only** | everyone that needs them, read-only |
| `config-ui` (rev. 3, M2) | named | `research.json` (caps, schedule-independent job settings), `research-ui.json` (Ask AI, chat and Ask me switches). No secrets. The Ask me velocity bound is **not** here (N5) | `init` (first write), then `dashboard` | `research-worker` (read-only, `research.json`) |
| `recovery` (rev. 3, M7) | named | active and pending recovery public keys (2.5) | `health-worker` | `init` (presence check) |
| `handoff` (rev. 4, M-2/M-3) | **tmpfs-backed local volume**: `driver: local`, `driver_opts: {type: tmpfs, device: tmpfs, o: "size=64k,uid=10004,gid=10001,mode=2750"}` | one-shot recovery-key file for the reveal | **`health-worker` only** (writer-owned); it deletes the file after the acknowledgement (2.5) | `dashboard` (group read only) |
| `keyin` (rev. 4, M-2/M-3) | **tmpfs-backed local volume**, `o: "size=64k,uid=10001,gid=10004,mode=2750"` | one-shot files carrying a typed recovery key (confirm, rotate, restore) | **`dashboard` only** (writer-owned); it deletes the file after the acknowledgement | `health-worker` (group read only) |
| `research-home` | named | `models/` (e5-large, 2.24 GB), `ai/` (prices, parity result, request ledger), `foods/` | `research-worker` | `dashboard` (read-only: models and foods) |
| `spool` | named | encrypted upload spool | `receiver` | — |
| `migration-scratch` | named, **defined only in `compose.platform.migrate.yaml`** (L4) | private copies of the legacy SQLite files during migration | `health-worker` | — |
| `<platform-home>\backups` | host bind | encrypted backups, manifests, legacy-profile archive | `health-worker`, `init` | — |
| `${PHI_BACKUP_COPY_ROOT}` | host bind, optional | weekly copy of `.enc` files and manifests (ADR-015 D2 second drive) | `health-worker` | — |
| `<profile>`, `<research-home>` | host bind, read-only, **migration overlay only** | legacy data and secrets | — | `init`, `health-worker` |

**Where things live.**

- Named volumes are inside Docker Desktop's WSL2 virtual disk on the system drive. That drive's BitLocker or Device Encryption is still what protects data at rest (ADR-015 D1).
- Backups are on the Windows side, so they survive a Docker Desktop reset or purge.
- Transient plaintext PDF copies, from extraction and rendering, live on a 256 MB `tmpfs` (`/run/phi/transient`, mode 0700) inside the `ocr` container. They never reach a disk.
- **`migration-scratch` (L4).** It is emptied on every exit path of the migration jobs (`finally`, and again at worker start). While it is non-empty, `/system` shows a warning. The lead removes the volume (`docker volume rm`) after the migration. Backup retention never matches `legacy-profile-*` files.
- **Host paths validated (M3).** Compose passes the host path strings `PHI_BACKUP_ROOT`, `PHI_BACKUP_COPY_ROOT`, `PHI_CHECKOUT` and `USERPROFILE` into `init` and `health-worker` as environment variables. Both refuse a backup root that is inside the checkout, under `%USERPROFILE%\OneDrive*`, or contains a cloud-sync marker (`onedrive`, `dropbox`, `google drive`, `icloud`, `box`). The refusal code `backup_root_refused` shows on `/system`. Unit test: `C:\Users\x\OneDrive\b` is refused.

### 2.5 Secrets

**Recommendation: generated secrets live in per-consumer named volumes; the restorable ones live in one core volume with one writer** (rev. 4, re-check H-1 and M-6). Each service mounts only what it needs.

- **Two classes.**
  - **Restorable (in the key envelope, exactly six):** `store-key`, `backup-key`, `upload-token`, `server.pem`, `server-key.pem`, `sync-ca.cer`. They live in **`secrets-core`** (`10004:10004`, `2770`).
  - **Regenerable (everything else):** role passwords, Qdrant keys, the drill password. `init` generates them into per-consumer volumes (`secrets-<consumer>`, and `secrets-dashboard-gen` and `secrets-receiver-gen` for the dashboard's and receiver's role passwords and Qdrant read key) and resets the roles to them on every run; they are never in the envelope.
- **Writers.**
  - `init` (10005) owns the regenerable volumes (`2750`, owner `init`, group the consumer) and writes them as owner. Its **only** supplementary group is `10004`, used to create missing core secrets in `secrets-core` and to read `backup-key` for the pre-update backup (L-9). It needs no consumer group, because it writes as owner.
  - **`health-worker` (10004) is the single writer of `secrets-core` after creation and of `secrets-receiver` and `secrets-dashboard`** (`10004:<consumer>`, `2750`). On first start, and before it reports healthy, it **seeds** those two from `secrets-core`: the receiver gets `store-key`, `upload-token`, `server.pem`, `server-key.pem`; the dashboard gets `store-key`, `upload-token`, `sync-ca.cer`. It **propagates** again after a restore (7.3) and after a token or certificate rotation, by the same write path (`.tmp`, `fsync`, `rename`).
  - `receiver` and `dashboard` have `depends_on: {health-worker: {condition: service_healthy}}`, so they never start on unseeded volumes.
  - There is **no** copy of the core secrets into `secrets-health`: `health-worker` reads `secrets-core` directly.
- **Permissions.** Real Linux permissions apply inside the VM. Files are `0440` (core files `0440`, owner and group `10004`). Consumers have group read only; no consumer has group write on any secret volume.
  - PostgreSQL (70) reads its group-readable files directly through `POSTGRES_PASSWORD_FILE`, with no root copy step (L1). Qdrant's wrapper reads its key files as 1000.
- **Child processes are not a boundary (L2).** A job child runs as the same user in the same container as its worker, so it could read any file that worker mounts. Handing each child only the credential paths its spec names reduces accidents, not attacks. The security boundary is the container: what is mounted and which networks it joins.
- **Not used.** Compose `secrets:` file sources are not used. They are single-file bind mounts that must already exist on the host at `up` time, which breaks a first start.
- **Not shared.** The `volume.subpath` option is not used either, because a subpath must exist before mount and has open Compose issues. One volume per consumer avoids both.

| Secret | Generated by | Consumers |
|---|---|---|
| `postgres-admin-password` | init (or imported) | postgres, init |
| `migrator-password` (`phi_migrator`) | init or imported | init, health-worker |
| `app-password` (`phi_app`) | init or imported | dashboard, receiver, health-worker (for owner-data job slots only) |
| `research-migrator-password`, `research-job-password`, `research-ui-password` | init or imported | init and health-worker; research-worker; dashboard |
| `ops-*-password` (5 roles, 4.3) | init | one each |
| `qdrant-api-key`, `qdrant-read-key` | init or imported | qdrant; research-worker and init (write); dashboard (read) |
| `store-key` (32 bytes) — **core** | imported from `<profile>`, else init, into `secrets-core` | health-worker (direct); dashboard and receiver (seeded copies) |
| `backup-key` (32 bytes) — **core** | imported, else init, into `secrets-core` | health-worker, init (both direct) |
| `recovery-public-key.json` and `recovery-public-key.pending.json` (X25519 public key and fingerprint; not secret; the recovery key itself is never stored) | `health-worker`, into `recovery` (M7) | health-worker (sealing), init (presence check) |
| `upload-token` — **core** | imported, else init, into `secrets-core` | receiver; dashboard (shown on request, 3.1); seeded copies |
| `server.pem`, `server-key.pem`, `sync-ca.cer` — **core** | imported, else init for `PHI_RECEIVER_IP`, into `secrets-core` | receiver; dashboard (`sync-ca.cer` only); seeded copies |
| `drill-admin-password` | init | pg-drill, health-worker |
| OpenRouter `job`, `ask`, `lab`, `askme` keys | **owner, through the web** (5.3) | research-worker (job); dashboard (the rest) |

**Recovery (revision 2, security finding M8).**

A Docker Desktop reset destroys the secret volumes together with the databases. Two keys are involved, and only one of them is ever on disk:

| Key | Where | What it opens |
|---|---|---|
| `backup-key` (32 bytes) | `secrets-core` volume, on disk | The database dumps of a set. These hold the typed columns, which are in clear inside the database by ADR-015 D1 |
| **Recovery key** (32 random bytes, shown once as 52 base32 characters in groups of four) | **Kept by the owner.** Never written to a persistent disk, named volume on disk, log or database. It exists briefly in the tmpfs-backed one-shot volumes (`handoff`, `keyin`), which live in the Docker VM's memory; the VM can page memory to its swap file on the system drive, which disk encryption covers (rev. 4 correction, M-2) | The **key envelope** of every set |

How the envelope works:

**Issue (rev. 3, platform review M7a, M7c, M7d).**

1. The owner presses **Show recovery key**. This queues the `recovery.issue` job on `health-worker`.
2. `health-worker` generates the key and derives an X25519 key pair from it (HKDF-SHA256, purpose `phi recovery x25519 v1`).
3. It writes the **pending** public key to `recovery/recovery-public-key.pending.json`.
4. It writes the key itself, formatted as 13 groups of four base32 characters each followed by a check character, to `handoff/<file-id>.once` (mode 0440, group dashboard). Then it forgets the key.
5. On the owner's `POST` (same-origin check, L-7), the dashboard reads that file **once**, writes an acknowledgement row (below), and returns the key in a single `no-store` response. `health-worker` sees the acknowledgement and deletes the file. A file older than 10 minutes is deleted unread.
6. To confirm, the owner **retypes the whole key**. The check character of each group catches typos as they type. The dashboard writes the typed key to `keyin/<file-id>.once` and queues `recovery.confirm` naming the file ID. The key never passes through `phi_ops` rows, command params or logs (M7b).
7. `health-worker` reads that file, acknowledges it, derives the public key, and compares it with the pending one. The dashboard deletes the file on the acknowledgement.
8. **Only on a match does the pending key become active** (M7d). Until then the previous key, if any, stays active.

**One-shot channels (rev. 4, re-check M-2 and M-3).**

- `handoff` and `keyin` are **writer-owned tmpfs-backed local volumes** (2.4). The reader has group read only, so it can neither delete nor replace a file.
- **Acknowledgement.** The reader records consumption as a code row in `ops.oneshot_ack (channel, file_id, code, at)`: `channel` in `handoff_reveal`, `keyin_confirm`, `keyin_rotate`, `keyin_restore`; `code` in `consumed`, `refused_type`, `refused_owner`, `refused_size`, `refused_link`. RLS lets each reader insert only its own channels. The writer polls for it and deletes the file. No key material is in the row.
- **Safe open (both sides, and `init`'s writes to `config-ui`).** Every file is opened relative to a directory descriptor (`os.open(name, flags, dir_fd=…)`, that is `openat`), with `O_NOFOLLOW | O_NONBLOCK`, plus `O_CREAT | O_EXCL` when creating. After open, `fstat` must show `S_ISREG`, the expected owner UID and a size within the cap (1 KiB for key files, 1 MiB for configuration); otherwise the reader refuses with the matching code and does not read. Names are fixed patterns (`[0-9a-f]{32}.once`), never taken from a request.

The dashboard never holds `backup-key` for this flow.

**Rotation (rev. 4, re-check M-1).** When an active key exists, **Rotate recovery key** first requires the **current** recovery key, typed through `keyin/<file-id>.once` (`keyin_rotate`). `health-worker` derives its public key and compares it with the active one; a mismatch or a missing file refuses the rotation (`403` from the route when no current key was supplied, `409` when it does not match). Only then does the issue flow above run. When the new key becomes active, `/system` shows **"Recovery key replaced at <time>"** until the owner dismisses it, and a `job_log` row with code `recovery_key_replaced` is written.

**Seal.**

- Every backup set writes `keys-<UTC>.env.enc`, sealed to the **active** public key: an ephemeral X25519 key exchange, then HKDF, then AES-256-GCM with the set's manifest digest as associated data, using the existing `cryptography` package.
- It holds **exactly the six core secrets** (`store-key`, `backup-key`, `upload-token`, `server.pem`, `server-key.pem`, `sync-ca.cer`; rev. 4, H-1). `init` regenerates everything else after a restore.
- Each member is named by its **registry name** (`secrets_registry.py`), never a tar path. The signed manifest carries a **set ID** (L5).

**What each key can open (M7e, stated precisely).**

- **A backup set plus `backup-key` alone cannot open any sealed content:** not documents, Apple originals, Ask me turns or journal entries. `store-key` exists only inside the envelope, and only the recovery key opens it.
- **They do open the typed columns** in the dumps: values, dates, names and units, which are in clear inside the database by ADR-015 D1.
- This is acceptance item A-M8 (section 14).

The owner keeps one thing: the recovery key. With it and the backup folder, everything comes back: databases, store key, upload token and certificate. The iPad needs no re-pairing.

This replaces "keep copies of `store-key` and `backup-key` away from the backups" (LOCAL_STORAGE §6.1). Revision 1 used `backup-key` itself as the recovery key; revision 2 replaced that.

### 2.6 Hardening baseline

These apply to every service unless the table in 2.1 says otherwise. The rehearsal checks each one with `docker inspect` (section 14):

- `read_only: true`, with `tmpfs` for `/tmp:noexec,nosuid,nodev` and `/run/phi`;
- `cap_drop: [ALL]`;
- `security_opt: [no-new-privileges:true]`;
- `init: true` (tini), so the worker's signal handling to child jobs is reliable;
- `pids_limit: 256`, with `mem_limit` as in 2.1;
- `logging: {driver: local, options: {max-size: 10m, max-file: "3"}}`;
- `stop_grace_period: 90s` for the workers (time for a child job to stop cleanly) and 20 s for the others.

**PostgreSQL and `pg-drill`.** They run as `user: "70:70"` with no `cap_add` (L1). A `tmpfs` for `/var/run/postgresql` uses `uid=70,gid=70`, and the existing volume is already owned by 70. If rehearsal shows the image needs root, they fall back to today's `cap_add: [CHOWN, DAC_OVERRIDE, FOWNER, SETUID, SETGID]` and the result is recorded. The server flags from `compose.local-health.yaml`, including the M1 log settings, stay.

**Policy test (CONT-14).** A test parses the Compose files and fails if any service has:

- a mount of `/var/run/docker.sock`, `\\.\pipe\docker_engine`, or any host path outside 2.4;
- `privileged: true`, `network_mode: host`, `pid: host` or `ipc: host`;
- `devices`;
- `security_opt` containing `seccomp=unconfined` or `apparmor=unconfined`;
- `extra_hosts`;
- a missing key from the baseline above.

**Platform environment.** The update and start commands set `PHI_REV` and `PHI_CHECKOUT` (10.1).

### 2.7 Files and project

| File | Purpose |
|---|---|
| `compose.platform.yaml` | The project above, `name: personal-health-local` |
| `compose.platform.migrate.yaml` | Overlay for section 9. Adds the read-only legacy mounts to `init` and `health-worker`, defines `migration-scratch`, and sets `PHI_IMPORT_LEGACY=1` |
| `compose.platform.test.yaml` | Rehearsal overlay: synthetic data class, ephemeral host ports, a `platform.selftest` job, no LAN binding |
| `<platform-home>\platform.env` | Per-PC values that are not secret: `PHI_RECEIVER_IP`, `PHI_TZ`, `PHI_DATA_CLASS=real`, `PHI_BACKUP_ROOT`, optional `PHI_BACKUP_COPY_ROOT`, edge subnets. Template at `containers/platform/platform.env.example` |

**Adopted volumes.** Service names `postgres` and `qdrant` and the volume keys `pgdata`, `qdrant` and `qdrant-snapshots` stay, so the existing volumes `personal-health-local_pgdata` and the others are adopted unchanged.

**Hazard to remove at cutover.** The old `compose.local-health.yaml` uses the same project name. Running it, directly or through `health.cmd`, `scripts/local_storage.py start` or the `Personal Health Storage` task, would recreate `postgres` and `qdrant` with the old settings and orphan the new services. Section 9 disables that task, and CONT-20 retires `health.cmd` and `health_system.ps1` (decision C5).

## 3. Trust boundaries

### 3.1 Owner access to the dashboard

**Today.**

- `local_sync.response_headers` and `owner_request.owner_only` both require `request.client.host == "127.0.0.1"`.
- `TrustedHostMiddleware` allows `Host: 127.0.0.1`.
- `/v1/` requests need `Origin` absent or `http://127.0.0.1:3110` and `Sec-Fetch-Site` absent, `none` or `same-origin`.
- Writes need the exact Origin.

**Behind Docker Desktop port publishing, the peer is not 127.0.0.1.** Community reports agree that Docker Desktop on Windows does not preserve the client address: a bridge network shows the subnet gateway. Host networking does not help there, and the settings page lists host networking for Mac only. The loopback test would therefore refuse every request.

| Option | For | Against |
|---|---|---|
| **T1. Trust the publish boundary (chosen).** Publish on `127.0.0.1:3110` only. Inside, accept a peer only if it equals the edge network's gateway, read from `/proc/net/route` at start and overridable by `PHI_TRUSTED_PEERS` if the rehearsal measures otherwise. Keep the Host, Origin and Sec-Fetch-Site checks unchanged. | No owner action, no new secret. The browser-facing defences (DNS rebinding, cross-site writes) are unchanged. | Anything that can open `127.0.0.1:3110` on this PC is treated as the owner, as today. **Confirmed by the platform review's probe:** a container on any non-internal network reaches the published port through `host.docker.internal` or the raw `192.168.65.254`, and arrives as the same gateway peer as the owner's browser. Containers on internal networks cannot. Hence rev. 3 keeps every untrusted-input container internal (2.3) |
| T2. Add a login (owner token or cookie) | Closes the "any local program" class | New credential and recovery flow. **The owner declined it on 12 Dec 2026** ("no necessary login now, running on my computer only and do not need login/auth") |
| T3. Mutual TLS from the browser | Strong | Certificate install in the browser and an HTTPS change for 3110. Disproportionate |
| T4. Host networking | Would keep loopback | Not available or not effective on Docker Desktop for Windows |

**Decision T1.** `api.platform.trust` builds the peer rule once, and both places use it. `PHI_RUNTIME=container` turns it on; host mode keeps today's code path through the rollback window. Rules:

- `GET /healthz` is allowed from `127.0.0.1`, the container itself. It returns `{"ok": true}` and nothing else.
- Every other request needs a peer in the trusted set.
- The expected Origin port comes from `PHI_PUBLIC_PORT`, default 3110. Inside the container the dashboard also listens on 3110, so the Origin is unchanged. Rehearsals publish on another host port and set this variable.

**Residual risk RC1. The owner accepted it on 12 December 2026, by declining a login.**

- Any program, user session, WSL distribution or container on this PC that can reach `127.0.0.1:3110` can read and change records without a password. This is the ADR-012 class ("users and programs with access to this computer"), widened by one item: other containers.
- The Host, Origin and Sec-Fetch-Site checks are not a login. They stop browser-borne attacks only: DNS rebinding and cross-site writes.
- **Measured on this PC by the platform review:** any container on a non-internal network, from any Compose project, reaches the dashboard as the owner through `host.docker.internal` or `192.168.65.254`. An `extra_hosts` override does not stop the raw address.
- **Platform containers.** The platform's own untrusted-input containers (`research-worker`, `ocr`, `receiver`) are therefore internal-only. The three non-internal ones are:
  - the dashboard itself;
  - `egress-proxy`, which parses only a CONNECT line;
  - `receiver-relay`, which copies bytes.
- **Accepted remainder.** Other people's containers on non-internal networks, plus `mobile-api` if it is ever started, plus local programs. 3.4 holds the platform's containers to a hard gate.
- T2 remains available if the owner changes their mind, for example if they start running untrusted containers on this PC.

**Upload token.** In containers the owner can no longer open `upload-token` from a file.

- The iPad set-up panel gets a **Show upload token** button. It is a `POST` with a same-origin check, and the answer is `no-store`.
- It sits beside **Rotate token**, which runs a `health-worker` job, then restarts the receiver.
- This stays inside the accepted boundary: today the token file is readable by the same local programs.

### 3.2 The receiver on the LAN

**What stays the same for the iPad.** The URL, port, certificate, CA and token do not change. The iPad needs nothing new.

**Publishing through a relay (rev. 3, platform review M8; lead decision: adopt if rehearsal shows it works).**

- `receiver-relay` publishes `${PHI_RECEIVER_IP}:8743` on `edge-receiver` and copies TCP bytes to `receiver:8743` on the internal `relay-net`. It is TLS pass-through, so the receiver still terminates TLS.
- The relay is about 100 lines of asyncio in `phi-core`, with no secrets, no parsing and no outbound connections except to the receiver.
- The receiver is then internal-only, so a flaw in its upload parser cannot reach the dashboard as the owner (3.1).
- Docker Desktop's Windows listener is `com.docker.backend.exe`. Per Docker's networking page, firewall rules for container traffic apply to that process.
- **If rehearsal shows the relay does not work** (published ports, TLS, throughput at 8 MiB uploads, or the spool behaviour on a database outage), the receiver goes back on `edge-receiver` directly. The receiver-reaches-dashboard path is then recorded as a residual risk: it gains little, because the receiver already holds `phi_app`.

**TLS.** Uvicorn serves `server.pem` and `server-key.pem` from `secrets-receiver` (copied into a 0700 tmpfs home at start). The certificate's IP SAN is `PHI_RECEIVER_IP`. `init` refuses with `cert_ip_mismatch` if it differs, and the System page shows that reason.

**Checks.**

- Host: `TrustedHostMiddleware` keeps `[config["bind"]]`. Service host names are used only for outbound database and Qdrant settings, never for TrustedHost or Origin (L6).
- Token: the bearer-token check is unchanged.
- Peer: the in-app subnet check (`client.host in config["network"]`) cannot work behind Docker Desktop. In container mode the peer must equal the relay's static `relay-net` address, or, without the relay, the `edge-receiver` gateway.
- **Trusted-peer validation (L6), for the dashboard and the receiver.** `PHI_TRUSTED_PEERS` must be single addresses inside the configured edge or relay subnet. The gateway read from `/proc/net/route` must equal the configured subnet's first address. Either mismatch refuses start-up with `trusted_peer_invalid`.
- The subnet restriction moves to the Windows Firewall rule below.

**Firewall (owner, one administrator command at cutover; M4).**

```powershell
New-NetFirewallRule -DisplayName "Personal Health receiver (Docker)" -Direction Inbound -Action Allow `
  -Protocol TCP -LocalPort 8743 -LocalAddress <LAN IP> -RemoteAddress <profile network CIDR> `
  -Program "<path>\com.docker.backend.exe" -Profile Private
```

- `<profile network CIDR>` is the `network` value of the legacy `profile.json` (for example `192.168.1.0/24`), not `LocalSubnet`. CONT-14 confirms the program path on the PC.
- CONT-21 keeps the check that no broader Docker Desktop allow rule, created by an earlier Windows prompt, admits 8743 on Public or Domain profiles.
- The legacy python rule is kept for rollback, and **removed when the window closes** (CONT-22, owner action).

**Residual risk RC2.** The subnet check moves from the application to the firewall rule above. Two things would let a host that can route to the LAN IP reach the token-protected endpoint: a broader rule (the CONT-21 check looks for one), or a wrong CIDR. The token and TLS still apply.

**Address change or no network at start.** If the LAN address is absent when Docker Desktop starts the container, the bind can fail and the container stays exited. Docker retries a crashed container but not a failed port allocation. This is to be confirmed in rehearsal with an unassigned address. Today's task retries three times.

- Mitigations: the DHCP reservation already advised in HEALTH_AUTO_EXPORT.md, and a "Receiver not running" state on the System page with the fix.
- The fix is to restart Docker Desktop or run the start command (section 10). This is risk RC3.

### 3.3 Egress per container

| Container | Route out | Hosts it contacts | Control |
|---|---|---|---|
| dashboard | **only through `egress-proxy` listener 3129** (rev. 3, H1). Its edge network has a route, but `dns: [127.0.0.1]` stops name resolution and its clients set `HTTPS_PROXY` | `openrouter.ai` (Ask AI, chat, ADR-014, Ask me, its own price and ZDR refresh, `GET /api/v1/key`) | Proxy allowlist plus the existing allow-listed clients. Residual: code in the dashboard could still dial an IP literal over its edge route. The dashboard parses no untrusted files now (PDF tools moved to `ocr`) |
| research-worker | **only through `egress-proxy` listener 3128**. All its networks are internal | ADR-016 RD1 list; `huggingface.co` and `*.hf.co`; `openrouter.ai`; and, for the weekly update check only, `auth.docker.io`, `registry-1.docker.io`, `api.osv.dev` and `api.github.com`. The update requests carry repository constants and the image's package list, no personal data (I4: through the proxy) | Proxy allowlist, plus the existing egress module as the inner check |
| egress-proxy | yes, the only member of `egress-out` | the union of the two allowlists, port 443 | 3.4 |
| receiver-relay | yes (edge network), but it dials only `receiver` | none | `dns: [127.0.0.1]`; no code path to any other address |
| receiver, ocr, health-worker, init, postgres, qdrant, pg-drill | **none** (internal networks only) | none | Network has no gateway route |
| mobile-api (off by default) | yes (edge network) | none | Unchanged mobile code; residual risk if started (2.1) |

### 3.4 Egress proxy (always built, rev. 3, H1) and the hard rehearsal gate (H2)

**Lead decision H1: build it.** It is no longer a fallback; the review's probe already showed that non-internal containers reach the dashboard.

**`egress-proxy`.** A single-purpose asyncio HTTP CONNECT proxy from `phi-core`, about 200 lines, standard library only. User 10006, read-only, `cap_drop ALL`, 128 MB, no secrets, no volumes.

| Listener | Network | Allowlist |
|---|---|---|
| `:3128` | `proxy-research` | the ADR-016 hosts, `huggingface.co`, the `*.hf.co` CDN, `openrouter.ai`, `auth.docker.io`, `registry-1.docker.io`, `api.osv.dev`, `api.github.com` |
| `:3129` | `proxy-dashboard` | `openrouter.ai` only |

Rules:

- **Requests.** It accepts only `CONNECT <host>:443` with an exact host match, or a match of the one listed wildcard, against the listener's own allowlist. IP literals are refused.
- **Resolution (rev. 4, re-check M-4).** It resolves names itself with `getaddrinfo(…, family=AF_INET)` only; IPv6 is off on every network (2.3), so no AAAA answer is used. Every candidate is parsed with `ipaddress`; an IPv6 form is normalised through `ipv4_mapped` first, so `::ffff:127.0.0.1` is checked as `127.0.0.1`. An address is allowed only if it **`is_global`** and is not in the explicit Docker Desktop list: `192.168.65.0/24`, the host-gateway address read at start, the address `host.docker.internal` resolves to, and the optional `PHI_DOCKER_SUBNET` (for a Docker Desktop configured on a non-default range). `is_global` already excludes RFC 1918, loopback, link-local, CGNAT (`100.64.0.0/10`) and the other special ranges; the explicit list does not rely on it alone, because the `ipaddress` special-range tables changed between Python patch releases. It connects to the address it checked, so rebinding does not apply.
- **No TLS inspection.** It does not inspect or terminate TLS. Idle tunnels close after 5 minutes.
- **Logs.** Listener, host, decision code and byte counts only.
- **Clients.** They set `HTTPS_PROXY=http://egress-proxy:<port>`. The existing allow-listed egress modules stay as the inner check.

**Hard gate (H2, CONT-16; gates CONT-21, ASKME-15 and EXAMS-16, not the build).** Each probe runs with Python sockets from inside the container on its real networks (`docker compose exec`).

| From | Must fail | Must succeed |
|---|---|---|
| `research-worker` | `192.168.65.254:<dash>`, `host.docker.internal:<dash>`, the edge gateway on `<dash>`, `<LAN IP>:8743`, `<LAN IP>:<dash>`, and an arbitrary internet IP on 443 (direct) | an allow-listed host through the proxy (fake upstream in rehearsal, or a keyless public endpoint with owner consent) |
| `research-worker` through the proxy | `CONNECT host.docker.internal:443`, `CONNECT 192.168.65.254:443`, `CONNECT [::ffff:127.0.0.1]:443` (rev. 4), `CONNECT <LAN IP>:443`, a non-allowlisted host, port 80 | — |
| `ocr`, `receiver` | the same direct set | — |
| `receiver-relay` | the dashboard paths (it has a route, so a failure here is recorded as residual and the relay code is re-reviewed) | `receiver:8743` |
| `mobile-api` (if started) | recorded only | — |

A `200` or any data on a "must fail" path fails the gate. The evidence (container, path, result) goes into STATUS.md.

## 4. Worker platform

### 4.1 Roles of the two workers

| | `research-worker` | `health-worker` |
|---|---|---|
| Data | `phi_research`, Qdrant (write key), public files in `research-home` | `phi_local`, `phi_research` (backup and prune as its migrator), `phi_ops` |
| Never has | `phi_local` credentials, `store-key`, `backup-key` | an internet route, the OpenRouter job key |
| Core jobs | `research.daily`, `research.resummarise`, `research.verify`, `research.model_fetch`, `research.prices`, `research.model_parity`, `nutrition.food_library_build`, `qdrant.snapshot`, `platform.update_check` (weekly, section 10) | `backup.scheduled`, `backup.manual`, `backup.restore_drill`, `backup.offsite_copy`, `receiver.rotate_token`, `receiver.renew_certificate`, `recovery.issue`, `recovery.confirm`, `backup.rotate_key`, `restore.into_empty`, and the exec-only (`web_allowed=false`) `migration.legacy_backup`, `migration.sqlite_import`, `migration.verify` |
| Slots for ADR-022 and ADR-023 | public-literature jobs, for example `research.intervals` (ADR-023) | owner-data jobs, for example `askme.reindex` |

Both run `python -m api.platform.worker --role research|health` from the same `phi-core` image, so only the mounted secrets differ.

**Child processes.** The worker runs each job as a child process in its own process group, never in-process. Per L2, this is hygiene, not a security boundary (2.5). It gives:

- cancel is a signal to the group, which reuses the existing `KeyboardInterrupt` → "interrupted" path in `scripts/research_daily.py`;
- memory, such as the e5-large model, is freed after each run;
- a crashing job cannot take the scheduler down;
- the child receives only the credential file paths its job spec names. For example, an `askme.*` job on `health-worker` receives `app-password`, never `migrator-password`.

### 4.2 Data model: database `phi_ops`, schema `ops`

`phi_ops` is a separate database, so the research worker can be given control-table access without any right on `phi_local`. Migrations live in `src/api/platform/migrations/` and are applied by the existing runner with `--schema ops` (class `ops`). The database has its own identity row (`data_class` `real` or `test`).

**No column holds free text from data.** Every text column is a code matched by a CHECK pattern, or a fixed enum.

```sql
-- illustrative; CONT-02 writes the real files
CREATE TABLE ops.job_kind (            -- upserted from the code registry by init on every start
  kind text PRIMARY KEY CHECK (kind ~ '^[a-z][a-z0-9_]{1,23}\.[a-z][a-z0-9_]{1,39}$'),
  worker text NOT NULL CHECK (worker IN ('research','health')),
  schedulable boolean NOT NULL, max_minutes int NOT NULL CHECK (max_minutes BETWEEN 1 AND 1440),
  params_schema jsonb NOT NULL,        -- allowlist: {name: {type: int|enum, min, max, values}}
  exclusive_group text NOT NULL);      -- kinds in one group never run at the same time
CREATE TABLE ops.job_schedule (
  kind text PRIMARY KEY REFERENCES ops.job_kind,
  enabled boolean NOT NULL, local_time time NOT NULL, weekdays smallint NOT NULL DEFAULT 127,
  catch_up_hours smallint NOT NULL DEFAULT 20, paused boolean NOT NULL DEFAULT false,
  revision int NOT NULL, updated_at timestamptz NOT NULL);
CREATE TABLE ops.job_command (
  id bigserial PRIMARY KEY, kind text NOT NULL REFERENCES ops.job_kind,
  action text NOT NULL CHECK (action IN ('run_now','pause','resume','cancel')),
  params jsonb NOT NULL DEFAULT '{}', requested_at timestamptz NOT NULL DEFAULT now(),
  source text NOT NULL CHECK (source IN ('web','init','worker','exec')),
  claimed_at timestamptz, claimed_by uuid,
  outcome text CHECK (outcome IN ('accepted','rejected','superseded')),
  outcome_code text CHECK (outcome_code ~ '^[a-z0-9_]{1,40}$'));
CREATE TABLE ops.job_run (
  id bigserial PRIMARY KEY, kind text NOT NULL REFERENCES ops.job_kind,
  trigger text NOT NULL CHECK (trigger IN ('schedule','catch_up','retry','run_now','init')),
  command_id bigint REFERENCES ops.job_command, scheduled_for timestamptz,
  state text NOT NULL CHECK (state IN ('starting','running','cancelling','succeeded','partial',
        'cancelled','failed_config','unavailable','skipped_locked','failed_internal','interrupted')),
  started_at timestamptz NOT NULL, heartbeat_at timestamptz NOT NULL, finished_at timestamptz,
  exit_code smallint, error_codes text[] NOT NULL DEFAULT '{}',   -- each ~ '^[a-z0-9][a-z0-9_.:-]{0,63}$'
  progress jsonb NOT NULL DEFAULT '{}',                           -- 4.6
  worker_instance uuid NOT NULL, image_revision text NOT NULL CHECK (image_revision ~ '^[0-9a-f]{7,40}$'));
CREATE TABLE ops.job_log (
  run_id bigint NOT NULL REFERENCES ops.job_run ON DELETE CASCADE, seq int NOT NULL,
  at timestamptz NOT NULL, level text NOT NULL CHECK (level IN ('info','warn','error')),
  code text NOT NULL CHECK (code ~ '^[a-z][a-z0-9_.]{0,63}$'), counts jsonb NOT NULL DEFAULT '{}',
  PRIMARY KEY (run_id, seq));
CREATE TABLE ops.service_heartbeat (
  service text PRIMARY KEY CHECK (service IN ('dashboard','receiver','research-worker','health-worker','init')),
  instance_id uuid NOT NULL, started_at timestamptz NOT NULL, heartbeat_at timestamptz NOT NULL,
  image_revision text NOT NULL, state text NOT NULL CHECK (state IN ('starting','ok','degraded')),
  reason_codes text[] NOT NULL DEFAULT '{}', counters jsonb NOT NULL DEFAULT '{}');
CREATE TABLE ops.service_command (
  id bigserial PRIMARY KEY, service text NOT NULL,
  action text NOT NULL CHECK (action IN ('restart','pause_uploads','resume_uploads')),
  requested_at timestamptz NOT NULL DEFAULT now(), claimed_at timestamptz, outcome text);
CREATE TABLE ops.secret_status (       -- names and dates only; never a value, prefix or hash
  name text PRIMARY KEY CHECK (name ~ '^[a-z0-9-]{3,48}$'), set_at timestamptz,
  verified_at timestamptz, verify_code text, limit_remaining_usd numeric(10,4));
CREATE TABLE ops.setup_step (
  step text PRIMARY KEY, state text NOT NULL CHECK (state IN ('todo','done','skipped','failed')),
  at timestamptz, code text);
CREATE TABLE ops.update_finding (      -- section 10; replaced as a whole by each update check
  component text NOT NULL CHECK (component ~ '^[a-z0-9][a-z0-9_.:+/-]{0,95}$'),  -- e.g. base:python, pypi:cryptography, debian:tesseract-ocr, qdrant
  kind text NOT NULL CHECK (kind IN ('digest','advisory','release')),
  current text NOT NULL CHECK (current ~ '^[A-Za-z0-9_.:+~-]{1,80}$'),
  available text CHECK (available ~ '^[A-Za-z0-9_.:+~-]{1,80}$'),
  advisory_ids text[] NOT NULL DEFAULT '{}',   -- each ~ '^[A-Z]+-[A-Za-z0-9-]{3,40}$' (OSV, CVE, GHSA, DSA)
  severity text CHECK (severity IN ('critical','high','medium','low','unknown')),
  checked_at timestamptz NOT NULL, PRIMARY KEY (component, kind));
CREATE TABLE ops.migration_step (      -- section 9; one row per store and phase
  store text NOT NULL, phase text NOT NULL, state text NOT NULL, counts jsonb NOT NULL DEFAULT '{}',
  digest_matches int, digest_total int, at timestamptz NOT NULL, PRIMARY KEY (store, phase));
```

**Revision 3 constraints (platform review M6; CONT-02 schema and CONT-04 worker).** These take precedence over the sketch above.

| Item | Rule |
|---|---|
| CHECK patterns | Every text column is a code or an enum with a CHECK:<br>• `service_command.service`: the service enum; `service_command.outcome`: `accepted`, `rejected`, `expired` or `superseded`;<br>• `setup_step.step`: `^[a-z][a-z0-9_]{1,39}$`; `setup_step.code`: `^[a-z0-9_]{1,40}$`;<br>• `migration_step.store`: enum of the six stores and `secrets`; `migration_step.phase`: `a` to `f`; `migration_step.state`: `pending`, `running`, `done`, `failed` or `skipped`;<br>• `secret_status.verify_code`: `^[a-z0-9_]{1,40}$`;<br>• `service_heartbeat.image_revision`: `^[0-9a-f]{7,40}$` |
| JSONB trigger | One trigger function checks `job_run.progress`, `job_log.counts`, `service_heartbeat.counters`, `job_command.params` and `migration_step.counts`. Rules: keys only from the per-kind or per-service allowlist (held in `job_kind.params_schema` and a `counter_keys` column, seeded by `init`); integer values in `[0, 2^53)`; one exception, `progress.phase`, a code; nesting depth of 2 at most; at most 64 keys and 4 KiB serialised |
| Who may write a command | RLS `WITH CHECK (source = 'web')` for `phi_ops_dashboard`, so the dashboard cannot forge `exec`, `init` or `worker` commands. `job_kind.web_allowed boolean`, checked by an RLS policy on insert. `migration.*` has `web_allowed = false` and is accepted only with `source = 'exec'`, inserted by `python -m api.platform.cli` run through `docker compose exec health-worker` |
| Re-validation | Workers re-validate `params` against the **in-code** `JobSpec.params_schema` before building argv, and never trust the database copy. `restore.into_empty` re-checks in `health-worker` that every `phi_local` data table is empty before step 3 of 7.3 |
| Expiry | A command not claimed within 10 minutes is marked `expired` and never runs |
| Claim and restart safety | A service claims a `restart` command and commits the claim **before** it exits. On start, every service ignores, and marks `superseded`, any `service_command` requested before its own `started_at`. This prevents restart loops |
| Rate limits | The dashboard routes allow at most 1 service command per service per 60 s and 10 job commands per minute. A `BEFORE INSERT` trigger on `service_command` repeats the per-service limit in the database |

**Retention.** `job_log` and `job_command` are kept for 30 days and `job_run` for 2 years, in line with `fetch_run`. A run keeps at most 2,000 log lines, and further lines are counted as `log.dropped`.

**Backups.** `phi_ops` is included in every backup set. It holds no personal data.

### 4.3 Database roles

| Database | Role | Used by | Rights |
|---|---|---|---|
| `phi_local` | `postgres` | `init` only | Superuser. Creates databases and roles, and resets role passwords from the secret files |
| | `phi_migrator` | `init` (migrations), `health-worker` (backup, import, reset) | Unchanged (LOCAL_STORAGE §1.2) |
| | `phi_app` | dashboard, receiver, `health-worker` owner-data slots | Unchanged |
| `phi_research` | `phi_research_migrator`, `phi_research_job`, `phi_research_ui` | init and health-worker; research-worker; dashboard | Unchanged (ADR-016 decision 10) |
| `phi_ops` | `phi_ops_migrator` | init, health-worker (backup) | Owner |
| | `phi_ops_dashboard` | dashboard | SELECT on all tables. INSERT into `job_command`, `service_command`, `secret_status` and `setup_step`. UPDATE on `job_schedule` and `setup_step`. Its own heartbeat row |
| | `phi_ops_research` | research-worker | Row-level security limits it to `job_kind.worker = 'research'` rows of `job_command` (claim columns only), `job_run` and `job_log`, plus its own heartbeat |
| | `phi_ops_health` | health-worker | The same, for `worker = 'health'`, plus `migration_step`, `secret_status` and the receiver's `service_command` rows |
| | `phi_ops_receiver` | receiver | Its own heartbeat. SELECT and claim on its `service_command` rows |

**Separation checks.** No `phi_ops_*` role can connect to `phi_local` or `phi_research`, and no other role can connect to `phi_ops`. `init` checks every direction with `has_database_privilege` and refuses on a gap. This extends the check `research_storage init` already runs.

### 4.4 Scheduler

- **Time zone.** Local time is `PHI_TZ`, an IANA name in `platform.env`, read through `zoneinfo`. The System page shows it.
  - Containers run in UTC. `PHI_TZ` is used only by the scheduler to place slots, and is never the process time zone.
  - Application "today" logic keeps taking the browser's `timezone` parameter (PANEL_EXAM_PLANNING CP7).
- **Defaults.** `research.daily` at 14:30 (RESEARCH_LAYER §3.1). `backup.scheduled` at 13:00 (the ADR-015 backup task time). `backup.restore_drill` quarterly, on the first Sunday at 13:30. `backup.offsite_copy` weekly on Sunday, if `PHI_BACKUP_COPY_ROOT` is set. `qdrant.snapshot` weekly. `platform.update_check` weekly, on Monday at 15:30.
- **StartWhenAvailable.** Every 60 s, and at worker start, the worker finds the newest slot at or before now.
  - It starts a `catch_up` run when no run of that kind started at or after the slot, and the slot is younger than `catch_up_hours` (20 by default).
  - A missed day older than that is skipped and logged as `schedule.missed`.
  - DST: a slot that does not exist on a spring-forward day runs at the first valid minute after it. A slot that occurs twice runs once.
- **Network and lock retries.** When the latest run of a slot (a scheduled, catch-up or retry run) ended `unavailable` (exit 4, without `locked`), the slot is retried 30 minutes after that run finished. It is retried at most 3 times, and only within 24 hours of the slot. No retry starts while a run of the kind is active, or once another run of the kind started after the failed one. Other end states, including `failed_config` and `skipped_locked`, are not retried. Runs started on command (`run_now`) have no slot and are not retried. As built in `scheduler.py` (`RETRY_AFTER`, `MAX_RETRIES`, `RETRY_WINDOW`). This is the analogue of `RunOnlyIfNetworkAvailable` plus the task's retries.
- **Pause.** `pause` sets `job_schedule.paused`. No scheduled or catch-up run starts, and slots missed while paused are not caught up. `run_now` still works, and a running run continues unless cancelled. `resume` clears it, and the next slot applies.
- **Exclusive groups.** `research.daily`, `research.resummarise`, `research.model_parity` and ADR-023's interval job (proposed name `research.intervals`; see 4.9) share the group `research.index`. `backup.*`, `migration.*` and `restore.*` share `storage`.
  - A command for a busy group is `rejected` with `outcome_code = 'busy'`, except `run_now` of a scheduled kind, which queues one run.
  - The research job's own PostgreSQL advisory lock stays as the second line. Exit 4 with `locked` becomes `skipped_locked`.
- **One active instance per role.** At start, each worker takes `pg_try_advisory_lock` on a key per role in `phi_ops`. A second instance waits and does not schedule.

### 4.5 Commands, states and exit codes

```
command row (web) ──claim (SELECT … FOR UPDATE SKIP LOCKED, every 2 s)──► accepted | rejected(code) | superseded
run: starting → running ──exit──► succeeded | partial | failed_config | unavailable | skipped_locked | failed_internal
              └─ cancel / timeout ─► cancelling ─► cancelled | partial(timed_out)
worker start finds own stale runs (heartbeat > 120 s) ─► interrupted
```

| Child result | Condition | Stored state |
|---|---|---|
| exit 0 | — | `succeeded` |
| exit 2 | a cancel was requested | `cancelled` |
| exit 2 | `max_minutes` reached (SIGINT sent) | `partial`, with `timed_out` added to `error_codes` |
| exit 2 | otherwise | `partial` |
| exit 3 | — | `failed_config` (no automatic retry) |
| exit 4 | `error_codes` contain `locked` | `skipped_locked` |
| exit 4 | otherwise | `unavailable` (retry policy in 4.4) |
| killed by signal | a cancel was requested | `cancelled` |
| any other | — | `failed_internal` |

**Cancel.** SIGINT to the child's process group. After 60 s, SIGTERM. After 30 s more, SIGKILL. The research job treats SIGINT as "interrupted", so its cursors do not move for unfinished pairs. That keeps the existing exit-code meaning.

**Alerts.** Three consecutive non-zero outcomes of a scheduled kind raise a warning on the System page (RESEARCH_LAYER §3.6).

### 4.6 Progress and logs: counts only, by construction

A child reports through `api.platform.progress.Reporter`. The reporter is given `PHI_OPS_RUN_ID` and the role's credential file, and writes:

- **`progress`.** `{"phase": <code>, "step": int, "steps": int, "counts": {<key>: int}}`.
  - Keys must be in the job kind's allowlist, for example for `research.daily`: `requests`, `fetched`, `new_items`, `changed_items`, `retracted`, `chunks_indexed`, `summaries_written`, `summaries_rejected`, `sources_ok`, `sources_failed`, `spend_microusd`.
  - Values are integers.
  - It is written at most once every 2 s.
- **`job_log`.** A code plus integer counts, for example `source.done {source_pubmed: 1, items: 42}`.

**What the reporter rejects.** Anything else: strings other than codes, floats, nested objects and unknown keys. A database trigger repeats the check, so a defect cannot store a title, a name or text. Error codes use the job's existing code vocabulary, for example `storage-error:operationalerror`.

**Child output.** The child's stdout JSON (the existing `research_daily` report) is parsed for the exit-code mapping and its counts, then discarded. Stderr is discarded, as M1 already requires for `pg_dump`.

**Job changes needed.** `research.job.Deps` gains an optional `progress` callback. Without it, the job behaves as today. CONT-08 adds this one hook.

### 4.7 Heartbeats and service commands

- **Heartbeats.** Every Python service upserts `ops.service_heartbeat` every 15 s. It carries state, reason codes and counters:
  - receiver: spool depth, quarantine count, and uploads accepted and refused in the last 24 h;
  - dashboard: pool state, schema state, and Ask AI and chat switches;
  - workers: running run ID, queue length, and disk figures (4.8).

  A heartbeat older than 60 s shows as **stale**.
- **PostgreSQL and Qdrant.** There is no heartbeat for these. The dashboard reports PostgreSQL from its own pool, and Qdrant from `GET /readyz` on the `vector` network.
- **Restart from the web.** A service that claims `restart` finishes in-flight requests, which takes up to 20 s. The receiver first drains its spool to disk. The service then exits with code 0, and `unless-stopped` restarts it.
- **Uploads paused.** `pause_uploads` makes the receiver answer `503` with `Retry-After: 300` without parsing. Its state is shown.
- **Not available from the web.** PostgreSQL, Qdrant and `pg-drill` cannot be restarted from the web, because they have no agent.

### 4.8 Disk, backup and revision figures

| Figure | Measured by |
|---|---|
| `phi_local`, `phi_research`, `phi_ops` sizes (`pg_database_size`, as each migrator) | health-worker, hourly |
| Docker disk free (`statvfs` on a named volume) | health-worker |
| Backup folder bytes, file count, newest set age, last drill outcome, and free space on the host drive (`statvfs` on the bind mount) | health-worker, after each backup and hourly |
| Qdrant points and on-disk size per collection, `models/` bytes, model hash state | research-worker, hourly |
| Image revision per service, and whether they agree | every heartbeat |
| Receiver certificate expiry | receiver heartbeat. Warning at 30 days |

### 4.9 Contract for ADR-022 (Ask me) and ADR-023 (panel exam planning)

Background work of other designs plugs in through this contract. Nothing else in the platform changes.

| Item | Contract |
|---|---|
| Job spec | A module `src/api/<feature>/jobspec.py` exports `JOBS: tuple[JobSpec, ...]`. A `JobSpec` has: `kind` (`<feature>.<name>`); `worker` (`research` or `health`); `argv` (module and fixed arguments; parameters come only from the validated `params_schema`); `max_minutes`; `exclusive_group`; `schedule` (default or `None`); `progress_keys`; `secrets` (names from 2.5 that the child receives); `db_roles`. The module name is added on one line to `src/api/platform/job_modules.py`. Feature tasks add their line in sequence, as the lead orders them |
| Which worker | Public data only, with egress: `research`. Any read of `phi_local` or `store-key`: `health`, with **no internet**. A `health` job that must call OpenRouter (for example a consented Ask me step) needs its design to justify an egress network for `health-worker`. That is an amendment to this ADR, not a default |
| Roles | `health` jobs use `phi_app`, or a narrower role their migration creates and `init` provisions. They never use `phi_migrator`. `research` jobs use `phi_research_job` |
| Secrets | Owner-entered keys use names `[a-z0-9-]{3,48}`, registered in `src/api/platform/secrets_registry.py` with their consumer service. They are written through the 5.3 API into `keys-dashboard` or `keys-research-job`. A new consumer volume needs a CONT amendment |
| Models | The `research-home` volume's `models/` is mounted read-only into the dashboard. A `health` job that needs e5-large (for example `askme.reindex`) gets the same read-only mount and a memory limit of at least 3 GB. ADR-022 says the index is built in the dashboard process; the slot exists if they choose a job instead |
| Dashboard code | Routes live in the dashboard container as today, mounted in `local_sync.create_app` |
| Progress | Counts only, as in 4.6. No free text |
| Spend | Every OpenRouter call by a slot is recorded in the existing spend ledger with its feature name, and shown in the `/system` spend section. **Ask me has no cap** (owner, 12 Dec 2026: "no limit"). The spend view shows its daily and monthly totals with no cap line, and the platform enforces no Ask me limit. How that interacts with ADR-022's shared question group is for ASK_ME to settle. The OpenRouter key-side limit, if the owner sets one, still applies at the provider |
| Notes to ADR-023 (PANEL_EXAM_PLANNING §10) | CP1: kinds follow `<feature>.<name>`, so `research-intervals` becomes `research.intervals`, on `research-worker`, with its `params_schema` `{mode: enum(backfill, reextract, dry_run), limit: int 1..100000}`. CP2: progress values are integers, so `spend_usd` is reported as `spend_microusd`. Cancel arrives as SIGINT to the child: the job finishes and records the in-flight request, then exits 2. CP3: met by the `research.index` group plus the advisory lock. CP4: met, because `research-worker` has no owner-data credentials; the per-kind egress limit to `openrouter.ai` is enforced by the job's allowlist in code. CP5 and CP6: met (2.5, 5.1). CP7: met (4.4). CP8: met (4.6) |

**Migration numbers (as assigned by the lead).** Health: `0012_exam_plan` (ADR-023), then `0013_askme` (ADR-022). Research: `0007_exam_intervals`, then `0008_askme`. Ops: `src/api/platform/migrations/`, in their own sequence. `init` applies each schema's pending files in number order (5.1 step 5).

### 4.10 Sharing latch, spend safeguards and key status (revision 2)

| Item | Design |
|---|---|
| Sharing latch (M2(a)) | The one-way **Stop all sharing now** latch lives in a `phi_local` row, not in a config file. The table is defined in ASK_ME's `0013_askme`; the platform depends only on the contract.<br>• The dashboard reads `health.sharing_state` on **every** owner-data request, with no cache, and fails closed when it cannot read it (N3). A restore that sets it to stopped therefore takes effect without a dashboard restart.<br>• `init` never writes it, so a restart or update cannot clear it.<br>• Every restore sets it to stopped (7.3 step 4.8).<br>• No web route clears it except **Resume sharing** on Ask me or `/system`, behind a confirmation dialog. That route writes a share-log row (category `consent`, no content).<br>• `/system` shows the latch state.<br>• **Stop all sharing now** sets the in-memory latch before it opens the store, then saves the stop. A stop that cannot be saved is `503 stop_not_saved` and holds in memory until the dashboard restarts (section 6).<br>• The acceptance test stops sharing, restarts the dashboard by service command, and finds sharing still stopped |
| Owner-data switch (M2(b)) | The web may turn Ask me's owner-data switch on, only through the confirmation dialog with the consent text, logged as above. This follows from the owner's "everything from the web". It is a deliberate departure from the reviewer, recorded by the lead |
| Velocity bound and spend alert (M1) | Not a spend cap (Ask me has none). **1 send start per 5 s and 60 sends per rolling hour**, plus a non-blocking alert above **$2 in the last hour**. Both live in **one place, the `askme_setting` table in `phi_local`** (N5; defined in ASK_ME's `0013_askme`), not in any config file. They are enforced in the dashboard process (single process, 2.3), and are shown and editable on `/system` beside the spend section and on Ask me |
| Key status (M1, M2(c), L5) | `GET https://openrouter.ai/api/v1/key` is called at most once per key every 5 minutes, cached in the dashboard process, and refreshed on a key write. `/system` and Ask me show each key's `set_at`, remaining credit, or **"your key has no limit"** when `limit` is null. A **key changed** banner appears when `set_at` differs from what the page last showed. The key value is never shown. **As built:** the key's OpenRouter label is never read or shown, because it can hold a fragment of the key (`secrets_api.py`). The `label` field is always `null`, so the page shows no label and the banner depends on `set_at` alone |
| Key files and precedence (M1) | `openrouter-askme-key` if present, else the shared `openrouter-ask-key`. A file that is present but unreadable means refuse. The job uses `openrouter-job-key` only. No environment or `.env` fallback in container mode |
| `.env` lab key (M1, rev. 3 L7) | The wizard's paste is the supported path. If the key is copied once from the checkout `.env` during cutover, with the owner's authorisation, it goes **only through stdin** into a CLI in the container: `docker compose exec -T dashboard python -m api.platform.cli secret set openrouter-lab-key`, with the value piped from the file by a PowerShell line the owner runs. The CLI reads exactly one line from stdin, applies the 5.3 validation and write path, and prints only a result code. No argv, no echo, no log, no intermediate file, and **never through an agent's context**: no agent reads, pipes or sees the value. The CLI then calls `GET /api/v1/key` and prints its result code (`verified`, `unauthorised`, `unreachable`). The page recommends that the owner sets a key-side credit limit at OpenRouter |

### 4.11 What each container trusts from the others (rev. 3, M1 and M2)

| Item | Rule |
|---|---|
| Prices and ZDR list (M1) | The dashboard keeps its **own** price and ZDR table. It refreshes it daily, and on a key change, from OpenRouter's keyless `models` and `endpoints/zdr` APIs over its own proxied egress. It never reads the `research-worker`-written `ai/model-prices.json`. The worker keeps its own file for its jobs (CONT-08) |
| Model files (M1) | `research-home/models` is written by `research-worker`, so the dashboard does not trust it. On every load, the dashboard verifies each model file's size and SHA-256 against the pins compiled into the code (`scripts/research_model.py`), and refuses local search with `model_hash_mismatch` on any difference. The worker cannot change the pins |
| Connection settings (M2) | In container mode the database host (`postgres`), port (5432) and Qdrant URL (`http://qdrant:6333`) are **constants in code**, not read from files. `config-system` is written only by `init` and holds names and paths, not hosts |
| Database authentication (M2) | Every libpq connection, from every service and job, sets `require_auth=scram-sha-256`. The existing L4 check of `instance_id` and `key_check` on new connections stays |
| UI configuration (M2) | `config-ui` is the only volume the dashboard writes configuration to. A tampered `research.json` there can change caps and switches, which the dashboard owns anyway, but never hosts, roles or paths |

## 5. Set-up: automatic and owner steps

### 5.1 `init`, on every `up`

`init` runs `python -m api.platform.init`. It is idempotent and exits 0 when everything is in place, 3 on a refusal, and 4 when PostgreSQL or Qdrant are not reachable within 5 minutes. `dashboard`, `receiver` and both workers have `depends_on: {init: {condition: service_completed_successfully}}`.

Docker Desktop's own restart at sign-in ignores `depends_on`. That is fine, because secrets and schema already exist then, and the applications keep their "starting" and spool behaviour (LOCAL_STORAGE §1.4).

1. **Secrets.** Create any missing regenerable secret in its consumer volume, and any missing core secret in `secrets-core` (2.5; never in `secrets-receiver` or `secrets-dashboard`, which `health-worker` seeds). With `PHI_IMPORT_LEGACY=1`, import from the read-only legacy mounts instead. The import refuses with `legacy_conflict` if a secret already in the volume differs from the legacy one, so an import never replaces a key silently.
2. **TLS.** If none exists, issue the CA and receiver certificate for `PHI_RECEIVER_IP` with the existing `create_profile` certificate code. Check the SAN of an existing certificate.
3. **Configuration.** Write `config-system/storage.json`, `research-storage.json` and `profile.json`. `init` validates these on every run and rewrites them when they differ from what it computes (M2). Write `config-ui/research.json` (defaults, AI caps from ADR-016) and `research-ui.json` (Ask AI, chat and Ask me off) only when missing; existing files there are validated, never overwritten. Because the dashboard can write `config-ui`, every `init` open there uses the 2.5 safe-open rules (`dir_fd`, `O_NOFOLLOW`, `O_NONBLOCK`, `O_CREAT|O_EXCL` temporary file then `rename`, `fstat` regular file and size cap) (rev. 4, M-3).
   - Validate the host backup paths (M3, 2.4) and refuse with `backup_root_refused`.
   - The trusted-peer checks of 3.2 (L6) run in the dashboard and receiver themselves, at start.
4. **Databases and roles.**
   - Connect as `postgres`.
   - Ensure databases `phi_local`, `phi_research` and `phi_ops`, and every role in 4.3. Reset role passwords to the secret files, as `research_storage init` does today, with SCRAM verifiers computed in Python.
   - Run the separation checks.
5. **Pre-update backup and migrations.**
   - **Pre-update backup.** If the image revision differs from the last revision recorded in `ops.service_heartbeat('init')`, take a full encrypted backup set of kind `pre-update` (7.1) before any other step that writes. It is skipped only when a complete set is less than 60 minutes old. This runs whether or not a migration is pending, because a new image can also change Qdrant's on-disk format or the application's write behaviour.
   - For each schema (`health`, `research`, `ops`), run `migrate status`.
   - If any file is pending and the database holds data, take a `pre-migration` backup of that database, unless the pre-update set was taken in this run. Then apply.
   - On a database without an identity row, use `--initialize-class ${PHI_DATA_CLASS}`.
   - If a pending migration changes tables, queue a restore drill (LOCAL_STORAGE §6.2).
6. **Qdrant.** Check `/readyz`, the version (at least 1.20.3, RT13), that no collection is outside the `public_` prefix, and the alias state. `init` does not create collections; the indexer does.
7. **Job catalogue.** Upsert `ops.job_kind` from the registry and insert default schedules where missing. If `models/` lacks a verified e5-large, queue `research.model_fetch`.
8. **Set-up steps.** Update `ops.setup_step` and write the `init` heartbeat with the revision.

### 5.2 Owner steps on `/system` (set-up wizard)

| Step | What the owner does | Done when |
|---|---|---|
| 1. Check storage | Reads the `init` results. Ticks "BitLocker or Device Encryption is on for the system drive" (a container cannot check it; ADR-015 D1) | Ticked |
| 2. Recovery key | Presses **Show recovery key** once. `health-worker` generates the key, stores only the pending public key, and leaves the key in the one-shot hand-off file; the dashboard reads it once, acknowledges it (`health-worker` then deletes it) and returns it in one `no-store` response to a same-origin `POST` (2.5, M7a, L-7). The owner writes it down, then **retypes the whole key**; each group's check character flags a typo in that group as it is typed (M7c). The typed key goes to a one-shot `keyin` file, never to `phi_ops` (M7b). Only when `health-worker` derives the same public key does the pending key become active (M7d). The key exists nowhere on the PC afterwards, so it cannot be shown again; a new key needs **Rotate recovery key** (7.4). Until this step is done, backups still run without an envelope. The page warns: "Backups made before you saved a recovery key cannot be restored after a Docker reset." | Confirmed |
| 3. Receiver | Sees the upload URL, downloads `sync-ca.cer`, and shows or rotates the token (3.1) | Optional |
| 4. OpenRouter keys | Pastes the job key and the Ask key, and optionally the lab cross-check key, which was previously in the checkout `.env`. Write-only (5.3). Each is verified with OpenRouter's free `GET /api/v1/key`, and the limit and remaining credit are shown. The page reminds the owner to set key-side limits at OpenRouter (RD12) | Both keys verified |
| 5. Spend caps | Edits the daily, monthly and Ask caps (defaults $2, $20 and $1, ADR-016). Written to `config-ui/research.json` and `research-ui.json` after the same validation `research.config.load` applies | Saved |
| 6. Model | Watches `research.model_fetch` progress (bytes and files) and hash verification. Presses **Run parity check** (`research.model_parity`, about $0.001) | Parity passed, or hosted embedding set to `never` |
| 7. First research run | Chooses backfill years (0–6, default 5) and sees the estimated backfill spend from RESEARCH_LAYER §6.6. Presses **Start first run** (`run_now`, `{backfill_years: 5}`) | Run started |
| 8. Schedules | Confirms 14:30 research and 13:00 backup, or changes them | Saved |
| 9. Backups | **Back up now**, then **Run restore drill** | Drill passed |

The steps can be done in any order once step 1 is done. The checklist stays on the page until every step is done or skipped.

### 5.3 Write-only secrets API

- **Write.** `PUT /v1/system/secrets/{name}` with `{"value": "…"}`.
  - The name must be registered and owner-entered.
  - The value is 20–256 printable ASCII characters, with no whitespace. For OpenRouter it matches `sk-or-v1-[A-Za-z0-9]{32,128}`.
  - The body is at most 1 KiB.
- **Storage.** The dashboard writes the value to `/run/phi/keys/<volume>/<name>/key.tmp` with mode 0440 and group set to the consumer, calls `fsync`, then `rename`s it over `key`. It updates `ops.secret_status.set_at` and answers `204` with no body.
- **Reads.** `GET /v1/system/secrets` lists `{name, set, set_at, verified_at, verify_code, label, limit_remaining_usd, unlimited}`, using the 5-minute cache of 4.10. `label` is always `null` (4.10, as built). No route returns a value, prefix, suffix, length or hash.
- **Delete.** `DELETE /v1/system/secrets/{name}` removes the key, which is the "revoke locally" rollback of ADR-016.
- **Hygiene.**
  - The value is never logged, put in an exception or echoed in a validation error. The error text is fixed.
  - The request body is excluded from every log.
  - The form uses `type=password`, `autocomplete=off` and `spellcheck=false`, and is cleared after send.
  - A canary test checks HTTP responses, `phi_ops`, container logs and `/proc/*/environ` of every service.
- **Readers.** Consumers read the file at use time. `research.config` and `api.openrouter_client` gain a key-file path from the environment, with no `.env` fallback in container mode. A new key takes effect on the next job or request, with no restart.

## 6. The `/system` page

`src/api/system_ui.html`, `system_ui.js` and `system_ui.css` follow the existing page conventions: `textContent` only, theme support, 320 and 1280 px, and the default CSP. A nav entry is added on every page. The page shows no health values.

| Section | Shows | Actions |
|---|---|---|
| Services | Each service: state (ok, degraded, starting, stale, not reporting), since, revision, reason codes. PostgreSQL and Qdrant come from probes. A banner appears when revisions disagree | **Restart** (dashboard, receiver, workers), **Pause uploads** and **Resume uploads** (receiver) |
| Jobs | Each kind: schedule, next run, last run (state, start, duration, exit code, error codes), a three-failures warning. While running: a progress bar and counts, polled every 2 s, and a log tail of codes and counts | **Run now** (with allowed parameters), **Pause**, **Resume**, **Cancel** (confirmation), **Edit schedule** |
| Storage | Database sizes, Qdrant points and size, models size, Docker disk free | — |
| Backups | Newest set and its age (warning above 36 h), count and bytes, last drill and outcome, off-site copy age, free space on the backup drive | **Back up now**, **Run restore drill** |
| Spend | Today and this month by feature (summaries, Ask AI, chat, Ask me, lab cross-check), each against its cap where one exists. Ask me is shown as "no cap set". Also the key-side remaining credit, read through `phi_research_ui`. Ask me's last-hour spend against the $2 alert level | Edit caps (5.2 step 5). Edit the Ask me velocity bound and alert level (4.10) |
| Sharing | Latch state (sharing on or stopped), and when it last changed. Each key's `set_at`, remaining credit or "no limit", and the **key changed** banner (4.10; no label, as built) | **Stop all sharing now**; **Resume sharing** (confirmation dialog) |
| Updates | Running revision and build date. Findings from the last `platform.update_check`: new base digests, advisories by severity with IDs, Qdrant release. Checked-at time. Text explaining that the lead prepares an update and the owner applies it with the update command | **Check now** (`run_now` of `platform.update_check`) |
| Set-up | The checklist of 5.2. The **"Recovery key replaced at <time>"** banner after a rotation (2.5, M-1) | Each step; dismiss the banner |
| Receiver | Upload URL, certificate expiry, last upload time, spool depth | **Show token**, **Rotate token**, **Renew certificate** (explains that the iPad must trust the new CA) |
| Migration | Shown while any `ops.migration_step` row exists (section 9) | none (the lead drives it) |

API under `/v1/system/`. Every route uses `owner_only` and the Origin middleware, and answers `no-store`. Writes answer `202 {command_id}`.

| Method and path | Body or answer |
|---|---|
| `GET overview` | services, jobs (summary), storage, backups, spend, set-up, revision |
| `GET jobs/{kind}/runs?limit=20` | runs, newest first |
| `GET runs/{id}` | run, progress, last 200 log lines |
| `POST jobs/{kind}/commands` | `{action, params}`. `params` validated against `params_schema`. Rate limit 10 a minute |
| `PUT jobs/{kind}/schedule` | `{enabled, local_time, weekdays, revision}`. 409 on a revision mismatch |
| `POST services/{name}/commands` | `{action}` |
| `GET secrets`, `PUT secrets/{name}`, `DELETE secrets/{name}` | 5.3 |
| `PUT settings/spend` | `{daily_usd, monthly_usd, ask_daily_usd}`, as decimal strings |
| `POST setup/recovery-key/reveal`, `POST setup/recovery-key/handoff`, `POST setup/recovery-key/confirm`, `POST setup/recovery-key/rotate` | Reveal queues `recovery.issue` and answers `202`. **Hand-off is a `POST` with the exact-Origin and same-origin checks, never a `GET`** (rev. 4, L-7): it reads `handoff/<file-id>.once` once with the safe-open rules, writes the `handoff_reveal` acknowledgement and returns the key (`no-store`); afterwards it answers 404. Confirm takes `{key}`, writes it to a new `keyin` file (`O_CREAT|O_EXCL`, 0440, group health-worker) and answers `202 {command_id}`. Rotate takes `{current_key}` when an active key exists: no body gives `403`, a non-matching key gives `409` once `health-worker` has checked it (M-1). Bodies are excluded from every log. Reveal works while `setup_step('recovery_key')` is `todo` or a verified rotation is pending |
| `POST receiver/token/reveal` | `{token}`, `no-store` |
| `GET sharing`, `POST sharing/stop`, `POST sharing/resume` | `{state, changed_at}`. Resume needs `{"confirm": "resume sharing"}`. Both write the share log (4.10). **Stop sets the in-memory latch first**, before the Ask me store is opened, so every feature in the process stops at once whatever the database. It then saves the stop to `health.sharing_state`. If the store cannot be opened or the save fails, it answers `503 stop_not_saved`: the stop holds in memory until the dashboard restarts. Stop has no "nothing changed" answer. The System page explains this with its own text (`system_ui.js`, `sharingStopNotSaved`) |
| `PUT settings/askme-velocity` | `{sends_per_5s, sends_per_hour, alert_usd_per_hour}`, validated, written to `askme_setting` in `phi_local` (N5) |
| `POST restore/key` | `{key}` for 7.3, written to a new `keyin` file (`keyin_restore`); answers `202`. Never stored in `phi_ops` |
| `POST jobs/restore.into_empty/commands`, `run_now` | `params` is `{set_id?}` (default `newest`). The whole set ID is checked **before** the pending restore key (the one-shot) is taken: another parameter is `422 invalid_params`, a malformed ID or an unknown set kind is `422 set_invalid`, and the typed key stays usable. Then the one-shot is taken: none pending, or one older than 10 minutes, is `409 restore_key_required`. From that point any refusal removes its `keyin` file, so the key must be typed again |
| Any route that queues a reset deleting Ask me conversations (rev. 4, ASK_ME C13). This design adds none; the rule binds any such System page route added later, and `maintenance` | Calls `askme.ledger.record_reset(scopes)` **before** queuing the reset, and refuses with `ledger_unavailable` (no reset queued) if that call fails. Resets that only truncate derived index data append nothing |

Polling is plain `fetch`, with no WebSocket or server-sent events. That keeps the CSP and the middleware unchanged.

## 7. Backups and restore

### 7.1 Backup

`backup.scheduled` runs daily at 13:00 and catches up for 20 hours when missed. It has no retry policy of its own: the scheduler's policy in 4.4 applies, so a run that ends `unavailable` (exit 4) is retried 30 minutes later, at most 3 times within 24 hours of the slot. A backup failure with any other exit code is not retried automatically. `backup.manual` is the same with kind `manual`. Both run on `health-worker` and use the existing `src/api/localdb/maintenance.py` format (M5 STREAM AES-256-GCM, signed manifests).

- **Changes to maintenance.** `pg_dump` and `pg_restore` run inside `health-worker` itself, with an empty `exec_prefix`.
  - They connect over the `db` network as each store's migrator: `phi_migrator`, `phi_research_migrator` and `phi_ops_migrator`.
  - The password comes from a `PGPASSFILE` written to tmpfs with mode 0600 and deleted afterwards.
  - The snapshot is exported and imported by the same role, so `--snapshot` stays valid.
  - The `postgres` superuser is no longer used for dumps.
- **Contents of a set.**
  - `phi_local`;
  - `phi_research`;
  - `phi_ops`;
  - `config-system/` and `config-ui/`, encrypted with `backup-key`;
  - the **key envelope** `keys-<UTC>.env.enc`, sealed to the recovery public key (2.5, M8). It holds exactly the six core secrets (2.5). Its manifest lists names only, plus the recipient fingerprint;
  - the **Ask me deletion ledger copy** and its `(count, head MAC, key generation)` in the manifest (7.5, M6).
- **Location.** `PHI_BACKUP_ROOT`, default `<platform-home>\backups`. The folder must pass `local_path()`. It is refused under the checkout or a cloud-sync folder (L8).
- **Retention.** 7 daily and 4 weekly, as today. `--kind scheduled` still prunes research rows.
- **Qdrant snapshot.** `qdrant.snapshot` runs on `research-worker` (weekly, before an alias switch, and from **Prepare update** in section 10). It asks Qdrant to write a snapshot into the `qdrant-snapshots` volume and keeps the two newest.
  - The snapshot stays inside Docker. No container that can reach Qdrant also has the host backup folder.
  - After a Docker reset the index is rebuilt from `phi_research`, which is in every backup set: the stored chunks are re-embedded locally (RESEARCH_LAYER §5).
  - This departs from LOCAL_STORAGE §6.1 "copied to the backup root" for isolation. It costs re-indexing time only.
- **Off-site copy.** Weekly, if `PHI_BACKUP_COPY_ROOT` is set. It copies `.enc` files and manifests only, and verifies them by SHA-256.

### 7.2 Restore drill (from the web)

1. `health-worker` authenticates the whole set offline (existing `verify`).
2. It connects to `pg-drill` as its superuser, then drops and recreates the scratch databases.
3. It streams the decrypted dumps into `pg_restore` over stdin (M4). Nothing decrypted touches the host.
4. It runs `migrate status` against the scratch databases, compares row counts with the manifests, runs the key check with the live `store-key`, and decrypts and digests one archived record and one document.
5. It applies the set's Ask me ledger to the scratch `phi_local` (7.5). It checks that no ledgered conversation is present afterwards, and that the ledger chain and `(count, head MAC)` verify.
6. It checks that the key envelope is present and that its recipient fingerprint equals the current recovery public key. The envelope cannot be opened without the recovery key, and the drill never asks for it.
7. It drops the scratch databases in `finally`.

The outcome is stored as a run with counts. `local_storage status`'s "leftover restore project" warning becomes "drill databases present", read from `pg-drill`.

### 7.3 Restore into an empty system (from the web)

This is the disaster-recovery path after a Docker Desktop reset.

1. A fresh `up` runs `init`, which creates new secrets.
2. The wizard offers **Restore from backup** only while every `phi_local` data table is empty.
3. The owner picks a set from the backup folder and types the recovery key. The dashboard writes the key to `keyin/<file-id>.once` (`keyin_restore`, M7b), a write-only channel: never `phi_ops`, command params or logs. `health-worker` reads it at job start with the safe-open rules of 2.5, acknowledges it, and holds it in memory for this job only; the dashboard deletes the file on the acknowledgement, or unread after 10 minutes. When the owner starts the job, the dashboard checks the chosen set ID before it uses the typed key, so a bad set ID leaves the key usable (section 6, `restore.into_empty` row).
4. `restore.into_empty` runs, in this order (rev. 4, re-check L-8: close the door first, re-check while closed, only then replace secrets):
   1. **Close the door.** As `phi_migrator` (owner of `phi_local`): `REVOKE CONNECT ON DATABASE phi_local FROM PUBLIC, phi_app`. Then `pg_terminate_backend` every `phi_app` session (`phi_migrator` is a member of `phi_app` WITH INHERIT TRUE, SET FALSE, so it can terminate only `phi_app` sessions; no `pg_signal_backend`; CONT-00S3, `roles.restore_membership`), and send `restart` service commands to `dashboard` and `receiver`. Wait until `pg_stat_activity` shows no `phi_app` session, up to 60 s, else stop with `sessions_open`. While the door is closed, the receiver spools and the dashboard answers 503.
   2. **Re-check emptiness while closed** (M6), in `health-worker` as `phi_migrator`: every `phi_local` data table must still be empty, else stop with `not_empty`. The web check of step 2 is not trusted, and nothing can write between this check and the restore.
   3. Open the key envelope with the recovery key, then verify the set with the recovered `backup-key`. Check the set ID against the signed manifest, and run the store-key check (`key_check`) of the recovered `store-key` against the set (L5). Envelope members are matched by registry name; an unknown name or a member outside the six core secrets stops the job with `envelope_member_unknown`.
   4. **Only now replace secrets.** `health-worker` writes the six core secrets into `secrets-core` and propagates them to `secrets-receiver` and `secrets-dashboard` (2.5). Regenerable secrets keep the values `init` generated. The recovery public key stays the one matching the typed key.
   5. Restore the three databases into the live cluster with `--no-owner`. `migrate` reapplies table grants; database `CONNECT` is not among them, so it stays revoked.
   6. **Apply the Ask me deletion ledger as `phi_migrator`** (7.5). The ledger's MAC key derives from `store-key`, so every chain is verified **only after `store-key` has been unwrapped from the envelope** (step 4.3) and written (step 4.4), never with the freshly generated key of step 1. A chain that fails with the recovered key fails toward deletion, as 7.5 says.
   7. Run the drill checks against the live databases.
   8. Set the sharing latch to **stopped** (M2(a), 4.10), before anyone can connect. A restored system shares nothing until the owner presses **Resume sharing**.
   9. `GRANT CONNECT ON DATABASE phi_local TO phi_app` (`PUBLIC` stays revoked), then restart `dashboard` and `receiver`. They read the propagated secrets at start, and the dashboard re-seeds the live ledger (7.5).

   A failure at any step leaves CONNECT revoked and reports the step code. The dashboard shows "Restore incomplete" from `ops`, and running the job again resumes it.

**A live restore over existing data stays a runbook step** for the lead, with the owner's go-ahead (LOCAL_STORAGE §6.2). It is not a button. It uses the same order: close the door, re-check, secrets, restore, ledger, latch stopped, open the door.

### 7.4 Recovery key rotation

**Rotate recovery key**:

1. when an active key exists, asks for the **current** recovery key first (2.5, rev. 4 M-1). Without it the route answers `403`; with a key that does not match, the job refuses and the route reports `409`;
2. runs the issue flow of 2.5: `health-worker` generates a new key, stores only its **pending** public key, and hands the key to the dashboard once through `handoff`;
3. asks the owner to retype the whole new key (`keyin`, `keyin_confirm`);
4. **makes the new public key active only after that confirmation matches** (M7d). Until then every backup is still sealed to the previous key, and an abandoned rotation leaves the old key in force; a pending key is discarded after 24 hours;
5. after activation, shows the **"Recovery key replaced at <time>"** banner, writes the `recovery_key_replaced` log row, and takes a full backup set, whose envelope is sealed to the new key.

Older sets open only with the old recovery key, and the page says so. Retention removes scheduled sets up to about 5 weeks later (7 daily and 4 weekly sets are kept); sets made by hand or before an update or migration stay until the owner removes them, so the old key is needed while any of them remain. `backup-key` can be rotated separately (**Rotate backup key**, no owner input) because it is inside every envelope. Restore reads older sets only through their own envelopes, so a set sealed to an older recovery key is usable only with that key.

#### Recovery key reset (exec only, CONT-18)

The web cannot take back a recovery key that someone else confirmed first, because rotation needs the current key. The owner resets it from a terminal with `docker compose exec health-worker python -m api.platform.cli recovery reset --confirm "reset recovery key"`. Owner steps and the effect on existing backups are in the [recovery runbook](../security/RECOVERY.md#recovery-key-reset-container-platform).

The command queues `recovery.revoke` (`web_allowed = False`) on `health-worker`, in the `storage` exclusive group. As built in `recovery_admin.py`, the job:

1. rejects every undecided `recovery.issue` and `recovery.confirm` command with the code `recovery_reset`, so none queued before the reset runs after it. When `phi_ops` cannot be reached it stops with `ops_unavailable` before changing anything;
2. writes a reset mark (`recovery-reset.json`, the reset time only);
3. deletes the one-shot hand-off files, then the pending and the active public keys;
4. writes one `recovery_key_reset` log line (level `warn`) with the counts.

The first key confirmed after a reset is treated like a rotation. `recovery.confirm` sees no active key and the reset mark, logs `recovery_key_after_reset` and takes a backup set sealed to the new key at once (`backup_jobs.confirm_recovery_key`). The key stays active if that set fails; the failure code is reported. The mark is then cleared. Sets taken between the reset and the confirmation have no key envelope.

Once the `health-worker` heartbeat reports no active key, the dashboard sets the `recovery_key` setup step back to `todo` (`system_routes._reopen_recovery_step`), so `/system` offers a fresh first issuance.

### 7.5 Ask me deletion ledger in backups and restores (M6)

ADR-022 decision 1 keeps a deletion ledger outside the database, so that a restore does not bring back deleted conversations. The platform provides its storage and its use in backups. The entry format, the hash chain and the MAC key purpose belong to ASK_ME.

| Item | Design |
|---|---|
| Storage | Named volume **`askme-ledger`**. The dashboard (10001) is the only writer and appends. `health-worker` (10004) and `init` (10005) mount it **read-only** (rev. 4, M-5), so both scheduled and **pre-update** sets include it. Not in the database, so a database restore cannot roll it back |
| In each backup set | A copy of the ledger file encrypted with the set's `backup-key`. The manifest carries `askme_ledger: {count, head_mac, key_generation}` (`key_generation` names the ledger MAC key generation, per ASK_ME), inside the manifest's HMAC |
| On restore and drill | Use the **longest valid chain across the live volume and every set in the backup folder** whose envelope or `backup-key` this restore can open (rev. 4, M-5); sets it cannot open are skipped and counted in the run. Chains are verified with the recovered `store-key` (7.3 step 4.6). If the chain is shorter than the manifest's `count`, or missing while the manifest shows entries, it **fails toward deletion**: every `askme_conversation` and `askme_turn` row restored from that set is deleted, and the owner is told "Saved Ask me conversations could not be safely restored and were removed". Otherwise, each ledgered conversation is deleted as `phi_migrator` before `phi_app` regains CONNECT (7.3 step 4.6) |
| Re-seeding the live ledger (rev. 4, M-5) | After a restore the live volume may be empty or shorter. `health-worker` cannot write it, so it writes the chosen chain (entries and MACs only, no content) to a staging table in `phi_local` as `phi_migrator` (the table is ASK_ME's, defined with `0013_askme`). At start, the dashboard verifies the staged chain with `store-key`; if it is valid and longer than, or an extension of, the live file, it replaces the live file atomically (safe open, `O_EXCL` temporary file, `fsync`, `rename`), then deletes the staged rows. It never shortens the live chain |
| Grants | `GRANT MAINTAIN` (PostgreSQL 17) on `health.askme_turn` and `health.askme_conversation` to `phi_app`, in ASK_ME's `0013_askme`, so the dashboard can vacuum after deletions without DDL rights |
| Tests (CONT-07) | Truncated ledger, missing ledger, ledger longer than the copy, head MAC mismatch, and the restore order: `phi_app` cannot connect between steps 4.1 and 4.9 of 7.3, and no secret file changes before step 4.4. Also: the emptiness re-check in `health-worker` refuses a non-empty store, and a wrong recovery key or a failed key check stops the job before any secret file changes (L5). Synthetic conversations only |

## 8. Scanned-PDF OCR and page rendering in the container

| Today (Windows host) | In the container |
|---|---|
| `pdftotext` found on absolute `PATH` entries | `/usr/bin/pdftotext` from poppler-utils (trixie), **in the `ocr` image only**, behind `POST /v1/text` |
| `scripts/ocr_windows_pdf.ps1` through PowerShell. Lines come as `@ocr-lines` with boxes, and `_ocr_page` rebuilds the rows | `api.ocr_tesseract`: `pdftoppm -r 300 -gray -f 1 -l OCR_MAX_PAGES -png` into the tmpfs, then `tesseract <page> stdout -l <lang> --psm <n> tsv`. Words are grouped by Tesseract's `(block, par, line)` into line boxes and printed as `@ocr-lines`, so `_ocr_page` and `ocr_rows` are reused unchanged |
| Languages: `pt-BR`, then `en-US` | `por`, then `eng`, or one `por+eng` pass, whichever wins the comparison |
| `scripts/render_windows_pdf.ps1` renders pages for the ADR-014 vision cross-check | `api.pdf_render_poppler`: `pdftoppm` with `-scale-to RENDER_LONGEST_SIDE`, PNG or `-jpeg` above `RENDER_JPEG_ABOVE_BYTES`, the same page and byte caps, and the same `PageImage` result. `can_render_pdf_pages()` checks the binaries. In the containers it runs in the single-use `ocr-render` service (8.1, OCR_AGREEMENT C1), never in `ocr` |
| Engine choice is implicit (Windows only) | `PHI_OCR_ENGINE=tesseract|none` in the containers, read by the dashboard; `windows` is also accepted on the host. **The container default is `none`** (OCR_AGREEMENT L7): Tesseract alone failed the CONT-12 gate. Any other value, `windows` included, gives `none` in the containers. Each extraction records `method: "ocr"` and `ocr_engine` in its findings |

**Agreement mode (OCR_AGREEMENT.md, ADR-024; as built by OCR-AGREE-11).** The switch is `PHI_OCR_ENGINE=tesseract` in `platform.env`. `compose.platform.yaml` always gives the dashboard `PHI_OCR_RENDER_URL=http://ocr-render:8080` beside `PHI_OCR_URL=http://ocr:8080`, and Tesseract takes effect only while that render URL names a service apart from `ocr` (C1); otherwise the engine falls back to `none` and the dashboard logs `ocr-render-missing`. With the switch on, a scanned PDF gets Tesseract candidates that are **never offered as values**: they are by-hand rows, and approving one is refused with 409. A row is saved, labelled machine-checked, only when the AI check's reading of the page image agrees in full (OCR_AGREEMENT 3). The AI check still needs its key on `/system` and the owner's consent per check. The rule follows each document's stored review, so turning the switch off later leaves Tesseract rows by hand. The switch stays off until OCR-AGREE-12 passes G2 and the owner agrees; the steps are in [the cutover runbook](../runbooks/CONTAINER_CUTOVER.md#after-the-cutover-scanned-pdf-agreement-mode). Changing it needs the dashboard to be recreated (`up -d --no-deps dashboard`); a restart from `/system` keeps the container's old environment.

The ADR-014 cross-check, its consent and its egress record are unchanged. Only the renderer that feeds it changes.

All of the right-hand column runs inside the `ocr` and `ocr-render` services (8.1), not inside the dashboard (rev. 3, M5). The dashboard image `phi-core` carries no poppler or Tesseract.

### 8.1 The `ocr` service (rev. 3, M5, adopted; rev. 4 as built)

Poppler and Tesseract parse untrusted files. If they ran in the dashboard, a parser exploit would reach `store-key` and `phi_app`. They therefore run in a separate service that holds nothing worth stealing.

| Property | Value |
|---|---|
| Image and user | `phi-ocr:<rev>`, UID 10007, command `uvicorn --factory api.ocr_service:create_app` on port 8080, `read_only: true`, `cap_drop: [ALL]`, `no-new-privileges`, `pids_limit: 128`, memory 768 MB, 1 CPU |
| Secrets and volumes | None. No named volume. One tmpfs, `/run/phi/transient`, 256 MB, `uid=10007,gid=10007,mode=0700`, `noexec,nosuid,nodev` |
| Network | `ocr-net` only (`internal: true`). Its only other member is the dashboard. No route to the internet, the stores, the host or the edge gateway |
| Bind and peer rule (rev. 4, L-1) | Uvicorn binds **only the container's `ocr-net` address** (read at start), not `0.0.0.0`. Requests are accepted only from the dashboard's address on `ocr-net`, resolved from the service name at start and re-checked every 60 s. **It fails closed:** if the name does not resolve, or resolves to anything but one address in the `ocr-net` subnet, every request gets 403 until it does. `GET /healthz` is also allowed from the container's own address, for the health check. There is no token: the network is the boundary, and the service holds no data a caller could read |
| API (rev. 3 plus Ask me re-check N1) | Three `POST` endpoints, all with the same caps: **`/v1/text`** (text layer: `pdftotext` output, page count and text-layer classification); **`/v1/ocr?language=…&seconds=…`** (returns `@ocr-lines` text); **`/v1/render?seconds=…`** (returns the page-image listing for the ADR-014 cross-check). Plus `GET /healthz` (`{ok, ocr, render}`). Bodies are raw PDF bytes, at most `MAX_PDF_BYTES` (the dashboard's existing cap), and must start with `%PDF-`. Responses keep the existing text (`MAX_TEXT_BYTES`) and render (`RENDER_PAGE_BYTES`, `RENDER_TOTAL_BYTES`) caps. The service applies the caps itself; it does not trust the dashboard's |
| Page cap (corrected by OCR-AGREE-11, OCR_AGREEMENT 8, F3) | **Only the first pages are read; a longer file is not refused for its length** (lead decision on CONT-11, as the Windows scripts do). OCR reads the first `OCR_MAX_PAGES` (16) pages, render draws the first `RENDER_MAX_PAGES` (16), and `pdftotext` reads the first `MAX_PAGES` (50). `/v1/ocr` reports `pages_read` and `pages_total` (the document's full page count), and the review shows a notice whenever fewer pages were read than the file has. The time or text cap can stop OCR earlier; `pages_read` then says how far it got. Before anything is drawn, `pdfinfo` checks the pages that would be drawn: a page of unknown size, a page larger than 5,000 pt on a side, or a page that would exceed 40 megapixels at its drawing resolution is refused with `pdf_too_large` |
| Concurrency and priority (N1, ASK_ME C12) | **Client side:** `api.ocr_service` counts interactive calls in flight (document import, the ADR-014 cross-check) in the dashboard process; a background call (the Ask me index pass) waits while any interactive call is in flight. **Service side:** at most `MAX_CONCURRENT = 2` jobs share the 768 MB. Each request carries `X-PHI-Priority: interactive` (an owner's import or review) or `background` (the Ask me index pass). **Interactive work has priority:** a background job is admitted only when no interactive request is waiting, and at most one slot ever runs background work, so an import always has a free slot within one job's time. A background request that waits more than 30 s gets `503 busy`, and the Ask me index pass retries later. The header is set by the dashboard client only; `ocr` serves no other peer |
| Process limits | Every child (`pdfinfo`, `pdftotext`, `pdftoppm`, `tesseract`) starts in its own session (`setsid`) under `prlimit --as=<AS> --cpu=60 --fsize=134217728 --nofile=64`, with `OMP_THREAD_LIMIT=1`. `<AS>` starts at 320 MiB and CONT-11 tunes it so that `MAX_CONCURRENT x AS` plus the service's own memory fits in 768 MB. On timeout the service kills the whole process group (`os.killpg`) |
| Transient files | Each request gets a `TemporaryDirectory` under `/run/phi/transient`, removed in `finally`. Nothing is written elsewhere (the root file system is read-only) |
| Logging | Request ID, endpoint, priority, page count, duration, outcome code. Never text, file names or image bytes |

**Binaries (N1).** `/usr/bin/pdftotext`, `pdftoppm`, `pdfinfo` and `tesseract` exist **only in the `phi-ocr` image, which only `ocr` and `ocr-render` run**. `phi-core` and its metadata tag `phi-web` (dashboard, receiver, workers, `init`) have none of them; the `phi-core` build fails if any is present. In container mode the dashboard's local lookups (`_pdftotext_path`, `can_render_pdf_pages()`) therefore find nothing: text and OCR go to `ocr`, and page rendering to `ocr-render`.

**Dashboard side.** The client functions in `api.ocr_service` (`remote_text`, `remote_ocr`, `remote_render`) replace the local calls when `PHI_RUNTIME=container`:

- The target comes from `PHI_OCR_URL=http://ocr:8080` (scheme, host and port only). Rendering for the cross-check goes only to `PHI_OCR_RENDER_URL=http://ocr-render:8080`; without it nothing is rendered (`render-failed`) and nothing is sent. Both URLs are fixed in `compose.platform.yaml`, not in `platform.env`.
- `inspect_pdf_path`, `ocr_rows` and `render_pdf_pages` keep their signatures and results. In container mode they send the bytes to `ocr` and map the reply to the same structures; on Windows they keep the existing local path.
- Connect timeout 2 s, read timeout 90 s for OCR and 30 s for text and render. Errors map to the existing `ocr_unavailable` finding, so the upload is saved and the owner can enter values by hand (the C3 fallback).
- **The dashboard sends the decrypted bytes from memory and writes no temporary file** (N1). The `ocr` service never sees a document ID, a file name or the owner's records.

**Transient files and bounds (L1).**

- The tmpfs rule applies **inside `ocr`**: every PDF copy and page image there is created with `tempfile.NamedTemporaryFile(dir=/run/phi/transient)`, or a `TemporaryDirectory` under it, on the service's own 256 MB tmpfs (2.4). The dashboard writes none.
- `pdftoppm` and `tesseract` run through the existing `_extract` helper, with its timeout, output-size limit and absolute-path lookup, wrapped in the `prlimit`/`setsid` launcher above.
- No page image is written outside that tmpfs.

**`ocr-render`, the single-use renderer (OCR_AGREEMENT 10.2, C1; as built by CONT-14 and OCR-AGREE-07/11).**

| Property | Value |
|---|---|
| Image and hardening | The same `phi-ocr:<rev>` image, UID 10007 and hardening as `ocr`; memory 256 MB, 1 CPU, `pids_limit: 128`, the same two tmpfs mounts. No secrets, no named volume, no published port, no dependency |
| Network | `ocr-render-net` only (`internal: true`, `<prefix>.48/29`, address `.50`). Its only other member is the dashboard. The same bind and fail-closed peer rule as `ocr` |
| Command | `uvicorn --factory api.ocr_service:create_app --limit-max-requests 1` with `init: true` and `restart: unless-stopped`; `PHI_OCR_ROLE=render` |
| One render per process | The process serves only `/v1/render` and only once; a second request gets `503 render_used`. It then exits, but never earlier than 10 s after it started, so Docker's restart backoff (which doubles for containers that ran under 10 s) does not grow. Docker starts a fresh container with a new tmpfs, so an exploit in one PDF cannot touch a later render. `ocr` (`PHI_OCR_ROLE=ocr`) refuses `/v1/render` |
| Health check | A process check: `grep` for the listening socket on port 8080 in `/proc/net/tcp`. An HTTP probe would use up the one request |
| Client readiness | The dashboard tries to connect every 0.5 s for up to 20 s (`RENDER_READY_SECONDS`) before each render, because the container may be restarting after the previous one. When that fails the check ends with `render-failed`, and nothing is sent |
| Measured (OCR-AGREE-11 rehearsal, 13 Dec 2026, synthetic) | Two renders 1 s apart: 0.6 s and 0.6 s. Ten in a row: the first two 0.6 s and 1.5 s, the next eight 10.5 to 11.1 s each (the 10 s minimum lifetime plus the restart), all served; restart count +10. `docker inspect` shows the container `restarting` for about a second after each render; that is expected |
| On `/system` | Not listed, like `ocr`: the dashboard has no Docker socket, so it never sees restart counts and never counts these restarts as failures. A renderer that does not come back shows as `render-failed` on the cross-check |

What this leaves (corrected in rev. 4, re-check L-4; updated for C1 and C4 by OCR-AGREE-11): a parser exploit inside `ocr` runs as UID 10007, **the same UID as every other child and the service itself**. So it could read or tamper with the files and processes of **concurrent** requests (at most one other at a time) and persist inside the service until it restarts. It still cannot reach a store, a secret, the internet or the dashboard's published port: `ocr-net` is internal and its only other member is the dashboard, which only calls it.

**C4: the owner check never covered agreed rows.** In container mode, rows the ADR-014 cross-check marks as agreed are saved without an owner check, whatever the OCR engine. This was already true before agreement mode (security review OCR-AGREE-02 M1 and C4, 12 Dec 2026), so "the owner confirms every value" was never a control for those rows. What protects them instead is that the two readings come from different processes: the text layer or the Tesseract reading from `ocr`, and the page images the AI reads from `ocr-render`, a fresh process that has seen no other document (C1). A compromised `ocr` can shape the Tesseract text but not the images, so it cannot make both readings agree on a false value. Residual RC19 is accepted with conditions C1 to C5 in [OCR_AGREEMENT.md](OCR_AGREEMENT.md). `ocr` itself runs `uvicorn --limit-max-requests ${PHI_OCR_MAX_REQUESTS:-50}`, so a compromise lasts at most the next N − 1 requests before Docker starts a fresh container with a new tmpfs (C2). Ask me's index text from a scanned PDF carries the same "machine-read" limit as any OCR output.

**Comparison before switching (CONT-11 and CONT-12).**

| Item | Plan |
|---|---|
| Corpus | 60 synthetic lab reports from the existing synthetic lab fixtures and generators: Portuguese and English, 1–3 pages, tables with names, values, units, ranges and flags, and collection dates. Each is rendered to PDF with a text layer, then rasterised to image-only "scans" at 200 and 300 dpi, rotated 0, 0.7 and 1.5 degrees, with mild noise and JPEG artefacts. Ground truth comes from the generator. No real report is used |
| Engines | Windows OCR via the existing script on the Windows host, as the baseline. Tesseract `por`, `por+eng` and `eng`, with `--psm 4` and `--psm 6`, in the `phi-ocr` container. Also `pdftotext` on the text-layer versions, Windows poppler against trixie poppler, to catch layout differences between poppler versions |
| Measures | Per field (exam name, value, unit, range, flag, collection date): recall of correct candidates from `classify_exam_text`, **wrong-value candidates** (a value present but different from the truth), character error rate, and seconds per page |
| Gate to switch | Tesseract's wrong-value candidates are no more than the baseline's. Candidate recall is at least 95 % of the baseline's. Text-layer classification is identical across poppler versions on all 60 reports. Median time is at most 10 s a page |
| If the gate fails | Tune DPI, PSM and binarisation, and re-run. If it still fails, scanned PDFs fall back to manual entry plus the optional vision cross-check (decision C3). Text-layer PDFs are unaffected |
| Output | A table of counts in the CONT-12 handback, kept in `tests/fixtures/ocr_synthetic/RESULTS.md`. No images of real documents |

A wrong digit that looks plausible is the main risk. The review step, where the owner checks each candidate beside the source PDF, and the labels stay as they are. The health-safety reviewer checks any new "OCR unavailable" or engine wording.

## 9. Moving the owner's real data

### 9.1 What moves

| Source (`<profile>`, read-only) | Target | Method |
|---|---|---|
| `records.sqlite3` (Apple Health batches, samples, workouts, daily totals, encrypted originals) | `phi_local.health` Apple tables | **Replay** each stored original record, in `received_at` order, through the PostgreSQL `SyncStore` save path with the recorded receipt time. This is the path the spool drain uses (§1.4). Daily-total precedence, deduplication and conflict counting come out as they did originally |
| `clinical.sqlite3` (documents with bytes, results, reviews, checklist, reminder, cross-check and egress records) | clinical tables | Store-level `export_all` → `import_all`. Identifiers, timestamps, revisions and document bytes are preserved, and bytes are re-encrypted under the PostgreSQL key purposes |
| `profile.sqlite3` (profile, measurement history, goals, plan fields; training preferences) | profile and training tables | Same. Carries the STORAGE-14 backlog items: `workout_preference`, `weekly_routine`, `training_plan_day`, `day_goal` with 0 targets, `owner_profile.plan_last` and `day_goal.metric_order` |
| `medicines.sqlite3`, `journal.sqlite3`, `planning.sqlite3` | tables from `0009` and `0011` | Same |
| `store-key`, `upload-token`, `server.pem`, `server-key.pem`, `sync-ca.cer`, `profile.json` | secret volumes and `config-system` | `init` import (5.1) |
| `<profile>\storage\secrets\*`, `<research-home>\secrets\*` | secret volumes | `init` import. The existing PostgreSQL volume keeps working because its role passwords are unchanged |
| Existing `phi_local` and `phi_research` contents, if any | in place (adopted volume) | `phi_local` must be empty apart from its identity row, or the import refuses. `phi_research` is kept |
| `<profile>\backups\*`, `<profile>\spool\*` | — | Not moved. Old backups stay readable with the imported `backup-key`. The legacy spool must be empty (checked) |

The same `store-key` root is used. That is why imported originals decrypt, and why the PostgreSQL key check passes.

**Alternatives.**

| Option | For | Against |
|---|---|---|
| **Contract-level export and import, with replay for Apple Health (chosen)** | Reuses the store code that already passes the parity suite. Encryption and derived keys stay in one place. Verification compares public payloads | Needs `export_all` and `import_all` methods in six stores |
| Table-level SQL copy | Fastest | Duplicates decryption, key derivation and mapping rules outside the stores. Drift risk |
| Re-import from the iPad and source documents (ADR-015 plan) | No new code | Not what the owner now wants. History needs many manual exports, and review decisions and edits are lost |

### 9.2 Job phases (all on `health-worker`)

| Phase | Job | Writes | Exit |
|---|---|---|---|
| A. Encrypted legacy backup | `migration.legacy_backup` | `legacy-profile-<UTC>.tar.enc` and a manifest (each file's name, size and SHA-256) in the backup folder. Same STREAM format and `backup-key` | 0 written and verified, 1 refused |
| B. Private copy | first step of the dry run | Copies `*.sqlite3` with `-wal` and `-shm` into `migration-scratch`, and checks the hashes against the phase A manifest. The read-only mount is never opened by SQLite, because a WAL database cannot be opened on a read-only mount | — |
| C. Dry run | `migration.sqlite_import {mode: dry_run}` | Nothing in PostgreSQL. Reports per store: row counts, decryption check (count of rows that fail to decrypt), target state (identity class `real`, schema version current, data tables empty), estimated duration and disk | 0 ready, 3 refused with codes (`target_not_empty`, `decrypt_failures`, `schema_behind`, `wrong_class`, `legacy_spool_not_empty`) |
| D. Apply | `{mode: apply}` | One transaction per store, as `phi_app` for the store writes, plus `phi_migrator` for the identity check. Progress per store goes to `ops.migration_step`. A failed store is rolled back by its transaction and can be re-run. Stores already done are skipped | 0 all stores done, 2 some failed |
| E. Verify | `migration.verify` | Runs the checks in 9.3 and stores `digest_matches` against `digest_total` per store | 0 all equal, 3 any difference |
| F. Clean | end of E | Empties `migration-scratch` | — |

### 9.3 Verification

All comparisons happen in memory inside `health-worker`. Only counts and match totals are stored or shown, never a value, title or name.

1. **Counts.** Rows per entity in each SQLite store against rows per mapped table. They must be equal, except for documented one-to-many mappings, which are checked by their own rule.
2. **Payload parity.** Build the owner app twice in process: once over the scratch SQLite stores and once over PostgreSQL (`create_app(..., storage=…)`). Request the same fixed set and compare SHA-256 digests of canonical JSON:
   - `status` for every day of the last 400 days in the reporting zone;
   - `review`, `panels`, profile and goals;
   - medicines;
   - journal pages;
   - planning, plans and targets;
   - timeline windows covering the full range;
   - health inventory, activity and metrics history at 7, 30, 90 and 365 days.

   This is the STORAGE-09 differential harness pointed at real data.
3. **Documents.** SHA-256 of each document's decrypted bytes on both sides. The counts must be equal and every digest must match.
4. **Originals.** SHA-256 of each decrypted Apple original record on both sides. The multiset must be equal.
5. **Identity and keys.** `data_class = 'real'`, and the key check passes.

### 9.4 Runbook

The lead tells the owner before step 1 and gets G3 approval for steps 2 and onward.

| # | Who | Step | Evidence |
|---|---|---|---|
| 0 | Lead | Preconditions: CONT-01 to CONT-18 done and G2 passed; CONT-16 and CONT-17 rehearsals passed at 2 M synthetic rows; OCR decision taken | Handbacks recorded in STATUS.md |
| 1 | Owner | Confirms disk encryption. In Docker Desktop: start at sign-in on; "Expose daemon on tcp://localhost:2375" off; usage statistics off; WSL integration only where needed (L7); memory at least 8 GB. Chooses the off-site backup folder. Picks a window with no iPad upload expected | Settings checked on screen |
| 2 | Owner (administrator) | Adds the firewall rule of 3.2 (M4): `-RemoteAddress <profile network CIDR>`, `-LocalAddress <LAN IP>`, `-Program` the Docker Desktop backend, `-Profile Private`. The lead checks that no broader Docker Desktop allow rule admits 8743 | `Get-NetFirewallRule` and `Get-NetFirewallAddressFilter` output |
| 3 | Lead | Writes `<platform-home>\platform.env` from the template, with `PHI_RECEIVER_IP` set to the address in the legacy `profile.json` (read for this step only, with approval) and `PHI_DATA_CLASS=real` | File exists. No secret in it |
| 4 | Lead | Stops, then **disables** (does not delete) the scheduled tasks `Personal Health Dashboard`, `Personal Health Receiver` and, if present, `Personal Health Storage` and `Personal Health Backup`. **Downtime starts** | `Get-ScheduledTask` shows `Disabled`. Ports 3110 and 8743 are not listening (`Get-NetTCPConnection`; no request sent) |
| 5 | Lead | `git tag pre-container-cutover` on the last host-mode revision | Tag exists |
| 6 | Lead | With `PHI_REV` set as in 10.1: `docker compose --env-file … -f compose.platform.yaml -f compose.platform.migrate.yaml up -d --build --wait postgres qdrant pg-drill init health-worker dashboard`. The receiver is not started. `init` imports the legacy secrets, takes pre-migration backups of existing databases and applies migrations | `init` exit 0. `docker compose ps` shows only `127.0.0.1:3110` published |
| 7 | Lead | Phase A, **only** with `docker compose exec health-worker python -m api.platform.cli run migration.legacy_backup`. `migration.*` kinds are not `web_allowed` (M6), so `/system` shows their progress but cannot start them | Run `succeeded`. File and manifest present |
| 8 | Lead | Phase C, dry run: `docker compose exec health-worker python -m api.platform.cli run migration.sqlite_import --mode dry_run` | Exit 0. Counts recorded |
| 9 | Lead | Phase D, apply: the same with `--mode apply` | Exit 0. Every store `done` |
| 10 | Lead | Phase E, verify: `… cli run migration.verify`. Then, only if the owner authorised it, the lab key copy of 4.10 (L7): the owner runs `Get-Content .env` filtered to the one key, piped to `docker compose exec -T dashboard python -m api.platform.cli secret set openrouter-lab-key`. No agent reads or relays the value | Exit 0. Every `digest_matches = digest_total`. Key copy prints `verified` (or the step is skipped and the owner pastes the key on `/system`) |
| 11 | Lead | `backup.manual`, then `backup.restore_drill` | Both `succeeded` |
| 12 | Lead | The start command of 10.1 (same `PHI_REV`, no `--build`), without the overlay. This removes the legacy mounts and `migration-scratch` from the services, and starts the relay and receiver. **Downtime ends**. Then `docker volume rm personal-health-local_migration-scratch` (L4) | All services ok on `/system`. Only `receiver-relay` publishes `<LAN IP>:8743`. No migration-scratch warning |
| 13 | Owner | On the iPad, taps **Run Now** on one automation | New batch counted on `/system`. A repeated send stores 0 |
| 14 | Owner | Spot-checks a few days, results, documents, medicines and journal entries against memory or the source | Owner's confirmation |
| 15 | Lead | Recomputes SHA-256 of every legacy profile file (`Get-FileHash`, with approval) and compares with the phase A manifest | Unchanged |
| 16 | Owner | Signs out and in. Checks the System page after 2 minutes and sends one upload within the first minute | Receiver accepted the upload, or it was spooled and drained |

**Downtime estimate.** 30–90 minutes from step 4 to step 12, dominated by the Apple replay. CONT-17 measures it at 2 million synthetic samples, and the lead tells the owner the measured figure before step 1. iPad uploads during the window fail to connect. Exports are idempotent, so the owner re-sends those dates afterwards.

**Done** means steps 6 to 16 are recorded with commands and exit codes in STATUS.md.

### 9.5 Rollback

Rollback is possible at any time until the owner closes the window (decision C4).

1. On `/system`, **Pause uploads**. Confirm the spool depth is 0 (L9). Then `docker compose -f compose.platform.yaml stop`. Never `down -v`; volumes are kept for diagnosis.
2. `Enable-ScheduledTask`, then `Start-ScheduledTask` for `Personal Health Dashboard` and `Personal Health Receiver`. They run the host code from the `pre-container-cutover` tag (check out that tag first if the branch has moved, with approval). They bind 127.0.0.1:3110 and the LAN address, which are free now that the containers are stopped.
3. Confirm the dashboard shows the pre-cutover data and the legacy hashes are unchanged. The profile was mounted read-only and only copied.
4. Records received or edited after cutover are not in SQLite. The owner re-sends those iPad dates and re-adds documents. A PostgreSQL-to-SQLite export is not built; this is risk RC6.
5. The old firewall rule for python is still in place during the window. Remove the Docker rule if wanted.

**Closing the window** (owner's action, after decision C4): unregister the four tasks with `register_local_health.ps1 -Uninstall`, and **remove the legacy python firewall rule for 8743** (M4; administrator, `Remove-NetFirewallRule -DisplayName <legacy rule name>`). CONT-22 then removes host-mode code. Deleting the legacy profile and the legacy archive is the owner's own action.

## 10. Keeping everything updated

The owner asked to "follow the best recommendation to keep everything updated". The lead decides; this section is the recommendation.

**Recommendation: detect automatically, change by review, apply with one command.**

- A weekly check inside the platform finds what is out of date and shows it on `/system`.
- The lead, or devops, makes the change in the checkout and runs the required checks.
- The owner, or the lead, applies it with one command.
- `init` backs up and migrates. The previous image tag stays available for rollback.

### 10.1 The one unavoidable command

**There is no web "update" button.** The web cannot build images or recreate containers without the Docker socket or a host agent, and the owner has ruled out both. Applying any change to code, dependencies or base images therefore needs **one documented command**. It is a single line pasted into PowerShell in the checkout. It is not a script file, and CONT-20 retires the `health.cmd` wrapper (decision C5; as built 13 Dec 2026 it stays as a notice pointing to `/system`, with the old task commands only behind `-Legacy` for rollback until the owner closes the rollback window).

| Purpose | Command, run from the checkout root (PowerShell) |
|---|---|
| First start, or apply an update | `$env:PHI_REV = git rev-parse --short=12 HEAD; $env:APT_REFRESH = "$env:PHI_REV-$(Get-Date -Format yyyyMMdd)"; $env:PHI_CHECKOUT = (Get-Location).Path; docker compose --env-file "$env:LOCALAPPDATA\PersonalHealth\platform.env" -f compose.platform.yaml up -d --build --wait` |
| Start after a manual stop, or after `platform.env` changes (for example a new LAN address) | the same line without `--build`. `PHI_REV` must name a revision that is already built. `PHI_CHECKOUT` is required by every line (M3: the backup root is refused inside it); Compose fails with `${PHI_CHECKOUT:?}` if it is unset |
| Roll back to a previous build | `$env:PHI_REV = '<previous rev>'; $env:PHI_CHECKOUT = (Get-Location).Path; docker compose --env-file … -f compose.platform.yaml up -d --wait` (no `--build`) |
| Stop everything (or quit Docker Desktop) | `docker compose --env-file … -f compose.platform.yaml stop` |
| Migration overlay (lead, once) | section 9.4 step 6 |
| Firewall rule (owner, administrator, once) | section 3.2 |

**Tags.** `compose.platform.yaml` names the images `phi-core:${PHI_REV:?}`, `phi-web:${PHI_REV:?}` and `phi-ocr:${PHI_REV:?}`, passes `PHI_REV` as the `REVISION` build argument, which becomes the image label, and passes `APT_REFRESH` (rev. 4, L-5; default empty when only starting) so each update re-reads the live Debian archives. Each update therefore leaves the previous images tagged and runnable.

**Image cleanup.** Each revision's images share most layers (`phi-web` adds none); CONT-01 measures the total. The update runbook keeps the newest three revisions and removes older ones with `docker image rm phi-core:<rev> phi-web:<rev> phi-ocr:<rev>`. That is a lead step, not an owner one.

**Committed code only.** Updates are applied from committed code only (R-021). `init` reports `dirty_build` when the build context's source hash, computed in the Dockerfile and labelled, does not match a clean checkout of `PHI_REV`. `/system` shows that state.

### 10.2 What the update flow does

1. **Prepare update (optional, on `/system`).** Press **Prepare update** when the update changes the Qdrant image. It runs `backup.manual` and `qdrant.snapshot` now, because Qdrant converts its storage when the new image starts, before `init` runs.
2. **Run the update command.** Compose rebuilds `phi-core`, `phi-web` and `phi-ocr` on the pinned base digests with a new `APT_REFRESH`, then starts `init`.
3. **`init` runs (5.1):**
   1. a **pre-update encrypted backup set**, whenever the revision changed (5.1 step 5);
   2. migrations for `health`, `research` and `ops`, applied by the init container;
   3. a restore drill queued if tables changed;
   4. a refusal (`schema_ahead`) if the database is newer than the code.
4. **Services restart.** They are recreated on the new tags. `/system` shows one revision everywhere and the last pre-update set.
5. **Rollback.** Use the rollback line above.
   - Without a schema change, rollback is immediate.
   - After a migration, going back needs the pre-update set and the live-restore runbook (LOCAL_STORAGE §6.4), because migrations are forward-only. `init` refuses to start older code on a newer schema.

### 10.3 How each component is kept current

| Component | Pinned where | Detected by `platform.update_check` (weekly, `research-worker`) | Who changes it, and how |
|---|---|---|---|
| Base images: `python:3.12-slim-trixie`, `postgres:17-alpine`, `qdrant/qdrant:v1.20.x-unprivileged` | Digests in `containers/platform/Dockerfile` and `compose.platform.yaml` | Anonymous token from `auth.docker.io`, then `HEAD /v2/<name>/manifests/<tag>` on `registry-1.docker.io`, reading `Docker-Content-Digest`. A different digest for the same tag means a rebuilt base, usually Debian or Alpine security fixes. The result is a `digest` finding | devops-engineer: verify with `docker buildx imagetools inspect`, bump the digest, run the rehearsal stack and the required checks, commit |
| Debian packages in the images: Tesseract 5.5, poppler, PostgreSQL client, `tini`, `util-linux` | Not version-pinned by default: live `trixie` and `trixie-security`, re-read whenever `APT_REFRESH` changes (2.2, rev. 4 L-5). Optional `DEBIAN_SNAPSHOT` for a reproducible rebuild. The installed versions are recorded in `/app/VERSIONS.json` | `POST https://api.osv.dev/v1/querybatch` with ecosystem `Debian:13` and each installed name and version. The result is an `advisory` finding with IDs and severity | The update command's new `APT_REFRESH` picks up the fixed versions, so no code change is needed unless the base digest also moves. If a snapshot is in use, devops moves `DEBIAN_SNAPSHOT` past the fix. A Tesseract or poppler version change re-runs the OCR regression corpus |
| Python dependencies | `uv.lock` | The same OSV batch with ecosystem `PyPI` and every locked package. This is the runtime counterpart of the `pip-audit --strict` required check | backend-engineer: `uv lock --upgrade-package <name>`, full required checks including `pip-audit --strict`, commit |
| Qdrant version | Tag and digest in `compose.platform.yaml` | `GET https://api.github.com/repos/qdrant/qdrant/releases/latest`. A newer tag than the running one is a `release` finding, and the running version comes from Qdrant `/` | devops-engineer: one minor version at a time (LOCAL_STORAGE §6.4), with **Prepare update** first |
| PostgreSQL | Digest (minor). Major version in the tag | The digest check. A new major version is not proposed automatically | Minor: digest bump. Major: dump, new volume and restore runbook (LOCAL_STORAGE §6.4), a separate change with owner approval |
| Tesseract language data (`tesseract-ocr-por` and `-eng`, 4.1.0) | Debian package | The OSV Debian batch | As Debian packages. A change of OCR engine version re-runs the section 8 comparison before release (CONT-12 corpus kept as a regression test) |
| Models: e5-large, and OpenRouter model IDs | `scripts/research_model.py` pins, `research.json` | Not by this check. `research.prices` already refreshes prices and ZDR status daily | ai-engineer, by design change |
| Docker Desktop itself | Owner's installation | Not checked: it has no socket API from inside a container | Owner accepts Docker Desktop's own update prompts. Containers restart by policy afterwards |

**Cadence (recommended).**

- **Weekly:** the automatic check.
- **Within 7 days of a `critical` or `high` advisory:** the lead prepares an update.
- **Monthly:** otherwise, one routine refresh of digests and lock-file upgrades, batched so the owner applies one update a month.
- **Hosted alternative.** Dependabot or Renovate could open these changes automatically, but they need a pushed repository. This branch is local-only, so the check above stands in until pushing is authorised.

**What the check sends.** Repository constants, and the image's own package names and versions, to three public services. There is no account, token or personal data. A separate allowlist is used only by this job. If a lookup fails, the panel shows when the last check succeeded. The check never changes anything by itself.

## 11. Monitoring and logging

| Need | Where |
|---|---|
| Per-service health | `/system` services section (4.7). Docker's own health status is visible only in Docker Desktop |
| Last job run, queue, errors | jobs section. `ops.job_run`, `job_log` |
| Disk, backup age, drill | storage and backups sections (4.8) |
| Spend | spend section |
| Container stdout | Docker `local` driver, 3 × 10 MB per service. Fixed messages, codes and counts only. Uvicorn access logs off. M1 PostgreSQL settings. Not shown on the web, because reading them needs the socket. Docker Desktop shows them |

**Logging rules, enforced by tests.**

- No request body, query string (`q`), title, name, value, key or token appears in any log line, `ops` row or error response.
- A canary test plants a document title, a name, a value, an OpenRouter key and an upload token, runs the web flows and jobs, then greps `docker compose logs`, all `phi_ops` tables and every HTTP response body. The canary must not appear.

## 12. Failure modes

| Failure | Behaviour |
|---|---|
| Docker Desktop not started at sign-in | Nothing runs: dashboard, receiver and jobs are all down. iPad uploads fail. **New dependency**: the SQLite dashboard used to work without Docker. Risk RC4 |
| PostgreSQL starting or stopped | As LOCAL_STORAGE §1.4: the dashboard answers 503 `starting` and the receiver spools. Workers wait and their runs exit 4 |
| `init` fails | Dependent services do not start on `up`. The owner sees `init` exited in Docker Desktop; the reason code is in `ops.service_heartbeat('init')` when PostgreSQL is reachable, and in the container log. Existing containers keep running |
| Worker crashes mid-run | Restarted by Docker. Its stale runs are marked `interrupted`. The research advisory lock is released with the session. Cursors did not move |
| Command never claimed (worker down) | Shows "waiting for worker" after 30 s, and "worker not running" after 60 s |
| Secrets volume missing or damaged | `init` regenerates what it can. A missing `store-key` with data present → refuse `store_key_missing`. Recovery is 7.3 |
| Backup folder unavailable (drive missing) | `backup.*` fails as `unavailable`. Warning on `/system`. The database is unaffected |
| Disk nearly full | Warnings at 10 GB free on the Docker disk or the backup drive. Backups refuse below 2 × the last set size |
| OpenRouter key invalid or out of credit | As RESEARCH_LAYER §3.6. `verify_code` shown in the secrets list |
| LAN address change | Receiver container cannot bind (RC3). `platform.env` and certificate must be updated: new address, **Renew certificate**, re-trust on the iPad, start command |
| Old host tooling run by mistake | `compose.local-health.yaml` gains a refusal header and `scripts/local_storage.py start` refuses when the platform project exists (CONT-20) |
| `egress-proxy` down | Research runs, model fetch, the update check, Ask AI, chat, Ask me and the lab cross-check fail to connect. Jobs exit 4 (`unavailable`) and retry per 4.4. The dashboard shows each AI feature's existing "service not reachable" state; nothing is sent another way. Docker restarts the proxy; `/system` shows it from its TCP probe |
| `ocr` down or busy | Uploads are still saved. Text-layer reading, OCR and rendering return `ocr_unavailable`; the owner can enter values by hand (C3) or retry. A background Ask me index pass gets `503 busy` and retries later. `/system` shows the service from its `/healthz` probe |
| `ocr` child exceeds a limit | The process group is killed; the request answers `pdf_too_large` or `ocr_timeout`. Nothing persists, because the tmpfs directory is removed in `finally` |
| `receiver-relay` down | The iPad cannot connect, as when the receiver is down today. Exports are idempotent and are re-sent. Docker restarts the relay. If the relay is not adopted (3.2), this row does not apply |
| Recovery-key hand-off or confirmation abandoned | `handoff` and `keyin` files older than 10 minutes are deleted unread. A pending public key is discarded after 24 hours and the previous key stays active (7.4) |
| Restore started on a non-empty store | `health-worker` re-checks and refuses with `not_empty` before touching any secret (7.3 step 4.2) |

## 13. Privacy and threat summary

This is an input for CONT-18 security review. It is not a substitute for it.

| Threat | Control |
|---|---|
| Container escape or host control through Docker | No socket. Non-root users (PostgreSQL as 70:70), `cap_drop ALL`, `no-new-privileges`, read-only root filesystems. Policy test refuses privileged, host namespaces, devices, unconfined profiles and `extra_hosts` (2.6) |
| Research parser compromise reaching health data | Separate worker without `phi_local` credentials. Row-level security in `phi_ops`. **Internal networks only**, so it cannot reach the dashboard as the owner (H1 probe, 3.4) |
| Research parser compromise exfiltrating or pivoting | Only route out is `egress-proxy` listener 3128: allow-listed names on 443, resolved and checked by the proxy, private and Docker addresses refused, IP literals refused (3.4) |
| Proxy compromise | It holds no secret and no volume; its only peers are the two internal proxy networks and the internet. It parses a CONNECT line only. A compromised proxy could reach the dashboard's published port (it is on a routed network). **The same holds for a compromised `receiver-relay`. Both are accepted under RC1 as a lead extension (rev. 4, informational item 11)**; they are kept small, standard-library only and secret-less to make that unlikely |
| PDF parser exploit (poppler, Tesseract) | Runs only in `ocr` and `ocr-render`: no secrets, no volumes, each on its own internal network with the dashboard only, `prlimit` and process-group kill per child, `pdfinfo` pixel cap. The dashboard sends bytes from memory and has no PDF tools (8.1) |
| Saved values the owner never checked (OCR_AGREEMENT C4) | In container mode, rows the ADR-014 cross-check agrees are saved without an owner check, whatever the OCR engine; this was so before agreement mode. They are labelled machine-checked and listable by `agreement` and the egress page hashes (C5). The two readings come from different processes, `ocr` and the single-use `ocr-render` (C1), so one compromise cannot make both agree. Agreement mode (`PHI_OCR_ENGINE=tesseract`) is off by default (8) |
| Upload parser exploit in the receiver | Receiver internal-only behind `receiver-relay` (if adopted, 3.2), so it cannot reach the dashboard's published port. It still holds `phi_app` and `store-key` by design |
| Dashboard dialling out directly | Outbound names do not resolve (`dns: 127.0.0.1`); clients use the proxy. Residual: an IP literal over the edge route (RC15) |
| Cross-site or rebinding attack on the dashboard | Host, Origin and Sec-Fetch-Site checks unchanged. `no-store`. Fixed CSP |
| Local program or container as owner | RC1. Accepted by the owner, 12 Dec 2026 |
| Update check leaking information | Constant registry, OSV and GitHub queries. The package list is public build information. No personal data, no account. Separate allowlist, `research-worker` only |
| Static secrets spread across volumes (rev. 4, H-1, M-6) | The six restorable secrets have one home (`secrets-core`) and one writer after creation (`health-worker`), which seeds the receiver and dashboard copies; `init` holds only group `10004`; no consumer has write on any secret volume |
| One-shot channel abuse (rev. 4, M-2, M-3) | Writer-owned tmpfs volumes; reader has group read only; consumption acknowledged in `ops.oneshot_ack` and deleted by the writer; safe open with `O_NOFOLLOW`, `O_EXCL`, `O_NONBLOCK`, `fstat` (regular file, owner, size) and `dir_fd` |
| Recovery key replaced by someone at the keyboard or by a local program (rev. 4, M-1) | Rotation needs the current key; replaced banner and log row |
| Proxy resolution tricks (rev. 4, M-4) | AF_INET only, `ipv4_mapped` normalised, `is_global` required, explicit Docker Desktop list; `::ffff:127.0.0.1` in the H2 matrix |
| Concurrent requests inside `ocr` (rev. 4, L-4) | Same UID for all children: a compromised child could read or tamper with one concurrent request. No exfiltration route. Cross-check agreed rows are not owner-confirmed in container mode (C4, row above). RC19; `--limit-max-requests 50` on `ocr` (C2), and the AI's page images come only from the single-use `ocr-render` (C1, `--limit-max-requests 1`, policy test) |
| Secret disclosure through the web | Write-only API. Recovery key revealed once from a one-shot `handoff` file written by `health-worker`; the dashboard never holds `backup-key` or `store-key` for it (M7a). Typed recovery keys travel only through one-shot `keyin` files, never `phi_ops` or params (M7b). Token revealed only on explicit POST. Canary tests |
| Forged or tampered control rows | Code-only columns with CHECK patterns, JSONB allowlist trigger, RLS `WITH CHECK (source='web')`, `web_allowed` per kind (`migration.*` exec-only), worker re-validation against the in-code schema, 10-minute expiry, rate limits (M6, 4.2) |
| Tampered configuration or model files | Hosts are constants in code; `config-system` written only by `init`; `require_auth=scram-sha-256`; the dashboard keeps its own price table and checks model hashes against compiled pins (M1, M2, 4.11) |
| Backup root in a cloud-sync folder | Host paths passed in and validated; `backup_root_refused` (M3, 2.4) |
| Copying the `.env` key | stdin-only CLI, never through an agent's context (L7, 4.10) |
| Secrets in images | Allowlist `.dockerignore` and explicit `COPY`. Test: `docker history` and a filesystem scan for `.env`, `sk-or-` and key files find nothing |
| Personal data in logs or control tables | Code-only columns with CHECKs, a trigger, and the canary test |
| Backup theft | Encrypted sets. A set plus `backup-key` opens typed columns only; sealed content needs `store-key`, which is only in the envelope sealed to the owner-held recovery key (M7e, A-M8) |
| Disk theft | BitLocker or Device Encryption on the system drive (Docker disk) and the backup drive. Owner confirmation in the wizard |

`health-safety-reviewer` checks the System page copy, the OCR fallback wording and the migration messages. No health value appears on the page.

## 14. Test strategy

| Level | Content | Command |
|---|---|---|
| Unit | Scheduler: slots, DST, catch-up, pause, retry. Command state machine and exit-code mapping. Progress and log validators reject strings, floats and unknown keys. Trust rule: gateway allowed, other peers refused, `/healthz` only from loopback, Host and Origin unchanged, `PHI_PUBLIC_PORT`. Secrets API: write-only, modes, atomic replace, validation, fixed errors. Home-layout builder. Tesseract TSV to `@ocr-lines`. Poppler render caps | `uv run --locked pytest -q tests/unit/platform tests/unit/test_ocr_tesseract.py` |
| Integration (`--postgres`) | `phi_ops` migrations, roles and RLS, and separation in every direction. Two workers claiming with `SKIP LOCKED`. Exclusive groups. Stale-run recovery. Advisory lock. `init` idempotence on an empty and on an adopted database. Legacy import refusals. Backup over TCP as migrators, drill against a second disposable server. Secrets bundle round trip. SQLite import on a synthetic profile with failure injection and resume | `uv run --locked pytest -q --postgres tests/integration/platform tests/integration/localdb/test_maintenance.py` |
| Compose rehearsal (opt-in `PHI_TEST_COMPOSE=1`) | Project `phi-cont-check` with `compose.platform.test.yaml`, a temporary `<platform-home>`, data class `test`, ephemeral host ports (never 3110, 8743 or 8745), and the receiver on `127.0.0.1` with a synthetic profile for `127.0.0.1/32`. Checks: all services healthy; only two published ports (dashboard and `receiver-relay`); only `dashboard`, `egress-proxy` and `receiver-relay` on non-internal networks; `docker inspect` meets 2.6 for every container; no socket mount; DNS fails in postgres, receiver and health-worker; outbound TCP fails from health-worker; peer measurement for 3.1 and 3.2 recorded; a container on another network is refused by the dashboard and receiver; `host.docker.internal` probe recorded; `platform.selftest` run, cancel and pause; worker restart mid-run → `interrupted`; dashboard restart command; PostgreSQL stopped → receiver spools and drains; backup and drill from the web; restore into empty; canary sweep; `down -v` in `finally` | `uv run --locked pytest -q tests/integration/platform/test_compose_rehearsal.py` |
| **H1 probe and H2 hard gate** (rev. 3) | The full 3.4 matrix, run from **inside** each container with Python sockets on its real networks: from `research-worker`, `192.168.65.254:<dash>`, `host.docker.internal:<dash>`, the edge gateway, `<LAN IP>:8743`, `<LAN IP>:<dash>` and an arbitrary internet IP on 443 all fail; an allow-listed host through the proxy succeeds (fake upstream). The proxy refuses `CONNECT` to `host.docker.internal`, `192.168.65.254`, the LAN IP, a non-allow-listed name and port 80. The same direct set fails from `ocr` and `receiver`. Any "must fail" success fails the gate. Results go into STATUS.md. Gates CONT-21, ASKME-15 and EXAMS-16 | inside `test_compose_rehearsal.py`, marked `h2_gate`; reported separately |
| Egress proxy (unit) | Allowlist per listener, wildcard only where listed, IP literals refused (including `[::ffff:127.0.0.1]`), every refused range after resolution (fake resolver returning each, including IPv4-mapped forms and a `PHI_DOCKER_SUBNET` address), AF_INET-only resolution, connect to the checked address, idle close, log lines carry no path or header | `pytest -q tests/unit/platform/test_egress_proxy.py` |
| `ocr` sandbox | Peer other than the dashboard → 403. Oversized body, non-PDF, too many pages and an over-cap page size → refusals before rasterising. A child that exceeds CPU or memory is killed with its process group (a synthetic `sleep` child and an allocation child). `OMP_THREAD_LIMIT=1` in the child environment. Tmpfs empty after each request, including failures. Interactive request admitted while a background request holds a slot; background refused with `503 busy` after 30 s. `phi-core` has no `pdftotext`, `pdftoppm`, `pdfinfo` or `tesseract` | `pytest -q tests/unit/test_ocr_service.py`; the image check in CONT-01; rehearsal |
| Control-row hardening (M6) | Every CHECK rejects free text; the JSONB trigger rejects unknown keys, strings, floats, depth over 2, more than 64 keys and more than 4 KiB; `phi_ops_dashboard` cannot insert `source <> 'web'`; a `migration.*` command from the web is refused; a forged param is refused by the worker's re-validation; an expired command becomes `expired`; a command older than the worker instance is ignored; the service-command rate trigger fires | `pytest -q --postgres tests/integration/platform/test_ops_schema.py tests/integration/platform/test_worker.py` |
| Recovery key (M7, rev. 4 M-1, M-2, M-3, L-7) | Hand-off by `POST` only (a `GET` is 405); it reads the file once and acknowledges, `health-worker` deletes it; a second hand-off is 404; a planted symlink, FIFO, wrong-owner or oversize file in `handoff` or `keyin` is refused with its code and never read; rotation without the current key gives 403, with a wrong one 409, and a successful rotation shows the replaced banner and log row; a file older than 10 minutes is removed unread; a typed key with one wrong character is flagged in its group; a mismatched confirmation leaves the old key active; a rotation is inactive until confirmed; the restore key never appears in `phi_ops`, logs or responses (canary) | `pytest -q --postgres tests/integration/platform/test_backup_jobs.py -k recovery`; `pytest -q tests/unit/platform/test_system_routes.py -k recovery` |
| Host paths (M3) and trusted peers (L6) | `C:\Users\x\OneDrive\b`, a path inside `PHI_CHECKOUT` and each cloud marker are refused with `backup_root_refused`. `PHI_TRUSTED_PEERS` with a CIDR, a name or an address outside the subnet refuses start with `trusted_peer_invalid`; a gateway that differs from the subnet's first address refuses too | `pytest -q tests/unit/platform/test_home_layout.py tests/unit/platform/test_trust.py` |
| **A-M8** (revision 2) | Take a synthetic backup set. With only the set and `backup-key`, an attempt to open the envelope or decrypt one sealed Apple original, document and Ask me test row must fail. With the recovery key it succeeds | `pytest -q --postgres tests/integration/platform/test_backup_jobs.py -k m8` |
| Ledger and restore order (M6) | 7.5 test list | `pytest -q --postgres tests/integration/platform/test_backup_jobs.py -k ledger` |
| Browser | Playwright on the rehearsal stack, 320 and 1280 px, light and dark: services, jobs (progress, log tail, cancel), wizard steps with a fake OpenRouter key endpoint, secrets never echoed, recovery-key reveal once, token reveal, warnings (stale, backup age, three failures). No horizontal overflow | `PHI_TEST_BROWSER=1 PHI_TEST_COMPOSE=1 uv run --locked pytest -q tests/integration/platform/test_system_browser.py` |
| Migration rehearsal | A synthetic legacy profile (`create_profile` plus synthetic Apple uploads, documents, medicines, journal, planning and profile), scaled to 2 M samples. Full 9.4 runbook against the rehearsal stack: phases A to F, injected failure in one store then resume, refusal on a non-empty target, rollback to host mode on an ephemeral port serving the untouched legacy data, legacy hashes unchanged. Downtime measured | `PHI_TEST_COMPOSE=1 uv run --locked pytest -q tests/integration/platform/test_migration_rehearsal.py` |
| OCR comparison | Section 8 | `docker compose … run --rm ocr python -m api.ocr_eval --corpus /fixtures` plus the Windows baseline on the host |
| Existing suites | Unchanged and still required, including host mode until CONT-22 | the required checks in CLAUDE.md |

CI: `.github/workflows/platform.yml` builds both targets, runs the unit and integration suites, and runs the compose rehearsal without the browser on a Linux runner, with actions pinned by SHA and `contents: read`. The branch is local-only, so this job is written but not exercised until a push is authorised.

## 15. Rollback of the platform

| Stage | Rollback |
|---|---|
| Before cutover | Nothing on the PC has changed. Rehearsal projects are removed with `down -v` |
| After cutover | Section 9.5 |
| After a code update | Section 10, code rollback |
| Abandon the platform after the window closes | Restore the newest set into a host-mode PostgreSQL with the LOCAL_STORAGE runbook at tag `pre-container-cutover` |

## 16. BUILD task graph

Write paths are exclusive to their task. Tests run with `uv run --locked`, plus both Ruff commands from CLAUDE.md on the task's paths. "Rehearsal stack" means `compose.platform.yaml` with `compose.platform.test.yaml` under a throwaway project name.

| ID | Role | Depends on | Write paths | Acceptance | Validation |
|---|---|---|---|---|---|
| CONT-01 | devops-engineer | G1 | `containers/platform/Dockerfile`, `containers/platform/Dockerfile.dockerignore`, `containers/platform/platform.env.example` | Three targets (rev. 4: as built). Base `python:3.12-slim-trixie` and the PostgreSQL and Qdrant digests verified with `docker buildx imagetools inspect`. Apt packages from the dated snapshot (rev. 3), with `/app/VERSIONS.json` written. Non-root users 10001 to 10008. Secret mount points with the 2.5 owners and modes. `REVISION` argument and source-hash label. Image size measured. Nothing outside the allowlist in the context<br>**Rev. 3 additions:** `phi-core` for `init`, dashboard, receiver, relay, proxy and workers; `phi-web` for `ocr` only, and **`pdftotext`, `pdftoppm`, `pdfinfo` and `tesseract` absent from `phi-core`** (N1). `util-linux` (`prlimit`, `setsid`) in `phi-core`. Apt from snapshot.debian.org at `ARG DEBIAN_SNAPSHOT`, `[check-valid-until=no]`, `Acquire::Retries=5` (L3), replacing the unpinned trixie sources. uv via `COPY --from=ghcr.io/astral-sh/uv:0.12.14@sha256:<digest>` (L3). Users 10001–10008 (`init` 10005, proxy 10006, `ocr` 10007, relay 10008; L2). Mount points for `askme-ledger`, `recovery`, `handoff`, `keyin`, `config-system`, `config-ui` with the 2.5 owners and modes. `/app/VERSIONS.json` lists the snapshot timestamp<br>**Rev. 4 additions:** As built: three targets, `phi-core`, `phi-web` (metadata-only tag for the dashboard) and `phi-ocr` (only `ocr`, UID 10007, port 8080, `uvicorn --factory api.ocr_service:create_app`); users 10001–10008. Supersedes the rev. 3 "`phi-web` for `ocr`" item. Apt default is the live archive plus `APT_REFRESH`; the optional `DEBIAN_SNAPSHOT` must use `https://` URLs (as built it writes `http://`: follow-up). `POSTGRES_IMAGE` default equals the Compose digest `sha256:69bacad2…cd67` (17.12). Mount points: add `/run/phi/secrets/core` (`10004:10004`, `2770`); `secrets/dashboard` and `secrets/receiver` stay `10004:<consumer>` `2750`; add `secrets/dashboard-gen` and `secrets/receiver-gen` (`10005:<consumer>`, `2750`); `handoff` and `keyin` become reader-group-read-only (`2750`; their tmpfs `driver_opts` set the final owner and mode) | `docker build -f containers/platform/Dockerfile --target phi-web -t phi-web:check .`; `docker run --rm phi-web:check tesseract --list-langs` lists `eng` and `por`; `docker run --rm phi-web:check pg_dump --version` shows 17; `docker run --rm phi-web:check sh -c 'id -u; ls -a /app'` shows no `.env`; `docker run --rm phi-core:check sh -c 'command -v pdftotext pdftoppm pdfinfo tesseract'` exits non-zero; `docker run --rm phi-core:check prlimit --version`; `docker run --rm phi-ocr:check id -u` prints 10007 |
| CONT-02 | database-engineer | G1 | `src/api/platform/migrations/*.sql`, `src/api/platform/roles.py`, `tests/integration/platform/test_ops_schema.py`, `tests/integration/platform/test_roles.py` | 4.2 tables and CHECKs. Trigger rejects non-code text. RLS per worker. Role set of 4.3 and separation in every direction. Password verifiers never on argv<br>**Rev. 3 additions:** M6 in full (4.2): CHECK patterns on `service_command.service` and `outcome` (incl. `expired`), `setup_step.step` and `code`, `migration_step.store`, `phase` and `state`, `secret_status.verify_code`, `service_heartbeat.image_revision`; JSONB trigger (allow-listed keys from `job_kind.counter_keys`/`progress_keys`, integers only, depth 2, 64 keys, 4 KiB) on `params`, `counters`, `progress` and `counts`; RLS `WITH CHECK (source='web')` for `phi_ops_dashboard`; `job_kind.web_allowed` (false for `migration.*`); `BEFORE INSERT` rate trigger on `service_command`<br>**Rev. 4 additions:** `ops.oneshot_ack (channel, file_id, code, at)` with CHECKs on `channel` (`handoff_reveal`, `keyin_confirm`, `keyin_rotate`, `keyin_restore`) and `code` (`consumed`, `refused_type`, `refused_owner`, `refused_size`, `refused_link`); RLS: the dashboard role inserts only `handoff_reveal`, the health role only `keyin_*`; each writer role reads its channels | `pytest -q --postgres tests/integration/platform/test_ops_schema.py tests/integration/platform/test_roles.py` |
| CONT-03 | backend-engineer | CONT-02 | `src/api/localdb/migrate.py`, `tests/integration/localdb/test_migrate_schema_option.py` | `--schema ops` with class `ops`. `health` and `research` behaviour unchanged | `pytest -q --postgres tests/integration/localdb/test_migrate.py tests/integration/localdb/test_migrate_schema_option.py` |
| CONT-04 | backend-engineer | CONT-02 | `src/api/platform/__init__.py`, `worker.py`, `scheduler.py`, `jobs.py`, `job_modules.py`, `progress.py`, `ops_store.py`, `cli.py`, `tests/unit/platform/test_scheduler.py`, `test_commands.py`, `test_progress.py`, `tests/integration/platform/test_worker.py` | 4.4 to 4.7. Child processes with per-job credential paths. Cancel ladder. Exit-code table. Heartbeats. `platform.selftest` kind<br>**Rev. 3 additions:** M6 worker side: re-validate `params` against the in-code `params_schema` before building argv; refuse kinds with `web_allowed=false` from `source='web'`; mark commands older than 10 minutes `expired`; commit the claim before acting on `restart`/`exit`; ignore commands created before the instance start. L2: the docstring and tests state that per-child credential paths are not a boundary | `pytest -q tests/unit/platform`; `pytest -q --postgres tests/integration/platform/test_worker.py`; `pytest -q tests/unit/platform/test_commands.py -k 'expired or web_allowed or instance'` |
| CONT-05 | backend-engineer | CONT-04 (`ops_store`) | `src/api/platform/trust.py`, `serve.py`, `home_layout.py`, `src/api/local_sync.py`, `src/api/owner_request.py`, `src/api/localdb/config.py`, `tests/unit/platform/test_trust.py`, `test_home_layout.py`, `test_serve.py` | 3.1 and 3.2 in container mode. Host mode unchanged and still tested. Service host names allowed only when `PHI_RUNTIME=container`. Multi-socket bind. Receiver uploads paused and restarted via service commands<br>**Rev. 3 additions:** L6: `PHI_TRUSTED_PEERS` accepted only as single addresses inside the configured edge or relay subnet; gateway from `/proc/net/route` must equal the subnet's first address; else refuse start with `trusted_peer_invalid`. Service host names used only for outbound database and Qdrant settings, never TrustedHost or Origin. Receiver peer in container mode is the relay's static `relay-net` address (or the `edge-receiver` gateway without the relay) | `pytest -q tests/unit/platform/test_trust.py tests/unit/platform/test_home_layout.py tests/unit/platform/test_serve.py tests/unit/test_local_sync.py` |
| CONT-06 | backend-engineer | CONT-02, CONT-03, CONT-07 (backup API) | `src/api/platform/init.py`, `src/api/platform/secrets_registry.py`, `src/api/platform/legacy_secrets.py`, `tests/integration/platform/test_init.py` | 5.1 steps 1 to 8. Idempotent. Legacy import with conflict refusal. Pre-migration backup. Exit codes 0, 3 and 4<br>**Rev. 3 additions:** M2: `config-system` written only by `init` and rewritten when it differs; `config-ui` first-write only and validated; database and Qdrant hosts are constants in container mode; `require_auth=scram-sha-256` on every libpq connection. M3: host path strings validated, `backup_root_refused`. M7: `init` only checks presence of `recovery/recovery-public-key.json`, never writes it<br>**Rev. 4 additions:** L-9: `init` has `group_add: [10004]` only; it creates missing core secrets in `secrets-core` and never writes `secrets-receiver` or `secrets-dashboard`. The envelope members are exactly the six core secrets; everything else is regenerated. `config-ui` writes use the 2.5 safe-open rules (`O_NOFOLLOW`, `O_EXCL` temporary file, `fstat`, `dir_fd`). Creates `phi_migrator` and `phi_app`, then calls `roles.provision` / `roles.restore_membership` (`phi_app` granted to `phi_migrator` WITH INHERIT TRUE, SET FALSE; never `pg_signal_backend`), and creates `phi_local` with `CONNECT` revoked from `PUBLIC`. Mounts `askme-ledger` read-only and includes it in the pre-update set (M-5) | `pytest -q --postgres --qdrant tests/integration/platform/test_init.py`; `pytest -q tests/unit/platform/test_home_layout.py -k backup_root` |
| CONT-07 | database-engineer | CONT-02 | `src/api/localdb/maintenance.py`, `src/api/platform/backup_jobs.py`, `tests/integration/localdb/test_maintenance.py`, `tests/integration/platform/test_backup_jobs.py` | 7.1 to 7.5: TCP dumps as migrators with tmpfs passfile, `pre-update` kind, key envelope sealed to the recovery public key (M8, A-M8 test), Ask me ledger copy with `(count, head MAC)` and fail-toward-deletion, the close-door restore order (M6), latch stopped after restore, `phi_ops` in sets, drill against a second server, restore into empty, key rotation, off-site copy. Existing M4 and M5 tests still pass<br>**Rev. 3 additions:** M7: `recovery.issue` writes the pending public key and the one-shot `handoff/<file-id>.once` (13 groups with check characters); `recovery.confirm` reads and acknowledges the `keyin` confirm file and activates the pending key only on a match; stale hand-off and key-in files removed after 10 minutes, pending keys after 24 hours. M7b: `restore.into_empty` takes its key only from a `keyin_restore` file. M6: `health-worker` re-checks emptiness (`not_empty`). L5: envelope members by registry name, set ID in the signed manifest, `key_check` of the recovered `store-key` before any secret is replaced. Ledger chain verified only after `store-key` is unwrapped (7.3 step 4.6). L4: `migration-scratch` emptied on every exit path; retention never matches `legacy-profile-*`. M3: backup root validation in `health-worker`<br>**Rev. 4 additions:** H-1/M-6: `health-worker` seeds `secrets-receiver` and `secrets-dashboard` from `secrets-core` before it reports healthy, and propagates after restore and rotation. L-8: the 7.3 order (close the door with `REVOKE CONNECT … FROM PUBLIC, phi_app` and `pg_terminate_backend`, re-check emptiness while closed, then key check, then secrets). M-5: longest valid ledger chain across the live volume and every openable set; staged chain for the dashboard's re-seed; `key_generation` in the manifest. M-2/M-3: one-shot files with the safe-open rules and acknowledgement rows. **New tests:** (a) restore into empty, then an `init` re-run, then digest parity of every core secret across `secrets-core`, `secrets-receiver` and `secrets-dashboard`; (b) a planted symlink, FIFO, wrong-owner file and oversize file in `handoff` and in `keyin` are each refused with their code and never read; (c) ledger continuity A/B: set A, delete conversations, set B, restore A, and the conversations deleted before B stay deleted (and the reverse with a reset entry) | `pytest -q --postgres tests/integration/localdb/test_maintenance.py tests/integration/platform/test_backup_jobs.py`; `pytest -q --postgres tests/integration/platform/test_backup_jobs.py -k 'recovery or restore or ledger'`; `pytest -q --postgres tests/integration/platform/test_backup_jobs.py -k 'secrets_parity or oneshot or ledger_ab'` |
| CONT-08 | backend-engineer | CONT-04, CONT-25 | `src/api/platform/research_jobs.py`, `src/api/research/job.py` (progress hook only), `src/api/research/config.py` (config and key paths from environment, service hosts in container mode), `src/api/openrouter_client.py` (key-file path, no `.env` in container mode), `tests/unit/platform/test_research_jobs.py`, `tests/unit/research/test_config_container.py` | Research kinds in 4.1 wrap the existing commands. Progress keys allow-listed. Cancel ends in exit 2 and `cancelled`. Two synthetic owners still produce identical egress. No `phi_local` connection<br>**Rev. 3 additions:** M1: the dashboard keeps its own price and ZDR table refreshed over the proxy and never reads the worker's `ai/model-prices.json`; model files verified by size and SHA-256 against compiled pins on every load (`model_hash_mismatch`). M2: research hosts are code constants in container mode. H1: every research HTTP client sets `HTTPS_PROXY=http://egress-proxy:3128`; the existing allow-listed egress module stays as the inner check. Must finish after CONT-25 | `pytest -q tests/unit/platform/test_research_jobs.py tests/unit/research`; `pytest -q --postgres --qdrant tests/integration/research/test_job.py`; `pytest -q tests/unit/research -k 'proxy or model_hash or prices'` |
| CONT-09 | backend-engineer | CONT-04, CONT-05 (same file `local_sync.py`, sequenced after) | `src/api/platform/system_routes.py`, `src/api/platform/secrets_api.py`, `src/api/local_sync.py` (router mount and `/system` page routes only), `tests/unit/platform/test_system_routes.py`, `tests/unit/platform/test_secrets_api.py`, `tests/unit/platform/test_cli.py` | Section 6 API and 5.3. Write-only secrets. Reveal-once recovery key through the `health-worker` hand-off (rev. 3 M7; the dashboard never generates it). Token reveal over POST. Rate limits. Revision 2 adds: sharing routes with confirmation and share-log rows (M2(a)); velocity settings (M1); 5-minute key-status cache with label and "no limit" (L5). Canary not in any response<br>**Rev. 3 additions:** M7a/b: reveal queues `recovery.issue` and returns the key once from the hand-off (`GET setup/recovery-key/handoff`, then 404); confirm and `POST restore/key` write one-shot `keyin` files and never put the key in `phi_ops`, params or logs. N5: velocity settings read and written in `askme_setting` (`phi_local`), not `research-ui.json`. L7: `python -m api.platform.cli secret set <name>` reads one line from stdin only, rejects argv values, prints only a result code, then the `GET /api/v1/key` result code. Dashboard OpenRouter clients use `HTTPS_PROXY=http://egress-proxy:3129`<br>**Rev. 4 additions:** L-7: hand-off is `POST` with the exact-Origin and same-origin checks (a `GET` is 405). M-1: `POST setup/recovery-key/rotate` needs `{current_key}` when an active key exists; **test: rotation without the old key gives 403, with a wrong old key 409**; replaced banner field in `GET overview`. ASK_ME C13: any route that queues a reset deleting Ask me conversations calls `askme.ledger.record_reset(scopes)` first and refuses with `ledger_unavailable` if it fails. Writes to `keyin` use the safe-open rules | `pytest -q tests/unit/platform/test_system_routes.py tests/unit/platform/test_secrets_api.py tests/unit/test_local_sync.py`; `pytest -q tests/unit/platform/test_cli.py -k secret_set`; `pytest -q tests/unit/platform/test_system_routes.py -k 'rotate or handoff or reset'` |
| CONT-10 | frontend-engineer | Section 6 contract (no code dependency) | `src/api/system_ui.html`, `src/api/system_ui.js`, `src/api/system_ui.css` | Section 6 page and 5.2 wizard. `textContent` only. 320 and 1280 px, light and dark. Allowlisted reason codes mapped to fixed text. **Revision 2 additions (additive):**<br>• Sharing panel with the latch state, **Stop all sharing now** and a **Resume sharing** confirmation dialog.<br>• Key label, `set_at`, "no limit" and the **key changed** banner.<br>• Ask me velocity and $2/hour alert settings beside Spend.<br>• Recovery-key copy: "shown once, not stored on this PC", the button **Rotate recovery key**, and the warning about backups made before it was saved<br>**Rev. 3 additions:** Recovery-key retype of the **whole key** with a per-group check-character indicator; reveal reads the hand-off once and the page says it cannot be shown again; rotation shows "pending until confirmed". Latch and sharing panel (unchanged). Key label and "no limit" (unchanged). Velocity settings now saved to the `askme-velocity` route backed by `phi_local` (N5; same UI). Fixed text for new codes: `backup_root_refused`, `trusted_peer_invalid`, `not_empty`, `envelope_member_unknown`, `model_hash_mismatch`, `ocr_unavailable`, `expired`. "Restore incomplete" banner. `migration-scratch` non-empty warning. Services list includes `egress-proxy`, `ocr` and `receiver-relay`<br>**Rev. 4 additions:** "Recovery key replaced at <time>" banner with dismiss; rotation form asks for the current key first and maps 403 and 409 to fixed text; `ledger_unavailable` text | `node --check src/api/system_ui.js`; Chromium harness against intercepted `/v1/system` answers |
| CONT-10b | frontend-engineer | CONT-10; any concurrent nav edit (ADR-022) finished first | The nav block of every `src/api/*.html` page | "System" entry on every page, same position and style | `node --check` on touched scripts; browser smoke of three pages |
| CONT-11 | ai-engineer | CONT-01 | `src/api/ocr_tesseract.py`, `src/api/pdf_render_poppler.py`, `src/api/ocr_eval.py`, `src/api/clinical_exams.py` (engine selection and renderer dispatch only), `tests/unit/test_ocr_tesseract.py`, `tests/unit/test_pdf_render_poppler.py`, `tests/fixtures/ocr_synthetic/**`, `src/api/ocr_service.py`, `tests/unit/test_ocr_service.py` | Section 8 conversion and rendering with the same caps and output types. `PHI_OCR_ENGINE`. Synthetic corpus generator. Windows path unchanged. Revision 2 (L1): PDF copies and page images only via `NamedTemporaryFile` or `TemporaryDirectory` under `/run/phi/transient`, with `pdftoppm` and `tesseract` run through `_extract`'s bounds<br>**Rev. 3 additions:** M5 and N1: the code runs **inside the `ocr` service**. `src/api/ocr_service.py` serves `POST /v1/text`, `/v1/ocr`, `/v1/render` and `GET /healthz`, accepts only the dashboard peer, and holds the client functions (`remote_text`, `remote_ocr`, `remote_render`, `PHI_OCR_URL`). `pdfinfo` page-count, page-size and 40-megapixel cap before rasterising (`pdf_too_large`). Every child under `setsid` plus `prlimit` (AS tuned so 2 × AS fits 768 MB, CPU 60 s, FSIZE 128 MiB, NOFILE 64) with `OMP_THREAD_LIMIT=1`; timeout kills the process group. `MAX_CONCURRENT = 2` with interactive priority over `background` (at most one background slot, `503 busy` after 30 s). The dashboard sends decrypted bytes from memory and writes no temporary file; tmpfs use only inside `ocr`. `clinical_exams` dispatches text, OCR and render to the client in container mode<br>**Rev. 4 additions:** L-1: bind the `ocr-net` address only; dashboard-only peer check that fails closed when the name does not resolve to one `ocr-net` address; `/healthz` also from the container's own address. ASK_ME C12: the client counts interactive calls in flight and holds background calls while any is in flight (in addition to the service-side priority). Run as `uvicorn --factory api.ocr_service:create_app` on 8080 | `pytest -q tests/unit/test_ocr_tesseract.py tests/unit/test_pdf_render_poppler.py tests/unit/test_clinical_exams.py`; `pytest -q tests/unit/test_ocr_service.py` |
| CONT-12 | ai-engineer, with qa-engineer | CONT-11 | `tests/fixtures/ocr_synthetic/RESULTS.md` | Section 8 comparison run on the Windows host and in `phi-ocr`. Gate result stated. health-safety-reviewer has seen any new wording | Commands and the counts table in the handback |
| CONT-13a | backend-engineer | CONT-04 | `src/api/platform/legacy_import.py` (framework, phases A to C, F), `src/api/platform/legacy_apple.py` (replay), `tests/integration/platform/test_legacy_apple.py` | Replay in `received_at` order with receipt times. Idempotent. Counts and originals match<br>**Rev. 3 additions:** L4: `migration-scratch` emptied in `finally` and again at worker start; `/system` warning while non-empty; `migration.*` kinds registered with `web_allowed=false` | `pytest -q --postgres tests/integration/platform/test_legacy_apple.py` |
| CONT-13b | backend-engineer | CONT-13a (framework) | `src/api/personal_clinical.py` (`export_all`), `src/api/localdb/clinical_store.py` (`import_all`), `tests/integration/platform/test_legacy_clinical.py` | IDs, timestamps, revisions, document bytes, reviews, cross-check and egress rows preserved. Refuses a non-empty target | `pytest -q --postgres tests/integration/platform/test_legacy_clinical.py` |
| CONT-13c | backend-engineer | CONT-13a | `export_all` in `src/api/personal_profile.py`, `training_preferences.py`, `medicines.py`, `journal.py`, `planning_store.py`; `import_all` in `src/api/localdb/profile_store.py`, `training_store.py`, `medicine_store.py`, `journal_store.py`, `planning_store.py`; `tests/integration/platform/test_legacy_records.py` | STORAGE-14 items carried (9.1). Every field round-trips | `pytest -q --postgres tests/integration/platform/test_legacy_records.py` |
| CONT-13d | qa-engineer | CONT-13a, CONT-13b, CONT-13c | `src/api/platform/legacy_verify.py`, `tests/integration/platform/test_legacy_verify.py` | 9.3 checks in memory. Only counts stored. A planted single-field difference is detected | `pytest -q --postgres tests/integration/platform/test_legacy_verify.py` |
| CONT-14 | devops-engineer | CONT-01, CONT-05, CONT-06, CONT-25 (proxy code), CONT-11 (`ocr` code) | `compose.platform.yaml`, `compose.platform.migrate.yaml`, `compose.platform.test.yaml`, `infrastructure/platform/**` (PostgreSQL and Qdrant entrypoint wrappers reading the secret volumes), `tests/unit/platform/test_compose_policy.py` | Section 2 in full, including the `askme-ledger` volume (dashboard read-write, health-worker read-only) and a single dashboard process (L3). Images named `phi-core:${PHI_REV:?}`, `phi-web:${PHI_REV:?}` and `phi-ocr:${PHI_REV:?}` with `REVISION` and `APT_REFRESH` passed through. Policy test parses the files: no socket, no host path outside 2.4, every hardening key, only two published ports, internal networks. Volumes adopted by name<br>**Rev. 3 additions:** Services `egress-proxy`, `ocr` and `receiver-relay` (2.1), networks of 2.3 (`egress-out`, `proxy-research`, `proxy-dashboard`, `relay-net`, `ocr-net`; `research-worker`, `ocr` and `receiver` internal-only), volumes of 2.4 (`config-system`, `config-ui`, `recovery`, `handoff`, `keyin`; `migration-scratch` only in the migrate overlay, L4). PostgreSQL and `pg-drill` as `70:70` with no `cap_add` (L1). Dashboard single process (L3). Dashboard and research-worker `HTTPS_PROXY` set; dashboard `dns: [127.0.0.1]`. `PHI_CHECKOUT`, `PHI_BACKUP_ROOT`, `PHI_BACKUP_COPY_ROOT` and `USERPROFILE` passed as strings to `init` and `health-worker` (M3). Policy test also refuses `privileged`, `network_mode: host`, `pid: host`, `ipc: host`, `devices`, unconfined seccomp or AppArmor, and `extra_hosts` (L3), and asserts that only the three named services are on non-internal networks. Confirms the `com.docker.backend.exe` path for the M4 rule<br>**Rev. 4 additions:** Policy test also asserts (L-6): exact membership of each internal network (`ocr-net` = {dashboard, ocr}; `proxy-research` = {research-worker, egress-proxy}; `proxy-dashboard` = {dashboard, egress-proxy}; `relay-net` = {receiver-relay, receiver}; `drill` = {pg-drill, health-worker}); `HTTPS_PROXY` set and **no `HTTP_PROXY`** on the dashboard and `research-worker`; `NO_PROXY=postgres,qdrant,ocr,127.0.0.1`; the `ocr` tmpfs is `uid=10007`, `mode=0700`; the relay binds the edge address only (its listen address is the `edge-receiver` static address, not `0.0.0.0`); **only `ocr` uses `phi-ocr`**, and only the dashboard uses `phi-web`; `handoff` and `keyin` are `driver_opts.type: tmpfs` volumes with the 2.4 owner and mode; `secrets-core` mounted only by `init` and `health-worker`; `init`'s `group_add` is exactly `[10004]`; `receiver` and `dashboard` `depends_on` `health-worker: service_healthy`; one PostgreSQL digest, equal to the Dockerfile's `POSTGRES_IMAGE`. Recommended: `ocr` command with `--limit-max-requests` (value set by the lead after CONT-16) | `docker compose -f compose.platform.yaml -f compose.platform.test.yaml config --quiet`; `pytest -q tests/unit/platform/test_compose_policy.py`; rehearsal stack `up -d --wait` then `down -v` |
| CONT-15 | devops-engineer | CONT-14 | `.github/workflows/platform.yml` | Builds, suites and headless rehearsal. Actions pinned by SHA, `contents: read` | `actionlint` if available; workflow runs on a future PR |
| CONT-16 | qa-engineer | CONT-04 to CONT-10b, CONT-14 | `tests/integration/platform/test_compose_rehearsal.py`, `tests/integration/platform/test_system_browser.py` | Section 14 rehearsal and browser rows. Peer measurements and the `host.docker.internal` result reported. **H2 hard gate (3.4)** run and reported per container and path. A "must fail" path that succeeds blocks CONT-21 until the cause is fixed and the gate re-run (CONT-25 is now built regardless)<br>**Rev. 3 additions:** The **H1 probe from inside `research-worker`** and the full 3.4 matrix (14, "H1 probe and H2 hard gate"). The same direct set from `ocr` and `receiver`. The relay rehearsal for CONT-27 (published port, TLS pass-through, an 8 MiB upload, spool on database outage), with an adopt or fall-back recommendation. `ocr` sandbox checks on the stack<br>**Rev. 4 additions:** `CONNECT [::ffff:127.0.0.1]:443` refused through the proxy; the `ocr` peer check refuses another container on a temporary extra network; `ocr` restart time measured for the `--limit-max-requests` decision | The two commands in section 14 |
| CONT-17 | qa-engineer | CONT-13d, CONT-16 | `tests/integration/platform/test_migration_rehearsal.py`, `tests/fixtures/legacy_profile/**` | 9.4 rehearsed end to end at 2 M synthetic samples, including failure, resume, refusal and rollback. Downtime measured | The command in section 14 |
| CONT-18 | security-engineer, code-reviewer, health-safety-reviewer | CONT-12, CONT-16, CONT-17, CONT-24 | none (read-only) | No unresolved Critical or High. Medium findings dispositioned. System page, OCR and migration wording approved | Review reports |
| CONT-19 | technical-writer | CONT-18 | `README.md` (run, update, stop, recovery), `docs/runbooks/CONTAINER_CUTOVER.md`, `docs/architecture/HEALTH_AUTO_EXPORT.md` (startup, firewall, certificate, token sections), `docs/security/RECOVERY.md`, `docs/adr/README.md` (ADR-021 entry) | Commands of section 10. Runbook of 9.4 and 9.5 with the firewall line. Recovery key. Nothing implies a script<br>**Rev. 3 additions:** M4 firewall rule with `-RemoteAddress <profile network CIDR>` and the removal of the legacy python rule at window close. L7 key-copy line (owner runs it; no agent sees the value) and the key-side limit advice. `PHI_CHECKOUT` in every command. `migration.*` via `docker compose exec` only | `uv run --locked python scripts/validate_framework.py` |
| CONT-20 | devops-engineer | Decision C5; CONT-19 | `health.cmd`, `scripts/health_system.ps1` (removed), `compose.local-health.yaml` (refusal header), `scripts/local_storage.py` (`start` refuses when the platform project exists) | No path left that recreates the storage project with old settings | `pytest -q tests/unit/test_local_storage*.py` (or the existing local storage tests); `docker compose -f compose.local-health.yaml config` shows the header |
| CONT-21 | lead with owner | CONT-20; G3 for every PC change | none in the repo | Section 9.4 steps 0 to 16<br>**Rev. 3 additions:** Runbook steps as amended in rev. 3: M4 rule and broad-rule check, `migration.*` only via exec, optional L7 key copy run by the owner, `migration-scratch` removed after step 12, H2 gate evidence present before step 1 | Evidence table in STATUS.md |
| CONT-23 | backend-engineer | CONT-04, CONT-08 (egress allowlist module), CONT-01 (`VERSIONS.json`) | `src/api/platform/update_check.py`, `src/api/platform/update_hosts.py` (separate allowlist), `tests/unit/platform/test_update_check.py`, `tests/fixtures/update_check/**` | Section 10.3: registry digest lookups, OSV batches for `PyPI` and `Debian:13`, Qdrant release lookup. Findings replace `ops.update_finding` atomically. Fake transport proves only the three update hosts are contacted, with no personal data, and nothing is changed by the check. The `/system` updates panel data appears in `GET overview` | `pytest -q tests/unit/platform/test_update_check.py` |
| CONT-24 | qa-engineer | CONT-16, CONT-23 | `tests/integration/platform/test_update_flow.py` | Rehearsal stack built at revision A, then rebuilt at B with one migration. Pre-update set present before the migration applied. Drill queued. One revision shown. Roll back to A's tag → `schema_ahead` refusal. Restore of the pre-update set plus A starts cleanly | `PHI_TEST_COMPOSE=1 uv run --locked pytest -q tests/integration/platform/test_update_flow.py` |
| CONT-25 (mandatory, rev. 3 H1) | backend-engineer | CONT-01 | `src/api/platform/egress_proxy.py`, `src/api/platform/egress_allowlists.py`, `tests/unit/platform/test_egress_proxy.py` | 3.4: two listeners (3128 research allowlist, 3129 `openrouter.ai` only), each bound to its own network address; `CONNECT host:443` only, exact match or the one listed wildcard; IP literals refused; resolution by the proxy with refusal of RFC 1918, 127/8, 169.254/16, 100.64/10, 192.168.65.0/24, the host-gateway address, IPv6 loopback, link-local and ULA; connect to the checked address; no TLS inspection; 5-minute idle close; logs carry listener, host, code and bytes only; standard library only. **Lands before CONT-08 and CONT-14 finish.** The compose service is part of CONT-14<br>**Rev. 4 additions:** M-4: AF_INET-only resolution, `ipv4_mapped` normalisation, `is_global` required, the explicit Docker Desktop list and optional `PHI_DOCKER_SUBNET` | `pytest -q tests/unit/platform/test_egress_proxy.py`; both Ruff commands on the paths |
| CONT-26 (withdrawn, rev. 3) | — | — | — | The isolated extractor is now the mandatory `ocr` service, built in CONT-11 (code) and CONT-14 (compose). The ID is not reused | — |
| CONT-27 (rev. 3 M8; adopted if the CONT-16 relay rehearsal passes) | backend-engineer (relay), devops-engineer (compose) | CONT-01; compose wiring after CONT-14 | `src/api/platform/tcp_relay.py`, `tests/unit/platform/test_tcp_relay.py` | 3.2: asyncio TCP pass-through from the `edge-receiver` address to `receiver:8743` only; no TLS termination, no parsing, no secrets; target is a fixed name resolved on `relay-net`; per-connection idle timeout 120 s and a 64-connection cap; logs carry counts and codes only. If the rehearsal fails, the lead records the fall-back (receiver on `edge-receiver`) and the residual in RC16<br>**Rev. 4 additions:** The relay listens on the `edge-receiver` static address only | `pytest -q tests/unit/platform/test_tcp_relay.py`; the CONT-16 relay rehearsal |
| CONT-22 | backend-engineer | Owner closes the rollback window (C4) | `scripts/register_local_health.ps1`, `scripts/ocr_windows_pdf.ps1`, `scripts/render_windows_pdf.ps1`, `scripts/run_local_sync.py` host serve paths, the host-mode branch of `trust.py`, `compose.local-health.yaml`, `compose.mobile-health*.yaml`; SQLite stores per STORAGE-16 | One runtime. The mobile service lives only in `compose.platform.yaml`<br>**Rev. 3 additions:** Remove the legacy python firewall rule for 8743 (owner, administrator) as part of closing the window (M4) | Full required checks |

**Parallel start after G1.** CONT-01, 02, 10 and 11 (all four already running). CONT-25 and CONT-27 code can start once CONT-01 exists.

**Then.**

- CONT-03, 04 and 07 follow 02.
- 05 and 08 follow 04.
- 13a follows 04, then 13b and 13c in parallel, then 13d.
- 06 follows 03 and 07.
- 25 follows 01 and must land before 08 and 14 finish.
- 14 follows 01, 05, 06, 11 (the `ocr` code) and 25.
- 27's compose wiring follows 14; its adoption follows the 16 relay rehearsal.
- 09 follows 05.
- 23 follows 04 and 08.
- 24 follows 16 and 23.

**Shared files, sequenced by the lead.**

- `src/api/local_sync.py`: CONT-05, then CONT-09. Any ADR-022 or ADR-023 mount comes after.
- `src/api/research/config.py`: CONT-08. Ask me config work waits or rebases on it.
- `compose.platform.yaml`: CONT-14 owns it; CONT-25 and CONT-27 compose additions go through CONT-14 or follow it, never in parallel.
- `src/api/clinical_exams.py`: CONT-11 (dispatch only). It is currently modified in the working tree by another task; the lead sequences them.
- `src/api/localdb/migrate.py`: CONT-03 only.
- Page nav: CONT-10b and the Ask me nav task, one at a time.
- `src/api/platform/job_modules.py`: CONT-04 creates it. Features append one line each, in order.

**Real data.** None is needed before CONT-21.

## 17. Risks

| ID | Risk | Mitigation |
|---|---|---|
| RC1 | Local programs and other containers can act as the owner on 127.0.0.1:3110. **Measured by the platform review:** any container on a non-internal network, from any project, arrives through `host.docker.internal` or `192.168.65.254` as the same gateway peer as the owner's browser; `extra_hosts` does not stop the raw address | **Accepted by the owner on 12 Dec 2026** (no login). Platform side reduced in rev. 3: every untrusted-input container is internal-only; only the dashboard, `egress-proxy` and `receiver-relay` are routed (2.3). Remainder: other projects' containers, `mobile-api` if started, local programs. Re-measured by the H2 gate |
| RC13 | Updates are detected but not applied until someone runs the command, so a known advisory can stay unfixed | Weekly check, warning on `/system` for critical and high findings, lead target of 7 days. Pre-update backup and tag rollback make applying cheap |
| RC14 | The update check is new egress (registry, OSV, GitHub) | Constant queries and public package lists only, separate allowlist, `research-worker` only. ADR-021 records it as an ADR-002 exception |
| RC2 | The LAN subnet check moves from the app to the firewall | Rule scoped by `-RemoteAddress <profile network CIDR>`, `-LocalAddress`, `-Program` and `-Profile Private` (M4). The broad-rule check at cutover. Legacy python rule removed when the window closes. Token and TLS unchanged |
| RC3 | Receiver cannot bind if the LAN address is missing at start, and Docker does not retry | DHCP reservation. Visible on `/system`. One command fixes it. Behaviour measured in rehearsal |
| RC4 | Docker Desktop becomes a hard dependency for the dashboard and receiver | Start at sign-in. Spool and retries in the apps. Documented |
| RC5 | Client-address behaviour of Docker Desktop is from community reports, not vendor documentation | `PHI_TRUSTED_PEERS` override. Measured in CONT-16 before CONT-21 |
| RC6 | Rollback loses records added after cutover | Short window, owner re-sends. Reverse export not built |
| RC7 | Tesseract reads scans worse than Windows OCR | Comparison gate: Tesseract alone failed it (CONT-12), so the container default is `PHI_OCR_ENGINE=none`, with manual entry and the vision cross-check as the fallback (C3). Agreement mode (OCR_AGREEMENT, ADR-024) passed its own gate (OCR-AGREE-10, 0 wrong values accepted): Tesseract rows are never offered as values and are saved only when the AI reading agrees in full. It is switched on per PC in `platform.env` after OCR-AGREE-12 and the owner's agreement (8) |
| RC8 | Memory: e5-large can be loaded in the dashboard and the research worker at once (about 2.5 GB each) | Lazy load, `mem_limit`, Docker Desktop memory at least 8 GB. Measured in rehearsal |
| RC9 | Key envelope and dumps share one backup folder. **Stated precisely (M7e):** someone with a set and `backup-key` (from the `secrets-health` volume) can read the typed columns in the dumps (values, dates, names, units), but **no sealed content** (documents, Apple originals, Ask me turns, journal entries), because `store-key` is only inside the envelope, which only the owner-held recovery key opens. Losing the recovery key loses everything after a Docker reset | One key to keep, full retype with check characters at issue, rotation active only after confirmation. Disk encryption covers the volume holding `backup-key`. A-M8 test |
| RC15 | The dashboard has a routed edge network, so code running in it could dial an IP literal directly and bypass the proxy | Outbound names do not resolve there; its clients use the proxy; it no longer parses PDFs (8.1). Accepted residual; a host-side block is not possible without a Docker Desktop feature |
| RC16 | The receiver relay is unverified on Docker Desktop (published port, TLS pass-through, 8 MiB uploads, spool) | CONT-16 rehearsal before adoption. Fall-back: receiver on `edge-receiver`, with the receiver-reaches-dashboard path recorded as residual |
| RC17 | Live-archive builds are not bit-for-bit reproducible, and an optional snapshot build can be slow or rate-limited (rev. 4, L-5) | Installed versions recorded in `VERSIONS.json` and checked by OSV; the previous image tag keeps running; `DEBIAN_SNAPSHOT` available for a reproducible rebuild; `Acquire::Retries=5`. Builds are infrequent |
| RC18 | The `ocr` service's limits (768 MB, 2 jobs, `prlimit` AS) may be too tight for large scans | CONT-11 measures on the synthetic corpus; a refusal is a clear `pdf_too_large` or `ocr_timeout` with manual entry as the fallback |
| RC19 | Inside `ocr`, all children share UID 10007, so a parser exploit could read or tamper with one concurrent request and persist until the process restarts (rev. 4, L-4) | No exfiltration route (internal network, dashboard-only peer, no secrets); at most two jobs at once. The owner confirms values except rows the ADR-014 cross-check agrees, which in container mode are saved without an owner check whatever the engine (OCR-AGREE-02 M1, C4); the owner check was never the control for them. Built: C1, the single-use `ocr-render` draws the AI's page images, so they never come from `ocr`; C2, `ocr` runs `--limit-max-requests 50` and the Compose policy test asserts both limits, `init`, restart policy and health checks; C3, rehearsed (sleeper gone after one render, restart latency within the client's 20 s wait); C5, page hashes in the egress log. Agreement mode stays off until OCR-AGREE-12 passes G2 |
| RC20 | Proxy or relay compromise reaches the dashboard's published port (both are on routed networks) | Accepted under RC1 as a lead extension (rev. 4). Both are small, standard-library only, secret-less and parse almost nothing |
| RC21 | The recovery key passes through tmpfs-backed volumes, which the Docker VM may page to its swap file (rev. 4, M-2) | Files live seconds to minutes and are deleted on acknowledgement or after 10 minutes; the system drive is encrypted (ADR-015 D1) |
| RC10 | Docker Desktop updates or reset change networking or wipe volumes | Daily encrypted backups outside Docker. Restore into empty from the web |
| RC11 | `compose.local-health.yaml` or old tooling recreates the storage project | CONT-20 refusals. Storage task disabled at cutover |
| RC12 | Migration import code is new and touches every store | Contract-level reuse, verification by payload digests, read-only source, rehearsal at scale |

## 18. Decisions for the owner

| ID | Decision | Recommendation |
|---|---|---|
| C1 | **Decided by the owner on 12 December 2026:** no login ("no necessary login now, running on my computer only and do not need login/auth"). Residual risk RC1 is accepted. The upload-token reveal follows from that boundary | Recorded. Nothing further is needed |
| C2 (accepted by the lead as recommended) | Keep generated secrets inside Docker volumes and keep one recovery key yourself, shown once, instead of keeping key files in `%LOCALAPPDATA%` | Accept. Each service sees only its own secrets, and one key restores everything after a Docker reset. **What protects what (M7e):** the store key is wrapped by your recovery key inside each backup's key envelope. A stolen backup plus the backup key that sits on this PC shows typed values, dates and names, but cannot open documents, Apple originals, Ask me conversations or journal entries; those need your recovery key |
| C3 (accepted by the lead as recommended) | If Tesseract misses the comparison gate, either switch anyway with scanned PDFs going to manual entry (plus the optional AI cross-check), or delay the move until OCR is tuned | Do not delay the move. Text PDFs are unaffected, and scanned reports can still be entered by hand |
| C4 (accepted by the lead as recommended) | When the rollback window closes, and when the disabled Windows tasks and the legacy profile may be removed | After 30 days of normal use and two passing restore drills. Deleting the old profile stays your action |
| C5 (accepted by the lead as recommended) | Retire `health.cmd` and `scripts/health_system.ps1`, replacing them with the documented Docker commands, or keep `health.cmd` as a one-line alias for the update command | Retire both. They start the Windows tasks and the old storage project, which would conflict with the containers |

The update mechanism (section 10) is the lead's decision, per the owner's instruction of 12 December. Section 10 recommends it.

Engineering defaults, not owner decisions: network subnets, user IDs, memory limits, poll intervals, retention of `ops` rows, drill schedule, and the OCR gate thresholds.

## 19. References (checked 12 December 2026)

- Docker Desktop networking (port binding to a specific address, localhost default option, firewall rules on `com.docker.backend`): https://docs.docker.com/desktop/features/networking/
- Docker Desktop settings (start at sign-in, 2375 exposure, usage statistics, host networking listed for Mac, WSL integration): https://docs.docker.com/desktop/settings-and-maintenance/settings/
- Compose secrets (file secrets are single-file bind mounts at `/run/secrets/<name>`): https://docs.docker.com/compose/how-tos/use-secrets/
- Compose services reference (restart policies): https://docs.docker.com/reference/compose-file/services/
- Volume subpath reports (Docker 26+, subpath must pre-exist, open issue): https://forums.docker.com/t/volume-subpath-in-docker-compose/143463 · https://github.com/moby/moby/issues/47687
- Client address not preserved on Docker Desktop for Windows (community reports): https://forums.docker.com/t/use-bridge-networking-instead-of-nat-in-docker-desktop-on-windows/147589 · https://forums.docker.com/t/services-that-need-to-know-source-ip-host-networking-only/141884
- Debian snapshot archive (dated `archive/debian/<timestamp>/` URLs; `check-valid-until=no` for older snapshots; HTTP-layer rate limiting): https://snapshot.debian.org/
- uv in Docker (pin by version and by SHA-256 digest with `COPY --from=ghcr.io/astral-sh/uv`): https://docs.astral.sh/uv/guides/integration/docker/
- PostgreSQL image (arbitrary `--user` as long as it owns `PGDATA`; `POSTGRES_PASSWORD_FILE`): https://hub.docker.com/_/postgres
- `prlimit` (util-linux: `--as`, `--cpu`, `--fsize`, `--nofile`, runs a command under the limits): https://man7.org/linux/man-pages/man1/prlimit.1.html
- Tesseract FAQ (`OMP_THREAD_LIMIT=1` disables multithreading; one single-threaded process per core for batch work): https://tesseract-ocr.github.io/tessdoc/FAQ.html
- Python `ipaddress` (`is_global`, `ipv4_mapped`; special-range tables changed in later releases): https://docs.python.org/3/library/ipaddress.html
- Uvicorn settings (`--limit-max-requests`: requests served before the process exits): https://github.com/encode/uvicorn/blob/master/docs/settings.md
- Python image tags (`3.12-slim` is trixie; `-slim-trixie` and `-slim-bookworm` variants): https://hub.docker.com/_/python
- Debian trixie `tesseract-ocr` 5.5.0: https://packages.debian.org/trixie/tesseract-ocr
- Debian trixie `tesseract-ocr-por` 4.1.0: https://packages.debian.org/trixie/tesseract-ocr-por
- Debian trixie `postgresql-client-17` 17.12: https://packages.debian.org/trixie/postgresql-client-17
- Qdrant releases (v1.20.3 latest, 1 December): https://github.com/qdrant/qdrant/releases
- OSV batch query API (`POST https://api.osv.dev/v1/querybatch`, package name, ecosystem and version): https://google.github.io/osv.dev/post-v1-querybatch/
- OSV ecosystem names (`PyPI`; `Debian` with a numeric release suffix such as `Debian:13`): https://ossf.github.io/osv-schema/
- Registry HTTP API (`HEAD /v2/<name>/manifests/<reference>` returns `Docker-Content-Digest`): https://distribution.github.io/distribution/spec/api/

## 20. Changes in revisions 2, 3 and 4

**Revision 2 (CONT-D2, first security review).**

- Re-baselined to `1e09e0e` (I3).
- M8: the recovery key is an owner-held key that seals a key envelope in each set; `backup-key` alone no longer opens everything (2.5, 7.1–7.4).
- M6: Ask me deletion ledger volume, its copy in each set, and the close-the-door restore order (7.3, 7.5).
- M2(a): the sharing latch lives in `phi_local` and every restore sets it to stopped (4.10).
- M1 (display): key label, "no limit", key-changed banner, velocity bound and a $2/hour alert (4.10, 6).
- H2: the hard rehearsal gate (3.4). L1: transient files on tmpfs. L3: one dashboard process. L5: key-status cache.
- Contracts: `research.intervals`, `askme.reindex` slot, migration numbers, ops migrations in `src/api/platform/migrations/` (4.9).

**Revision 3 (CONT-D3, platform security review; every finding accepted).**

| Change | Sections | Affects running task |
|---|---|---|
| H1: `egress-proxy` always built; `research-worker` internal-only; the dashboard's OpenRouter egress through listener 3129; never `extra_hosts` | 2.1, 2.3, 3.3, 3.4, 13, 14; CONT-25 now mandatory | CONT-01 (users, `util-linux`) |
| M5 and N1: separate secret-less `ocr` service on `phi-web`; dashboard on `phi-core` with no PDF tools; endpoints `/v1/text`, `/v1/ocr`, `/v1/render`; interactive priority; dashboard sends bytes from memory | 2.1, 2.2, 2.3, 8.1, 12, 14; CONT-26 withdrawn | **CONT-01, CONT-11** |
| M8: `receiver-relay`, receiver internal-only, adopted if rehearsal passes | 2.1, 2.3, 3.2; new CONT-27 | — |
| M7: recovery key issued by `health-worker` through a one-shot hand-off; full retype with check characters; `keyin` write-only channel for confirm and restore; pending key active only after confirmation; RC9 and C2 restated | 2.4, 2.5, 5.2, 6, 7.3, 7.4, 17, 18 | **CONT-10** |
| M6: CHECK patterns, JSONB trigger, RLS `WITH CHECK`, `web_allowed`, re-validation, expiry, instance-start rule, rate trigger; `restore.into_empty` re-checks emptiness | 4.2, 7.3, 9.4, 14 | **CONT-02** |
| M1, M2: dashboard's own price table and model-hash check; config split into `config-system` and `config-ui`; hosts as code constants; `require_auth=scram-sha-256` | 2.4, 4.11, 5.1 | — |
| M3: host backup-path validation (`backup_root_refused`), `PHI_CHECKOUT` | 2.4, 2.6, 10.1 | CONT-10 (message) |
| M4: firewall rule by profile CIDR; legacy python rule removed at window close | 3.2, 9.4, 9.5 | — |
| L1: PostgreSQL and `pg-drill` as 70:70. L2: `init` own UID; child processes not a boundary. L3: snapshot.debian.org, uv by digest, wider policy test. L4: `migration-scratch` overlay-only and emptied. L5: registry names, set ID, key check before replace. L6: trusted-peer validation. L7: stdin-only `.env` key copy | 2.1, 2.2, 2.4, 2.5, 2.6, 3.2, 4.10, 7.3, 9.4 | **CONT-01** (L2, L3) |
| Ask me re-check: N1 (above), N3 (latch read on every request, so a restore takes effect without restart), N5 (velocity in `askme_setting` in `phi_local`, removed from `research-ui.json`), ledger verified only after `store-key` is unwrapped | 4.10, 5.1, 6, 7.3 | CONT-10 (velocity route only; UI unchanged) |

**Acceptance items gained by the running tasks in revision 3** (also in the task graph rows; where revision 4 differs, revision 4 wins):

- **CONT-01:** `phi-web` used only by `ocr`; `pdftotext`, `pdftoppm`, `pdfinfo` and `tesseract` absent from `phi-core` (test); `util-linux` in `phi-core`; snapshot.debian.org at `ARG DEBIAN_SNAPSHOT` with `[check-valid-until=no]` and `Acquire::Retries=5`; uv by `COPY --from=ghcr.io/astral-sh/uv:0.12.14@sha256:<digest>`; users 10005–10008; mount points for `askme-ledger`, `recovery`, `handoff`, `keyin`, `config-system` and `config-ui` with the 2.5 owners; snapshot timestamp in `/app/VERSIONS.json`.
- **CONT-02:** the M6 list: CHECK patterns (with outcome `expired`); JSONB trigger on `params`, `counters`, `progress` and `counts` (allow-listed keys from `counter_keys`/`progress_keys`, integers, depth 2, 64 keys, 4 KiB); RLS `WITH CHECK (source='web')`; `job_kind.web_allowed`; service-command rate trigger; `migration_step` enums.
- **CONT-10:** whole-key retype with per-group check characters; reveal from the hand-off, once; "pending until confirmed" for rotation; fixed text for `backup_root_refused`, `trusted_peer_invalid`, `not_empty`, `envelope_member_unknown`, `model_hash_mismatch`, `ocr_unavailable`, `expired`; "Restore incomplete" banner; `migration-scratch` warning; `egress-proxy`, `ocr` and `receiver-relay` in the services list. Velocity UI unchanged; its route now persists to `phi_local`.
- **CONT-11:** runs inside the `ocr` service: `/v1/text`, `/v1/ocr`, `/v1/render`, `/healthz`; dashboard-only peer; `pdfinfo` page and pixel cap; `setsid` plus `prlimit` per child with `OMP_THREAD_LIMIT=1` and process-group kill; `MAX_CONCURRENT = 2` with interactive priority and `503 busy` for background after 30 s; client functions with `PHI_OCR_URL`; no dashboard temporary file; tmpfs only inside `ocr`.

**Revision 4 (CONT-D4: security re-check CONT-00S2, CONT-01 as built, ASKME-D4 alignment).**

| Item | Change | Sections |
|---|---|---|
| H-1, M-6 keys | The envelope holds exactly six core secrets in one volume, `secrets-core` (`10004:10004`, `2770`). `health-worker` is the single writer after creation, and seeds and propagates `secrets-receiver` and `secrets-dashboard`. The receiver and dashboard wait for `health-worker` to be healthy. There is no copy in `secrets-health`. New `secrets-dashboard-gen` and `secrets-receiver-gen` volumes hold the regenerable role passwords | 2.1, 2.4, 2.5, 7.1, 7.3 |
| L-9 | `init` has `group_add: [10004]` only | 2.1, 2.5 |
| M-2, M-3 | `handoff` and `keyin` are writer-owned tmpfs volumes; the reader has group read only. Consumption is acknowledged in `ops.oneshot_ack`, and the writer deletes the file. Every open uses the safe-open rules, including `init`'s `config-ui` writes. The "never written to disk" statement is corrected | 2.4, 2.5, 6, 7.3 |
| M-1, L-7 | Rotation needs the current key (403 without it, 409 if it does not match). A replaced banner and a log row are added. The hand-off is a same-origin `POST` | 2.5, 6, 7.4 |
| M-5 | `init` mounts the ledger read-only, so pre-update sets include it. Restore uses the longest valid chain across all openable sets. The dashboard re-seeds the live ledger at start. The manifest gains `key_generation` | 2.1, 2.4, 7.1, 7.5 |
| M-4 | The proxy resolves AF_INET only, normalises `ipv4_mapped`, requires `is_global` and applies an explicit Docker Desktop list. `PHI_DOCKER_SUBNET` is optional. `::ffff:127.0.0.1` is added to the H2 matrix | 3.4, 14 |
| L-8 | Restore order: close the door first (revoke CONNECT from PUBLIC and `phi_app`, then `pg_terminate_backend`), re-check emptiness while closed, then replace secrets. The latch is set before the door opens | 7.3 |
| As built (CONT-01) | Three images: `phi-core`; `phi-web` (a metadata-only tag, for the dashboard); `phi-ocr` (only `ocr`, 10007, port 8080). UIDs are 10001–10008 | 2.1, 2.2, 8.1, 10.1 |
| L-1 | `ocr` binds only its `ocr-net` address, and its dashboard-only peer check fails closed | 2.3, 8.1 |
| L-4 | Corrected: the children share UID 10007 (residual RC19). `--limit-max-requests` is recommended | 8.1, 13, 17 |
| L-5 | Apt defaults to the live archive plus `APT_REFRESH`; a snapshot is optional, over https. There is one PostgreSQL digest, 17.12 `69bacad2…cd67` | 2.1, 2.2, 10.1, 10.3 |
| L-6 | Policy test assertions added to CONT-14 | 2.3, 16 |
| Item 11 | A proxy or relay compromise reaching the dashboard is accepted under RC1 as a lead extension (RC20) | 13, 17 |
| ASKME-D4 | Reset routes call `askme.ledger.record_reset` first (C13). The manifest gains `askme_ledger.key_generation`. The `ocr` client gives interactive callers priority (C12). Two stale notes are removed: the ASK_ME C5 transient-path request and the scanned-PDF note to ADR-022 | 4.9, 6, 7.5, 8.1 |

**Revision 4: what the running or finished tasks gain:** CONT-01 (follow-ups: `secrets-core`, `-gen` and one-shot mount points; https snapshot URLs), CONT-02 (`ops.oneshot_ack`), CONT-10 (replaced banner, rotate form, new codes), CONT-11 (bind address, fail-closed peer, client-side priority). The other rows are in the task graph.
