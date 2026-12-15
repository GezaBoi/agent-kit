# Repository instructions

Run `agent-kit instructions init` in a new Git worktree to opt in to a
repository-local instruction layout. Use `--root PATH` to select a different
worktree. Use `--rules-path PATH` to scaffold the rule sheet in a custom
directory. Commit the generated configuration, instruction pair, and rule directory
with the project. If the root already has instruction files or the selected rules
directory has content, use the
[migration preview](instructions-migration.md). Running init again after the
layout is configured leaves your files as they are.

Keep the project overview and essential constraints in `AGENTS.md`. Place
task-specific Markdown under `docs/rules` and add a relative link under
`## Instruction routing`. The starter layout includes a verification sheet.

```markdown
## Instruction routing

| When | Read |
| --- | --- |
| Changing the database | [Database rules](docs/rules/database.md) |
```

`CLAUDE.md` imports the same instructions with `@AGENTS.md`. For instructions
specific to a directory, put `AGENTS.md` and an importing `CLAUDE.md` in that
directory. Keep project text outside any `agent-kit:begin` and `agent-kit:end`
markers so sync can update the kit-managed section.

Launch Claude Code from the project root to load the root adapter at startup.
Claude loads nested instructions on demand when it reads files in their
directories. A launch from a subdirectory can require trust approval for
parent imports outside the working directory.

The following values are the defaults in `.agent-kit-instructions.toml`.

```toml
rules_path = "docs/rules"
root_budget_bytes = 8192
warning_percent = 95
nested_budget_bytes = 4096
rule_budget_bytes = 12288
index_budget_bytes = 2048
decisions_path = "docs/decisions/instructions.json"
archive_path = "docs/decisions/archive"
```

Paths are relative to the worktree and cannot traverse symlinks or overlap
reserved kit outputs such as `.agent-kit`. The archive directory is separate
from the live rule tree. The optional decisions file contains a JSON array
of records. Each record has a unique lowercase slug `id`, a nonblank string
`rationale`, and a `measurement` that is a nonblank string, finite number,
or nonempty object. IDs start with a letter or digit and use at most 100
lowercase letters, digits, hyphens, or underscores.

For a project with an instruction layout, sync uses the existing compact kit
section when the overlay omits `agents_md.mode`. An explicit overlay mode
continues to apply. To review a change before applying it, use the
[instruction proposal queue](instruction-proposals.md).

## Check the layout

Run `agent-kit instructions check` from the worktree or pass `--root PATH`.
The check is read-only. Add `--json` for a stable report containing the root
used for project routing, measured byte counts, reachable rule files, and diagnostics. Missing or
invalid configuration and other errors give a nonzero exit status. Warnings
leave the exit status successful.

The check measures project text in root and nested `AGENTS.md` files, any
project-owned `AGENTS.override.md` alongside them, and live rule sheets. It
excludes kit-managed blocks in shared guides from project byte budgets and
routing. A private root override is excluded when its content matches the
worktree's private sync receipt and Git lists it as untracked and ignored.
Other overrides are checked as project instructions. Rule files named
`index.md` or `README.md`, ignoring case,
use the smaller index budget. At or above the warning percentage, a file warns.
A file fails only when it exceeds its byte limit.

For staged adoption, record the measured size of an existing oversized file
as a ceiling for that exact path. This example allows an existing 5,216-byte
nested instruction file to continue with a warning. Further growth fails.

```toml
[legacy_ceiling_bytes]
"src/AGENTS.md" = 5216
```

Keep active instructions intact when splitting an oversized sheet. Move
superseded material to the separate archive. A managed private Codex override
can become stale after changes to root project instructions. Run
`agent-kit sync <worktree>` to regenerate the private outputs. If sync reports
drift, use `agent-kit doctor <worktree>` to inspect the pin and generated files.
The check compares project text in project-owned overrides with the canonical
file. Claude imports the current `AGENTS.md` directly
and can also load the separate, locally generated `CLAUDE.local.md`.

### Routing and references

- Put each routing key and its rule link or standalone path in a Markdown table under
  `## Instruction routing`. Keys must be unique. Several keys can point to
  the same rule sheet.
- Use paths relative to the file containing the link. Routing targets are
  Markdown files under `rules_path`. Rule indexes can link onward to more
  sheets. Every live sheet needs a path from the root routing table.
- The check validates local inline links such as `[Details](more.md#safe-changes)`,
  reference links such as `[Details][more]` with a `[more]: more.md` definition,
  defined shortcut reference links, and bare or backtick paths following
  `See`, such as `See more.md#safe-changes`. Encode spaces as `%20` or
  enclose Markdown link destinations in angle brackets. Fragments can identify
  Markdown headings or explicit HTML anchors. Ordinary links can point to
  directories. Fenced examples, HTML comments, and kit-managed sections are
  excluded from link validation.
- Nested provider pairs are discovered from tracked and non-ignored untracked
  Git files with common vendor and generated directories excluded. An
  ignored, untracked provider file does not complete a pair. Each `CLAUDE.md`
  imports the `AGENTS.md` in its own directory, with optional agent-kit markers
  around the import.
