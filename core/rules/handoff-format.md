# Handoff Format

Every brief and successor checkpoint must contain: safety_prelude (full project safety text, never a pointer), objective, approved_scope, acceptance_criteria, repository, branch, head, decisions, remaining, findings, questions, authority, verification. Begin worker briefs with routing to the lead, including lead identity and supported messaging mechanism. Preserve unresolved findings, failed-correction escalation and approval boundaries across handoffs.

## File references

In reports and owner messages, reference files as markdown links with a `file://` URL and the full absolute path, e.g. `[name.sql](file:///Users/me/evidence/name.sql)`. Never shorten paths with `...` or `~`.

## Successor attribution

For every role handover, create the successor with `role=<exact Paseo profile name>`, `predecessor=<old agent ID>` and the same `deliverable` label when present; include these labels in the checkpoint. Use Paseo MCP `create_agent` to record `paseo.parent-agent-id` automatically, or CLI `--label "parent=$PASEO_AGENT_ID"` to record the creator. Carry the deliverable into all child agents and add `pr=<number>` once available if cheap.

## Archiving and successions

Archiving cascades to children and can kill their running work; messaging children does not protect them.
Before archiving a predecessor or any parent, run `agent-kit agents reparent --from <old> --to <successor>`.
Always archive via `agent-kit agents archive <agent-id>`.
