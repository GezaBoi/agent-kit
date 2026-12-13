# Merge train design

## Purpose and boundaries

The merge train tests an ordered set of eligible pull requests against the exact base and heads it plans to publish. It is an opt-in, reusable GitHub Actions workflow released with agent-kit. The caller pins an explicit kit release version or its full immutable SHA; `main` and `latest` are invalid. The engine checkout derives its repository and SHA from GitHub's `job.workflow_repository` and `job.workflow_sha`, avoiding a duplicate caller-supplied ref. No daemon or plugin is exposed to inbound cloud traffic.

The design has two independent execution domains:

1. A GitHub-hosted, read-only check job receives no publication credential or repository write token. It checks candidate metadata and required checks and runs candidate code inside an isolated Docker container. The container has no runner environment, Docker socket, Actions cache, or credentials mounted into it.
2. A privileged publication job independently reconstructs the deterministic synthetic merge tip from verified commit SHAs, rechecks eligibility and review state, and publishes only the tested prefix through Git. It uses a narrowly scoped credential available only to this job.

The runner's normal process environment is not passed to candidate code. Candidate code cannot access the host Docker socket, Actions cache, or credentials. Check outputs are treated as untrusted data and are not executable instructions to the publication job.

## Configuration and activation

The feature in `agent-kit.toml` `[merge_train]` is off by default. When the caller exists, its default cron is enabled at `17,47 * * * *` as a best-effort backup. PR metadata gating uses `pull_request_target` and executes only trusted base-revision code. Schedule and manual dispatch recheck review-only changes; a configurable `workflow_run` trigger may observe trusted required-check workflows without executing PR workflow definitions in the write job. A local Paseo timer is optional and creates no inbound route to a local daemon.

Defaults are conservative and reversible:

- Minimum batch size: 6 eligible items before a normal scheduled train runs.
- Maximum batch size: 16.
- Oldest eligible item wait threshold: 24 hours; reaching it permits a smaller batch.
- An urgent label may override the minimum batch and wait threshold, but not eligibility, checks, review, batch maximum, or publication guards.
- Up to 4 additional test runs may be spent on failure isolation after the initial batch run.
- Scheduled runs are best effort at the default non-peak UTC minutes above, configurable by the caller. A missed schedule does not weaken PR-event gating.

An explicitly requested approved Queue card is a separate operator path. It uses the existing owner's `gh` authentication and supplies an explicit `commit_id`; it never silently approves a newer pushed head. The card is scoped to the requested head and must pass the same fresh eligibility and publication checks.

## Candidate selection and eligibility

A PR is a candidate when either its head branch has the configured candidate prefix or its author matches the configured candidate author policy. A PR matching neither is excluded. Draft PRs are excluded. The candidate prefix and author policy are configurable; no example in this document names a real account or project.

Before testing and again immediately before publication, the train verifies:

- The PR is open, non-draft, and still matches candidate policy.
- Its base branch is the configured protected base and its head/base SHAs are the pinned SHAs for this batch.
- Every required check is green for that exact head. Optional check names are accepted only when bound to a trusted GitHub App identity; an untrusted check with the same display name cannot satisfy the requirement.
- The latest-head GitHub approving review is authorized under repository policy. This is mandatory.
- The repository's custom approval hook is an additional veto. It cannot grant an approval missing from GitHub review state.
- A trusted base-hold hook may return a named reviewer. While that hold exists, only a current-head review by that named reviewer clears it. A configured hold label is an optional additional signal, not a substitute for the trusted hook result.

Required checks, authorized reviewers, trusted App identities, candidate policy, base-hold hook, and optional label are repository configuration. A missing, malformed, unavailable, or ambiguous authorization result fails closed for eligibility. Infrastructure failures are reported as infrastructure failures rather than attributed to a candidate. Native GitHub merge queue availability is separate: org-owned public repositories, including free-plan organizations, qualify; private organization repositories require Enterprise Cloud. The train does not depend on native queue availability.

## Ordered batches and publication

Eligible PRs are ordered deterministically by oldest eligible time, then a stable repository-local tie breaker. The selected sequence is pinned as `(PR identity, base SHA, head SHA)` tuples before tests start. No PR is rebased or silently replaced during a run. At most 16 PRs enter a batch.

For each ordered prefix, the workflow constructs the synthetic merge result in order against the pinned base. The test job checks the resulting tree in the isolated container. The privileged job independently reconstructs the expected deterministic synthetic tip from the same verified SHAs and checks that it matches the tested tip. It then performs fresh review, check, hold, base, and head validation.

