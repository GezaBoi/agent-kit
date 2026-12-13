# Agent setup rehearsal

## Scope

The setup flow was rehearsed on Paseo 0.21.1 using separate empty local homes
for each provider preset. Each rehearsal exposed only that preset's native
provider CLI on `PATH`. Home, Paseo, provider configuration, XDG directories,
and temporary files were confined to physical temporary roots. Daemon and
model endpoints used loopback. No credentials were copied. These were isolated
rehearsals performed separately from real user homes and live daemons.

## Results

- Agent-native preflight succeeded with loopback Codex. Invocation outside a
  Paseo agent chat was refused. An invalid approval left machine configuration
  absent.
- In a separate clean Claude-only home using the final corrected implementation,
  editing the Work Board plugin bundle and editing an instruction imported by
  `CLAUDE.md` each invalidated the prior approval. Fresh approvals installed
  the plugin and transferred to a verified top-level Claude agent.
- Claude-only, Codex-only, and mixed presets produced the selected profiles
  and provider-specific rules and skills. Work Board and the now read-only Dev
  Insights plugin reached running status. Owner configuration and a private
  Git project were registered.
- Main Orchestrator transferred to a new top-level Claude agent in the
  Claude-only rehearsal and a new top-level Codex agent in the Codex-only
  rehearsal. The mixed rehearsal adopted the existing top-level Codex agent.
  Each resulting agent was verified with an explicit null parent.
- All three Paseo run-once schedules reported success, and the scheduled native
  agent command verified summary delivery. A second plan reported each schedule
  complete. An additional Codex-only run confirmed a closed, unarchived recipient
  resumed and received the summary.
- A separate mixed-provider configuration transaction preserved an unknown
  profile. Rollback restored two prior configuration files by checksum and
  removed a file that had been absent before the transaction. The setup
  interview rollback input from an apply result was also exercised
  successfully through replanning and approval.
- An archive exercise accidentally registered the clean feature worktree.
  Paseo archive removed it. It was recreated at the same path and revision.
  Worker worktrees and the live daemon were unaffected.
- Through the exact heavy scheduler, 29 Dev Insights tests and 51 unchanged
  Work Board tests passed, along with both typechecks and the PR-watch shell
  suite.
- The combined Python gate passed 464 tests. After agent setup was tightened to
  require a discovered model catalog, all 38 machine setup tests and 18 setup
  tests passed through the same scheduler.

## Limits

Usage logs were generated from synthetic model responses. Provider account
authentication, billing, and an actual macOS login session were not exercised.
A temporary `launchctl` stub checked the managed plist, ownership, load and
unload behavior, and removal of installed files. Quota history is retained by
design. Weekly reports cannot estimate models whose local rate table has no
price. These results validate the isolated setup paths above. They do not
establish behavior on every owner machine or a live daemon.
