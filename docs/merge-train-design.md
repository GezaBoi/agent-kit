# Merge train design

## Purpose and boundaries

The merge train tests an ordered set of eligible pull requests against the exact base and heads it plans to publish. It is an opt-in, reusable GitHub Actions workflow released with agent-kit. The caller pins the full published kit commit SHA; tags, branches, `main`, and `latest` are invalid. The engine checkout derives its repository and SHA from GitHub Cloud's `job.workflow_repository` and `job.workflow_sha`, avoiding a duplicate caller-supplied ref; these `job.workflow_*` values are unavailable on GitHub Enterprise Server. No daemon or plugin is exposed to inbound cloud traffic.

The design has two independent execution domains:

1. A GitHub-hosted, read-only check job receives no publication credential or repository write token. It checks candidate metadata and required checks and runs candidate code inside an isolated Docker container. The container has no runner environment, Docker socket, Actions cache, or credentials mounted into it.
2. A privileged publication job independently reconstructs the deterministic synthetic merge tip from verified commit SHAs, rechecks eligibility and review state, and publishes only the tested prefix through Git. It uses a narrowly scoped credential available only to this job.

The runner's normal process environment is not passed to candidate code. The test container has no network access or Git metadata and does not fetch submodules; its digest-pinned image must already contain all test dependencies. Candidate code cannot access the host Docker socket, Actions cache, or credentials. Check outputs are treated as untrusted data and are not executable instructions to the publication job. Gate workflows, actions, and dependencies use immutable commit references or an independently trusted dependency policy.

## Configuration and activation

The feature in `agent-kit.toml` `[merge_train]` is off by default. Enabling it with the CLI validates prepared project settings, sets `enabled=true`, and generates a caller pinned to the requested kit commit. The caller schedules `17 */4 * * *` as a best-effort backup and starts with one cheap, read-only scan of current eligibility; only a ready scan starts expensive work. PR metadata gating uses `pull_request_target` and executes only trusted base-revision code. Schedule and manual dispatch recheck review-only changes; an optional `workflow_run` trigger is only a wake-up for trusted required-check workflows. No caller artifact is consumed as a test result. No local repository hooks or inbound Paseo daemon route are used.

Defaults are conservative and reversible:

- Minimum batch size: 6 eligible items before a normal scheduled train runs.
- Maximum batch size: 16.
- Oldest eligible item wait threshold: 24 hours; reaching it permits a smaller batch.
- An urgent label may override the minimum batch and wait threshold, but not eligibility, checks, review, batch maximum, or publication guards.
- Up to 4 additional test runs may be spent on failure isolation after the initial batch run.
- Scheduled runs are best effort at `17 */4 * * *`; GitHub may delay scheduled events. A missed schedule does not weaken PR-event gating. At one minute per scan, this is about 180 billable minutes in a 30-day private-repository month versus about 1,440 for a twice-hourly scan, because private GitHub-hosted job minutes round up per job.
- PRs touching configured `single_lane_paths` always run as a batch of one, including when otherwise eligible neighbors exist.

An owner must first record a wait with `agent-kit board waiting --pr <verified-PR-number>`; Queue generates a review card specifically for that owner wait. The operator of the owner's private trusted host sets `[work_board].merge_train_approver`; the active `gh` account must match it. The review action supplies an explicit `commit_id`, does not self-approve, and never silently approves a newer pushed head or merges the PR. The card is scoped to the requested head and must pass the same fresh eligibility and publication checks.

## Candidate selection and eligibility

A PR is a candidate when any configured head branch prefix matches or its author matches; drafts and all other PRs are excluded. Candidate branch prefixes, authors, and approvers are repository configuration.

Before testing and again immediately before publication, the train verifies:

- The PR is open, non-draft, and still matches candidate policy.
- Its base branch is the configured protected base and its head/base SHAs are the pinned SHAs for this batch.
- Every required check is green for that exact head and bound to its trusted GitHub App identity. Built-in Actions checks also bind `{app_id=N, workflow="ci.yml"}` so a same-named check from another workflow cannot qualify. Accept a workflow-bound Actions result only with a verified `pull_request` event, matching PR/base/head association, and run-attempt job. Missing API association fails closed, including cases where fork metadata is unavailable. The repository author may use a trusted external check App or explicitly set `required_checks = {}` when relying on the isolated synthetic merge check.
- The latest-head GitHub approving review is authorized under repository policy. This is mandatory. Provenance requires a matching authenticated workflow run/attempt artifact and GitHub bot comment for that exact head; no additional private key is used. Artifact availability follows repository retention; target up to 90 days where policy permits. After proof expires, repeat checks for the same head; delayed notification may wait for that fresh proof.
- The configured approval hook receives JSON and must return strict JSON `true`; `false`, malformed output, or failure vetoes. A true result is an additional condition and cannot grant a missing GitHub approval. Approval and pre-merge hook programs are resolved from the original trusted base SHA at attempt start and stay frozen for that attempt, including culprit revalidation after a green-prefix push.
- The trusted pre-merge hold hook receives pinned PR/base/head JSON. `{"approver": null}` clears the hold; `{"approver": "reviewer-login"}` requires that reviewer. Blank, malformed, missing-field, or other output fails closed. While held, that reviewer must approve the current SHA; self-approval is disallowed. A repository may use a label as an administrative hold signal; the label is not an eligibility input and cannot clear a named hold. `merge-train:urgent` may override batch thresholds only, never review, hooks, or holds.