Publication uses an exact base lease and an ancestry guard. The train publishes only the tested prefix whose reconstructed tip matches the successful test result. It never force-pushes around a changed base or head. If the lease or ancestry guard fails, publication stops and the batch is retried against fresh state.

GitHub provides no atomic transaction spanning repository base, PR heads, and review state. Therefore the design pins exact commits, validates as late as possible, and uses an exact base lease plus ancestry checks to close the publication race window. A state change after final validation can still race with a Git operation; the guards prevent advancing an unexpected base, and a subsequent run re-evaluates eligibility. Direct pushes and repository rulesets that prohibit the train's exact publication operation are incompatible prerequisites. The train does not promise up-front compatibility detection: it fails closed if GitHub rejects the guarded remote update and reports the rejection. Repository protections must not be weakened to make the train work.

## Failure isolation and reporting

When a batch fails, the train bisects known-failing ordered prefixes using no more than four additional test runs. A prefix is publishable only if it has explicit green test evidence and the privileged job can reconstruct its exact tip. A first failing addition is reported only when adjacent prefix evidence isolates that addition. The report includes clean-prefix confidence and distinguishes a reproducible candidate failure from infrastructure, timeout, nondeterministic, or ambiguous outcomes. It never blames a PR when the evidence is infrastructure-related or ambiguous.

For every blocked head, the workflow persists a trusted bot marker keyed by the exact blocked head SHA. Notifications are routed locally through a provider-neutral Paseo `gh` bridge to the PR-owning agent or the project orchestrator. Routing is deduplicated by blocked-head marker so repeated schedule and event deliveries do not create repeated handoffs. The bridge operates from the local side; there is no cloud-to-local-daemon connection.

## Provider mixes

Merge-train decisions and GitHub credentials are provider-neutral. The workflow and local bridge must behave the same under each supported agent routing mix:

1. Claude-only: all agent roles use Claude.
2. Codex-only: all agent roles use Codex.
3. Mixed: roles use both Claude and Codex.

The test matrix verifies that each mix receives the same blocked-head identity, deduplicated routing, and destination selection. Provider choice does not change GitHub authorization or workflow privilege boundaries.

## Delivery slices and acceptance scenarios

Exactly eight requested commits make up the delivery: this design, then the seven implementation slices below, in order. Each commit must remain independently reviewable and build on the preceding slice.

| Slice / commit | Scope | Acceptance scenarios |
| --- | --- | --- |
| 1. Engine | Selection engine, pinned synthetic tips, eligibility and exact publication core. | S3–S12 |
| 2. Workflow and schema | Reusable workflow, `agent-kit.toml` schema, event triggers, privilege boundaries and pinned engine checkout. | S1, S2, S7–S10 |
| 3. Approval and Queue | GitHub review authorization, veto/hold integration and explicit Queue review confirmation. | S5, S6, S18 |
| 4. Candidates and hold | Candidate policy, ordering, batch thresholds and base-hold behavior. | S3, S4, S6 |
| 5. Routing | Trusted blocked-head marker and local provider-neutral bridge. | S13–S15 |
| 6. CLI | `enable`, `disable`, and `status` controls, including current effective configuration. | S19 |
| 7. Docs and rules | Operator guidance, local simulations, gated scratch rehearsal and rules/known prerequisites. | S16, S17, S20 |

### Given / When / Then scenarios

