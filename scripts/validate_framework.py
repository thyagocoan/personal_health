#!/usr/bin/env python3
"""Validate framework structure and agent definitions, not Claude Code runtime or application quality."""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EXPECTED = {
    "project-manager", "solution-architect", "backend-engineer", "frontend-engineer",
    "database-engineer", "security-engineer", "devops-engineer", "qa-engineer", "code-reviewer",
    "technical-writer", "ai-engineer", "research-analyst", "health-safety-reviewer",
}
READ_ONLY = {"security-engineer", "code-reviewer", "health-safety-reviewer"}
WRITE_TOOLS = {"Edit", "Write", "NotebookEdit"}
EFFORTS = {"low", "medium", "high", "xhigh", "max"}
COLORS = {"red", "blue", "green", "yellow", "purple", "orange", "pink", "cyan"}
MEMORY = {"user", "project", "local"}


def parse_agent(path):
    lines = path.read_text(encoding="utf-8").splitlines()
    assert lines and lines[0] == "---", f"Missing frontmatter: {path}"
    end = lines.index("---", 1)
    fields = {}
    for line in lines[1:end]:
        key, sep, value = line.partition(":")
        assert sep and key.strip(), f"Invalid frontmatter line in {path}: {line!r}"
        fields[key.strip()] = value.strip()
    return fields, "\n".join(lines[end + 1:])


def tool_set(value):
    return {tool.strip() for tool in value.split(",") if tool.strip()}


def main():
    found = {path.stem for path in (ROOT / ".claude/agents").glob("*.md")}
    assert found == EXPECTED, f"Agent set differs: missing {EXPECTED - found}, extra {found - EXPECTED}"
    for name in sorted(EXPECTED):
        p = ROOT / ".claude/agents" / f"{name}.md"
        fields, body = parse_agent(p)
        assert fields.get("name") == name, f"Name mismatch: {p}"
        assert 0 < len(fields.get("description", "")) <= 400, f"Description missing or too long: {p}"
        assert body.strip(), f"Missing instructions: {p}"
        assert fields.get("effort", "medium") in EFFORTS, f"Invalid effort: {p}"
        assert fields.get("color", "blue") in COLORS, f"Invalid color: {p}"
        assert fields.get("memory", "local") in MEMORY, f"Invalid memory scope: {p}"
        assert "Agent" in tool_set(fields.get("disallowedTools", "")), f"Specialists must not spawn agents: {p}"
        assert "CLAUDE.md" in body, f"Instructions must point to the shared rules in CLAUDE.md: {p}"
        if name in READ_ONLY:
            tools = tool_set(fields.get("tools", ""))
            assert tools and not tools & WRITE_TOOLS, f"Reviewer must be read-only: {p}"
            # Agent memory adds Read, Write and Edit, which would make a reviewer writable.
            assert "memory" not in fields, f"Reviewer must not have agent memory: {p}"
    for name in ("CLAUDE.md", "docs/project/PROJECT_CHARTER.md", "docs/project/BACKLOG.md", "docs/project/STATUS.md", "docs/project/RISKS.md", "docs/project/ROADMAP.md", "docs/standards/SDLC.md", "docs/templates/AGENT_HANDOFF.md"):
        assert (ROOT / name).is_file(), f"Missing {name}"
    print(f"Framework structure and agent definitions passed ({len(EXPECTED)} roles). Runtime and application checks are NOT covered.")


if __name__ == "__main__":
    main()
