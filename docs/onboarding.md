# Project onboarding

This guide covers a fresh Paseo user getting a project kickoff from agent-kit,
including a project that has no named Paseo profile yet.

## Prerequisites

- Access to the private agent-kit repository and its pinned release tags.
- Paseo installed and signed in to the subscription that owns the project
  workspace. A local Paseo CLI is needed only to launch an orchestrator; the
  kickoff can be rendered without Paseo.
- Git and Python 3.11 or newer. Agent-kit uses Python's standard library and
  has no package installation step. Its launchers check the active interpreter;
  set `AGENT_KIT_PYTHON` to Python 3.11+ or put Homebrew `python3` on `PATH`
  if the system Python is older. macOS candidates checked by the launchers are
  `/opt/homebrew/bin/python3` and `/usr/local/bin/python3`.
- A local clone of the project and a checkout of the agent-kit repository.

Clone agent-kit from the authorized private-repository URL supplied by your
organization, then put its directory on `PATH` (for example, add the clone's
absolute path to your shell configuration). Keep releases pinned to tags; do
not use a floating branch for an installation. The installed command is
`agent-kit`, backed by `sync.py` in the clone.

## Install agent-kit for the project

Ask the project owner or Main Orchestrator to select the intended visibility
mode and release tag. Shared mode commits generated rules and adapters in the
project; private mode stores them locally and installs a Git hook, so it is a
one-time human/orchestrator operation. Review the project diff and resolve any
reported conflicts before starting agents. For example:

```sh
agent-kit sync /path/to/project --mode shared --version v0.4.1
```

Use the approved tag for your organization if it differs from this example.
Sync does not fetch, commit, push, merge, or run project gates. For a first
shared sync, the default overlay is `core/templates/agent-kit.toml`; review its
safety text and gate commands for the project before use.

## Configure the project overlay

In the project's `agent-kit.toml`, fill in the project safety and workflow
fields, then add the orchestrator settings. The owner can be a name or GitHub
login; use the value the team recognizes. The `profiles` table is optional and
may remain empty while the team has no named profile.

```toml
schema_version = 1
project = "Project name"
safety_prelude = "Follow repository instructions. Preserve unrelated work."
workflow = "Use the project branch and review process."
deploy_rules = "Only the owner may authorize reserved delivery actions."
gates = []
targeted_tests = []
heavy_classes = ["unit-test"]

[profiles]

[orchestrator]
audience = "non-technical"
owner = "<name/github login>"
```

The requested settings are currently blocked by a validator mismatch:
`generate.py` rejects unknown top-level fields, and `[orchestrator]` is not an
allowed field. Thus adding the table makes `agent-kit sync` fail with
“unknown overlay field”; do not commit it as a valid overlay until the CLI
schema is extended. `agent-kit orchestrator` itself renders from the existing
required project fields and does not need a profile mapping, so a kickoff can
still be printed before that schema fix. Record this as launch friction for the
agent-kit maintainer; the intended project settings are:

```toml
[orchestrator]
audience = "non-technical"
owner = "<name/github login>"
```

Replace the placeholder with the recognized project owner when the schema
accepts this table.

## Render and start the kickoff

Render first to inspect the prompt without creating an agent:

```sh
agent-kit orchestrator /path/to/project
```

To start it, Paseo must be installed, authenticated, and able to see exactly
one local workspace whose root is that project. If there are zero or multiple
matching workspaces, specify one explicitly with `--workspace WORKSPACE_ID`.
Then run:

```sh
agent-kit orchestrator /path/to/project --launch
```

The CLI calls `paseo run --no-wait` with the project root as working directory
and labels the new agent `role=Orchestrator`. Provider, thinking, and mode can
come from machine-local `machine.toml` `[orchestrator]` settings or explicit
CLI options. The launcher's defaults do not select a named profile. An
orchestrator may report the missing profile as setup friction and ask the owner
to resolve it before dispatching agents that require profile names. Do not
invent or silently substitute a profile.

## Machine setup and approvals

The current checked-out CLI does not implement a `machine-setup` command or
options `--rollback`, `--preset`, `--apply`, and `--json`. Do not follow those
commands against this checkout. The repository has an `agent-kit doctor`
preflight and machine-local configuration support, but no implementation of
the requested machine setup/rollback flow. This is a launch friction to resolve
before publishing instructions for that flow; in particular, no backup stamp
format or preset behavior can be verified here.

If the organization supplies a separate machine-setup tool, inspect its dry-run
output and review the exact proposed changes before applying. A dry-run is a
proposal and approval gate, not evidence that setup was applied. A human with
authority over the affected machine configuration should approve it. The
project owner approves project scope and delivery decisions; only the
authorized owner/reviewer with merge authority may approve a merge. Agents do
not gain approval or merge authority by running setup or reviewing a diff.

For any separately documented rollback procedure, use its exact recorded
backup stamp, then reload Paseo as that procedure instructs so it rereads the
restored configuration. The requested command shape is
`machine-setup --rollback <backup-stamp>` followed by Paseo reload, but this
checkout provides neither command to validate. Do not manually edit live
`~/.claude/settings.json`, `~/.codex/config.toml`, or `~/.paseo/config.json` as
a substitute.