- **S1 — Feature switch and release pin:** Given a repository with no enabled `[merge_train]` section, then the feature is off. Given a caller that invokes the reusable workflow, then cron `17,47 * * * *` runs as best-effort backup. Given a missing, mutable, or non-immutable kit reference, then configuration is rejected; engine repository and SHA come from `job.workflow_repository` and `job.workflow_sha`.
- **S2 — Event handling:** Given an enabled train, when a qualifying PR metadata event occurs, then `pull_request_target` evaluates it using trusted base-only code. Schedule/manual triggers revisit review-only changes; an optional configured `workflow_run` observes trusted required-check workflows without running PR workflow definitions in the write job.
- **S3 — Candidate and draft rules:** Given open PRs, when selection runs, then branch-prefix OR configured-author matches are candidates and drafts are excluded.
- **S4 — Batch thresholds:** Given fewer than six eligible PRs, when the oldest has waited less than 24 hours, then no ordinary scheduled batch starts. At the threshold, a smaller batch may start; an urgent label may bypass these two thresholds. In all cases no batch exceeds 16.
- **S5 — Checks and reviews:** Given a candidate head, when checks are evaluated, then every required check for that exact head is green and optional names match the configured trusted App identity. The latest-head authorized GitHub approval is mandatory; a stale-head approval does not qualify.
- **S6 — Veto and hold:** Given a passing candidate, when the custom approval hook vetoes, then it is blocked. Given the trusted base-hold hook returns a named reviewer, then only that reviewer's current-head review clears the hold; the optional label can add a hold but cannot clear the hook result.
- **S7 — Untrusted code boundary:** Given a candidate containing arbitrary code, when tests run, then only the isolated Docker container can execute it and it has no runner environment, Docker socket, Actions cache, or credentials.
- **S8 — Exact test input:** Given a pinned ordered batch, when the check job builds the test result, then it records the base/head SHAs and deterministic synthetic tip; changes to a PR head invalidate the run.
- **S9 — Fresh publish validation:** Given green exact-tip evidence, when publication begins, then the privileged job reconstructs the same tip and freshly checks eligibility, review, checks, and holds before attempting Git publication.
- **S10 — Lease and compatibility:** Given the base changed or the ancestry guard fails, when publication is attempted, then no unexpected ref is advanced. Given direct-push or ruleset restrictions reject the exact operation, then publication fails closed and reports the remote rejection without weakening protections.
- **S11 — Prefix diagnosis:** Given a failed ordered batch, when at most four additional runs are made, then only explicitly green prefixes reconstructed to their exact tip may publish.
- **S12 — Attribution confidence:** Given adjacent prefix evidence that isolates a failing addition, then the report names that first failing addition and clean-prefix confidence. Given infrastructure or ambiguous evidence, then no candidate is blamed.
- **S13 — Durable blocked marker:** Given a blocked head SHA, when the workflow records it, then a trusted bot marker persists against that exact head; a new head receives a distinct marker.
- **S14 — Local deduplicated routing:** Given a blocked-head marker, when routing occurs, then a provider-neutral local Paseo `gh` bridge sends one notification to the owning agent or project orchestrator. Repeated deliveries are deduplicated and no cloud service contacts the local daemon.
- **S15 — Provider mix parity:** Given Claude-only, Codex-only, or mixed Claude/Codex assignments, when routing is simulated, then identity, deduplication, and destination behavior are identical.
- **S16 — Local simulation:** Given simulated GitHub states and local fixtures, when selection, eligibility, prefix isolation, and routing are exercised, then results match the scenarios without contacting a live repository or changing live daemon/plugin/config state.
- **S17 — Gated scratch rehearsal:** Given a separately configured disposable scratch repository, when a human explicitly enables the rehearsal gate, then the workflow rehearses the pinned publication path there. Without that explicit gate, no scratch publication occurs.
- **S18 — Queue review confirmation:** Given an approved Queue card with an explicit `commit_id`, when the owner confirms the review action through existing `gh` authentication, then exactly that commit is reviewed. If the head advances, the confirmation does not silently apply to the newer commit.
- **S19 — CLI controls:** Given a configured repository, when the operator runs CLI `enable`, `disable`, or `status`, then enable/disable changes only the feature switch and status reports the effective switch, release pin, and schedule.
- **S20 — Native queue and rules prerequisites:** Given an org-owned public repository, including one in a free-plan organization, native queue availability may be used where configured; given a private org repository, native queue requires Enterprise Cloud. The train documents these prerequisites and still fails closed on a rejected remote update.

## Local simulation and rehearsal boundary

Local simulations use fixtures for event payloads, candidate metadata, check identities, reviews, hook responses, Git refs, and Paseo bridge destinations. They must cover all three provider mixes and the key race, stale-review, veto, hold, lease-failure, prefix-bisect, infrastructure-failure, and duplicate-delivery cases. These simulations do not contact a live repository or mutate a live daemon, plugin, or configuration.

The scratch rehearsal is distinct from local simulation and is separately gated. It requires an explicitly designated disposable repository, explicit operator enablement, and a pinned release. It exercises real GitHub workflow mechanics only in that scratch boundary. It is not a production rollout and must not run as an implicit CI side effect.

## Open questions for the Lead

The architecture is approved; implementation can proceed with these conservative defaults unless the Lead directs otherwise:

- Is the default cron suitable? Default: `17,47 * * * *` whenever the reusable workflow caller exists; the feature remains off until enabled.
- Which check names, trusted App identities, candidate prefix/author policy, and reviewer authorization policy apply? Default: required explicit repository configuration; missing values fail closed.
- Which GitHub remote-update mechanism and ruleset configuration will be used? Default: publish with the guarded Git operation and fail closed on remote rejection; document known prerequisites, never weaken rulesets.
- What is the approved isolated scratch repository and who enables its rehearsal? Default: none; rehearsal remains unavailable until explicitly designated and gated.
- What durable storage and retention mechanism should hold blocked-head markers? Default: a trusted GitHub-side marker keyed by head SHA, with no secrets or private handoff content in marker text.
