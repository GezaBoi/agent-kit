# Merge train operator guide

The merge train is opt-in per repository. See the [design and acceptance scenarios](merge-train-design.md). It opens a tested gate for an exact ordered prefix; `ready` means the gate opened, not that any pull request merged.

## Configure a project

Start with prepared project settings and keep the feature disabled until reviewed. Example values below are neutral placeholders; the numeric App ID is deliberately fictitious.

```toml
[merge_train]
enabled = false
branch_prefixes = ["train/"]
authors = ["automation-account"]
approvers = ["reviewer-account"]

test_image = "ghcr.io/example/ci@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
test_command = ["./scripts/test"]
single_lane_paths = ["db/migrations/**", "lockfile", "**/lockfile"]
approval_hook = ["./tools/merge-train-approval"]
pre_merge_hook = ["./tools/merge-train-hold"]
min_batch = 6
max_wait_hours = 24
batch_cap = 16
bisect_runs = 4
urgent_label = "merge-train:urgent"

# Exact check name -> trusted GitHub App ID.
# Bind the shared GitHub Actions App to a workflow file too.
[merge_train.required_checks]
"lint" = 999999999
"CI / test" = { app_id = 999999999, workflow = "ci.yml" }
```

A PR is eligible when its head branch matches a configured prefix **or** its author matches. Drafts are excluded. Once eligible, its age is measured from the GitHub PR creation timestamp (`created_at`). Path patterns use Python `fnmatchcase` semantics. `single_lane_paths` makes any matching PR run alone; list both `"lockfile"` and `"**/lockfile"` to cover root and nested lockfiles. The urgent label can bypass the six-item minimum and 24-hour wait only; it cannot bypass checks, authorized approval, either hook, a hold, or the 16-item cap.

Required checks must match their exact names and trusted GitHub App identity. Numeric values map a check name to its App ID. For the shared GitHub Actions App, include both `app_id` and `workflow` so another workflow's same-named check cannot qualify. Accept a workflow-bound result only with a verified `pull_request` event, matching PR/base/head association, and run-attempt job. If GitHub's API omits an association, including for some forks, fail closed. Use a trusted external check App or explicitly set `required_checks = {}` when the repository author knowingly relies on the isolated synthetic merge check. Hooks are trusted base-revision programs called with pinned PR/base/head JSON. The approval hook must return strict JSON `true`; any other value, invalid output, or error vetoes. The pre-merge hook returns `{"approver": null}` to clear a hold or `{"approver": "reviewer-login"}` to create a blocking hold that requires that reviewer's approval of the current head SHA. Blank output, malformed JSON, a missing field, or any other shape fails closed. Self-approval is not allowed. A repository may use a label as an administrative hold signal. Labels do not control eligibility or clear a named hold. The hooks do not run on the local machine. Hook programs are resolved from the original trusted base SHA at attempt start and remain frozen through culprit revalidation after a prefix push. The isolated check job has no CI secrets.

## Enable, inspect, and disable

From the prepared project settings, run:

```sh
agent-kit merge-train enable --kit-repository OWNER/REPO --kit-sha SHA [--cron EXPR]
agent-kit merge-train status [--offline] [--json]
agent-kit merge-train poll
agent-kit merge-train disable
```

`enable` validates `[merge_train]`, sets `enabled=true`, and generates the managed caller pinned to the full published kit commit SHA. Tags, branches, `main`, and `latest` are not valid pins. The default cron is `17 */4 * * *`. `disable` sets `enabled=false` and removes the caller only when it is still intact and managed. `status` reports the latest completed trusted run, either from an eligible PR event running trusted default-branch code or the schedule/manual fallback; it is not a live query. `status --offline` reports local config, pin, and schedule without network access.

Snapshot reasons are `disabled`, `empty`, `waiting`, or `ready`. A useful summary is, for example, `3 of 6 eligible, oldest 5h of 24h`. It is derived from the latest completed trusted run and includes that run's timestamp, so check its freshness before acting. A waiting or empty result is not a merge failure. From an enabled worktree, `agent-kit merge-train poll` routes pending trusted markers once; an optional local timer may call the same command. No local listener or cloud-to-Paseo connection is used.

