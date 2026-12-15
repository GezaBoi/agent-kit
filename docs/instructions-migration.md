# Previewing an instruction migration

Run `agent-kit instructions plan` from the target Git worktree. Use
`--root PATH` (also accepted as `--project PATH`) to select a worktree
explicitly. The default preview is read-only. It shows a unified diff,
the root sections selected for a rule sheet, the sections staying in
`AGENTS.md`, and the nested guides left in place. Changed files include
before and after UTF-8 byte totals. Use `--json` for the
same preview with structured edits and diagnostics.

The plan detects existing topic sheets and proposes moving them into
`docs/rules`, preserving their basenames and subdirectories. It converts the
existing table to `## Instruction routing` and previews changes to links in
repository documents, including relative links inside the moved sheets.
Link fragments stay intact. The planner uses headings, column labels, and
local destinations to identify routing tables. It preserves policy headings
and referenced anchors. Routes can use Markdown links or standalone paths
in cells, including code-formatted paths.

The table keeps its rows and points them at the moved sheets. The preview
lists rows that need review, such as links to an external site or a non-sheet
file. It also shows each old and new sheet path and flags external URLs in
the inspected repository that still point to those paths. Links stored
outside the checkout need to be updated at their source. When the planner
finds competing tables or directories, it shows the candidates for owner
review.
After migration, run `agent-kit instructions check` to validate routing
coverage and byte budgets for the existing sheets.

Use `--rules-path PATH` to override the destination. Point it at the
detected directory or set `keep_existing_rules_path = true` in
`.agent-kit-instructions.toml` to keep the sheets in place. Without a layout
to migrate or a configured directory, the plan uses `docs/rules` and
proposes a new routing table.

Repeat `--rename OLD=NEW` to give moved sheets new names. Use a
worktree-relative source path or a path relative to the detected topic
directory. A basename on the right keeps the sheet's subdirectory. A path
on the right is relative to the destination directory unless it already
starts with that directory.

The plan also proposes repository-local configuration when missing and a
Claude adapter if needed, including when `AGENTS.md` already has an instruction
routing section. When there is no routing table to adopt, the default move candidates
are exact, case-insensitive second-level headings named Lead,
Orchestrator, Worker, DB, Database, Permissions, UI, Tickets, or Domain.
Project overview and standing guidance stay in the root. Duplicate
headings, sections containing links, and sections with detected links
to their headings stay in place for manual review. Review references
outside the inspected instruction guides before approving a move.

To choose specific sections, repeat
`--move 'Heading=docs/rules/sheet.md'`. Explicit mappings replace the
default heading selection. Use the complete heading text and a
worktree-relative Markdown path under the configured `rules_path`.
Existing sheets and symlink targets require manual review. Nested guides stay
in their original directories, where their instructions retain nearest
precedence.

A root `CLAUDE.md` containing standalone instructions pauses the plan
until you request `--migrate-claude`. This includes files that already
import `@AGENTS.md` and also contain project prose. The preview shows the
standalone text in `AGENTS.md` and the pure `@AGENTS.md` adapter in
`CLAUDE.md`. Review any provider-specific wording before submitting
because the migrated prose becomes shared. Compatible routing tables in both
guides merge under the root routing heading. A populated Claude table can
replace an empty scaffold. Reference links and fragment links keep their
original destinations. The preview shows rebased links to migrated Claude
headings and renamed reference labels. Conflicting routing keys, unresolved
inbound anchors, and conflicting definitions within one guide need owner
review before those guides can be merged.

Other imports and managed content beyond the root import require manual review.
A standalone Claude guide without a root import or an identified routing table
also needs manual review for links.
Standalone Claude files with YAML front matter also require manual review,
including files that start with a UTF-8 byte order mark.

Run the same command with `--submit --deliverable SLUG` to queue the
reviewed edits for the Work Board deliverable. Submission records the
proposal for review and leaves repository files untouched.
Approved application moves the sheets, stages the path changes for already
tracked sheets, and removes emptied directories below the former rules
path. Review the working-tree link edits and stage them with the migration
when committing.

An identical submission reports the existing proposal's status. To request a
new review of a discarded or invalidated batch, pass `--reissue` with
`--submit --deliverable SLUG`.
