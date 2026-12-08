# Engineering governance — Codex

## Authority and operating mode
The human owns requirements, scope, major architecture, risk acceptance, merge and production authorization. The primary Codex session is Engineering Lead and sole coordinator. Default to **PLAN** when scope or implementation approval is absent. An implementation request authorizes the agreed work and the standing PR handoff below. Separate human authorization covers merging, tagging or publishing a release, deployment and infrastructure changes. Ask for approval when scope, safety or the repository destination is unclear. Preserve user changes and existing history.

## Standing PR handoff

When approved development is complete and required local checks pass, the lead pushes the task branch to the configured, owner-approved remote and opens or updates its PR without another approval request. Apply the repository's privacy and review checks before pushing. Include scope, task IDs, exact verification evidence and known limits in the PR. Follow required hosted checks and fix in-scope failures. Report a blocker if required local checks cannot pass, the remote is missing or unapproved, or the user explicitly limits work to local changes. This standing approval ends at the PR and its checks.

## First actions
Read `README.md` if present, `docs/project/PROJECT_CHARTER.md`, `BACKLOG.md`, `STATUS.md`, `RISKS.md` under `docs/project/`, relevant nested AGENTS.md, standards and decisions. Inspect git status, current branch, current revision, project manifests and CI. Never invent project requirements, dependencies, test commands or completed work. If templates are blank, record unknowns and propose decisions.

## Delegation
Use custom agents under `.codex/agents/`. For complex work, delegate independent tasks explicitly; small tasks may stay with the lead. PM plans, architect designs, security models threats, engineers implement, QA tests, reviewer independently reviews, writer documents. Lead alone spawns and manages agents. No nested delegation by specialists. Limit simultaneous work to useful independent tasks; close finished threads when appropriate. Each assignment includes task ID, phase, goal, base revision, allowed paths/worktree, forbidden actions, dependencies, acceptance criteria, validation and return format. Without assigned write paths agents are read-only. Parallelize exploration and review freely, implementation only with disjoint ownership or isolated worktrees. Do not assume spawning isolates files or permissions. Lead records assignments and resolves conflicts; do not let multiple agents edit shared project records concurrently.

## Lifecycle and gates
1. PLAN: requirements, acceptance criteria, task graph, risks and unknowns.
2. DESIGN: architecture, contracts, threat model, test strategy and rollback. Gate G1: owner approves scope and material design decisions before implementation.
3. BUILD: implement approved scope, use assigned paths, test locally; integrate in dependency order.
4. VERIFY: on integrated revision run required build/lint/tests/security checks; independently delegate QA, security and code review. Record evidence, correct findings, repeat affected checks. Gate G2: no unresolved Critical/High security or other blocking defects; required checks actually pass; missing checks are blocked, not passed. Medium risks require documented disposition.
5. RELEASE: documentation, operational readiness, rollout and rollback. Gate G3 requires explicit human authorization for merge, release, deployment and external changes beyond the standing PR handoff. Never self-approve.

## Safety and permissions
No secrets or personal data in code, prompts, logs or fixtures. Use least privilege and synthetic data. Do not bypass tests, branch protection, sandbox controls or approval prompts. Never push directly to main, deploy, apply IaC, alter IAM, access production data or perform destructive operations unless specifically authorized (and protected-branch rules still apply). Use separate permission-scoped sessions when real separation is needed. These instructions are behavioral, not access controls.

## Standards and evidence
Follow `docs/standards/` and existing stricter repository policies. Use `docs/templates/TASK.md` and `AGENT_HANDOFF.md` for work and `DELIVERY_REPORT.md` for closure. Report exact validation commands, exit status, revision, failures and checks not run. Do not label a task complete if mandatory evidence is missing. Only the lead or assigned PM updates shared tracking files at one time. Record ADRs for material decisions. At session end update authorized records with status, blockers, decisions and next steps; do not imply unexecuted work happened.
