# Design review flow

This flow adds an optional, owner-controlled design review path to Work Board. It keeps implementation under the Lead's control and makes visual approval an explicit Board decision.

## Install and opt in

- Offer a machine-level install only as an optional action approved by the owner. Explain that providers may need separate trust steps and that enabling detector hooks is not the same as approving tool permissions.
- Install and configure only after the owner opts in. Keep shared project guidance in tracked documentation and shared design context; put machine-specific consent, paths, and overrides in private local configuration. `init` and `document` should make this shared-versus-private distinction explicit.
- The project Orchestrator routes one yes/no question for the project owner to confirm in Work Board. `agent-kit design decide` records the answer as `[design].impeccable` in the effective overlay. Absence means unasked and `false` records a decline. The project choice and machine installation are separate. The guarded Board answer stores its delivery receipt in the same transaction and records local consent under the existing user account trust.
- Run the pinned installed skill's `init` and `document` workflows to capture missing context and preserve existing design. `agent-kit design context --json --prepare` provides the paths and a private draft area. `agent-kit design context --publish` promotes only new Markdown. Shared kit mode commits the published PRODUCT.md and DESIGN.md. Private kit mode keeps new documents under the Git common directory, accessible from linked worktrees. Sidecars and other generated artifacts stay in scratch. If the upstream context loader sees only a local document, use both effective paths printed by the project command.
- The owner’s local Board confirmation is required for user-scope hooks in a shared project. A checked-in `impeccable = true` without that confirmation uses the manual detector by default. If the owner wants automatic checks, record their explicit local confirmation on the same enrollment question. An existing setting does not trigger a repeat prompt.
- Effective opt-in for hooks combines the owner's project choice, any required local confirmation, and provider capability and trust. Run provider-specific hooks only when both permit it. Codex requires a trusted project and review of the exact non-managed hook through `/hooks`; tool approval alone is insufficient. If provider trust or runtime execution cannot be confirmed, explain the manual detector fallback and do not claim that automatic checks ran. See [Codex hooks](https://learn.chatgpt.com/docs/hooks) and [Claude Code hooks](https://code.claude.com/docs/en/hooks).

## Web review

