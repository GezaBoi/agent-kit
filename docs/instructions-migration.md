# Previewing an instruction migration

Run `agent-kit instructions plan` from the target Git worktree. Use
`--root PATH` (also accepted as `--project PATH`) to select a worktree
explicitly. The default preview is read-only. It shows a unified diff,
the root sections selected for a rule sheet, the sections staying in
`AGENTS.md`, and the nested guides left in place. Changed files include
before and after UTF-8 byte totals. Use `--json` for the
same preview with structured edits and diagnostics.

The plan detects existing topic sheets and proposes moving them into
`docs/rules`, preserving their basenames and subdirectories. It follows
the routing table and links between sheets in the detected directory.
The preview identifies other Markdown files in that directory that stay
in place. A routed sheet excluded from the repository inventory, such as
an untracked Git-ignored sheet, needs review before the move.
Git-ignored destinations block the move.

The plan converts the existing table to `## Instruction routing` and
previews changes to links in repository Markdown files. This includes
relative links inside moved sheets, image links to assets that stay in
place, and links to directories emptied by the move. Code examples and
source files stay intact. Routes can use Markdown links or standalone
paths in cells, including code-formatted paths. After computing the
rewrites, the preview scans Git-visible text files, including untracked
files. It matches moved filenames and emptied directory names in paths
after decoding common path escapes, normalizing Unicode, and folding
case. The scan includes BOM-marked UTF-16 and UTF-32 text and blocks if
the declared encoding cannot be decoded. Occurrences outside supported
links with valid destinations block the move and list their file and line.
This includes literal examples, unsupported syntax, and paths through
symlink aliases. Resolve flagged references by hand or convert them to
supported links before running a new preview.

The table keeps its rows and points them at the moved sheets. The preview
lists rows that need review, such as links to an external site or a non-sheet
file. It also shows each old and new sheet path and flags external URLs in
the inspected repository that still point to those paths. External URLs
that use those names can also block the move. Links stored outside the
checkout need to be updated at their source. When the planner
finds competing tables or directories, it shows the candidates for owner
review.
After migration, run `agent-kit instructions check` to validate routing
coverage and byte budgets for the existing sheets.

Use `--rules-path PATH` to override the destination. Point it at the
detected directory or set `keep_existing_rules_path = true` in
`.agent-kit-instructions.toml` to keep the sheets in place. The setting
cannot be combined with a different destination or with `--rename`.
A completed routing layout uses its configured rules path on subsequent
runs. Without a layout to migrate or a configured directory, the plan
uses `docs/rules` and proposes a new routing table.

Repeat `--rename OLD=NEW` to give moved sheets new names. Use a
worktree-relative source path or a path relative to the detected topic
directory. A basename on the right keeps the sheet's subdirectory. A path
on the right is relative to the destination directory unless it already
starts with that directory. In a completed layout, a rename with a missing
source is treated as complete if it identifies one existing destination
in the routed inventory. Path-specific legacy byte ceilings follow their
sheets and keep the same limits.

The plan also proposes repository-local configuration when missing and a
Claude adapter if needed, including when `AGENTS.md` already has an instruction
routing section. When there is no routing table to adopt, the default move candidates
are exact, case-insensitive second-level headings named Lead,
Orchestrator, Worker, DB, Database, Permissions, UI, Tickets, or Domain.
Project overview and standing guidance stay in the root. Duplicate
headings, sections containing links, and sections with detected links
to their headings stay in place for manual review. Review references
outside the checkout before approving a move.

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
original destinations. The preview shows links rebased to their original
headings from either guide, including when a heading's generated anchor
changes, and renamed reference labels. Conflicting routing keys,
unresolved inbound anchors, and conflicting definitions within one guide
need owner review before those guides can be merged.

Other imports and managed content beyond the root import require manual review.
A standalone Claude guide without a root import or an identified routing table
also needs manual review for links.
Standalone Claude files with YAML front matter also require manual review,
including files that start with a UTF-8 byte order mark.

Run the same command with `--submit --deliverable SLUG` to queue the
reviewed edits for the Work Board deliverable. Submission records the
proposal for review and leaves repository files untouched.
Approved application moves the sheets in the working tree and removes
the directories emptied by the move. The Git index stays untouched.
Before writing, application checks the Git ignore rules and scans for
inbound paths again. If a new reference appeared or a destination is
now ignored, make a fresh preview and request new approval.
Review the moved files and link edits, then stage them when committing.

An identical submission reports the existing proposal's status. To request a
new review of a discarded or invalidated batch, pass `--reissue` with
`--submit --deliverable SLUG`.
