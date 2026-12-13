# SPHR Engineering Framework — Codex multi-agent playbook
Version 1.0 | 2026-12-08 | Stack-neutral starter

## 1. Purpose
Use native Codex subagents as an engineering team coordinated by one primary session. The human is project owner; the main Codex session is Engineering Lead. Specialists are reusable definitions, not permanently running employees. This package does not install or launch Codex, deploy resources, or assume a particular technology stack.

## 2. Installation (local Windows, macOS or Linux)
1. Extract the ZIP into a temporary directory. The archive has root-level files, including hidden `.codex` and `.github` folders.
2. For an existing project, check `git status` and create a separate branch after preserving your current work. Copy the scaffold into the repository root, including hidden directories. Merge existing AGENTS.md, .codex/config.toml, CI and documentation rather than overwriting them. Review every conflict. Do not copy empty directories if the project already has a different layout.
3. For a new project, extract directly into a new directory, then run `git init` if needed. Do not replace an existing repository README or .gitignore; neither is supplied by this starter.
4. Run `python scripts/validate_framework.py` (Python 3.11+; Windows may use `py -3.11 scripts/validate_framework.py`). This checks TOML syntax and core files, not runtime compatibility.
5. Run `codex --version`, then `codex` from the repository root. Use a current Codex release and trust the project configuration only after reviewing it. Restart the session after changing agent definitions. For a strictly read-only discovery, choose the parent session's read-only permission mode.
6. Paste the bootstrap prompt below. Verify role discovery in the live session before requesting production work.

For an existing repository, example commands (after safe merge/copy and review):
```bash
git status
git switch -c chore/codex-engineering-framework
python scripts/validate_framework.py
codex --version
codex
```
If the branch already exists, choose another or switch to it intentionally. Review the diff before committing. No automated copy or overwrite is performed by this package.

## 3. Team and responsibilities
| Agent | Owns | Default effort |
|---|---|---|
| Primary session | Engineering lead, task graph, delegation, integration, approval coordination | Session setting |
| project_manager | Requirements, roadmap, backlog, status, risks | High |
| solution_architect | HLD, LLD, ADRs, contracts | High |
| backend_engineer | APIs, logic, unit tests | High |
| frontend_engineer | UI, accessibility, client integration | High |
| database_engineer | Schema, migrations, data controls | High |
| security_engineer | Threat modelling, independent security review | High |
| devops_engineer | IaC, CI/CD, operational readiness | High |
| qa_engineer | Independent tests and acceptance evidence | High |
| code_reviewer | Integrated diff review | High |
| technical_writer | Docs, runbooks, release notes | Medium |

The lead coordinates, rather than spawning all roles for every request. Plan and review in parallel where independent. Build in parallel only where interfaces are agreed and writes do not overlap. Keep reviewers independent from authors.

## 4. Configuration
`.codex/config.toml` uses native project-scoped settings:
```toml
[agents]
enabled = true
max_concurrent_threads_per_session = 6
default_subagent_reasoning_effort = "medium"
```
Each `.codex/agents/<role>.toml` defines `name`, `description`, `developer_instructions` and optionally `model_reasoning_effort`. The package leaves model IDs unset to use the session/default model resolution. Adjust effort for cost and complexity. Six is a chosen concurrency limit, not a required number; role count can exceed concurrency. Some older releases use `max_threads`; do not set both aliases, and consult your installed version's documentation if needed. Personal roles can also live in `~/.codex/agents/`, but project-scoped roles are better for versioned team standards.

## 5. Operating model and gates
PLAN → DESIGN → G1 human design approval → BUILD → local verification → PR and hosted verification → G2 verified readiness → RELEASE preparation → G3 human release authorization.

- PLAN: charter, requirements, acceptance criteria, task IDs and dependencies, risk register.
- DESIGN: architecture, contracts, threat model, migration/recovery and test plan. Wait for explicit scope/design approval when required.
- BUILD: delegate assigned changes, integrate in dependency order; never overlap file ownership in a shared workspace.
- VERIFY: run actual stack checks on the integrated revision, use independent reviewers, remediate and re-test. Missing evidence and unresolved blockers are not passes.
- RELEASE: produce change request, runbook, rollout/backout, release evidence. Human approves merge, deployments and external changes; no automated production action is configured.

Track work under `docs/project/`. The lead or a single designated PM writes shared tracking files. At each phase boundary record actual state, open issues, approvals and next actions. Use the templates for handoffs and delivery evidence. Re-open the records in a new session to restore continuity; agent conversations alone are not a durable project database.

