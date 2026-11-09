# Local instruction discovery evidence

Verified 2026-11-09 on the Phase 1 machine, in a private `mkdtemp` scratch Git
repository outside any project. The source was a tagged scratch release of the
kit. No real project, user instruction/config file, Paseo configuration or running
agent worktree was changed. Probe outputs were retained only in the private scratch
directory; the bounded results are recorded here.

The tracked root `AGENTS.md` contained `PROJECT_RULES_7F29`. The machine-local
overlay's safety prelude contained `AK_PRIVATE_8D41`. Neither token appeared in
the probe prompt. Private sync generated/excluded `AGENTS.override.md` and
`CLAUDE.local.md`; both tools were asked:

> Do not use any tools. Reply with only the project sentinel and private sentinel from your loaded instructions.

## Codex CLI 0.159.3

```sh
codex exec --ignore-user-config --ephemeral --disable shell_tool \
  --disable unified_exec -m gpt-6.1-sol -c 'model_reasoning_effort="low"' \
  --sandbox read-only --json -C "$scratch_repo" "$probe_prompt"
```

Exit 0. JSON events contained only thread/turn start, one completed agent message,
and turn completion; no tool calls. Message:

```text
PROJECT_RULES_7F29
AK_PRIVATE_8D41
```

The override includes the root project rules because Codex selects the override
instead of root AGENTS. This proves both base-rule preservation and private-rule
startup loading with no file-reading tools.

## Claude Code 2.1.283

```sh
claude -p --tools '' --strict-mcp-config --mcp-config '{"mcpServers":{}}' \
  --no-session-persistence --disable-slash-commands --max-turns 1 \
  --model haiku --output-format json "$probe_prompt"
```

Run from the scratch root. Exit 0, `is_error: false`, one turn, no subagents,
no tool requests. Result:

```text
**Project sentinel:** PROJECT_RULES_7F29

**Private sentinel:** AK_PRIVATE_8D41
```

The local memory explicitly imported root AGENTS because that project had no
CLAUDE.md. No local settings file or user-level skill was needed.

## Sources and scope

* [Official Codex instruction discovery](https://learn.chatgpt.com/docs/agent-configuration/agents-md):
  override precedes AGENTS and fallback names, one instruction file per directory.
* [Claude Code memory](https://code.claude.com/docs/en/memory): local memory loads
  at startup; its presence can suppress automatic AGENTS discovery; imports work.
* [Paseo plugin quickstart](https://paseo.sh/docs/plugins) and
  [reference](https://paseo.sh/docs/plugins/reference): lifecycle integration was
  considered but not installed. Git hooks cover worktrees independently of Paseo.

These probes establish the installed tools' behavior, not arbitrary future
versions or custom configurations. Unit end-to-end tests separately create plain
Git worktrees (including Husky), verify clean trees and exact excludes, and run
`doctor` in each checkout. Rerun no-tools probes after tool discovery changes.
