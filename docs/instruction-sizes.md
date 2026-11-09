# Generated instruction sizes

Measured for v0.2.4 using the stock `core/templates/agent-kit.toml`, an empty
repository instruction surface and `generate.outputs`. Estimates are characters / 4,
not tokenizer counts; no content was trimmed. Private tool paths use this checkout
(`/Users/me/Dev/agent-kit/tools`); deployed absolute path lengths change counts.
Existing project text and Claude imports are excluded from these baseline sizes.

| Surface | Estimated tokens |
|---|---:|
| Shared AGENTS.md (marked section included) | 2926.50 |
| Shared CLAUDE.md (marked section included) | 14.75 |
| Private AGENTS.override.md | 2945.25 |
| Private CLAUDE.local.md | 2945.25 |

All three skill discovery paths (`.claude/skills`, `.codex/skills`,
`.agents/skills`) have identical sizes for each role. Commands live under
`.claude/commands`. The table reports each individual file. A runtime total is
one repository instruction surface plus one selected skill or command; it does
not add alternative discovery copies or assume all roles load together.

| Role | Each skill | Command | Shared + skill | Shared + command | Private + skill | Private + command |
|---|---:|---:|---:|---:|---:|---:|
| orchestrator | 1855.25 | 1848.75 | 4781.75 | 4775.25 | 4800.50 | 4794.00 |
| lead | 1932.50 | 1928.00 | 4859.00 | 4854.50 | 4877.75 | 4873.25 |
| implementer | 1025.00 | 1018.75 | 3951.50 | 3945.25 | 3970.25 | 3964.00 |
| reviewer | 1007.50 | 1002.00 | 3934.00 | 3928.50 | 3952.75 | 3947.25 |
| risk-reviewer | 988.50 | 981.75 | 3915.00 | 3908.25 | 3933.75 | 3927.00 |
| watcher | 971.25 | 966.00 | 3897.75 | 3892.50 | 3916.50 | 3911.25 |

Physical output totals (all 26 files, including alternative adapter copies): shared
34026.50; private 36975.75 estimated tokens.

The three largest logical sections (individual core rule bodies, stripped as
the generator embeds them) are:

| Section | Estimated tokens |
|---|---:|
| friction.md | 541.25 |
| lead.md | 481.50 |
| orchestrator.md | 400.25 |
