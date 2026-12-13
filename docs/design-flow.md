# Design review flow

This proposal adds an optional, owner-controlled design review path to Work Board. It keeps implementation under the Lead's control and makes visual approval an explicit Board decision.

## Install and opt in

- Offer a machine-level install only as an optional action approved by the owner. Explain that providers may need separate trust steps and that enabling detector hooks is not the same as approving tool permissions.
- Install and configure only after the owner opts in. Keep shared project guidance in tracked documentation and shared design context; put machine-specific consent, paths, and overrides in private local configuration. `init` and `document` should make this shared-versus-private distinction explicit.
- On first setup, ask one conclusive yes/no question about whether design checks are enabled for this project. Record the answer so startup does not keep prompting. A false answer leaves the flow available for explicit manual use but does not silently enable hooks.
- Effective opt-in is the combination of the owner's project choice and provider capability/trust. Run provider-specific hooks only when both permit it. Codex requires a trusted project and review of the exact non-managed hook through `/hooks`; tool approval alone is insufficient. If provider trust or runtime execution cannot be confirmed, explain the manual detector fallback and do not claim that automatic checks ran. See [Codex hooks](https://learn.chatgpt.com/docs/hooks) and [Claude Code hooks](https://code.claude.com/docs/en/hooks).

## Web review

1. The Lead proposes a shape and starts a static web mockup on loopback. Keep helper and preview URLs on loopback ports at or above 8400. Do not expose the helper to the network or sign the user into Impeccable.
2. Ask the owner through the existing Work Board question flow, with the typed action **Review design** and the mockup URL. Include the workspace and host route needed by the client.
3. Open the URL with Paseo's supported workspace navigation API, `navigation.openBrowser({ url, workspaceId, serverId? })`. The workspace must exist on the selected host. Do not add an automatic external-browser fallback. See [Paseo's browser contract](https://paseo.sh/docs/plugins/reference.md#open-a-workspace-browser).
4. Keep the agent session active while live review is running. The owner may accept an upstream variant or discard it. An accepted variant changes only the mockup; it is a proposal, not implementation authorization. Discarding does not approve any work.
5. The owner explicitly approves the proposed design in Work Board. That approval is the signal for the Lead to implement the approved direction. Review the resulting source diff as usual.
6. Stop the live helper when review ends. Report that the helper and preview are loopback-only, that no sign-in is used, and that model requests still travel through the active provider's normal model transport. Impeccable's telemetry and update-check opt-outs do not change that model transport. See [Impeccable live mode](https://impeccable.style/docs/live).

If live web review is unavailable, the Lead can offer static screenshots and record the owner's decision in the same Board question flow. An operational failure blocks the automated path; it does not count as approval.

## Native interface review

For native UI, use screenshots or static visual exploration, then perform a manual visual audit. Run the detector only over supported source or assets. Do not inject a browser helper into a native app. Static source findings cannot establish rendered quality; device or simulator screenshots are required for that judgment.

## Checks and reporting

- Reviewer's critique and audit should examine the changed interface. Identify UI paths from the working diff, including committed changes in the review scope; do not limit detection to currently uncommitted files.
- Use Impeccable's default error threshold. Errors and operational failures block completion. Review warnings and advisories manually, record which were adjudicated, and leave anything not inspected unclassified. Optional SARIF output may be offered for consumers that need it.
- Hook output is evidence only when the relevant provider hook is trusted and its execution is confirmed. Otherwise, state that hooks were not verified and run the explicit detector fallback when available.
- Do not add a CI workflow as part of this flow. Keep all preview/helper URLs loopback-only and use provider model transport as configured by the active session.
