# Project onboarding

Get Paseo, a provider login, and agent-kit ready, then create a project kickoff.
You do not need a named profile or to sync agent-kit into the project first.

## Before you start

- Install Paseo and sign in to the Paseo account/subscription that has access to
  your project workspace. Confirm the Paseo CLI is available in your shell.
- Install Git and Python 3.11+. Agent-kit uses Python's standard library; no
  package installation is needed. If `python3` is older, set
  `AGENT_KIT_PYTHON` to a 3.11+ interpreter or put Homebrew Python on `PATH`.
- Sign in separately to the provider you intend to use (Claude or Codex) using
  that provider's supported login flow. Provider discovery only means Paseo can
  see an integration; it does not prove that the provider account is logged in
  or has an active subscription.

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

Replace the placeholder with the human owner's name or GitHub login. The owner
handles project decisions and approves reserved actions. Agents can prepare
work and reviews, but only a human with repository merge authority approves or
merges a change.

## Set up the machine

Run machine setup to inspect the proposed configuration. It defaults to a
dry-run and automatically detects a preset:

```sh
machine-setup
```

The supported presets are `auto`, `claude`, `codex`, and `mixed`. Review the
dry-run output with the machine owner; it describes proposed changes and does
not apply them. The orchestrator detects the available setup, asks the owner
once for any needed choice, and applies only after approval. To select a preset
explicitly or get machine-readable output, use:

```sh
machine-setup --preset claude --json
```

The interface is `machine-setup [--preset auto|claude|codex|mixed]
[--apply | --rollback STAMP] [--json]`.

Apply only after the human owner approves the displayed plan:

```sh
machine-setup --apply
```

After applying, reload Paseo only when the setup instructions tell you to, then
run `agent-kit doctor .` for the project to check the installation. Do not treat
provider discovery as successful provider authentication.

## Generate and launch the kickoff

From the project checkout, render the kickoff for review:

```sh
agent-kit orchestrator .
```

Then launch it:

```sh
agent-kit orchestrator . --launch
```

The launcher uses the local Paseo workspace for the checkout. If workspace
selection is ambiguous, pass `--workspace WORKSPACE_ID`. The orchestrator can
start without a named profile; it should ask the owner once about any missing
setup decision before applying setup or starting dependent work.

## Roll back machine setup

Use the backup stamp printed by machine setup. Restore the configuration, then
reload Paseo as the rollback instructions direct:

```sh
machine-setup --rollback <backup-stamp>
```

Run `agent-kit doctor .` again after the instructed Paseo reload. Do not hand-edit
Paseo, Claude, or Codex configuration files to perform setup or rollback.
