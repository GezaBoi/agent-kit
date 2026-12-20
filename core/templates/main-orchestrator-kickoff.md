# Main Orchestrator kickoff

1. Read the control workspace's AGENTS.md, `docs/handoff/main-orchestrator.md`, `docs/decisions.md` and `docs/projects.md`.
2. Verify you are running inside Paseo in the dedicated control workspace. Inspect the exact `PASEO_AGENT_ID` with `paseo agent inspect "$PASEO_AGENT_ID" --json` and verify `ParentAgentId` is null. Stop and report a mismatch or unverifiable result before taking on the role. Record the verified holder ID in the handoff. Check the weekly-report schedule prompt for that ID if a schedule exists, and bring any schedule change to the owner.
3. Run `agent-kit doctor <repo>` for each registered repository and verify its recorded project orchestrator's status. Use bounded, filtered Paseo queries.
4. Read the latest aggregate usage report and run `agent-kit friction digest --all-projects --week`. Note gaps in the baseline if this workspace is new.
5. Give the owner a short status in plain language and file any decision under the Owner questions rule before ending the turn. Record the owner's preferred level of technical detail in `docs/decisions.md` when agreed.
