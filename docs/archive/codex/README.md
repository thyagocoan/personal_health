# Archived Codex engineering framework

Archived on 11 December 2026 when the project moved from Codex to Claude Code. These files are kept for history and are no longer loaded by any tool or checked by CI.

| Archived file | Original path | Replaced by |
|---|---|---|
| `AGENTS.md` | `/AGENTS.md` | [`/CLAUDE.md`](../../../CLAUDE.md) |
| `config.toml` | `/.codex/config.toml` | Not needed; Claude Code discovers agents from `.claude/agents/` |
| `agents/*.toml` | `/.codex/agents/*.toml` | [`/.claude/agents/*.md`](../../../.claude/agents) |
| `CODEX_ENGINEERING_GUIDE.md` | `/CODEX_ENGINEERING_GUIDE.md` | Delegation and gates sections of `/CLAUDE.md` |

Role names changed from underscores to hyphens (`backend_engineer` → `backend-engineer`). Earlier delivery reports that mention "ten role definitions" or `.codex` refer to these files.

The product requirements document `PERSONAL_HEALTH_INTELLIGENCE_CODEX_HANDOFF_V1_2.md` stays at the repository root. It is not part of the Codex tooling.
