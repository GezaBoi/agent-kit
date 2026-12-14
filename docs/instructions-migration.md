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
place under `## Instruction routing`. The table keeps its rows and link
targets, and the sheets stay at their existing paths. The preview lists any
rows that need review, such as links to an external site or a non-sheet file.
After migration, run `agent-kit instructions check` to validate routing
coverage and byte budgets for the existing sheets.

Use `--rules-path PATH` to override the selected directory. An existing
configuration supplies the directory when present. Without a layout to
adopt or a configured directory, the plan uses `docs/rules` and proposes a
new routing table.

The plan also proposes repository-local configuration when missing and a
Claude adapter if needed. When there is no routing table to adopt, the default move candidates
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
Existing sheets and symlink targets require manual review. Repositories
with an existing root routing section are left alone. Nested guides stay
in their original directories, where their instructions retain nearest
precedence.

A root `CLAUDE.md` containing standalone instructions pauses the plan
until you request `--migrate-claude`. This includes files that already
import `@AGENTS.md` and also contain project prose. The preview shows the
standalone text in `AGENTS.md` and the pure `@AGENTS.md` adapter in
`CLAUDE.md`. Review any provider-specific wording before submitting
because the migrated prose becomes shared. Other imports and managed
content beyond the root import require manual review. A standalone Claude
guide without the root import also needs manual review for links outside
its routing table.
Standalone Claude files with YAML front matter also require manual review,
including files that start with a UTF-8 byte order mark.

Run the same command with `--submit --deliverable SLUG` to queue the
reviewed edits for the Work Board deliverable. Submission records the
proposal for review and leaves repository files untouched.

An identical submission reports the existing proposal's status. To request a
new review of a discarded or invalidated batch, pass `--reissue` with
`--submit --deliverable SLUG`.