1. The Lead uses the installed skill’s `shape` workflow and starts a scratch static web mockup on loopback. Keep helper and preview URLs on loopback ports at or above 8400. Do not expose the helper to the network or sign the user into Impeccable.
2. Ask with `agent-kit board ask SLUG "Approve this design for implementation?" --choice Accept --choice Revise --preview-port PORT`. The question includes the available tailnet link, the loopback link, and any live editing instructions. Tell the project Orchestrator the returned question ID. They route it with `agent-kit board with-owner SLUG q-N`. Attach the preview with `agent-kit board waiting SLUG --reason "Review design" --question q-N --design-url URL --design-workspace WORKSPACE_ID`. Use the question’s tailnet URL when available and the loopback URL otherwise. The client uses the linked workspace and host when opening the preview.
3. Open the URL with Paseo's supported workspace navigation API, `navigation.openBrowser({ url, workspaceId, serverId? })`. The workspace must exist on the selected host. Do not add an automatic external-browser fallback. See [Paseo's browser contract](https://paseo.sh/docs/plugins/reference.md#open-a-workspace-browser).
4. Keep the agent session active and poll Impeccable while live review is running. The owner may accept an upstream variant or discard it. An accepted variant changes only the mockup; it is a proposal, not implementation authorization. Discarding does not approve any work.
5. The owner selects **Accept** in Work Board to authorize implementation. **Revise** returns the proposal to design review. Review the resulting source diff as usual.
6. Stop the live helper when review ends. Report that the helper binds to loopback, that the review share ends when the owner answers, and that model requests still travel through the active provider's normal model transport. The flow uses no Impeccable sign-in. Impeccable's telemetry and update-check opt-outs do not change that model transport. See [Impeccable live mode](https://impeccable.style/docs/live).

If live web review is unavailable, the Lead can offer static screenshots and record the owner's decision in the same Board question flow. An operational failure blocks the automated path; it does not count as approval.

## Tailnet preview links

Run `agent-kit preview share --port 8401` for other local HTTP previews you send to the owner. Include the HTTPS link and the loopback link, or include the reported reason when only loopback is available. Link an existing Board question with `--deliverable SLUG --question q-N` from its repository. For new questions, use `board ask --preview-port PORT` to create the share and include both links in the question automatically. An HTTPS design URL must match a verified, unexpired share linked to that exact question.

The preview server binds to `127.0.0.1`. Tailscale Serve proxies it to a URL such as `https://host.example.ts.net:8401` on the owner’s tailnet. The kit checks Tailscale’s local view for a running client, one visible user and no visible shared devices. The local view reflects devices and users visible to this host under the tailnet policy. Configure this only on a personal tailnet where you control access. HTTPS must be available in Tailscale and the port must pass an HTTPS HEAD check before the kit publishes a link. The kit skips ports occupied by other Serve or Funnel entries. See [Tailscale Serve](https://tailscale.com/docs/reference/tailscale-cli/serve).

In `machine.toml`, the defaults are:

```toml
[preview]
tailnet = "auto"  # Set to "off" to use loopback only.
max_lifetime_hours = 24
```

Use `agent-kit preview list` for share age, expiry, and reason. Repeat `preview share` on the same port to renew it. Use `preview unshare --port PORT` to remove it early. The sweep runs on `preview share`, `preview list`, and `board check stale`. It removes kit shares on expiry, closed loopback ports, answered or resolved questions, and completed deliverables. Board answer, resolve, and done also trigger cleanup after saving the change. Sweep-based expiry is applied the next time a sweep runs. The kit leaves Serve entries it finds changed outside the kit alone. Avoid managing the same port concurrently with the Tailscale CLI, which applies changes separately from the kit’s ownership checks.

For a page using Impeccable Live, the HTTPS link is **view only**. The browser’s live script points to a loopback helper that can write source. The kit keeps that helper out of Serve. The HTTPS proxy serves the preview HTML as generated, including Impeccable’s script tag and its token. Restrict the share to your own devices. If the live script is injected only on a subpage, pass the helper’s `serverPort` with `board ask --preview-helper-port PORT` or `preview share --helper-port PORT`. The kit checks the helper on loopback. If it detects an SSH listener on the host’s tailnet address, the question and share output include a command to forward both loopback ports over SSH. Run `agent-kit preview connect --host owner@host.example.ts.net` on your review device. It lists active shares over SSH, asks which preview to open when there are several, and starts one SSH tunnel with loopback forwards for all listed preview and helper ports. Use `--port PORT` to choose directly. It opens the local preview in your browser and closes the tunnel on Ctrl-C. It reports local port conflicts before opening the tunnel. It prompts for the Remote Login account if you omit `--host` and have no `AGENT_KIT_PREVIEW_HOST` setting.

If the review device has Python 3 and SSH but lacks agent-kit, copy [the standalone client](../tools/preview_connect.py) or fetch its source from your host with the command in the question. Save it as `preview-connect.py` and run `python3 preview-connect.py --host owner@host.example.ts.net`. The client starts only when you run it and accepts connections only on your review device’s loopback interface. The question also includes a manual SSH command when Remote Login is reachable. If Remote Login is unavailable, live editing is host-only.

## Native interface review

For native UI, use screenshots or static visual exploration, then perform a manual visual audit. Run the detector only over supported source or assets. Do not inject a browser helper into a native app. Static source findings cannot establish rendered quality; device or simulator screenshots are required for that judgment.

## Checks and reporting

- Reviewer's critique and audit should examine the changed interface. Run the installed skill’s critique and audit, then run `agent-kit design check --base REF` against the local review target. The gate passes explicit supported paths from the merge base to the working checkout to the pinned detector, including committed changes and non-ignored untracked source. It uses the detector’s default rules without project detector overrides.
- The kit gate blocks on errors or operational failures. The pinned detector returns exit 2 for warnings as well as errors, so the kit classifies severity from its structured output. Review warnings and advisories manually, record which were adjudicated, and leave anything not inspected unclassified. Add `--sarif` for the upstream SARIF report.
- Hook output is evidence only when the relevant provider hook is trusted and its execution is confirmed. When trust or execution is unverified, report that and use the explicit detector check as the default.
- Do not add a CI workflow as part of this flow. Keep the preview and live helper bound to loopback and use provider model transport as configured by the active session.
