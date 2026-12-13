# Engineering governance — Claude Code

Personal Health Intelligence Platform: a local-first, single-owner health workspace. This file replaces the archived Codex `AGENTS.md` ([archive](docs/archive/codex/README.md)); the lifecycle, gates and evidence rules are unchanged.

## Authority and operating mode
The human owns requirements, scope, major architecture, risk acceptance, merge and production authorization. The primary Claude Code session is Engineering Lead and sole coordinator. Default to **PLAN** when scope or implementation approval is absent. An implementation request authorizes the agreed work and the standing PR handoff below. Separate human authorization covers merging, tagging or publishing a release, deployment and infrastructure changes. Ask for approval when scope, safety or the repository destination is unclear. Preserve user changes and existing history.

## Standing PR handoff
When approved development is complete and required local checks pass, the lead pushes the task branch to the configured, owner-approved remote and opens or updates its PR without another approval request. Apply the repository's privacy and review checks before pushing. Include scope, task IDs, exact verification evidence and known limits in the PR. Follow required hosted checks and fix in-scope failures. Report a blocker if required local checks cannot pass, the remote is missing or unapproved, or the user explicitly limits work to local changes. This standing approval ends at the PR and its checks.

Branches named `local/*` (for example `local/dashboard-overview`) are local-only working branches: do not push them or open PRs from them unless the owner asks.

## First actions
Read `README.md` and the user guide `docs/USER_GUIDE.md`, then `PROJECT_CHARTER.md`, `BACKLOG.md`, `STATUS.md` and `RISKS.md` under `docs/project/`, plus relevant standards (`docs/standards/`) and decisions (`docs/adr/`). Inspect git status, current branch, current revision, project manifests and CI. Never invent project requirements, dependencies, test commands or completed work. `STATUS.md` is the session-continuity record; agent conversations are not.

## Repository map
- `src/api/` — Python 3.12 FastAPI backend, local dashboard assets (`*_ui.html/js`, `health_ui.css`, `body_explorer.js`), `schema.sql`.
- `src/web/` — Next.js app and `browser-smoke.mjs`.
- `src/apple/` — Swift Playgrounds companion package (paused).
- `tests/unit/`, `tests/integration/`, `tests/fixtures/` — synthetic fixtures only.
- `scripts/` — settings, import, sync and verification tooling.
- `compose*.yaml`, `containers/`, `infrastructure/`, `.github/workflows/` — runtime and CI.
- `docs/` — charter and tracking (`project/`), architecture, ADRs (`adr/`), security, standards, templates.
- `PERSONAL_HEALTH_INTELLIGENCE_CODEX_HANDOFF_V1_2.md` — product requirements source. Its SHA-256 is recorded in `STATUS.md`; do not edit, rename or reformat it.

## Required local checks
Run the ones relevant to the change and report command, exit status and revision.

```powershell
uv sync --locked
uv run --locked ruff check src tests scripts/create_local_settings.py scripts/verify_slice.py scripts/run_local_sync.py
uv run --locked ruff check --select S src/api
uv run --locked pytest -q
uv run --locked python scripts/validate_framework.py
uv run --locked pip-audit --strict
npm --prefix src/web run lint
npm --prefix src/web run build
npm --prefix src/web audit --audit-level=high
uv run --locked python -B scripts/verify_slice.py --browser   # needs Docker and Chromium
```

## Delegation
Specialists are Claude Code subagents defined in `.claude/agents/`, invoked by name through the Agent tool. Small tasks may stay with the lead.

| Role | Use for | Writes |
|---|---|---|
| `project-manager` | Requirements, acceptance criteria, backlog, status, risks | `docs/project/` when assigned |
| `solution-architect` | HLD and LLD, contracts, ADRs, build task graphs | Design docs and ADRs when assigned |
| `security-engineer` | Threat modelling, security and privacy review | Read-only |
| `backend-engineer` | FastAPI routes, stores, scripts, Python tests | Assigned paths |
| `frontend-engineer` | Dashboard pages, Next.js workspace, UI design | Assigned paths |
| `database-engineer` | Schema, SQL migrations, PostgreSQL, Qdrant, backups | Assigned paths |
| `devops-engineer` | Docker Compose, Windows tasks, CI, runbooks | Assigned paths |
| `ai-engineer` | OCR, OpenRouter models, prompts, embeddings, extraction evaluation | Assigned paths |
| `research-analyst` | Literature search, evidence appraisal and curation | `docs/research/` when assigned |
| `qa-engineer` | Independent acceptance testing on the integrated tree | Assigned test paths |
| `code-reviewer` | Independent review of the integrated change | Read-only |
| `health-safety-reviewer` | Health wording, explanations, AI output, data leaving the PC | Read-only |
| `technical-writer` | Public README, `docs/USER_GUIDE.md` user guide, runbooks, on-screen copy | Assigned doc paths |

