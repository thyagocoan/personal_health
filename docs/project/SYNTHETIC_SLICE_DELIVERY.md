# Synthetic insole slice delivery

**Scope** TASK-004 through TASK-007 · **Verified implementation** `c1bb048` on `feat/synthetic-insole-slice` · **Baseline** `72bceb2` · **Date** 8 December 2026

## Acceptance evidence

| Criterion | Result |
|---|---|
| Local setup and authorization | Built and started PostgreSQL, FastAPI and Next.js in isolated Compose projects. Verified loopback-only publication, internal API/database networks, explicit local DNS, reply-only web ingress policy and no effective capabilities in the web process. Missing bearer and cross-origin upload were rejected. |
| Ingest, replay and export | Verified concurrent duplicate import, changed-byte conflict, rollback after simulated interruption, orphan cleanup, typed oversize rejection, expected pressure/contact values, visible missing frame and hash-matched export. Chromium exercised owner login, keyboard replay, export and locking. |
| Delete and recovery | Completed purge over HTTP and refused tombstoned uploads. Rejected missing or stale ledger and wrong database-to-directory binding. An encrypted older backup restored a retained capture with matching digest, excluded a previously deleted capture and reconciled another deleted after restore but before cutover. |

## Local verification

| Check | Command | Result |
|---|---|---|
| Framework | `python -B scripts/validate_framework.py` | Exit 0. Ten role definitions parsed. |
| Python tests | `uv run --locked pytest -q -p no:cacheprovider` | Exit 0. 16 passed. Independently rerun at `c1bb048`. |
| Lint and source security rules | `uv run --locked ruff check src tests scripts/create_local_settings.py scripts/verify_slice.py` and `uv run --locked ruff check --select S src/api` | Exit 0. |
| Frontend | `npm run lint` and `npm run build` in `src/web` or its build container | Exit 0. |
| Dependency advisory checks | `uv run --locked pip-audit --strict` and `npm audit --audit-level=high` in `src/web` | Exit 0. No known advisories reported by either tool at verification time. |
| Image build and integrated verification | `python -B scripts/verify_slice.py --browser` rebuilt the final images. The exact-revision retest ran `python -B scripts/verify_slice.py --browser --no-build` against those images. | Exit 0 on retest. Chromium, PostgreSQL and encrypted restoration passed on the Windows Docker Desktop host. |

## Independent review and limits

- Code review found a startup data-loss risk when a live storage directory was paired with the wrong database. An encrypted database-to-directory binding now gates cleanup. Independent static retest and the integrated wrong-database scenario verified the fix.
- Security review drove protected PostgreSQL credential handoff, explicit local DNS, reply-only web ingress, package and file checks, and both API and web log assertions. The final targeted review reported no new blocker.
- QA reran unit and static checks. Browser smoke checked cancellation of the delete confirmation dialog. The HTTP suite performed deletion. The suite checks both serialized replay/delete outcomes and runs a concurrent attempt whose scheduler may choose either order.
- The hosted workflow is configured but has not run because this is a local repository without a remote. Real records, hardware, clinical validation and external connectors were outside the increment. Joint rollback of the canonical ledger and its independent head remains a residual risk before any real-data approval.

**G1** Owner approved the synthetic LLD and new local repository. **G2** Local acceptance evidence passed on the tested implementation. **G3** No merge, publication or deployment approved. See the [setup](../USER_GUIDE.md#run-locally-on-windows) and [recovery runbook](../security/RECOVERY.md).
