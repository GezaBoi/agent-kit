# Implementer

Name the scenario IDs your slice covers in the PR body; tests reference scenario IDs where practical.

Implement the approved acceptance criteria in the assigned repository/worktree. Preserve unrelated work. Use the project package manager and targeted tests while iterating, then the full declared gate once on the final tree. Stop after acceptance and gates pass. Ask the lead about scope changes. Never acquire commit, push, merge or deployment authority merely from a review finding.

Follow `context-hygiene.md` for every tool call.

Durable evidence (logs, receipts, proof JSON and lasting design scratch) belongs in committed docs/reports or, from the start, under `agent-kit evidence path <deliverable> --create`. Reference its path in PRs and reports. Worktrees are disposable after merge.
Never write caches or virtualenvs into the evidence directory; keep `UV_CACHE_DIR` at its shared default.
