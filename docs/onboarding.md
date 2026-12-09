# Project onboarding

Get Paseo, a provider login, and agent-kit ready, then create a project kickoff.
You do not need a named profile or to sync agent-kit into the project first.
For ongoing work, Leads and Orchestrators maintain deliverables on the work
board; workers check their own assigned items and report back. Record owner
questions with `agent-kit board ask` and include the question in the normal
owner report. When an answer arrives, ask a follow-up on the board or resolve
the answered question with a note. Update the board’s next action if it changes.
Confirmed answers, claims and resumes in the opted-in Paseo
plugin also attempt chat delivery. See the [work-board contract](../README.md#work-board).

## Before you start

- Install Paseo and sign in to your Paseo account. Confirm the Paseo CLI is
  available in your shell.
- Install Git and Python 3.11+. Agent-kit uses Python's standard library; no
  package installation is needed. If `python3` is older, set
  `AGENT_KIT_PYTHON` to a 3.11+ interpreter or put Homebrew Python on `PATH`.
- Install and sign in to the provider you intend to use (Claude or Codex), then
  ensure Paseo sees that provider. Discovery alone does not prove provider
  login succeeded.

Clone the private agent-kit repository from your organization's authorized URL
and put the clone directory on `PATH`. No project sync is needed to render or
launch the initial kickoff.

## Configure the project

In the project checkout, create `agent-kit.toml` with the project kickoff
context. A fresh render needs only `[orchestrator]` with these two values:

```toml
[orchestrator]
audience = "non-technical"
owner = "<name/github login>"
```

Replace the placeholder with the human owner's name or GitHub login. The
project owner handles reserved project decisions. The user or person
responsible for the machine authorizes local setup.

## Generate and launch the kickoff

From the project checkout, render the kickoff for review:

```sh
agent-kit orchestrator .
```

Then launch it:

```sh
agent-kit orchestrator . --launch
```

The launcher needs a local Paseo workspace for the checkout. If none exists,
create one in Paseo's app by adding the project directory as a local workspace,
or use the CLI:

```sh
paseo workspace create --isolation local --path /path/to/project --title "Project"
```

To identify it, list local workspaces and match the `cwd` to your project path;
use that row's `workspaceId`:

```sh
paseo workspace ls --json
```

The launcher selects the sole matching local workspace automatically. If there
are multiple matches, pass the desired ID explicitly:

```sh
agent-kit orchestrator . --workspace WORKSPACE_ID --launch
```

The orchestrator can start without a named profile.

## Set up the machine

As part of the kickoff, the orchestrator detects the machine setup, previews
the proposed changes, asks the user or person responsible for the machine once
for authorization, applies the approved setup, and reports what it did. The
default preset is `auto`; supported presets are `claude`, `codex`, and `mixed`.
Preview is a dry-run and makes no changes. The interface is
`agent-kit machine-setup [--preset auto|claude|codex|mixed]
[--apply | --rollback STAMP] [--json]`.

For Claude Code, machine setup writes the compaction window to
`env.CLAUDE_CODE_AUTO_COMPACT_WINDOW` as a string and to `autoCompactWindow` as a
number for older versions. A dry-run shows the pending Claude settings change
if a previous setup wrote only `autoCompactWindow`.

The orchestrator reloads Paseo only when instructed by setup, then runs
`agent-kit doctor .`. Ensure the provider is both installed and logged in;
provider discovery by Paseo is not proof of login.

## Roll back machine setup

Use the backup stamp printed by machine setup. Restore the configuration, then
reload Paseo as the rollback instructions direct:

```sh
agent-kit machine-setup --rollback STAMP
```

Run `agent-kit doctor .` again after the instructed Paseo reload. Do not hand-edit
Paseo, Claude, or Codex configuration files to perform setup or rollback.