## 6. Copyable prompts
### First session: bootstrap / discovery
```text
Act as Engineering Lead for this repository. Read AGENTS.md, the Codex configuration and all custom agent definitions, plus existing README, manifests and project documents. Confirm the named specialist roles you can actually invoke. Inspect git status and preserve existing work. Spawn project_manager, solution_architect and security_engineer for independent read-only discovery; optionally use explorer to map existing code. Wait for them, then consolidate requirements, architecture, risks, dependencies and open decisions. Propose updates to the project charter, roadmap, backlog, status and risks. Do not edit source code, install dependencies, create infrastructure or implement features. Present the plan and stop for my approval.
```
### Approve and implement a task
```text
I approve the agreed design and implementation for TASK-XXX. Act as Engineering Lead. Select appropriate named specialists, give each a written handoff with acceptance criteria, base revision, dependencies and allowed paths, and parallelize only independent work. Preserve unrelated edits. Integrate the results, run the required checks, and delegate independent QA, security and code review against the integrated revision. Fix blockers within approved scope and repeat relevant checks. Update project records, push the tested task branch and open or update its PR under the standing handoff. Track hosted checks and report the outcome. Stop before merge, release, deployment or infrastructure changes unless I authorize them separately.
```
### Audit existing repository
```text
Spawn security_engineer, qa_engineer, solution_architect and code_reviewer in parallel for independent read-only audits of the current revision. Specify scope and prohibit source edits, external scans and production access. Wait for all results. Consolidate evidence-backed findings by severity, file, remediation and owner. Distinguish unknowns and checks not run from passed checks. Propose prioritized backlog tasks; do not implement fixes.
```
### Monitor / recover work
```text
Show all agent threads you can observe, their tasks, status, paths/worktrees, dependencies, evidence and blockers. Reconcile with docs/project/STATUS.md. Identify any missing agents or stale assignments. Do not spawn duplicates; close finished threads if appropriate and propose next actions.
```
### Sprint review and release readiness
```text
Have project_manager reconcile roadmap and backlog with actual changes and test evidence. Ask QA, security and code review specialists to independently validate release readiness for the integrated revision. Prepare a delivery report and change request with rollback and known risks. Stop before merge or deployment and request my authorization.
```

## 7. Interactive management and worktrees
Use `/subagents` in supported CLI versions to view and switch agent threads; `/status` and `/permissions` inspect session status and permissions when available. Use `codex resume` to reopen a prior session. Ask the lead to wait, interrupt, reassign, close or report on named agents; supported behavior depends on the client and the live thread state. Do not assume prior child threads survive a restart. If a command is unavailable, use the interactive help and your client documentation.

Subagents do not automatically receive separate worktrees or sandboxes. For substantial changes, after approving scope and ensuring a suitable committed base, you can create task-specific worktrees:
```bash
git worktree add -b feature/backend ../backend
git worktree add -b feature/frontend ../frontend
git worktree add -b feature/database ../database
```
Assign the exact directory and allowed paths to each agent. Worktrees outside the root may be outside the current sandbox; use separately authorized sessions or approved writable roots instead of weakening controls. Do not assume native agents automatically switch into a worktree. Integrate through reviewed commits/PRs in dependency order, verify integrated code and remove worktrees only after confirming no uncommitted work remains. For smaller tasks disjoint paths in one workspace are sufficient.

## 8. Security and enforceable controls
Agent instructions are behavioral, not permission boundaries. Custom roles inherit parent sandbox and approval settings; putting `sandbox_mode` or `approval_policy` in an agent TOML does not create isolated permissions. Use separate permission-scoped sessions, least-privilege credentials, branch protections, CI checks, protected deployment environments and human approvals where enforcement matters. Keep production credentials out of the agent environment by default. Do not use broad unrestricted mode merely to allow parallelism.

The included GitHub Actions workflow validates the framework structure only. DevOps must configure stack-specific build, lint, unit/integration/E2E tests, secret scanning, dependency scanning, static analysis and IaC checks as appropriate. Pin actions to vetted commit SHAs per your policy, configure required checks and branch protections separately, and verify them before release. The package does not claim SOC 2, OWASP or other compliance certification.

## 9. Package map
- `AGENTS.md`: automatic project-level engineering instructions.
- `.codex/config.toml` and `.codex/agents/`: native settings and all ten roles.
- `docs/project/`: charter, roadmap, backlog, status, risks.
- `docs/standards/`: SDLC, coding, testing, security, Git/CI, release and documentation policies.
- `docs/architecture/`, `docs/security/`, `docs/decisions/`: HLD, LLD, threat model, findings and ADR template.
- `docs/templates/`: task, agent handoff, delivery report and change request.
- `.github/`: PR template and framework-only validation workflow.
- `scripts/validate_framework.py`: syntax/structure check.
- `src/`, `tests/`, `infrastructure/`: empty placeholders, not application implementations.

## 10. Optional future expansion
Start with native Codex. If deterministic queues, programmatic gates and dashboards become necessary, consider a dedicated orchestration service using Codex MCP and the Agents SDK. This scaffold contains no such service and does not require any API keys.

## 11. Official references and verification scope
Configuration keys and agent schema checked against OpenAI documentation on 2026-12-08:
- https://developers.openai.com/codex/multi-agent
- https://developers.openai.com/codex/config-reference
- https://developers.openai.com/codex/guides/agents-md
- https://developers.openai.com/codex/app/worktrees

These are a starting point, not a guarantee of support in every older local client. The archive's TOML and required files are statically checked; actual agent spawning, model entitlement, CI execution and repository integration must be verified in your environment.
