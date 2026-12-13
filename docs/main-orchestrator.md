# Set up a Main Orchestrator

The Main Orchestrator coordinates agent-kit and shared operations across your
projects. Each project's orchestrator remains your point of contact for project
decisions. Use one Main Orchestrator per machine.

Run setup from the top-level Paseo agent that received the setup prompt. For the
conversational Setup Agent, review and approve `orchestrator-scaffold` first,
then generate a fresh plan for `orchestrator-activate`. The optional
`inputs.extensions.orchestrator` object accepts `control_dir` for an absolute
local directory and `provider` for a Paseo provider and model such as
`codex/<model>` or `claude/<model>`. When the interview supplies a technical
level, scaffold setup records it in the local decisions log.

For manual setup, start with the read-only scaffold plan:

```sh
agent-kit setup-orchestrator --plan
agent-kit setup-orchestrator --apply <scaffold-plan-id>
agent-kit setup-orchestrator --stage activate --plan
agent-kit setup-orchestrator --stage activate --apply <activation-plan-id>
```

Replace the placeholder IDs with the IDs from the approved plans. Repeat any
`--control-dir` or `--provider` options when applying. Add `--json` for
structured output. The default control directory is
`${XDG_DATA_HOME:-$HOME/.local/share}/agent-kit/control`. Setup creates private
local Git with no remote and preserves existing regular scaffold files. Use a
dedicated directory, with mode `0700` if it already exists. The local
`AGENTS.md` governs the workspace and `CLAUDE.md` imports it for Claude.

Activation reuses the active Main Orchestrator when already verified. It adopts
the exact pasted-to session when Paseo reports that it is top-level and already
belongs to the control workspace. After adoption, that session follows the
kickoff returned by setup.

The activation plan lists workspace instruction paths and SHA-256 hashes.
Files that match the kit templates are marked `kit-default`. Other instruction
files are marked `owner-local`. Review the local instructions privately before
approving. If they change before adoption or launch, review a fresh plan.
Claude `@path` imports are reviewed recursively, relative to the importing
file. Use whitespace-delimited, simple relative paths inside the control
workspace. Setup rejects unsupported import syntax, traversal, missing files,
symlinks, and cycles before activation.

Paseo has no supported session move between workspaces. When adoption is
unavailable, the transfer plan identifies the original session, the dedicated
control workspace, and the model for a new independent session. With no
explicit model, setup looks for the local `Main Orchestrator` profile, then the
`Orchestrator` profile. Only apply a reviewed transfer after explicit approval.
On the manual CLI pass `--approve-transfer` alongside the transfer plan ID.
Continue in the verified new session with the supplied kickoff. The original
session remains available in its workspace, with its conversation history.

If Paseo does not confirm creation, rerun the read-only plan to reconcile the
pending attempt. A verified matching agent can be reused. If it stays
unresolved, check the selected local daemon for the workspace and matching
agent, including archived agents. Only clear the pending file reported by the
CLI after verifying that no such workspace or agent was created. Resolve a
parent-link problem explicitly before continuing.