The scheduled workflow starts with one cheap no-op scan job and launches tests only when the scan is ready. `17 */4 * * *` means 180 scans in a 30-day month, compared with 1,440 scans at twice hourly. At one minute per scan, private-repository billing is about 180 versus 1,440 minutes because billable job time rounds up to the next minute. GitHub may delay scheduled events during load; the schedule is a backup, not a deadline. See [scheduled workflow behavior](https://docs.github.com/en/actions/how-tos/troubleshoot-workflows) and [billable job execution time](https://docs.github.com/en/actions/how-tos/monitor-workflows/view-job-execution-time).

## Reviews, gates, and provenance

PR metadata events use `pull_request_target` with trusted base-only code. This event has elevated trust: it may inspect metadata, but must not check out or execute PR code in a privileged job. Tests run separately in the isolated Docker container with no runner environment, network, Git metadata, submodule fetching, Docker socket, Actions cache, credentials, or CI secrets. The digest-pinned image contains all test dependencies. Schedule and manual dispatch revisit review-only changes. An optional `workflow_run` trigger is only a wake-up for trusted required-check workflows; no caller artifact is consumed as a test result, and PR workflow definitions never execute in the write job. See GitHub's [pull_request_target security guidance](https://docs.github.com/en/actions/reference/security/securely-using-pull_request_target) and [workflow event guidance](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows).

Culprit-report provenance is valid only when the authenticated workflow run/attempt artifact attests the report and agrees with the GitHub bot comment for the exact head SHA. This binds the report to its run and attempt without an additional private key. Artifact availability follows repository retention; target up to 90 days where policy permits. After proof expires, the same head needs fresh checks, which may delay notification. Latest-head authorized GitHub approval remains mandatory, and repository approval hooks can only veto. GitHub does not provide an atomic transaction spanning base SHA, PR head, and review state, so the privileged publisher revalidates exact commits immediately before its guarded Git update.

A test-failure culprit report requires exact evidence at adjacent ordered-prefix boundaries and a repeat red result for the same failing prefix within the four extra probes. A deterministic merge conflict needs one conflict result. Reports make no global monotonicity inference and identify only the addition supported by adjacent boundary evidence. They include clean-prefix confidence; infrastructure or ambiguous outcomes do not blame a PR.

For an owner-requested review from Work Board Queue, the owner must first record a wait with `agent-kit board waiting DELIVERABLE --pr N --reason "Review the train candidate"`; the review card is generated for that specific owner wait, not for general approval requests. The operator of the owner's private trusted host sets `[work_board].merge_train_approver` to the configured host account and includes that account in the repository's `[merge_train].approvers` list. The active `gh` account must match both. Confirm the review with an explicit `commit_id`; this reviews that exact commit only. A newer push needs a new review confirmation. This action does not merge a PR or override repository authority.

## Publication prerequisites

The workflow pins the caller-selected release using GitHub Cloud's reusable-workflow `job.workflow_repository` and `job.workflow_sha` values; the caller does not duplicate the engine ref. These `job.workflow_*` values are unavailable on GitHub Enterprise Server. The reusable workflow reference must use the full published kit commit SHA. Actions and reusable workflows implementing the gate must use immutable commit references or an independently trusted dependency policy. See the GitHub [contexts reference](https://docs.github.com/en/actions/reference/workflows-and-actions/contexts) and [reusable workflow reference guidance](https://docs.github.com/en/actions/how-tos/reuse-automations/reuse-workflows).

GitHub may mark a PR merged when its commits reach the base through another PR or a direct push ([indirect merge semantics](https://docs.github.com/en/pull-requests/reference/pull-request-merges#indirect-merges)). The train uses an exact base lease and ancestry guard, then fails closed on remote rejection. Direct-push rules or rulesets can conflict with this update, including linear-history, signed-commit, and required-check constraints. Check the repository's [protected branch settings](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-protected-branches/managing-a-branch-protection-rule) with its administrator; never weaken protections for the train. A push made with `GITHUB_TOKEN` does not trigger ordinary push workflows, so required CI must be independently configured for the tested gate. See [GITHUB_TOKEN event behavior](https://docs.github.com/en/actions/concepts/security/github_token).

GitHub's native merge queue is available for organization-owned public repositories, including free-plan organizations; private organization repositories require Enterprise Cloud. The agent-kit train does not require the native queue. See [GitHub merge queue availability](https://docs.github.com/en/enterprise-cloud%40latest/repositories/configuring-branches-and-merges-in-your-repository/configuring-pull-request-merges/managing-a-merge-queue).

Scratch rehearsal is held until its separate owner gate is released. Do not run a live rehearsal as part of setup or routine verification. Local simulations use fixtures only. Keep documentation-only changes outside the train unless the repository explicitly opts them in. Run independent repository CI checks for code changes.
