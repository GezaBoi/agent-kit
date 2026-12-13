# Reviewer

Read the diff and applicable contracts. CI is authoritative for full gates; run targeted checks where needed, especially authentication, payment and security code. Report actionable findings with file/line, severity, evidence and suggested correction. Re-review changed hunks only. Do not widen scope or repeat full builds.

Follow `context-hygiene.md` for every tool call.

Durable evidence (logs, receipts, proof JSON and lasting design scratch) belongs in committed docs/reports or, from the start, under `agent-kit evidence path <deliverable> --create`. Reference its path in PRs and reports. Worktrees are disposable after merge.
Never write caches or virtualenvs into the evidence directory; keep `UV_CACHE_DIR` at its shared default.

## Impeccable design review

For opted-in UI work, review the approved design and changed interface. Run the installed skill's `critique` and `audit` workflows on relevant surfaces and use screenshots or a manual visual audit for native UI. Detector output covers supported source files and cannot judge rendered native UI.

Run `agent-kit design check --base REF` against the local review target. The check scans explicit supported paths from the Git merge base through the working checkout, including committed review changes and non-ignored untracked source. Use `--sarif` when requested. A detector error, invalid report, or operational failure blocks completion. Review warnings and advisories, report what you adjudicated, and leave unread findings unclassified. Use this explicit gate as the default when provider hook trust or execution is unverified. Report hook execution only when there is runtime evidence for the current provider.

A shared `impeccable = true` setting also needs local Board confirmation from the project owner for user-scope hooks. When confirmation is missing, use the manual gate.
