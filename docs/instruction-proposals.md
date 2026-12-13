# Instruction proposals

Capture an exact batch on an existing Work Board deliverable. Use the source
reference to find the original board discussion, friction event, correction,
or migration plan. Regular proposals require an existing instruction layout.
A migration proposal can include the initial config.

```sh
agent-kit instructions propose instruction-review \
  --source correction --source-ref review-note --plan - < /path/to/proposal.json
agent-kit instructions proposal-list
agent-kit instructions proposal-next
agent-kit instructions proposal-show PROPOSAL_ID
agent-kit instructions proposal-apply PROPOSAL_ID
```

All commands accept `--root WORKTREE`. Run `proposal-next` in the checkout
whose proposals you want to review. It asks about the oldest eligible batch
for that checkout and branch. The project can have one proposal question
outstanding, including a Yes that still needs application. The board question
includes the exact review command, digest, and source. Saying No releases the
slot and keeps the declined proposal in the queue history.

A plan contains exact UTF-8 preimages and replacements. Use JSON `null` for
a file that does not exist before or after the change. Use `--plan -` to supply
the plan on stdin.

```json
{
  "edits": [
    {
      "path": "docs/rules/testing.md",
      "before": null,
      "after": "# Testing\n\nRun the targeted checks first.\n"
    }
  ]
}
```

Include the root or nearest nested instruction file in the same batch when a
new sheet needs a route under `## Instruction routing`. For an owner decision,
append the record to the configured JSON register and add a one-line link with
its ID in the applicable instruction file or sheet. A record includes a stable
lowercase ID, a nonempty rationale, and a measurement as a nonempty string,
nonempty JSON object, or finite number. Keep earlier records when superseding
a decision and append the new record. Include `"checker": "scripts/check-instructions.py"`
in the plan to review a checker placement with its file edit. Applying the batch
writes the reviewed bytes. Checker execution is a separate action.

To preserve superseded text, add an `archive` array with entries containing
`path` and `text`. The text must be an exact removed excerpt of the planned
edit. Capture creates a reviewed addition under the configured `archive_path`
with the capture date, source reference, and stable archive ID.

The board's configured project owner answers the question. If recording an
already received owner decision through the CLI, follow the board convention
and use the configured owner's exact display name with `board answer --by`.
The explicit `--by "PROJECT OWNER"` convention also records an owner decision
when the project has no configured display name. Local board state relies on
trusted owner attribution and stays private to the machine account.

For a configured-name answer, the name at review must still match when
application starts. If the owner changes before application, discard the
answered batch and submit it again using `propose --reissue` with the same
plan. The new proposal keeps the same digest and gets a new question ID.
Repeated capture of a live proposal returns its existing ID.

Application rechecks the affected files and preserves generated blocks. If a
file changed before application, restore the reviewed preimage or discard the
answered batch and submit a fresh one. Use `proposal-discard PROPOSAL_ID` for
a queued batch or an answered batch whose application has not started. If the
process stops after applying part of the batch, rerun `proposal-apply` for the
same ID. Recovery checks every file against the reviewed preimage and result
before continuing, so a third version must be reconciled first. A started
application can resume under its recorded approval if the board answer is
still the same. Keep other editors clear of the affected files during application.

If Git no longer registers the original checkout, and its directory is gone
or belongs to a verified replacement checkout,
use `proposal-discard PROPOSAL_ID --abandoned --reason "Checkout removed"`
from another checkout of the same repository. The command records the agent
and reason on the board. It reads the agent ID from Paseo or `--by AGENT_ID`.
An application that already started keeps its journal for recovery.

For a shared checkout, inspect the applied diff and follow the project's commit
and review rules. For a private checkout, keep the edits local. When a private
proposal changes the root `AGENTS.md`, use the current kit to resync the private
override so it includes the updated project instructions.
