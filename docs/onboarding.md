# First-time setup

## Before you start

- Install Git and Python 3.11 or later. Agent-kit uses Python’s standard library. If
  `python3` is older, set `AGENT_KIT_PYTHON` to the path of a supported interpreter or
  put a newer Python on `PATH`.
- Install Paseo 0.20.0 or later and make sure its local daemon is running and reachable
  with `paseo status`. Run setup on that machine. The wizard targets the local daemon.
- Install and sign in to Claude Code, Codex, or both. Paseo can discover a provider
  before you finish signing in. You can check discovery with `paseo provider ls` and
  verify your login in the provider itself. Agent-kit leaves Paseo installation and
  provider sign-in to you.
- Install and sign in to GitHub CLI (`gh`) if you want agents to check GitHub PRs and
  their status. Setup works without it.

Clone this public agent-kit repository using its repository URL. Keep the release tags
and use a stable directory that the local Paseo daemon can read. The plugin and skill
links refer back to this clone.

## Run the setup wizard

From the agent-kit clone, run `./agent-kit setup`. You can preview setup without making
changes or answering prompts.

```sh
./agent-kit setup --dry-run
./agent-kit setup --json
```

The wizard asks for an explicit yes before each change. It offers to configure the
machine through `machine-setup`, set the absolute runner path for the daemon, enable
Paseo plugins if needed, install and reload the Work Board plugin from
`plugins/work-board` in the clone, and link the user-level `/o` and `/tour` skills.
Review any proposed provider or permission changes with the person responsible for
the machine.

The wizard also offers to link `~/.local/bin/agent-kit` to the launcher in your
clone. Keep that checkout in a durable location. After approving the link, verify
PATH from an agent in each Paseo provider you use. Run
`"$HOME/.local/bin/agent-kit" link --check` in the agent's shell to verify which
entry its PATH resolves. Link placement leaves the daemon's environment unchanged.

Work Board uses the Paseo daemon's environment to find `machine.toml`. With
neither config override set, it reads `~/.config/agent-kit/machine.toml` under the
daemon user's home. If you set `AGENT_KIT_CONFIG_HOME` or `XDG_CONFIG_HOME` for
setup, make sure the daemon uses the same override. If setup cannot verify the
override, confirm it only if both environments point to the same file. You can
also configure the daemon's file manually. See the [Work Board settings](../README.md#work-board).

You can set up your first project now or come back to it later. If you choose a project,
supply the path to its existing Git checkout and the human owner’s name or GitHub login.
The owner decides project priorities and approves reserved actions such as merges and
releases.

- **Private** is the default. The project overlay stays outside the checkout. Generated
  instructions are excluded locally, and a local Git hook makes them available in new
  worktrees.
- **Shared** makes the overlay and generated kit files available for the project to
  review and commit. Choose this only for configuration the project can share. Keep
  private overlay content out of the checkout and any commit.

The wizard pins a new installation to the current release tag in the clone. If setup
reports a missing tag, fetch that tag in the clone and rerun setup. The wizard checks
the project with `doctor`, creates or reuses a local Paseo workspace for the checkout,
and offers to launch the project orchestrator. Guided launch skips the machine setup
prompts in the kickoff. Review the summary and next steps before giving the orchestrator
work.

## Meet your orchestrator

Open the orchestrator chat in Paseo. On the first launch for a new project, the
orchestrator starts the tour automatically. Prefer Claude when it’s available and
signed in so you can also use the native `/tour` and `/o` skills. With Codex, answer
the same tour in chat. If you need to start the tour manually or replay it, type
`/tour` in Claude or ask for the first-run tour in Codex chat.

For guided setup owner consent, the orchestrator creates or reuses one question on Work
Board. Chat points to the same card without
repeating the question. Follow a card link where available; otherwise open Work Board
→ Queue and find the project, card, and question label. After an answer, the orchestrator
runs the setup's persistence action and, on success, resolves the question and finishes
the enrollment item. For design enrollment, that action is `agent-kit design decide`.
Follow-on design-context setup is separate. If the board does not provide a card URL,
the Queue locator is the supported fallback.

The orchestrator covers one topic and asks one question at a time. It explains how it
delegates work, how to find goals in `/board`, how to handle decisions with `/o`, and
which actions need explicit approval. Ask for more detail on the current topic, say
you’re ready to continue, or stop the tour.