Required checks, authorized reviewers, trusted App identities, candidate policy, hooks, and labels are repository configuration. A missing, malformed, unavailable, or ambiguous authorization result fails closed for eligibility. Infrastructure failures are reported as infrastructure failures rather than attributed to a candidate. Native GitHub merge queue availability is separate: organization-owned public repositories qualify, including on free plans; private organization repositories require Enterprise Cloud. The train does not depend on native queue availability. [GitHub merge queue availability](https://docs.github.com/en/enterprise-cloud%40latest/repositories/configuring-branches-and-merges-in-your-repository/configuring-pull-request-merges/managing-a-merge-queue).

## Ordered batches and publication

For an eligible PR, age starts at its GitHub creation timestamp (`created_at`); eligibility does not reset that timestamp. Eligible PRs are ordered by GitHub creation timestamp (`created_at`), then a stable repository-local tie breaker. The selected sequence is pinned as `(PR identity, base SHA, head SHA)` tuples before tests start. No PR is rebased or silently replaced during a run. At most 16 PRs enter a batch.

For each ordered prefix, the workflow constructs the synthetic merge result in order against the pinned base. The test job checks the resulting tree in the isolated container. The privileged job independently reconstructs the expected deterministic synthetic tip from the same verified SHAs and checks that it matches the tested tip. It then performs fresh review, check, hold, base, and head validation.

Publication uses an exact base lease and an ancestry guard. The train publishes only the tested prefix whose reconstructed tip matches the successful test result. It never force-pushes around a changed base or head. If the lease or ancestry guard fails, publication stops and the batch is retried against fresh state.

GitHub provides no atomic transaction spanning repository base, PR heads, and review state. Therefore the design pins exact commits, validates as late as possible, and uses an exact base lease plus ancestry checks to close the publication race window. A state change after final validation can still race with a Git operation; the guards prevent advancing an unexpected base, and a subsequent run re-evaluates eligibility. Direct pushes and repository rulesets may reject publication, including policies requiring linear history, signatures, or required checks on the target update. These are prerequisites to assess with the repository administrator; the train fails closed on remote rejection. Never weaken protections to make the train work. A push authenticated with `GITHUB_TOKEN` does not trigger ordinary push workflows, so required CI must be independently configured for the tested gate. See [protected branch settings](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-protected-branches/managing-a-branch-protection-rule) and [GITHUB_TOKEN event behavior](https://docs.github.com/en/actions/concepts/security/github_token).

## Failure isolation and reporting

When a batch fails, the train bisects known-failing ordered prefixes using no more than four additional test runs. A prefix is publishable only if it has explicit green test evidence and the privileged job can reconstruct its exact tip. A test-failure culprit report requires exact evidence at adjacent ordered-prefix boundaries and a repeat red result for the same failing prefix within the four extra probes. A deterministic merge conflict needs one conflict result. Reports make no global monotonicity inference and identify only the addition supported by adjacent boundary evidence. They include clean-prefix confidence and distinguish reproducible candidate failures from infrastructure, timeout, nondeterministic, or ambiguous outcomes; ambiguous or infrastructure failures do not blame a PR.

For every blocked head, the workflow persists a trusted bot marker keyed by the exact blocked head SHA. Notifications are routed locally through a provider-neutral Paseo `gh` bridge to the PR-owning agent or the project orchestrator. Routing is deduplicated by blocked-head marker so repeated schedule and event deliveries do not create repeated handoffs. The bridge operates from the local side; there is no cloud-to-local-daemon connection.

## Provider mixes

Merge-train decisions and GitHub credentials are provider-neutral. The workflow and local bridge must behave the same under each supported agent routing mix:

1. Claude-only: all agent roles use Claude.
2. Codex-only: all agent roles use Codex.
3. Mixed: roles use both Claude and Codex.

The test matrix verifies that each mix receives the same blocked-head identity, deduplicated routing, and destination selection. Provider choice does not change GitHub authorization or workflow privilege boundaries.

## Delivery slices and acceptance scenarios

Exactly eight requested commits make up the delivery: design, engine, approval/Queue, candidates/hold, workflow/schema with attestation, routing, CLI, and docs/rules. The workflow author owns schema, approval, and candidate logic.

| Slice / commit | Scope | Acceptance scenarios |
| --- | --- | --- |
| 1. Engine | Selection engine, pinned synthetic tips, eligibility and exact publication core. | S3–S12 |
| 2. Approval and Queue | Workflow-author-owned GitHub review authorization, veto/hold integration and owner-wait Queue review confirmation. | S5, S6, S18 |
| 3. Candidates and hold | Workflow-author-owned candidate policy, ordering, single-lane paths, batch thresholds and base-hold behavior. | S3, S4, S6, S21 |
| 4. Workflow and schema | Reusable workflow, shared `agent-kit.toml` schema, event triggers, privilege boundaries, immutable dependencies and attestation. | S1, S2, S7–S10, S13 |
| 5. Routing | Trusted blocked-head marker and local provider-neutral bridge. | S13–S15 |
| 6. CLI | `enable`, `disable`, and `status` controls, including current effective configuration. | S19 |
| 7. Docs and rules | Operator guidance, local simulations, gated scratch rehearsal and rules/known prerequisites. | S16, S17, S20 |

### Given / When / Then scenarios

- **S1 — Feature switch and release pin:** Given prepared settings and an enabled caller, then cron `17 */4 * * *` runs a best-effort no-op scan. Given disabled or missing configuration, then the feature remains off. Any pin other than the full published kit commit SHA is rejected; engine repository and SHA come from `job.workflow_repository` and `job.workflow_sha`.
- **S2 — Event handling:** Given an enabled train, when a qualifying PR metadata event occurs, then a read-only scan evaluates current eligibility using trusted base-only code and makes no PR or repository state changes. Schedule/manual triggers revisit review-only changes; optional `workflow_run` is only a wake-up and no caller artifact becomes test evidence.
- **S3 — Candidate and draft rules:** Given open PRs, when selection runs, then configured branch-prefix OR configured-author matches are candidates and drafts are excluded.
- **S4 — Batch thresholds:** Given fewer than six eligible PRs, when the oldest eligible PR has existed for less than 24 hours since its GitHub creation timestamp, then no ordinary scheduled batch starts. At the threshold, a smaller batch may start; an urgent label may bypass these two thresholds. In all cases no batch exceeds 16.
- **S5 — Checks and reviews:** Given a candidate head, when checks are evaluated, then every required check for that exact head is green and bound to the configured trusted App identity. A workflow-bound Actions check also requires verified PR event, PR/base/head association, and run-attempt job; missing association fails closed. An empty `required_checks` is an explicit repository-author choice to rely on the isolated synthetic merge check. Latest-head authorized GitHub approval is mandatory.
- **S6 — Veto and hold:** Given an approval hook returning anything except strict JSON `true`, then the candidate is vetoed. Given the trusted pre-merge hook returns `{"approver": "reviewer-login"}`, then only that reviewer's approval of the current SHA clears the blocking hold; self-approval is rejected. `{"approver": null}` clears it, while blank or malformed output fails closed. A repository label may signal a hold administratively but does not control eligibility.
- **S7 — Untrusted code boundary:** Given a candidate containing arbitrary code, when tests run, then only the isolated Docker container can execute it; the container has no runner environment, network, Git metadata, submodule fetch, Docker socket, Actions cache, or credentials. The digest-pinned image supplies all dependencies.
- **S8 — Exact test input:** Given a pinned ordered batch, when the check job builds the test result, then it records the base/head SHAs and deterministic synthetic tip; changes to a PR head invalidate the run.
- **S9 — Fresh publish validation:** Given green exact-tip evidence, when publication begins, then the privileged job reconstructs the same tip and freshly checks eligibility, review, checks, and holds before attempting Git publication. Hook programs stay frozen at the original trusted base for the attempt, including culprit revalidation after prefix push.
- **S10 — Lease and compatibility:** Given the base changed or the ancestry guard fails, when publication is attempted, then no unexpected ref is advanced. Given direct-push or ruleset restrictions reject the exact operation, then publication fails closed and reports the remote rejection without weakening protections.
- **S11 — Prefix diagnosis:** Given a failed ordered batch, when at most four additional runs are made, then only explicitly green prefixes reconstructed to their exact tip may publish.
- **S12 — Attribution confidence:** Given exact adjacent prefix-boundary evidence that isolates an addition, then a culprit report identifies that addition with clean-prefix confidence. A test-failure report needs repeat red evidence for the same prefix within four extra probes; a deterministic merge conflict needs one conflict result. The report makes no global monotonicity inference. Given infrastructure or ambiguous evidence, no candidate is blamed.
- **S13 — Durable blocked marker:** Given a blocked head SHA, when the workflow records it, then a trusted bot marker persists against that exact head; a new head receives a distinct marker. Artifact proof follows repository retention, targets up to 90 days where allowed, and after expiry requires fresh checks of the same head before notification.
- **S14 — Local deduplicated routing:** Given a blocked-head marker, when routing occurs, then a provider-neutral local Paseo `gh` bridge sends one notification to the owning agent or project orchestrator. Repeated deliveries are deduplicated and no cloud service contacts the local daemon.
- **S15 — Provider mix parity:** Given Claude-only, Codex-only, or mixed Claude/Codex assignments, when routing is simulated, then identity, deduplication, and destination behavior are identical.
- **S16 — Local simulation:** Given simulated GitHub states and local fixtures, when selection, eligibility, prefix isolation, and routing are exercised, then results match the scenarios without contacting a live repository or changing live daemon/plugin/config state.
- **S17 — Gated scratch rehearsal:** Given a separately configured disposable scratch repository, when a human explicitly enables the rehearsal gate, then the workflow rehearses the pinned publication path there. Without that explicit gate, no scratch publication occurs.
- **S18 — Queue review confirmation:** Given an owner wait recorded with `agent-kit board waiting --pr <verified-PR-number>`, when its generated Queue review card is confirmed by the authorized operator with matching `gh` authentication and explicit `commit_id`, then exactly that SHA receives the review. Self-approval, a changed head, or an implied merge is rejected.
- **S19 — CLI controls:** Given prepared project settings, `enable --kit-repository OWNER/REPO --kit-sha SHA [--cron EXPR]` requires the full published kit commit SHA, sets `enabled=true`, and generates a pinned caller; `disable` sets false and removes only an intact managed caller. `status` shows the latest completed trusted run, from an eligible PR event running trusted default-branch code or the schedule/manual fallback; `status --offline` shows local config, pin, and schedule. Status includes the latest completed trusted run timestamp. Snapshot labels distinguish `disabled`, `empty`, `waiting`, and `ready`; ready means the gate opened, not that a PR merged.
- **S20 — Native queue and publication prerequisites:** Given an org-owned public repository, including one on a free plan, native merge queue is available; private organization repositories require Enterprise Cloud. GitHub may also mark a PR merged when its commits reach the base through another PR or a direct push ([indirect merge semantics](https://docs.github.com/en/pull-requests/reference/pull-request-merges#indirect-merges)). Given incompatible direct-push/ruleset requirements or a `GITHUB_TOKEN` push, then publication fails closed and ordinary push workflows are not assumed to run.
- **S21 — Single-lane paths:** Given a PR touching any configured `single_lane_paths`, when a batch is formed, then it runs alone regardless of other eligible PRs. PR age continues from its creation timestamp after becoming eligible.

## Local simulation and rehearsal boundary

Local simulations use fixtures for event payloads, candidate metadata, check identities, reviews, hook responses, Git refs, and Paseo bridge destinations. They must cover all three provider mixes and the key race, stale-review, veto, hold, lease-failure, prefix-bisect, infrastructure-failure, and duplicate-delivery cases. These simulations do not contact a live repository or mutate a live daemon, plugin, or configuration.

The scratch rehearsal is distinct from local simulation and is separately gated. It requires an explicitly designated disposable repository, explicit operator enablement, and a pinned release. It exercises real GitHub workflow mechanics only in that scratch boundary. It is not a production rollout and must not run as an implicit CI side effect.

## Open question for the Lead

From an enabled worktree, `agent-kit merge-train poll` routes pending trusted markers once; an optional local timer may call the same command. Confirm the local routing writer interface before implementation; it must not expose a network listener or accept cloud inbound connections.
