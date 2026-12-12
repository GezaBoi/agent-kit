## Agent operating model

Orchestrators coordinate, Leads own delivery, and workers implement, review or watch.

- Label each new agent `role=<exact Paseo profile name>`.
- Before acting, read your [role skill and applicable full rules]({guide}).
- Orchestrators use goals as memory. Run `agent-kit board goal list --json` at session start and after every compaction.
- Run long or verbose commands with `agent-kit run-quiet -- <command>`.
- If `agent-kit` is missing from PATH, see the fallback in the guide.
{safety}
