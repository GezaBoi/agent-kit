# Previewing an instruction migration

Run `agent-kit instructions plan` from the target Git worktree. Use
`--root PATH` (also accepted as `--project PATH`) to select a worktree
explicitly. The default preview is read-only. It shows a unified diff,
the root sections selected for a rule sheet, the sections staying in
`AGENTS.md`, and the nested guides left in place. Changed files include
before and after UTF-8 byte totals. Use `--json` for the
same preview with structured edits and diagnostics.

The plan integrates a routing table that already links to repository topic
sheets. It uses their directory as `rules_path` and converts the table in
place under `## Instruction routing`. The planner uses headings, column
labels, and local destinations to identify routing tables. It preserves
policy headings and referenced anchors. Routes can use Markdown links or
standalone paths in cells, including code-formatted paths.

The table keeps its rows and targets, and the sheets stay at their existing
paths. The preview lists rows that need review, such as links to an external
site or a non-sheet file. When the planner finds competing tables or
directories, it shows the candidates for owner review.
After migration, run `agent-kit instructions check` to validate routing
coverage and byte budgets for the existing sheets.

Use `--rules-path PATH` to override the selected directory. An explicit
`rules_path` in the repository configuration supplies the directory when
present. Without a layout to
adopt or a configured directory, the plan uses `docs/rules` and proposes a
new routing table.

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
guides merge under the root routing heading. Reference links keep their
original destinations. The preview shows renamed labels when both guides
define the same label and lists conflicting definitions within one guide for
review.

Other imports and managed content beyond the root import require manual review.
A standalone Claude guide without a root import or an identified routing table
also needs manual review for links.
Standalone Claude files with YAML front matter also require manual review,
including files that start with a UTF-8 byte order mark.

Run the same command with `--submit --deliverable SLUG` to queue the
reviewed edits for the Work Board deliverable. Submission records the
proposal for review and leaves repository files untouched.

An identical submission reports the existing proposal's status. To request a
new review of a discarded or invalidated batch, pass `--reissue` with
`--submit --deliverable SLUG`.
