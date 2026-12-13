# Repository instructions

Run `agent-kit instructions init` in a new Git worktree to opt in to a
repository-local instruction layout. Use `--root PATH` to select a different
worktree. Use `--rules-path PATH` to scaffold the rule sheet in a custom
directory. Commit the generated configuration, instruction pair, and rule directory
with the project. If the root already has instruction files or the selected rules
directory has content, use the migration workflow. Running init again after the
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

The following values are the defaults in `.agent-kit-instructions.toml`.

```toml
rules_path = "docs/rules"
root_budget_bytes = 8192
warning_percent = 95
decisions_path = "docs/decisions/instructions.json"
archive_path = "docs/decisions/archive"
```

Paths are relative to the worktree and cannot traverse symlinks. The archive
directory is separate from the live rule tree. Decision records are kept in a
JSON array in the decisions file.

For a project with an instruction layout, sync uses the existing compact kit
section when the overlay omits `agents_md.mode`. An explicit overlay mode
continues to apply.
