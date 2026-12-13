# ADR-021 · Container platform: every service in Docker, run from the web

**Status** Accepted, revision 4: owner approved at G1 on 12 December 2026, as relayed by the Engineering Lead: proceed, with the recommended answers.

- Proposed on 12 December 2026.

- The owner's answers of 12 December 2026 are G1 inputs and are recorded below.
- The lead accepted C2–C5 of [CONTAINER_PLATFORM §18](../architecture/CONTAINER_PLATFORM.md#18-decisions-for-the-owner) as recommended. C1 (no login) is the owner's own decision.
- Revision 2 adds the first security review's H2 gate, M2(a), M6, M8, L1, L3 and L5.
- Revision 3 adds every finding of the platform security review, with the lead's decisions: build the egress proxy (H1), a separate secret-less `ocr` service (M5), and a receiver relay if rehearsal shows it works (M8). It also takes the Ask me re-check items N1, N3 and N5.
- Revision 4 adds the security re-check CONT-00S2 with the lead's decisions, the CONT-01 as-built images, and the ASKME-D4 alignment.

Design detail: [Container platform](../architecture/CONTAINER_PLATFORM.md). Base revision `1e09e0e` on `local/dashboard-overview`.

## Context

Today the system runs in two places:

- **Windows sign-in tasks.** The dashboard (`run_local_sync dashboard`, `127.0.0.1:3110`) and the HTTPS receiver (`serve`, LAN address `:8743`) run as host Python. They are started by tasks, use SQLite, and use Windows OCR through PowerShell.
- **Docker.** PostgreSQL and Qdrant run in Docker (ADR-015). Research set-up is a series of host commands, and the daily research job has no scheduler.

On 12 December 2026 the owner asked:

- "everything in containers", with "no script to run locally", and start, stop and monitor from the web;
- no Docker socket in any container;
- Tesseract (`por`, `eng`) in place of Windows OCR, after a comparison;
- the real SQLite data moved into PostgreSQL, behind an encrypted backup and a rollback path;
- "no necessary login now, running on my computer only and do not need login/auth";
- "follow the best recommendation to keep everything updated";
- local commits only.

A probe in the platform security review showed that, on Docker Desktop, any container on a non-internal network reaches a `127.0.0.1` publish through `host.docker.internal` or `192.168.65.254`, arriving as the same peer as the owner's browser. Internal networks cannot.

## Decision

1. **One Compose project.**
   - `personal-health-local`, in `compose.platform.yaml`, keeps the name so the existing volumes are adopted.
   - Services: `postgres`, `qdrant`, `pg-drill`, one-shot `init`, `dashboard`, `ocr`, `receiver`, `receiver-relay`, `egress-proxy`, `research-worker`, `health-worker`, and `mobile-api` behind a profile.
   - All use `restart: unless-stopped` (except `init`), read-only root filesystems, `cap_drop: [ALL]` and `no-new-privileges`, and run as non-root users, PostgreSQL included (70:70 unless rehearsal needs root).
   - Three images are built from the checkout on pinned base digests: `phi-core` (init, receiver, workers, proxy, relay); `phi-web`, a metadata-only tag of it for the dashboard; and `phi-ocr`, used by `ocr` alone and the only image with PDF tools. Apt reads the live Debian archive, refreshed on every update by `APT_REFRESH`, with an optional dated snapshot over https. uv and the one PostgreSQL 17.12 image are pinned by digest. Docker Desktop starts at sign-in.
2. **Two published ports, internal by default.**
   - The dashboard is published on `127.0.0.1:3110` and the receiver relay on `<LAN IPv4>:8743`. PostgreSQL and Qdrant are no longer published.
   - Only `dashboard`, `egress-proxy` and `receiver-relay` sit on routed networks. Every container that parses untrusted input (`research-worker`, `ocr`, `receiver`) is internal-only. No defence relies on `extra_hosts`.
   - **`egress-proxy`** is the single way out: a secret-less CONNECT proxy on 443 with one allowlist for `research-worker` (ADR-016 hosts, Hugging Face, `openrouter.ai`, update hosts) and one for the dashboard (`openrouter.ai` only). It resolves IPv4 names itself, normalises IPv4-mapped forms, and connects only to globally routable addresses outside the Docker Desktop ranges.
3. **Owner trust.**
   - **No login, by the owner's decision.** The published loopback port is the boundary.
   - Inside the container, a request must come from the edge network's gateway, validated against the configured subnet. Host, Origin and Sec-Fetch-Site checks are unchanged. They stop browser attacks; they are not a login.
   - **The owner accepted** that any local program, session or container that reaches `127.0.0.1:3110` acts as the owner (RC1). The platform keeps its own untrusted-input containers off routed networks.
   - The receiver keeps its TLS, certificate, CA and token, so the iPad changes nothing. It sits behind a TLS pass-through relay when rehearsal confirms the relay works. Its subnet check moves to a Windows Firewall rule scoped by the profile network CIDR, local address, program and Private profile.
4. **Control without the Docker socket.**
   - A new database, `phi_ops`, holds job kinds, schedules, commands, runs, progress, logs, heartbeats, service commands, secret status and update findings.
   - Every text column is a code with a CHECK pattern; JSONB columns accept allow-listed integer keys only; the dashboard can insert only `source='web'` rows; `migration.*` kinds cannot be started from the web; workers re-validate parameters; commands expire and are rate-limited.
   - The web writes commands. The workers claim them, and services exit to be restarted by Docker. Starting a stopped container and rebuilding images are outside the web.
5. **Two workers on one framework.**
   - **`research-worker`** reaches the internet only through `egress-proxy` and holds research credentials only. It runs the daily job at 14:30 with StartWhenAvailable semantics, plus model fetch, parity, prices, food library and the update check.
   - **`health-worker`** has no route out and holds the owner-data credentials. It runs backups, the restore drill, recovery-key issue and confirmation, token and certificate rotation, restore into an empty system, the SQLite import, and the owner-data slots of ADR-022 and ADR-023.
   - Jobs run as child processes. That is hygiene, not a boundary; the container is the boundary. Exit codes 0, 2, 3 and 4 map to stored states, cancel is SIGINT, and the research advisory lock is kept.
6. **Set-up.**
   - `init` generates secrets into per-consumer volumes, writes `config-system` (it is the only writer), and creates databases and roles. It takes a backup before any update or migration, then applies migrations. It also checks Qdrant and queues the model download. Database and Qdrant hosts are code constants, and every connection requires SCRAM.
   - The owner finishes on `/system`:
     - recovery key, shown once and confirmed by a full retype;
     - OpenRouter keys, write-only and never readable back;
     - spend caps (Ask me has none, by the owner's decision; its spend is logged and shown);
     - parity check;
     - first run;
     - schedules;
     - backup and drill.
7. **Backups and recovery.**
   - Encrypted sets of `phi_local`, `phi_research`, `phi_ops`, the configuration, the Ask me deletion ledger and a **key envelope** go to `%LOCALAPPDATA%\PersonalHealth\backups`, with an optional second drive. The backup root is refused inside the checkout or a cloud-sync folder.
   - The envelope holds exactly six secrets (`store-key`, `backup-key`, `upload-token` and the three TLS files), sealed to the public half of an owner-held **recovery key**. They live in one volume, `secrets-core`; after creation, `health-worker` is their only writer and copies them to the receiver's and dashboard's volumes. Everything else is regenerated by `init`.
   - `health-worker` issues the recovery key through a one-shot hand-off; a typed key returns through a one-shot channel, never the control database. Both channels are writer-owned in-memory volumes, read once with safe-open checks and acknowledged. A new key becomes active only after the owner confirms it, and replacing an active key needs the current one.
   - A set plus `backup-key` opens the typed columns only. Sealed content (documents, Apple originals, Ask me turns, journal entries) needs `store-key`, which only the recovery key unwraps.
   - A drill runs against `pg-drill`. Restore into an empty system first closes `phi_local` to every client, re-checks emptiness while closed, checks the recovered key, and only then replaces secrets. It applies the longest valid deletion ledger found across all sets after `store-key` is unwrapped, and leaves sharing stopped.
8. **OCR.**
   - Tesseract and poppler run only in a separate **`ocr`** service (`phi-ocr`, UID 10007): no secrets, no volumes, bound only to an internal network shared with the dashboard, a fail-closed dashboard-only peer check, a page and pixel cap, per-child `prlimit` and process-group kill, and interactive work ahead of the Ask me index pass. The dashboard sends bytes from memory and has no PDF tools.
   - The ADR-014 vision cross-check is unchanged.
   - A synthetic comparison gates the switch.
9. **Data move.** The legacy profile is mounted read-only during migration only, and the migration jobs run only through `docker compose exec`. Order:
   1. encrypted archive;
   2. private copy (in an overlay-only volume, emptied on every exit and removed afterwards);
   3. dry run;
   4. store-by-store import (Apple originals replayed, other stores exported and imported through their contracts);
   5. verification by counts and digests of payloads, documents and originals;
   6. backup and drill;
   7. receiver started.

   The Windows tasks are disabled, not deleted. The legacy firewall rule is removed when the rollback window closes.
10. **Updates.**
    - A weekly `platform.update_check`, through the proxy, finds new base digests (registry), advisories for the image's Debian and Python packages (OSV), and Qdrant releases. It shows them on `/system` and never changes anything.
    - The lead makes the change in the checkout (digests, lock file, snapshot date). The owner applies it with **one documented command**, which is unavoidable without a socket.
    - Images are tagged by revision, so the previous tag is the rollback.

## Amends

| Record | Change |
|---|---|
| [ADR-015](015-postgresql-qdrant-local-storage.md) | Decision 1: the applications move into containers. PostgreSQL and Qdrant are unpublished. Credentials move from `<profile>\storage\secrets` to per-consumer volumes, with `store-key` recoverable only through the recovery-key envelope. Settled input "no data migration" is replaced by the copy in decision 9, which is the STORAGE-14 data-copy item. The Storage and Backup tasks are replaced by the workers. The Qdrant snapshot stays inside Docker (index rebuildable). Dumps run as each store's migrator over TCP, not as `postgres` through `docker exec` |
| [ADR-012](012-local-personal-records.md) | The loopback client check becomes the published-boundary check, and the receiver's subnet check becomes a scoped firewall rule. The passwordless dashboard is reaffirmed by the owner. The upload token can be shown on the System page |
| [ADR-016](016-research-layer.md) | The job runs in `research-worker` instead of a Windows task (resolves RT3 and RD10 "container for the job"). Separation from `phi_local` is enforced by mounts, and its egress allowlist by the proxy as well as by code. Keys are entered on the web, with no `.env` fallback in containers. Caps are edited on the web |
| [ADR-014](014-hosted-lab-crosscheck.md) | OCR engine is Tesseract. Page rendering uses poppler. Both run in the secret-less `ocr` service, not the dashboard. The lab key is entered on the web, or copied once through stdin, instead of read from the checkout `.env`. Consent and egress record unchanged; the dashboard's OpenRouter traffic goes through the proxy |
| [ADR-002](002-local-first-privacy.md) | Internal networks make "no egress" a network control for every container except the dashboard, the proxy and the relay. All internet egress passes one allow-listing proxy. New scoped exception for the weekly update check: `auth.docker.io`, `registry-1.docker.io`, `api.osv.dev` and `api.github.com`, carrying constants and public package lists only |
| [ADR-010](010-backup-deletion.md) | Backup sets include a key envelope of six secrets sealed to the owner's recovery key, and the Ask me deletion ledger (restores use the longest valid ledger across all sets). One recovery key replaces two escrowed keys. The restore drill and restore into an empty system are available from the web |
| [ADR-013](013-native-health-companion.md) | The mobile container joins the project under a profile, unchanged and off by default. Starting it widens RC1 |

## Alternatives

| Alternative | Why not |
|---|---|
| Docker socket, or a restricted socket proxy, in a control container | Root-equivalent on the host. Ruled out by the owner |
| Host agent or Windows service to run Compose | A local script. Ruled out by the owner |
| One worker for every job | A research parser flaw would reach every health record |
| Restorable secrets in each consumer's volume, written by `init` (revision 3) | Several writers and copies of `store-key`; a restore had to touch many volumes |
| One-shot files on ordinary named volumes, deleted by the reader | The reader could replace or link the file; the key would sit on disk |
| `research-worker` on a routed network, relying on `extra_hosts` or code allowlists | The probe showed routed containers reach the dashboard as the owner, and the raw gateway address bypasses `extra_hosts` |
| Poppler and Tesseract inside the dashboard | A parser exploit would reach `store-key` and `phi_app` |
| Receiver directly on the routed edge network | Its upload parser could then reach the dashboard as the owner. Kept only as the fall-back if the relay fails rehearsal |
| Secrets as Compose file secrets, or on the Windows disk | File secrets must exist before the first `up`. Windows bind mounts show every file to every user in the container |
| `backup-key` as the recovery key (revision 1) | A set plus that one on-disk key would open everything |
| Login (token or cookie) on the dashboard | Declined by the owner on 12 Dec 2026 |
| Table-level SQL copy of the SQLite data, or a re-import from the iPad | Duplicates key and mapping rules; or loses history and review decisions, which the owner wants kept |
| Restore drill in a scratch Compose project | Needs the Docker socket |
| Web "update" button, or Watchtower-style automatic updates | Need the socket or a host agent. An untested change would reach real data without review |
| Dependabot or Renovate | Need a pushed repository. Possible later when pushing is authorised |

## Consequences

- Docker Desktop becomes a hard dependency: if it does not start, the dashboard and receiver are down. The receiver may not start if its LAN address is missing at sign-in.
- Four one-line commands remain, and none is a script:
  - start or update (`PHI_REV`, `PHI_CHECKOUT` plus `compose up`);
  - stop;
  - the lead's migration overlay and its `exec` steps;
  - the owner's one-time firewall rule.
- Any local program, other project's container, or `mobile-api` if started, can use the dashboard as the owner (accepted). Code inside the dashboard could still dial an IP literal over its edge route (residual RC15).
- Three small new services (proxy, relay, `ocr`) must stay up; each failure degrades one feature with a visible state and no data loss.
- A compromise of the proxy or the relay could reach the dashboard's published port; this is accepted under RC1 as a lead extension. Inside `ocr`, all children share one UID, so a parser exploit could read or tamper with one concurrent request, without any route out (RC19).
- The recovery key briefly sits in tmpfs-backed volumes in the Docker VM's memory, which can be paged to the encrypted system drive.
- The receiver and dashboard start only after `health-worker` is healthy.
- Losing the recovery key and the Docker disk together loses everything, as losing both escrowed keys does today.
- The Apple replay, store export and import, the worker framework, the proxy, the relay, the `ocr` service, the System page and the OCR integration are new code. Rehearsal at 2 million synthetic samples precedes the move.
- Downtime for the move is an estimated 30–90 minutes, measured in rehearsal. Uploads in that window are re-sent.
- e5-large may be resident in the dashboard and the research worker at once. Docker Desktop needs at least 8 GB.
- The update check adds weekly egress to four public hosts. Updates still need someone to run the command. A snapshot.debian.org outage can delay a build, not a running system.

## Rollback

| To undo | Do this |
|---|---|
| The move, within the window | Pause uploads with spool at 0, then `compose stop`. Enable and start the two Windows tasks at tag `pre-container-cutover`. The legacy profile and legacy firewall rule are untouched. Re-send post-cutover dates from the iPad |
| A code update | Run the start command with the previous `PHI_REV` and no build. Across a migration, use the pre-update backup set and the live-restore runbook |
| The update check | Disable its schedule on `/system`. Nothing else depends on it |
| Tesseract | `PHI_OCR_ENGINE=none` gives manual entry for scanned PDFs. Text PDFs are unaffected |
| The relay | Put the receiver back on `edge-receiver` and publish it directly; record the residual |

## Acceptance

- `docker inspect` on the rehearsal stack shows the hardening baseline on every container, no Docker socket mount, only the two published ports, and only `dashboard`, `egress-proxy` and `receiver-relay` on non-internal networks. The policy test refuses privileged mode, host namespaces, devices, unconfined profiles and `extra_hosts`.
- **H1 probe and H2 gate:** from inside `research-worker`, `192.168.65.254:<dash>`, `host.docker.internal:<dash>`, `<LAN IP>:8743` and an arbitrary internet IP all fail, while an allow-listed host through the proxy succeeds; the proxy refuses private, IPv4-mapped (`::ffff:127.0.0.1`) and Docker targets; the same direct paths fail from `ocr` and `receiver`. Evidence is in STATUS.md before cutover.
- The dashboard serves through `127.0.0.1` and refuses a peer from another container. The receiver accepts TLS uploads through its published port and refuses other peers. The peer measurements are recorded.
- From the web, on synthetic data: run now, pause, resume and cancel give the documented states. A worker restart mid-run gives `interrupted`. Backup, drill and restore into empty pass. A `migration.*` command from the web is refused. Secrets are written and never returned.
- **A-M8:** with only a set and `backup-key`, the envelope and every sealed record stay closed; with the recovery key they open. A rotation is inactive until confirmed, and refused without the current key (403) or with a wrong one (409).
- After a restore into empty and an `init` re-run, the six core secrets are identical in every volume that holds them. A planted symlink, FIFO, wrong-owner or oversize file in a one-shot channel is refused unread. Conversations deleted before a later set stay deleted when an earlier set is restored.
- The policy test proves each internal network's exact membership, `HTTPS_PROXY` without `HTTP_PROXY`, the `NO_PROXY` list, `ocr`'s tmpfs owner and mode, the relay's edge-only bind, `phi-ocr` used by `ocr` alone, and tmpfs-backed one-shot volumes.
- The `ocr` service refuses other peers, over-cap files and over-limit children, leaves its tmpfs empty, and gives interactive work priority. `phi-core` has no PDF tools.
- A canary title, name, value, OpenRouter key, upload token and recovery key appear in no container log, `phi_ops` row or HTTP response.
- The OCR comparison meets its gate, or the owner's fallback (C3) is recorded.
- The migration rehearsal at 2 million synthetic samples passes the dry run, apply, verification (all digests equal), the injected failure and resume, and rollback with the legacy hashes unchanged.
- The update rehearsal shows the pre-update set before migration, the `schema_ahead` refusal on rollback, and a clean restart on the previous tag.
- Security, code and health-safety reviews pass with no open High.
