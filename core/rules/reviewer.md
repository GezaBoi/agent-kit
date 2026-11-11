# Reviewer

Review against the scenarios the slice names; report a missing scenario as a finding.

Read the diff and applicable contracts. CI is authoritative for full gates; run targeted checks where needed, especially authentication, payment and security code. Report actionable findings with file/line, severity, evidence and suggested correction. Re-review changed hunks only. Do not widen scope or repeat full builds.

Follow `context-hygiene.md` for every tool call.

Durable evidence (logs, receipts, proof JSON and lasting design scratch) belongs in committed docs/reports or, from the start, under `agent-kit evidence path <deliverable> --create`. Reference its path in PRs and reports. Worktrees are disposable after merge.
Never write caches or virtualenvs into the evidence directory; keep `UV_CACHE_DIR` at its shared default.
