# Git and CI standard
Inspect status before editing. Use task branches and approved worktrees. Preserve other contributors' changes, define disjoint file ownership and integrate dependency-first. Review diffs against the intended base.

After approved development and required local checks pass, the lead pushes the task branch and opens or updates its PR on the owner-approved remote. Reuse the PR for the same change. Record commands, results, the tested revision and known gaps. Track hosted checks to a result and resolve failures within the approved scope. Keep protected data and credentials out of the branch, PR and CI. A missing remote, failed local requirement or explicit local-only instruction blocks automatic publication.

Protect main and require PR review and applicable hosted lint, build, test, SAST, dependency and secret scans. Use minimal CI token permissions and approved pins for dependencies and actions. Framework validation covers the scaffold. Synthetic verification covers the app and recovery workflow. Use the protected merge path after human G3 authorization.
