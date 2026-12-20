# Set up agent-kit with an owner

This guide is for an agent helping an owner set up agent-kit on the owner's
machine. Ask one question at a time and explain each proposed change. File
decisions on Work Board once it is available. Before enrollment, put the
question in your final message and resume when the owner replies. Use plain
chat for setup and apply each step only after the owner's affirmative reply.
The owner chooses the scope and controls the machine.

## 1. Confirm this is the setup agent context

Before cloning, confirm that `PASEO_AGENT_ID` is present in the agent
environment and that `PASEO_HOST` is unset, so setup targets the local Paseo
daemon. Do not print or expose the agent ID. If the context is missing or
`PASEO_HOST` is set, stop before checkout and ask the owner to continue from an
agent chat on the target machine with local Paseo targeting.

## 2. Get a durable checkout

Paste this repository’s URL into a new agent chat in Paseo. Ask the owner to
approve the clone location before creating it. Use a durable location readable
by the local Paseo daemon, and retain the checkout and its release tags for
maintenance. Do not clone into a temporary task worktree. If the owner has not
chosen a location, ask in your final message and end the turn. Do not guess account names,
private repository URLs, or credentials.

```sh
git clone <THIS_REPOSITORY_URL> <OWNER_APPROVED_DIRECTORY>
cd <OWNER_APPROVED_DIRECTORY>
```

## 3. Require daemon preflight from the checkout

Run the read-only preflight with the checkout's launcher. Show the owner a
concise summary of whether setup can proceed and any constraints. This checks
the Paseo CLI and local daemon, the current agent, and provider availability.
If preflight fails, stop and help resolve the reported issue before continuing.

```sh
./agent-kit setup preflight --json
```

## 4. Interview one question at a time

Ask the owner one question per turn and resume on their reply. Start with
technical level because it changes how every later question, preview, and
explanation should be phrased. Use the owner's preference consistently.

1. **Technical level:** Ask whether the owner prefers `technical` or
   `non-technical` explanations.
2. **Name and login:** Ask what display name or login to use as `owner_name`.
   Record what the owner provides. Do not infer identity.
3. **Subscriptions and providers:** Ask which available providers they want to
   use, based on preflight. Supported choices are Claude only (`claude`),
   Codex only (`codex`), and mixed (`codex` and `claude`). The setup flow
   supports each choice. Provider selection does not verify a subscription or
   create one.
4. **Projects:** Ask which existing local Git project folders to include. For
   each, confirm the absolute path with the owner. An empty list is valid if
   they do not want to include a project yet.

Main Orchestrator is a core part of this setup flow. The optional
`extensions.orchestrator` object accepts `control_dir` (an absolute local
directory) and `provider` (a provider/model string such as `codex/<model>` or
`claude/<model>`). Ask whether they want a specific location or provider/model.
Do not guess. For adoption, the control directory must already exist, be
private, and be the workspace of the current session. If it does not exist,
ask the owner before creating it. For example:

```sh
mkdir -m 700 "$HOME/.local/share/agent-kit/control"
```

Then explain the scaffold plan and request approval for its step.
After scaffold completes, generate a fresh plan for the separate activate step
and request its approval separately. Activation can adopt the current agent
only when it is already top-level in the control workspace. Otherwise the plan
may transfer to a new independent top-level agent: disclose that Paseo cannot
move the current session, the new agent starts with the supplied kickoff, and
the original session and conversation remain in their workspace. Explain
whether the plan adopts or transfers before asking for approval. Never treat
general setup approval as approval for either step.

Efficiency is optional and its settings are also provided under
`extensions.efficiency`. Ask whether the owner wants any of its distinct
operations. Do not enable them by default. `agent-kit usage` ships with the kit
and can be offered without installing an extension.

Ask whether the owner wants to install the optional Impeccable design skill
and detector for the selected providers. Record an affirmative answer as
`extensions.impeccable.enabled: true`. Setup pins the skill and npm entrypoint
to 4.13.11 and the engine to 0.1.46. The separate `impeccable-install` approval
allows downloads from GitHub Releases and the npm registry and installs into
user-private directories on macOS or Linux with Node.js 18.19 or later.

## 5. Preview all steps

Write interview answers as JSON to a private transient file, then pass that
same input on standard input to the plan and apply commands. Set `umask 077`
before creating it, keep it outside every project checkout, and delete it
after setup. Do not commit it or include it in a project. The following core
fields are valid. `extensions` is optional:

```json
{
  "technical_level": "non-technical",
  "owner_name": "Project Owner",
  "providers": ["codex"],
  "projects": [
    {"path": "/path/to/project-a"}
  ]
}
```

Use the owner's actual answers and paths in the working input. The example
values illustrate the format. Replace them with the owner's choices. An
owner-approved optional extension configuration can look like this:

```json
{
  "orchestrator": {
    "control_dir": "/path/to/agent-kit/control",
    "provider": "codex/example-model"
  },
  "efficiency": {
    "dev_insights": false,
    "quota_launch_agent": false,
    "weekly_schedule": false,
    "timezone": "Etc/UTC"
  },
  "impeccable": {"enabled": true}
}
```