A subagent starts with no knowledge of this conversation. Each assignment follows `docs/templates/AGENT_HANDOFF.md`: task ID, phase, goal, base revision, allowed paths, forbidden actions, dependencies, acceptance criteria, validation and return format. Without assigned write paths agents are read-only. Parallelise exploration and review freely, and implementation only with disjoint write paths. Keep reviewers independent from authors and give them the code, not the conclusion. Use `health-safety-reviewer` before shipping anything that shows health information or AI output. The lead records assignments and resolves conflicts; only one agent edits shared project records at a time.

Do not use `isolation: "worktree"` while work is uncommitted: a worktree starts from the last commit and would miss it. Specialists cannot spawn agents (`disallowedTools: Agent`). `security-engineer`, `code-reviewer` and `health-safety-reviewer` have no edit tools. Implementers keep notes in `.claude/agent-memory-local/`, which is git-ignored and must never hold personal data. Other role limits are behavioural, not access controls.

## Specialist operating rules
These apply to every agent, including the lead.
- **Scope.** Edit only assigned paths. Other agents may be editing other files at the same time: re-read a file just before editing it, never revert changes you did not make, and never run `git stash`, `checkout`, `reset`, `restore` or `clean`, commit or push unless the lead's handoff says so.
- **Real data.** The owner's live services hold real health data: the dashboard on `127.0.0.1:3110`, the Apple Health receiver on port `8743` and the mobile backend on `8745`. Never send them requests, and never start, stop or restart them or the Windows sign-in tasks. Never read the private profile directory under `%LOCALAPPDATA%`, the root `.env` (it holds a real API key), `Launch-Claude.ps1` or the owner's own documents, unless the handoff states the owner authorised that exact action.
- **Synthetic data** only in code, tests, fixtures, screenshots and harnesses.
- **External services.** No calls to OpenRouter or any inference or embedding API with real data unless the handoff states owner consent; tests inject fake transports. Check current vendor documentation before relying on model IDs, API parameters or prices.
- **Browser checks.** Build a throwaway harness in the system temp directory: a temp profile from `create_profile(home, "127.0.0.1/32", 8743)`, `create_app(home, config, owner=True)` served by uvicorn on an ephemeral loopback port, Playwright from `src/web/node_modules`. The owner app only accepts writes whose Origin is `http://127.0.0.1:3110`, so set `api.local_sync.LOCAL_PORT` to the ephemeral port in the harness process. Check 320 and 1280 px. Delete the harness afterwards.
- **Windows.** Git Bash and PowerShell are available. An `rtk` hook rewrites some shell commands; if a call is refused because of that, reissue it exactly as rewritten. Socket tests occasionally fail with `ConnectionAbortedError`; rerun before calling it a failure.
- **Evidence.** Report exact commands with exit codes, and say what you did not run.

## Health content rules
The product supports research and education. It does not diagnose, advise treatment or doses, or decide when a test is due; those are the clinician's decisions. Reference ranges and high or low flags come only from the owner's own report. Missing, zero and out-of-range values must look different. Label AI-written or machine-checked content as such, show the source document and date, and state limits plainly without alarming or reassuring wording.

## Lifecycle and gates
1. PLAN: requirements, acceptance criteria, task graph, risks and unknowns.
2. DESIGN: architecture, contracts, threat model, test strategy and rollback. Gate G1: owner approves scope and material design decisions before implementation.
3. BUILD: implement approved scope, use assigned paths, test locally; integrate in dependency order.
4. VERIFY: on the integrated revision run required build/lint/tests/security checks; independently delegate QA, security and code review. Record evidence, correct findings, repeat affected checks. Gate G2: no unresolved Critical/High security or other blocking defects; required checks actually pass; missing checks are blocked, not passed. Medium risks require documented disposition.
5. RELEASE: documentation, operational readiness, rollout and rollback. Gate G3 requires explicit human authorization for merge, release, deployment and external changes beyond the standing PR handoff. Never self-approve.

## Safety and permissions
No secrets or personal data in code, prompts, logs or fixtures. Use least privilege and synthetic data. The owner's real health records, the encrypted companion profile, owner tokens and the settings home outside the checkout are off limits unless the owner authorizes a specific task. Never read or commit `Launch-Claude.ps1` (it holds a plaintext API key and is git-ignored). Do not restart or migrate the owner's running Windows dashboard and receiver tasks without approval. Do not bypass tests, branch protection, sandbox controls or approval prompts. Never push directly to main, deploy, apply IaC, alter IAM, access production data or perform destructive operations unless specifically authorized (and protected-branch rules still apply).

## Standards and evidence
Follow `docs/standards/` and existing stricter repository policies. Use `docs/templates/TASK.md` and `AGENT_HANDOFF.md` for work and `DELIVERY_REPORT.md` for closure. Report exact validation commands, exit status, revision, failures and checks not run. Do not label a task complete if mandatory evidence is missing. Only the lead or assigned PM updates shared tracking files at one time. Record ADRs in `docs/adr/` for material decisions. At session end update authorized records with status, blockers, decisions and next steps; do not imply unexecuted work happened.
