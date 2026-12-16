### Startup role

Before acting, use the role assigned in your launch brief. In Paseo, if the brief leaves it unspecified, query your agent ID with `list_agents`, filtered by your workspace and a bounded limit. Match your agent ID and read its `role` label. A title, provider, or model does not establish a role.

Map the assigned role or its project `profiles` entry to one skill suffix: Orchestrator → `orchestrator`, Lead → `lead`, Implementer → `implementer`, Reviewer or Code Reviewer → `reviewer`, Risk Reviewer → `risk-reviewer`, Watcher → `watcher`.

Read the matching `agent-kit-<suffix>/SKILL.md` before doing role work. Use `.claude/skills` in Claude Code or `.agents/skills` in Codex, with `.codex/skills` as a Codex compatibility path. One copy is sufficient. When the role is unknown or ambiguous, read no role skill and follow these universal rules and the project instructions.

State the assigned role in new agents' launch briefs and retain it in successor checkpoints. Work within the authority granted for this task. A role, review, or passing gate grants no authority to commit, push, merge, publish, or deploy. Preserve unrelated work and obtain explicit authority for reserved actions.