This object is the value of the top-level `extensions` key. Include only
settings the owner selected. `provider` may be left unspecified. Setup can use
a matching local profile or show the provider/model choice needed for a
transfer. `timezone` is an optional IANA timezone override for the weekly
schedule. Request the plan and review
every step's `id`, `summary`, `review`, `state`, and, for ready steps,
`approval`. Explain the specific effects in `review`, including destinations
and any material changes. Clarify anything incomplete or unexpected before
seeking approval.

```sh
./agent-kit setup plan --json < answers.json
```

## 6. Apply only individually approved steps

For each ready step, preview and explain that step, then ask for an affirmative
owner reply that clearly approves it. Silence, general enthusiasm, or approval
of another step does not approve this step. Apply only that step using the
exact `id` and `approval` digest from the current plan, with the same JSON
input:

```sh
./agent-kit setup apply STEP --approve DIGEST < answers.json
```

Replace `STEP` and `DIGEST` with the values for the specifically approved
step. The digest binds approval to the current step, review, interview, agent,
and local setup context. If application reports a mismatch or fails, stop, show
the result, and replan before asking for approval again. Report each outcome
before proceeding to another step, and get a separate affirmative reply for
every step, including Main Orchestrator.

The `model-schedule` step shows the weekly check's selected model, execution
permissions and cadence, or that it will remove the managed schedule. Apply
`command-link` first. The schedule step can be planned again after the initial
setup, including after a change to `model_freshness.weekly` in the local
`machine.toml`.

## 7. Rollback and optional changes

Use only recovery guidance returned by the relevant step or documented for
that operation. If an apply result includes `rollback.input`, merge its entries
into the top-level setup interview JSON. For example, when the result contains
`"rollback.input": {"rollback":"STAMP"}`, the next input includes
`"rollback":"STAMP"` at the top level. Replan, review the
`setup-file-rollback` step, explain its effects, and obtain the owner's
affirmative approval before applying it with that step's current approval
digest. Do not construct rollback paths or promise a general rollback command
or automatic rollback.

Before an owner approves an efficiency operation, disclose its actual scope:

- `dev_insights` trusts and installs the local unsandboxed Paseo plugin, then
  reloads it. The plugin reads usage, local project and agent metadata, and
  GitHub pull request status for registered repositories. Its metadata access
  is read-only. The step preview lists these effects.
- `quota_launch_agent` installs and loads a recurring per-user macOS
  LaunchAgent that records cached quota at login and every 15 minutes. Its
  separate uninstall command is `agent-kit usage quota uninstall`. Uninstall
  removes the managed LaunchAgent but retains quota history.
- `weekly_schedule` creates a Paseo run for Monday at 07:00 in the selected
  timezone (system timezone unless `timezone` overrides it). It runs usage,
  cross-project friction, and context-audit reports and sends a numeric summary
  to the verified active Main Orchestrator. Schedule removal is a separate
  action in Paseo. Explain the recipient and schedule shown in the plan.

Apply `command-link` before installing the quota LaunchAgent or weekly schedule. Each selected efficiency operation has its own preview and approval. Leave
unselected operations disabled. Do not describe the separate uninstall or
schedule removal as a general rollback facility.

### Impeccable hooks and removal

Apply `command-link` before `impeccable-install`. The user hooks and skill
launchers call the approved `~/.local/bin/agent-kit` link. Setup records the
entry point for Python without following its symlinks, so provider shells can
use it with a minimal environment. Put a stable `python3` on an absolute PATH
directory, or set `AGENT_KIT_PYTHON` to a stable absolute path before setup. If you
move the checkout, verify where the link points and recreate it from the new
checkout using the link setup step. Existing hooks that call Python or
`sync.py` directly can be replaced using the installation's guarded rollback
followed by a newly approved `impeccable-install`.
The managed hooks check the effective agent-kit overlay for the Git worktree,
including its registered private overlay. Automatic checks require both
`[design]` with `impeccable = true` and the project owner's matching **Yes**
to the enrollment question in the machine-private Work Board. The skill
launcher, managed CLI, and hooks use a private Impeccable home with telemetry
and update checks off.

- In Claude, start a session using the configured user settings. Claude Agent
  SDK sessions need the `user`, `project`, and `local` settings sources for
  the expected combination of user, shared project, and local settings.
- In Codex, follow the normal project trust process and review and trust the
  exact installed hook definitions in `/hooks`. The kit installs user-scope
  definitions, which Codex can load even in an untrusted project. Codex loads
  project-scope definitions only for trusted projects. The kit wrapper checks
  for the current worktree's trust entry in the configured Codex user settings.
  If the entry is missing or unsupported, use the explicit detector. Tool
  approval is separate from project and hook trust. [Codex hooks](https://learn.chatgpt.com/docs/hooks), [Codex configuration reference](https://learn.chatgpt.com/docs/config-file/config-reference)
- Use the explicit detector by default until a real hooked edit returns output
  for the current setup. Use it for final coverage of changed UI files,
  including shell edits outside the edit hook's matcher.

  ```sh
  agent-kit impeccable detect --json path/to/changed-ui-file
  ```

Keep the `rollback.input` stamp from `impeccable-install`. To uninstall,
include it in the interview and preview and approve `setup-file-rollback`
as above. Review each planned removal or restoration. If a target has newer
edits, reconcile those locally before applying rollback. Setup retains the
private runtime home and its data when removing the installation.
If the approved Node executable changes, use the same guarded rollback and
review a new install with the current Node executable.