If the board is empty, the orchestrator asks in chat what you want the project to
achieve first. Give it one outcome, such as “I want a contributor to be able to run the
project locally.” Agree on the outcome and short next steps. It records those on the
Work Board when you confirm and waits for your authorization to start work. Open
**Board** or type `/board` in Paseo to see the goal. If the board already has a goal, the
tour shows it to you. Later, use `/o` in Claude to review pending owner decisions one
item at a time. Questions appear on that agenda after the orchestrator routes them
to the owner. See the [Work Board guide](../README.md#work-board).

## Set up manually

Use the steps below if you prefer to do the setup yourself or need to resume a part of
it. Run the commands from the agent-kit clone with `PASEO_HOST` unset. If you use a
custom local Paseo home, pass `--home` with that directory to Paseo commands and use
the same `PASEO_HOME` for agent-kit commands.

### Preview and apply machine settings

```sh
./agent-kit machine-setup --json
```

`machine-setup` previews by default. It proposes role profiles and settings based on the
discovered providers. The default preset is `auto`. You can also use `--preset claude`,
`--preset codex`, or `--preset mixed`. The shipped preferences are in
`core/routing.toml`; a machine owner can override individual entries in
`[routing.profiles]` in `machine.toml`. Use `--providers claude,codex` to select
the available providers explicitly. Shipped per-role mixed-provider choices and
the Claude and Codex fallback chains are in `core/routing.toml`; a machine can
override a role's mixed-provider choice under `[routing.profiles]`. The preview
reports each selected model and the reason
for its choice, and reports unknown existing Paseo profiles while preserving them.
When catalog discovery is unavailable it identifies the legacy alias fallback and
the resulting uncertainty; a discovered catalog with no configured match stops
with guidance to check availability or routing.

Review `changed_files` and `proposed_values`. If you authorize those changes, replace
`PLAN_ID` with the preview’s `plan_id` and apply with the same provider selection. If the plan has
changed, preview it again and approve the new plan before applying.

```sh
./agent-kit machine-setup --apply --expect-plan PLAN_ID --json
```

Save the resulting `backup_stamp` if setup created a backup. Run `paseo reload` if the
result reports `reload_required`.

To restore the machine settings from that backup, use the stamp and reload Paseo if
directed. This restores settings managed by `machine-setup`. Plugin installation, skill
links and project enrollment are separate changes.

```sh
./agent-kit machine-setup --rollback STAMP
```

### Install the Work Board and link the skills

On a fresh Paseo daemon, trusted plugins are usually disabled. Check the
`value` in the output of `paseo daemon config get pluginsEnabled --json`.
If it’s off, use **Settings → Plugins → Enable plugins** in Paseo, or run the
commands below. This switch lets installed, trusted plugins run code with the
daemon user’s permissions. Install the Work Board only from the clone you trust.

```sh
paseo daemon config set pluginsEnabled true
paseo reload
```

Run these commands from the agent-kit clone on the daemon host. Install the
locked dependencies before the first path install and after a plugin dependency
update.

```sh
npm ci --prefix plugins/work-board --ignore-scripts --no-audit --no-fund
paseo plugin install "$(pwd -P)/plugins/work-board"
paseo plugin reload work-board
paseo plugin ls work-board
```

The daemon needs to be able to read and execute the `agent-kit` launcher. If the installed
link is outside the daemon’s `PATH`, set `[work_board].agent_kit` in the daemon
user’s `machine.toml` to the absolute path of the link. See the
[configuration and delivery settings](../README.md#work-board).

Create the user-level skill links. The loop preserves any entries already in your
Claude skills directory.

```sh
skills_dir="${CLAUDE_CONFIG_DIR:-$HOME/.claude}/skills"
mkdir -p "$skills_dir"
for skill in o tour; do
  target="$skills_dir/$skill"
  if [ ! -e "$target" ] && [ ! -L "$target" ]; then
    ln -s "$(pwd -P)/core/skills/$skill" "$target"
  fi
done
```

### Configure and launch a project

For a pinned installation, create an overlay from `core/templates/agent-kit.toml`. Set
the project name, safety rules, workflow and checks to fit the repository. Add this
section, replacing the placeholder with the human owner’s name or GitHub login.

```toml
[orchestrator]
audience = "non-technical"
owner = "<name or GitHub login>"
```

For private mode, prepare the overlay outside the project checkout and pass it with
`--overlay`. For shared mode, pass `--mode shared` and use an overlay suitable for
committing. Replace `RELEASE_TAG` with the current release tag available in the
agent-kit clone. Keep the private overlay and generated private instructions out of
commits.

```sh
./agent-kit sync /path/to/project --mode private --version RELEASE_TAG --overlay /private/path/agent-kit.toml
./agent-kit doctor /path/to/project
```

For a kickoff before enrollment, you can instead put just the `[orchestrator]` section
in an untracked `agent-kit.toml` in the project root. When you’re ready for private
sync, move that temporary file outside the checkout. Complete the required fields from
`core/templates/agent-kit.toml` and pass the moved file with `--overlay`. `doctor`
reports an unenrolled checkout until you sync it.

Open or create a local workspace in Paseo for the project checkout. You can do this in
the app or use the CLI if there’s no workspace for that path.

```sh
paseo workspace ls --json
paseo workspace create --isolation local --path /path/to/project --title "Project"
```

Render the kickoff for review, then launch it. No named profile is needed. Use
`--provider codex` if Codex is your signed-in provider. If several local workspaces
match, add `--workspace WORKSPACE_ID`, using the `workspaceId` from the row whose `cwd`
matches the checkout.

```sh
./agent-kit orchestrator /path/to/project
./agent-kit orchestrator /path/to/project --launch --provider claude
```

The manual kickoff checks the machine settings. If it finds pending changes, it previews
them and asks the person responsible for the machine to approve the plan before applying
it. It then checks the project and reports its findings. Continue in the chat with the
[first conversation](#meet-your-orchestrator).

### Choose the repository cleanup mode

Scheduled worktree cleanup defaults to `auto` for enrolled repositories when the
machine runs a cleanup schedule. It can archive an older linked checkout after
verifying its commits, local files, workspace, agents, and terminals. It leaves
ambiguous worktrees for review and keeps a Git recovery ref for every automatic
archive. Before acting, the runner writes and prints the exact worktree and
agent preview on every scheduled run, including the first after an upgrade.
The archive audit records the recovery ref and restore command. The primary
checkout stays in place.

Set the project overlay to `report-only` for reports without automatic archive,
or `off` to skip cleanup entirely. Preview the current results with
`agent-kit worktrees /path/to/repo --archive --dry-run --json`. Explicit cleanup
remains available in every mode. See the [worktree cleanup guide](../README.md#worktree-cleanup).

## Fresh-install smoke test

Run this from a checkout containing the smoke script. Set `KIT_SOURCE` to the
public repository URL. The script clones the source into a fresh user home for
each of Claude-only, Codex-only, and mixed setup. Git, Python 3.11+, Node.js,
npm, the npm distribution of Paseo 0.21.3 or later, and both provider CLIs must be on PATH for the full
matrix. Use `--preset claude`, `--preset codex`, or `--preset mixed` to run a
single row.

```sh
python3 tests/smoke_install.py --source "$KIT_SOURCE"
```

The smoke test follows the manual install above, initializes project
instructions with `agent-kit instructions init`, runs private sync and doctor
in the primary and linked worktrees, and writes and reads a goal-linked item
through the Work Board CLI and the plugin's workspace RPC. It installs the
plugin in a separate foreground Paseo daemon using a private Unix socket with the relay
disabled. Each case cleans up its own daemon and files. Provider discovery and
configuration run without sign-in, model calls, or the Paseo desktop UI.
The script uses the source's release tag by default. To test an unpublished
commit, pass an absolute path to a local clone or Git bundle as `--source`
and a reachable `--ref`. The test tags that commit inside its disposable clone.

For Linux, run the same matrix in a disposable Debian container. This example
installs the prerequisites inside the container.

```sh
docker run --rm --init -e KIT_SOURCE \
  --mount "type=bind,source=$PWD,target=/suite,readonly" \
  node:22-bookworm /bin/sh -ec '
    apt-get update -qq
    apt-get install -y -qq python3
    npm install --global @getpaseo/cli@0.21.3 @openai/codex@0.177.4 @anthropic-ai/claude-code@2.1.347
    python3 /suite/tests/smoke_install.py --source "$KIT_SOURCE"
  '
```
