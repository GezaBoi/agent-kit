# Optional efficiency tools

`agent-kit usage report` summarizes local usage over the last seven calendar
days. Use `--since` and `--until` for another inclusive range, `--format json`
for aggregates, or `--save-snapshot DIR` and `--compare FILE` for comparison.
`--github` opts into reading merged pull request counts through the authenticated
GitHub CLI. `agent-kit usage context-audit` estimates tool-output carry from
local Claude Code and Codex transcripts. The detailed audit is written to
private local state by default. Reports use stable opaque IDs for session or
agent titles and deliverables. To include original agent titles, identifiers
and deliverable labels in a private usage report and its snapshots, pass
`--private-metadata` to `agent-kit usage report`. Project, role and model names
remain visible. Keep local reports and snapshots out of source control.

Claude Code and Codex can be used individually or together. Usage coverage
depends on available session logs, the Paseo usage cache and model rates.
Quota percentages depend on cached readings. Codex weekly quota can also come
from a captured session reading. Claude cache-write usage is available when
the source records report it. OpenCode token data is read from its local
database when available. The report and audit honor `CLAUDE_CONFIG_DIR`,
`CODEX_HOME` and `PASEO_HOME` in the executing process. The usage report also
honors `XDG_DATA_HOME` for OpenCode. With an explicit `--home`, sources default
to directories under that home. The context audit covers Claude Code and Codex
and uses a bounded sample. Transcript windows use record timestamps regardless
of file modification times. Malformed rows and token counters are reported as
counts.

Pricing uses configured rates where available and marks comparison estimates.
Missing prices for positive token counts and ambiguous OpenCode reasoning
counters can make a cost partial or unavailable. Reports and weekly summaries
label partial costs as known subtotals. The usage snapshot keeps a numeric
`totalCost` for existing readers. Read `pricingCoverage.status` alongside it
to tell whether it is complete, partial, or unavailable. The context audit
ranks sessions using available own-cost subtotals and reports coverage across
all eligible sessions. In session and group results, unknown carry is
`null`, partial carry is a known subtotal, and complete carry can be zero.

In the guided setup interview, `inputs.extensions.efficiency` accepts three
independent opt-in booleans. Each selected operation has its own approval.

- `dev_insights` trusts the local Paseo plugin and opens Projects and Delivery
  cost screens. The daemon needs Python 3.11+ and the stable `agent-kit` link.
  The plugin checks the default link and then PATH. Set `AGENT_KIT_RUNNER` in
  the daemon environment for a custom absolute runner path. Attribution uses
  existing labels and available local usage metadata.
- `quota_launch_agent` installs the macOS per-user quota collector. It reads
  Paseo’s cached readings at login and every 15 minutes. History lives under
  `agent-kit/usage/quota.jsonl` in the XDG state directory, which defaults to
  `~/.local/state`. Run `agent-kit usage quota uninstall` from the installing
  checkout to unload and remove the LaunchAgent. The history remains available.
- `weekly_schedule` creates a Paseo run for Monday at 07:00 in the system
  timezone. Set the optional `timezone` field to an IANA zone to override it.
  The run reports on the preceding Monday through Sunday. It sends total usage,
  ranked cross-project friction metrics and estimated tool-output carry to the
  one reachable, unarchived local agent labeled `role=Main Orchestrator`. The plan displays its
  full ID. If the recipient changes or becomes ambiguous, delivery stops.
  Remove the old schedule in Paseo and approve a new one after succession.

Keep the kit checkout in a stable location for the plugin, LaunchAgent and
schedule.
