#!/usr/bin/env python3
"""Validate framework structure and TOML syntax, not Codex runtime or application quality."""
from pathlib import Path
import tomllib

ROOT = Path(__file__).resolve().parents[1]
EXPECTED = {"project_manager", "solution_architect", "backend_engineer", "frontend_engineer", "database_engineer", "security_engineer", "devops_engineer", "qa_engineer", "code_reviewer", "technical_writer"}

def main():
    config = tomllib.loads((ROOT / ".codex/config.toml").read_text(encoding="utf-8"))
    agents = config["agents"]
    assert agents.get("enabled", True) is True, "Agents disabled"
    limit = agents.get("max_concurrent_threads_per_session", agents.get("max_threads", 6))
    assert type(limit) is int and limit > 0, "Invalid concurrency limit"
    for name in sorted(EXPECTED):
        p = ROOT / ".codex/agents" / f"{name}.toml"
        data = tomllib.loads(p.read_text(encoding="utf-8"))
        assert data["name"] == name, f"Name mismatch: {p}"
        for key in ("description", "developer_instructions"):
            assert isinstance(data[key], str) and data[key].strip(), f"Missing {key}: {p}"
    for name in ("AGENTS.md", "CODEX_ENGINEERING_GUIDE.md", "docs/project/PROJECT_CHARTER.md", "docs/project/BACKLOG.md", "docs/project/STATUS.md", "docs/project/RISKS.md", "docs/project/ROADMAP.md", "docs/standards/SDLC.md", "docs/templates/AGENT_HANDOFF.md"):
        assert (ROOT / name).is_file(), f"Missing {name}"
    print(f"Framework structure and TOML parsing passed ({len(EXPECTED)} roles). Runtime and application checks are NOT covered.")

if __name__ == "__main__":
    main()
