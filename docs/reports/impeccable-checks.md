# Impeccable detector check

## Result

The pinned Impeccable detector (`impeccable@4.13.11`, engine `0.1.46`) was run in JSON mode with configuration disabled against the Work Board client source and eight static HTML mockups. The client source scan returned **0 findings**. The static mockups returned **237 warnings, 14 advisories, and 0 errors**.

Manual review adjudicated eight warnings as false positives: four side-tab reports are status-semantic examples, and four monotonous-spacing reports are deliberate recurrences on the documented spacing scale. The remaining warnings and all advisories are unclassified; they were not individually reviewed. Counts include the eight adjudicated warnings.

Use the kit’s error threshold. The pinned detector returns exit 2 for primary warnings as well as errors. Warnings and advisories require manual review; an operational failure or error blocks the check. Optional SARIF output is available for future tooling, but no CI workflow was added. A static React Native source scan cannot establish the quality of rendered screens.

## Method and evidence

The reproducible command shape is `impeccable detect --no-config --json <paths>`. The detector supports JSON output and SARIF according to its [published package documentation](https://www.npmjs.com/package/impeccable). This report records counts from sanitized output; local paths and raw diagnostic payloads are intentionally omitted.

The separate live-mode spike used project-local Impeccable `4.13.11` with engine `0.1.46`, telemetry disabled, and update checks disabled. The inspected environment reported Paseo CLI/server `0.21.1`, Codex CLI `0.167.1`, and Claude Code `2.1.341`. Its evidence showed the helper and browser page communicating over loopback. The agent session must remain active to poll for selections and variant requests. Accept writes the chosen variant to source; discard restores the original selection. Impeccable does not require sign-in for this flow, but the active coding agent's model transport remains in use and can receive project content. A live result is therefore not a local-only model workflow. See [Impeccable live mode](https://impeccable.style/docs/live).

The browser contract supports `navigation.openBrowser({ url, workspaceId, serverId? })`; the workspace ID must belong to the selected host, and no external-browser fallback occurs automatically. `localhost` refers to the local desktop, including for remote workspaces. See [Paseo's workspace browser reference](https://paseo.sh/docs/plugins/reference.md#open-a-workspace-browser).

## Hook and trust evidence

The reviewed upstream registrations are Codex `PostToolUse` for `Edit|Write|apply_patch` (5-second timeout) and `Stop` (30 seconds), and Claude Code `SessionStart` (5 seconds), `PostToolUse` for `Edit|Write` (5 seconds), and `Stop` (30 seconds). Neither provider registration uses `PermissionRequest`. These are provider hooks, not Paseo plugin lifecycle hooks.

The initial live Paseo inspection, before the isolated rehearsal below, recorded 0 hook executions and 0 hook trust approvals. For Codex, a trusted project and explicit approval of the exact non-managed hook definition through `/hooks` are distinct requirements; ordinary tool approval does not grant hook trust. No Paseo-facing Codex hook trust control was confirmed. Claude Code loads user, project, and local settings, while its tool permission mode remains independent of hooks. See the [Codex hooks documentation](https://learn.chatgpt.com/docs/hooks) and [Claude Code hooks reference](https://code.claude.com/docs/en/hooks).

### Isolated provider rehearsal

A scratch Paseo daemon started one Claude Code agent and one Codex agent for successful edit probes against local mock model streams. The mocks requested the edits through real provider tools. Both providers ran the pinned Impeccable hook (`4.13.11`, engine `0.1.46`) through a scratch launcher. Across the two successful edits, each `PostToolUse` invocation returned two findings (`gradient-text` and `low-contrast`). Each agent's next model request contained its exact hook output. Both `Stop` invocations completed quietly. The rehearsal exercised provider dispatch and model-context delivery. Managed setup and launcher validation have their own gate.

Codex accepted project trust first. App-server `hooks/list` then showed the exact non-managed `PostToolUse` and `Stop` definitions as untrusted. After explicit approval through the normal `/hooks` interface, the same definition hashes showed as trusted. A fresh Paseo-started agent in auto mode then used `apply_patch` and received the findings.

Claude's isolated terminal onboarding stopped at its connectivity check before folder trust. The Paseo-started agent received one normal permission approval for `Write`, independent of hook execution, and the findings reached its next model request. To verify unattended edits, complete normal Claude Code onboarding, accept folder trust in the same project and configuration, and repeat the edit in a fresh Paseo-started agent.

Use the explicit detector by default whenever the current setup cannot show hook output from a real edit. Resume the explicit detector gate if a provider or hook configuration changes and hook delivery is unverified.

## Limits

Detector results are static rule matches, not a rendered visual review. Manual review remains necessary for warnings and advisories, and screenshots or a live visual exploration are needed to judge rendered quality. The scan does not establish native UI quality, interaction behavior, or accessibility across device sizes. Live mode supports web pages and static HTML, not native iOS or Android interfaces. The evidence records one spike environment and does not prove that every host or provider setup behaves identically.
