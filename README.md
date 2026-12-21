# agent-kit

Portable operating rules and notification tools for coding agents. Python 3.11+
standard library, Git and POSIX shell; no package installation required. Optional
integrations: GitHub CLI for PR watching, Paseo CLI for notifications and weekly
model checks.

## Platforms and prerequisites

The core CLI targets macOS and Linux with Git, Python 3.11+ and a POSIX
`/bin/sh`. The launchers work independently of your login shell. Install
Python using your platform's package manager or a user-local environment and
put its `python3` on PATH. If another interpreter comes first, set
`AGENT_KIT_PYTHON` to an absolute executable path. Work Board needs the same
Python support in the **Paseo daemon's** environment. See the
[manual setup and fresh-install smoke test](docs/onboarding.md) for Paseo and
provider prerequisites.

The optional quota LaunchAgent requires a macOS login session. To record quota
on Linux, run `agent-kit usage quota record` explicitly. The managed Impeccable
install supports macOS and Linux on arm64 and x64 and requires Node.js 18.19+.
The optional worktree archive checks need `mount`, `lsof`, and `du`.
Preview sharing needs Tailscale, and the Live client also needs SSH.
Windows is outside the tested scope.

## Use

For agent-assisted setup, paste this repository’s URL into a new agent chat in
Paseo and follow the public [setup guide](SETUP-FOR-AGENTS.md). The guide covers
the owner interview, per-step previews, and approvals. For the legacy manual
wizard and its prerequisites, see the [onboarding guide](docs/onboarding.md).

Keep the clone in a durable location. To install the link separately, preview it
from that checkout. Apply it after the machine operator approves the destination
and target.

```sh
./agent-kit link
./agent-kit link --apply
```

By default this creates `~/.local/bin/agent-kit`, pointing to the checkout's
`agent-kit` executable. Use `--bin-dir DIR` if agents use another directory.
Check visibility from each agent's own shell with `command -v agent-kit`. Run
`agent-kit link --check` there once the command is visible to verify that PATH
selects the installed link. The apply step never edits shell or daemon settings. If you move the checkout,
remove the old symlink after verifying it points to that checkout and reinstall
the link from the new location.

The link selects the pinned private release by the current repository's Git
common directory, or the `.agent-kit/` copy in the current shared worktree.
Outside a registered repository it runs the current checkout. `sync`, `link`
and `setup` use the current checkout for installation and maintenance. Running
an explicit checkout launcher (for example `./agent-kit`) selects that copy.
For manual enrollment, choose a release tag in the clone and replace
`RELEASE_TAG` below. Private mode keeps the overlay outside the checkout.
Shared mode produces project files you can review and commit.

```sh
./agent-kit sync /path/to/repo --mode shared --version RELEASE_TAG
./agent-kit sync /path/to/private-repo --mode private --version RELEASE_TAG
./agent-kit status
./agent-kit doctor /path/to/repo
./agent-kit versions --json
```

`--overlay /path/to/agent-kit.toml` supplies project-specific rules. Without it,
first sync uses `core/templates/agent-kit.toml`; edit its safety prelude and gate
commands before real adoption. Later syncs reuse the chosen mode, pin and overlay.
`--source /path/to/release-repository` selects a local tagged source.

The machine-local registry is `~/.config/agent-kit/repos.toml`, keyed by the
absolute common Git directory (so all worktrees share one choice). Mode, tag,
installed release location and the registered checkout are recorded there.
`agent-kit sync PATH` writes checkout files only to the Git worktree containing
`PATH`. For a temporary or Paseo-managed linked worktree, the registry records
the durable main checkout. If Git cannot verify that durable checkout, sync
stops. Guided enrollment previews its target before writing.

Run `agent-kit versions` to compare each registered project's kit version with
the machine install. Private projects show their registered pin and shared
projects show the manifest committed in the primary checkout. Use
`agent-kit versions --json` for structured output. The command only reads
local data.

When a local release record is available, `agent-kit versions` shows whether
the release is approved or published alongside each project's rollout status.
Shared projects adopt the published version through their own workflow. The
reminder worker version describes the worker selected for the local Paseo
daemon and may differ from the machine install. For an incomplete published
rollout, the command shows the recorded release checkout and a resume command
when that checkout is verified and no rollout is in progress.

Doctor checks the installed Paseo CLI and macOS desktop app against Work
Board's declared minimums when their versions are available. An older version
adds an upgrade hint to doctor without changing its exit status.
Work Board's All deliverables view shows the same compatibility notice and
offers an expandable Kit versions list for registered projects.

Run `agent-kit registry prune` to preview entries whose checkout and common Git
directory are both gone. A surviving common directory can serve other worktrees.
`agent-kit registry prune --apply` writes a timestamped backup alongside
`repos.toml` before removing the listed entries. Doctor points to prune for a
missing registered checkout and checks the overlay and managed files of the
requested checkout.
`XDG_CONFIG_HOME/agent-kit` and `XDG_DATA_HOME/agent-kit` are respected
(defaults: `~/.config/agent-kit` and `~/.local/share/agent-kit`).
`AGENT_KIT_CONFIG_HOME` and `AGENT_KIT_DATA_HOME` take precedence and name the
complete kit directories, for isolated machines/tests. Releases live at
`~/.local/share/agent-kit/<tag>-<content-hash>/`, with commit and per-file SHA-256
hashes in `MANIFEST.json`. Modified installed/vendored releases fail validation.

## Weekly model checks

Guided setup and sync through the installed kit reconcile one weekly schedule
for the local Paseo daemon. It runs Mondays at 07:00 UTC. The schedule uses the
cheapest supported model with a known price and an available catalog. Its fresh
agent runs one local command with the permissions needed to update the machine
configuration, then archives the run. The command defers writes and reloads if
another Paseo agent is active or agent status is unavailable.

```sh
agent-kit machine-setup --check-models
agent-kit machine-setup --check-models --apply
agent-kit machine-setup --model-report
```

The check lists newer advertised models in each profile’s family, missing price
or context entries, and proposals for shipped routing pins. Runtime checks leave
shipped kit files alone. Apply updates the model IDs, saves a private backup, and
reloads Paseo. When reload fails, the transaction restores the previous config.

Set these machine-local options in `~/.config/agent-kit/machine.toml`:

```toml
[model_freshness]
weekly = true
price_policy = "ask-first"
# board_repo = "/absolute/path/to/example-project"
```

With `ask-first`, an increase in any known standard price component or an
unknown price holds the upgrade. Review the old and new rates in the current
preview. To approve a specific held candidate, rerun with
`--check-models --apply --expect-plan PLAN_ID --approve-upgrade PROVIDER:OLD:NEW`.
The machine-wide `price_policy = "allow"` opts into higher and unknown prices.
Set `weekly = false` and rerun setup or sync to remove the managed schedule.

Held upgrades and pricing or context gaps appear under **Waiting on you** on
the kit repository’s Work Board, when it has one. Set `board_repo` to choose
another board. Each held candidate is recorded once. If no board is configured,
changed findings appear in the schedule log. The latest report is available
locally through `--model-report`.

## Merge train

The repository opt-in merge train tests ordered PR batches against pinned heads and publishes only a tested prefix. It is disabled until enabled from prepared project settings. See the [operator guide](docs/merge-train.md) and [design](docs/merge-train-design.md).

## Releasing agent-kit

Use `release prepare` to assemble and verify approved local branches together.
It fetches live `origin/main` as needed, merges the named tips in order in a
separate temporary worktree, and creates `integrate-<version>` after the gate passes.
Each branch needs its own new bullet under `# Unreleased`. On a terminal, prepare
prompts for a missing entry. Supply `--entry 'BRANCH=CHANGELOG TEXT'` when
running non-interactively. If an entry is missing, prepare prints the retry
command. On a conflict, it prints the branch, paths and worktree so you can
inspect the merge. Fix the source branch before trying again.

```sh
agent-kit release prepare v0.9.15 --branch feat/first --branch feat/second
agent-kit release v0.9.15 --branch integrate-0.9.15
```

Applying a generated integration branch requires its passing prepare receipt
for the exact release tag and commit. If the branch changes, run prepare again
after retiring the stale integration ref. Direct releases from other branches
still use the apply workflow below.

Prepare runs the Python suite, pr-watch tests, Work Board rehearsal and
typecheck, and dev-insights tests and typecheck. The plugin checks require
Node.js and npm and install from the committed lockfiles. The gate uses a
fresh copy of the committed candidate with the proposed release file edits.
Release reports the launcher commit that supplies the gate controller.
To select a newer controller, check out its trusted commit in a linked worktree
of the same repository and invoke that worktree's `agent-kit` by absolute path.
Keep your working directory in the checkout where you intended to run release.
Preflight reports a local untracked `agent-kit.toml`, which stays in the source
checkout. Keep the prepared worktree for candidate-bound smoke evidence.

Run the executable from your agent-kit Git checkout or one of its linked
worktrees. From a clean checkout of local `main` matching live `origin/main`,
preview the release. Dry run is the default and also accepts `--dry-run`. Name local
branches in fast-forward order. Omit `--branch` when main already contains the
release changes. The candidate must start its changelog with `# Unreleased`,
and the target tag must be new. If the launcher on `PATH` still points to a
checkout predating the release command, invoke the candidate worktree's
`agent-kit` by absolute path while your working directory is the main checkout.

```sh
agent-kit release v0.9.3 --branch feat/first --branch feat/second
agent-kit release v0.9.3 --branch feat/first --branch feat/second --apply
```

Run `release --apply` directly from the main checkout so the unittest gate can
obtain its own scheduler admission. Type `yes` after reviewing the printed plan,
or use `--apply --yes` for explicit noninteractive approval. Release rechecks
the approved plan, fast-forwards main, updates `VERSION` and the top changelog
heading, and runs the full unittest suite through `agent-kit heavy unit-test`.
Without a configured scheduler it runs directly. The default limit is 75 minutes
for the unittest suite and for each additional candidate check run by
`release prepare`. Set `AGENT_KIT_RELEASE_GATE_TIMEOUT_MINUTES` to a whole
number from 1 to 120 to override the per-check limit. Each deadline starts when
its command launches after scheduler admission. On timeout, the worker
terminates the command's process group and reports its runtime separately
from the wait for the gate worker to start. The limit and setting are implemented
by the selected gate controller, and an apply resumed from a journal keeps its
original controller. Release records the tested tree in a release
commit, creates the local tag, then pushes the exact commit to main and the tag in
one atomic, non-forced push. Origin must support atomic pushes.

For changes under `plugins/` since the latest reachable published version, use
the plan's visual checklist in the Paseo browser on the exact candidate.
Capture a screenshot and record what you checked. From the candidate branch
worktree the helper uses its committed HEAD. For a preview, check out the
exact candidate commit printed in the release plan in a linked worktree.
The plugin files must be clean. When you supply the ordered `--branch`
arguments, the helper checks that they resolve to the checked-out candidate.

Run Work Board smoke checks with a fixture `PASEO_HOME` and a separate fixture
`XDG_STATE_HOME`. After capturing the screenshot, close the fixture clients and
run the following from the candidate checkout with both fixture variables still
exported. Continue to record the smoke after the command reports that the worker
stopped. Keep the fixture directory until that check succeeds.

```sh
./agent-kit board reminders --stop-for "$PASEO_HOME"
```

```sh
agent-kit release v0.9.3 --record-smoke --screenshot /path/to/screenshot.png \
  --note "Paseo browser verified sidebar, agent and project routing"
```

Evidence is stored privately under `<evidence_dir>/release-command/` if
configured. Unenrolled checkouts use `<agent-kit data directory>/evidence/release-command/`
with the same directory protections. The helper prints the resulting path.
Evidence is bound to the target, prior tag and exact candidate commit.
`--skip-smoke "reason"` explicitly overrides the gate and records the reason
in the release summary and recovery record. After publication, a plugin
release runs `paseo plugin reload work-board`.

After publication, release checks and syncs registered private repositories,
then runs `doctor` in each existing worktree. It resolves each repository to
Git's primary worktree (the first record from `git worktree list --porcelain -z`),
even when an older registry entry points at a linked checkout. Release rollout
verifies each private worktree before materializing its excluded files under the
registry lock. The release operator's
summary contains the private sync results and the shared adoption reminders.
Sync selects the machine-local Work Board reminder worker from the synced pin
when that version supports worker handover. The most recent successful sync
to a compatible version selects the worker across all projects, including when
you sync to an older compatible version. Release also refreshes the worker when
the registry has only shared repositories or is empty. If the upgrade starts
with the v0.9.17 release driver and has no private sync targets, a manual sync
to the new release refreshes the worker.
It sends no routine Paseo prompts. Shared repositories are reported as “adopt
via your own flow” even when an approved or resumed plan contains them.
Update shared copies
through the project's normal review workflow. Release reports a private
repository with dirty managed files as skipped and stops before touching later
repositories. Other project files can have ongoing edits.
After staging a replacement, sync moves an existing managed file to a
private sibling directory and verifies the displaced bytes and mode before
linking the replacement into the vacant path. If another writer recreates
the path first, sync preserves both files and stops rollout. This requires
hard-link support in managed directories. The registry lock coordinates
agent-kit writers. Avoid editing managed files during the
rollout, including through file descriptors that were already open.
Shared upgrades leave generated changes for each project's normal review.

After a failure, resolve the reported problem and rerun
`agent-kit release TAG --apply` from the same main checkout. Once the Git-local
recovery record exists, the branch list, immutable candidate and smoke override
are retained. Release verifies the saved progress and re-runs doctor even
for private repositories already pinned to the target. Shared entries remain
adoption-only during resume. If main advanced after
publication, release can resume reload and rollout once it verifies the tag
and main history. Fetch origin/main if prompted. If the gate fails, release
prints the failing unittest names it captured and the path to a private log
under the agent-kit data directory. The log retains up to 256 KiB of output
and can contain credentials. Other subprocess diagnostics stay hidden.

To abandon an attempt before a release commit or tag exists, run
`agent-kit release abort v0.9.15` from local main. Abort checks the recovery
record and live origin, backs up the record, restores the release edits, and
resets local main to live `origin/main`. Approved feature branches remain
available, and a recovery ref protects a previous main tip that would otherwise
lose reachability. Abort refuses unexpected checkout changes and preserves
untracked files. Retry an interrupted abort from the same worktree. Abort reports
the private directory containing displaced originals and a path manifest. Keep
that directory until you have verified the originals and the restored checkout,
then remove it explicitly. If a competing change stops abort, reconcile local
main and its index with the recorded target before rerunning abort to finish the
journal. Once a release commit exists, use the existing resume flow.

After a conflict or interruption during a
regular file install, look for the displaced file
in a private `.agent-kit-displaced-*/` directory beside its original path.
Compare the displaced file with the current path, preserve both versions
when they differ, and reconcile the managed file before retrying. Commit ordinary shared upgrades through the
project's workflow before a later release. If a process stops during the
Paseo reload before success is recorded, a retry can request the reload again.

## Shared mode

Commit `agent-kit.toml`, `.agent-kit/`, the marked sections in `AGENTS.md` and
`CLAUDE.md`, and generated adapters. The vendored core and tools run offline with
no machine runtime dependency. Generation preserves everything outside
`<!-- agent-kit:begin -->` and `<!-- agent-kit:end -->`. Role skills are generated
under `.claude/skills`, `.codex/skills` (compatibility), and `.agents/skills`
(current Codex discovery); Claude commands live in `.claude/commands`.

```sh
python3 .agent-kit/generate.py . --check
python3 .agent-kit/generate.py .
agent-kit heavy unit-test -- python3 -m unittest
```

If PATH is unavailable in shared mode, run `.agent-kit/agent-kit` from the
repository root after syncing to a release with the tool subcommands. The
owning project decides which generated files to commit and how to review the
diff. Reconcile existing files and the registry explicitly before changing mode
to preserve tracked files and private rules.

Every generated entrypoint supplies the universal rules and the project's safety
and operating constraints. At startup, agents use their assigned role from the
launch brief or their own Paseo role label to read one generated role skill.
Claude Code uses `.claude/skills` and Codex uses `.agents/skills` or its compatibility
copy under `.codex/skills`. Sessions without an assigned role use the universal
rules. The next sync to a release with role routing updates existing managed
blocks and skills in the project's current sync mode.

Set `[agents_md]` / `mode = "compact"` in the overlay to keep the generated
instruction block within 1,500 UTF-8 bytes, including its markers. The block links
to `.agent-kit-guide.md`, which contains the universal rules and lists the generated role skills and full rules
already vendored under `.agent-kit/core/rules/`. Commit the guide in shared mode.
Set `guide_header` in the same table to put project text, such as lifecycle
or ownership lines, at the top of the guide, right after its generated marker.
The project safety prelude stays in the block when it fits. Longer preludes are
linked from the block and must be read before acting. The byte limit applies to
the generated block. The project still owns its surrounding instructions.

The default is `mode = "inline"` unless the project opts into the
[repository instruction layout](docs/instructions.md). Run generation or sync
after changing the overlay option. Shared Claude continues to import `AGENTS.md`. Private sync uses
the selected format in `AGENTS.override.md` and `CLAUDE.local.md`, excludes the
compact guide locally, and points its rule links at the pinned machine release.
`doctor` checks the generated guide and its targets against the expected
outputs and release manifest.

## Private mode and worktrees

**Private installation and upgrades are a one-time human/orchestrator step per
repository**, because sync sets local `core.hooksPath` and installs a dispatcher.
Claude Code auto-mode may classify this as Unauthorized Persistence; route the
installation to the human/orchestrator rather than asking implementation agents
to bypass that classifier. A manual sync materializes the named checkout.
Run sync with the path of each other existing worktree you want to update.
Guided private enrollment and release rollout cover existing worktrees and
report conflicts.
**New worktrees need no follow-up action**: the installed hook materializes them
when Git creates them. Use a stable `python3` on PATH (or set `AGENT_KIT_PYTHON`
to a stable absolute entry point) when syncing. Existing private installations
must upgrade to a release with the portable hook to retain that interpreter
entry point across worktree creation. Ordinary agents use the already-installed files and tools.

The overlay and release remain outside the repository. Local instructions and
role adapters are materialized in each checkout and excluded by **exact paths**
in `<common-git-dir>/info/exclude`. No tracked files or `.gitignore` are modified;
Git metadata is machine-local and is not cloned/pushed to collaborators.

* Codex: `AGENTS.override.md` includes the full current root `AGENTS.md` text,
  followed by generated rules. Codex selects at most one instruction file at each
  level, so merely pointing at `AGENTS.md` would lose safety rules in a no-tools
  session. Nested repository instructions still apply. Resync after changing root
  `AGENTS.md`; `doctor` catches a stale copy.
* Claude Code: `CLAUDE.local.md` holds the rules. When no root `CLAUDE.md` exists,
  it imports `@AGENTS.md` explicitly, because local Claude memory can suppress
  AGENTS auto-discovery. Existing local memory outside the generated markers is
  retained. No `.claude/settings.local.json` or user-level skills are needed.
* Each tool's native role adapters are local/excluded. New releases generate
  `agent-kit` commands. Sync to a release containing this change to refresh
  previously generated instructions that contain release paths.

**Materialization uses a local Git hook dispatcher**, installed by private sync
with repository-local `core.hooksPath=<common-git-dir>/agent-kit-hooks`. It chains
existing executable hooks, including relative Husky paths, and materializes after
`post-checkout` (branch/worktree checkout). It does not edit tracked Husky files.
Only existing hooks plus `post-checkout` receive dispatchers: inventing an absent
`push-to-checkout` or fsmonitor hook would change Git behavior. New releases refresh
the dispatcher without losing its original hook chain. A registry lock serializes
concurrent worktree materialization. Plain `git worktree add` is covered.
Doctor and kit-managed worktree setup warn when a configured hooks directory
is missing or contains no executable Git hooks. Run your project's hook setup
and check `core.hooksPath` to restore them.

A Paseo `workspace.create`/session lifecycle plugin was considered. It would need
an installed/trusted TypeScript plugin and daemon configuration, miss worktrees
made outside Paseo, and violate this phase's no-Paseo-change boundary. Git's hook
is stdlib-only and works independently of the workspace creator.

Failure modes and recovery:

* `git -c core.hooksPath=/dev/null worktree add`, disabled hooks, a failing chained
  hook, or later hook-manager reconfiguration can bypass materialization. Run
  `agent-kit sync <worktree>` then `agent-kit doctor <worktree>` before agent launch.
* Global/worktree-specific hooksPath overrides require explicit reconciliation;
  sync refuses them. Do not suppress the error. A missing local release, moved
  config directory, unavailable Python interpreter or insufficient permissions
  also makes the hook fail visibly. Hook failure can leave a created worktree;
  inspect and sync it rather than retrying creation blindly.
* Newly added hooks in the old hook directory require another sync to get a
  dispatcher. Git commands suppressing hooks cannot be made transparent; doctor
  is the launch preflight. Concurrent launches before worktree creation completes
  are unsupported.
* Existing unowned overrides, edited role adapters, symlink outputs or tracked
  private output paths are refused rather than overwritten. Private mode cannot
  conceal files already tracked in a branch; resolve that conflict explicitly.
* Turning off Claude local settings, safe mode, changing Codex discovery settings,
  or instruction byte limits may disable/truncate instructions. Doctor checks file
  setup, hashes and active hooks, not an already running model's context.

Rollback of the dispatcher is local: read `previous` from
`<common-git-dir>/agent-kit-hook.json`, restore `git config --local core.hooksPath`
(or unset it if it pointed to the default hooks directory), then remove only
agent-kit-owned local files, exact excludes, hook/state directories and registry
entry. Do not delete shared files or another tool's hooks.

## Overlay contract

`core/overlay.schema.json` describes the schema; `generate.py` enforces it with
stdlib `tomllib`. Unknown fields are rejected. Required fields:

| Field | Type | Meaning |
|---|---|---|
| `schema_version` | integer, `1` | Schema revision |
| `project` | nonempty string | Project label |
| `safety_prelude` | nonempty string | Full safety text for every worker/successor |
| `workflow` | nonempty string | Branch/PR/spec/worktree process |
| `deploy_rules` | nonempty string | Reserved promotion/deployment actions |
| `gates` | string array | Project full gate commands |
| `targeted_tests` | string array | Iteration/review checks |
| `heavy_classes` | string array | Classes used by the project |
| `profiles` | string map, optional | Role to local profile name; documentation only |
| `agents_md.mode` | `inline` or `compact`, optional | Entrypoint format for generated instruction files |
| `agents_md.guide_header` | string of at most 15 lines, optional, compact only | Text placed after the generated marker at the top of `.agent-kit-guide.md`, e.g. documentation lifecycle lines a project validator requires |
| `friction` | table, optional | Machine-local storage and fix-proposal thresholds; see [friction contract](docs/friction.md) |
| `disposable` | string array, optional | Ignored paths/globs safe to regenerate during workspace cleanup; project opt-in |
| `preserve` | string array, optional | Ignored paths/globs treated as data even when a disposal rule matches |
| `disposable_if_identical` | string array, optional | Exact ignored file paths disposable only when their contents match the main checkout |
| `gate.steps` | array of tables, optional | Ordered scheduler submissions for `agent-kit gate run` |
| `integration` | table, optional | Base branch and allowed GitHub reviewers for `agent-kit integrate gate` |
| `deploy.targets` | table, optional | Full Git refs and command arguments for Work Board-approved deployments |
| `heavy.project_max` | nonnegative integer, optional | Concurrent jobs for this repository across classes; 0 = unlimited |

Project caps default to unlimited. Set `[heavy]` / `project_max = 1` in the
project overlay to replace an outer per-project lock. The same field in
machine.toml supplies a machine-wide default; an explicit overlay value (including
0) wins. `heavy` resolves private overlays from the local registry and shared
overlays from the checkout. Identity is the canonical Git common directory, so
worktrees share a cap; the overlay `project` is the display label, so equal names
in unrelated repositories do not accidentally share a cap. Outside Git, the
current directory provides identity and only the machine default applies.

The runner passes `--project ID --project-name NAME --project-max N` before the
scheduler's class/command arguments. Admission rotates between waiting projects
and retains FIFO within each project/class. Projects at their cap or blocked on a
class/memory/legacy resource are skipped so eligible projects can run. A project's
backlog cannot monopolize subsequent admissions. Caps are enforced with inherited
kernel leases across all classes, including `container` (Docker/OrbStack build or
smoke, one memory-heavy slot) and `batch` (multi-hour sweeps and backtests: one
at a time, not memory-heavy-exclusive, background QoS). Status keeps the per-class data and adds `projects`,
keyed by identity, with name, effective max, holders and queue. A limit of 0 means
unlimited. If concurrent worktrees supply different limits, the smallest nonzero
limit among queued/active requests applies until those requests finish.

The machine scheduler must be upgraded with this runner. Older runners do not
supply identity and are grouped as `unscoped`; they cannot enforce repository caps.
Do not remove an existing project lock until its callers use the new runner and
the configured cap. No project lock removal is performed by sync.

Core policy is distilled from the original lead and routing templates and the
token-efficiency policy. Concrete branch names, ticket/spec systems, test/deploy
commands, profile names and machine facts belong in overlays.

## Friction tracking

Delivery friction is a core Lead/Orchestrator responsibility. At merge-ready or a
terminal blocked boundary, record a concise 3–5-line episode through the tool:

```sh
agent-kit friction add --what "Review reran full gates" --kind systemic \
  --cause "Brief omitted review budget" --confidence high --lost-minutes 45 \
  --fix-idea "Target changed hunks and cap rounds" --agent-id SOURCE_AGENT \
  --occurrence-id DELIVERY_EPISODE --scope kit
agent-kit friction list
agent-kit friction show ITEM_ID
agent-kit friction set-state ITEM_ID fix-agreed --owner lead --evidence "Owner approved scoped fix"
agent-kit friction set-state ITEM_ID solved --evidence "Targeted regression passed"
agent-kit friction digest --week
agent-kit friction digest --all-projects --week --format json
agent-kit friction export --format md
agent-kit friction --project PROJECT import-md /private/path/FRICTION.md
agent-kit friction --project PROJECT import-json /private/path/items.json
```

`tools/friction` is also directly executable, including from vendored/pinned kits.
Project selection defaults to the shared/private overlay label; `--project` can
select one explicitly. Use unique labels for unrelated projects. `--id` merges
explicitly; otherwise similar what+cause deduplicate. Repeated reports must reuse
`--occurrence-id` to avoid counting an episode twice. Keep unknown time/cost
unknown; optional `--estimated-tokens`, `--estimated-usd`, repeated `--agent-id`,
`--pr`, `--commit`, and `--link` retain evidence for reporting/usage joins.

Logs are **always machine-local**, regardless of shared/private mode:
`$XDG_STATE_HOME/agent-kit/friction/<project>.jsonl` (fallback
`~/.local/state/agent-kit/friction/`). Override with `AGENT_KIT_FRICTION_DIR` or
`[friction].storage_dir`, both absolute directories outside every Git repository.
No friction data is automatically exported, staged or committed. Flock protects
appends and state changes; each versioned event retains the complete item and
occurrences. Malformed/partial histories fail visibly without silent truncation.

`add` prints **FIX PROPOSAL DUE** at three occurrences, 120 known lost minutes, or
any human interruption (`--human-interruption`). Override with overlay fields
`friction.proposal_occurrences`, `friction.proposal_lost_minutes`, and
`friction.proposal_human_interruptions`. A proposal is not implementation approval.
Authorized fixes become fix-agreed; verified fixes become solved with a 14-day
watch. Recurrence reopens the same item. Completed watches archive, and only an
open, nonrecurring one-off expires after 30 days; systemic/agreed work never
expires. History is retained. Lifecycle transitions are applied on access, without
a daemon.

Digests default to three actionable records (`--limit 5` selects five), ranked
by human interruptions, occurrences,
lost time, then estimated cost. `--week` selects the current ISO week, and
`--week YYYY-Www` selects a specific week. Week selection defaults to UTC and accepts
`--timezone` with an IANA timezone. `--all-projects --format json` is the Dev
weekly usage-report hook, including agent ids and episode cost provenance. A local
index discovers previously used override storage roots. The CLI prints reports;
it never publishes messages, schedules work, or invents a punctual supervision
loop. The orchestrator owns weekly publication and its delivered-week marker.

JSON imports accept arrays or `{"project": "NAME", "items": [...]}` wrappers.
Use `import-json FILE --dry-run` to inspect mappings, coercions and rejections
without writes. Unknown fields remain in `extra`; `details` becomes notes,
`source` becomes links, and `occurrences` becomes count. Project selection requires
a registry match or existing named store; pass `--new-project` intentionally for
a new name. Numeric names also require explicit authorization or a registry match.

See the [import contract](docs/friction.md) for Sophie-tabs Markdown migration, estimate
limits and recovery. Migration/rollout remains a separate project action.

## Safe Paseo archiving

```sh
agent-kit agents children OLD_ID --recursive --json
agent-kit agents reparent --from OLD_ID --to SUCCESSOR_ID --dry-run
agent-kit agents reparent --from OLD_ID --to SUCCESSOR_ID
agent-kit agents archive OLD_ID
```

Children reads persisted records under `$PASEO_HOME/agents` (default
`~/.paseo/agents`); without `--recursive` it lists direct children. Archived
agents are excluded. Reparent changes only unarchived direct children via Paseo
argv and rereads records to verify each update; any failure exits nonzero.
The successor must be outside the old parent's descendant tree to avoid cycles;
move a successor created under the predecessor to its intended parent first.
Archiving cascades to children and may kill running processes. Archive can
proceed when every unarchived descendant is closed. If a descendant has any
other or unknown status, archive refuses and prints the reparent command.
`--force-cascade` lists the affected descendants before proceeding.
Messaging children does not protect them. Record errors fail closed; these
checks are a snapshot, so avoid concurrent child creation during succession.

## Project orchestrators

```sh
agent-kit orchestrator /path/to/repo                      # print the kickoff
agent-kit orchestrator /path/to/repo --predecessor OLD_ID --note "..." --launch
```

The kickoff uses the project overlay (`core/templates/orchestrator-kickoff.md`):
safety prelude, workflow, reserved actions, gates, pinned tool paths, operating rules
(delegation, checkpoints instead of size successions, closed agents, owner versus Main
Orchestrator routing) and a first turn that reports state without starting work. With
`--predecessor` it tells the new orchestrator to adopt the old one's children with
`agents reparent` instead of reading an oversized transcript. Unenrolled repositories are
bootstrapped by setting `[orchestrator] audience = "non-technical"` and
`owner = "<name/github login>"`; see the [fresh-start onboarding guide](docs/onboarding.md).
`--launch` runs `paseo run --no-wait` in the single local workspace at the
repository root (or `--workspace`); create a local workspace with
`paseo workspace create --isolation local --path /path/to/repo` when needed. It is
labelled `role=Orchestrator` and `predecessor=`. It drops
`PASEO_AGENT_ID`, so Paseo records no parent and archiving the launcher cannot cascade. Provider, thinking and mode
come from flags or `[orchestrator]` in machine.toml. Printing needs no Paseo.

For machine-wide kit coordination, see [Main Orchestrator setup](docs/main-orchestrator.md).

## Work board

`agent-kit board` records project deliverables, status, next action, blockers,
checklists, questions and linked design. Its verbs include `list`, `show`, `add`, `about`,
`start`, `next`, `block`, `waiting`, `done`, `log`, `check`, `lint`, `ask`, `answer`,
`resolve`, `claim`, `resume` and `link`. Request help on a verb for its arguments,
for example `agent-kit board list --help`.
The plugin also uses `identity` for Git verification and `delivery` to record
recipient outcomes.
Run it from any worktree of the repository: linked worktrees share a private
machine-local board under `$XDG_STATE_HOME/agent-kit/board` (fallback
`~/.local/state/agent-kit/board`), guarded by a repository lock. Repository
identity uses Git's common directory, so another repository gets separate state.
Board JSON and lock files are user-owned mode 0600 in a mode 0700 directory and
must remain outside every repository/worktree. `board list --all` discovers
known repository boards; derived status/counts are computed when reading items.

Use `--next` for the next action, `--reason` for waits and blockers, `--text` for
message bodies, and `--note` for annotations. Commands with one unambiguous
text argument accept quoted positional text before or after options. For example,
`board ask guide --headline "Review" --choice Yes --choice No "Is the guide ready?"`
and `board next guide --next "Publish the guide"`. On `board ask`, `--by` identifies
the asker. Use `--text` or `--other` to identify the answer mode on `board answer`.
Existing flags such as `board block --text` still work. Add `--brief`
to `board list` or `board ask` for compact text output.

Goals describe an outcome in plain words. Steps are short text and can be
recorded before assigning any work. For example, run these from your repository.

```sh
agent-kit board goal create "Make onboarding easier" --id onboarding --step "Review the setup guide"
agent-kit board goal about onboarding --about "A new contributor can set up without help." --about "Done when a first-time contributor can run the sample."
agent-kit board add "Update the guide" --deliverable guide --goal-id onboarding --about "Give new contributors one path from checkout to a working example."
agent-kit board goal attach onboarding existing-deliverable
agent-kit board goal step add onboarding "Get feedback" --phase "Review"
agent-kit board goal step add onboarding "Publish the guide" --deliverable guide
agent-kit board goal step link onboarding STEP_ID guide
agent-kit board goal step unlink onboarding STEP_ID
agent-kit board goal step complete onboarding STEP_ID
agent-kit board goal step remove onboarding STEP_ID
agent-kit board goal list --json
agent-kit board goal list --all --json
agent-kit board check stale --days 2 --idle-hours 24
agent-kit board goal park onboarding --reason "Waiting for the next release"
agent-kit board goal done onboarding --as-owner
agent-kit board goal done onboarding --owner-approval "Owner's approval in project chat, message 123"
agent-kit board goal reopen onboarding
```

A linked step follows the completion time of a deliverable in the same goal.
Starting that deliverable again reopens the step. Unlinking restores its manual
completion state. Unlink or remove any referencing steps before moving a
deliverable to another goal. `board add --goal "legacy text"` still sets the
deliverable's goal text and can be combined with `--goal-id`.

A goal projects as **Done** once all attached deliverables and steps are complete
and there is at least one deliverable or step. In the plugin, a named goal with
completed steps shows **Ready to close** until someone records its closure.
Adding or reopening work can change the projected status. Explicit closure
takes precedence and requires no running deliverables. Reopen an explicitly closed goal before editing its steps,
starting or moving its deliverables, or adding work to it. Reopening retains
earlier closure records.

The global Work Board keeps healthy projects visible when a project board
cannot be read. The warning identifies the project when its Paseo checkout
can be verified. For the same behavior on the command line, use
`board list --all --allow-partial` or `board goal list --all --allow-partial`.
With `--json`, these commands report affected repositories in `repository_errors`.

### Writing for the Work Board

- Give goals two to four short About points covering the outcome, why it matters,
  and what counts as finished. Give a deliverable one sentence about what it
  changes and why. Use About to add context beyond the title.
- About is optional. Pass `--about` once per point when creating goals or
  deliverables. Use `board goal about GOAL --about "…"` or
  `board about DELIVERABLE --about "…"` to replace the list, or `--clear` to
  remove it. Each record accepts up to four one-line points of 240 characters each.
  Existing entries without About still work.
- Write the next action in human terms with a verb and the person or role who
  acts. For example, “Release lead adds this to the next release.” Keep remaining
  scope in the checklist. Put commit hashes, PR numbers, paths and other
  evidence after the summary or in the activity log. If a blocker needs an
  explanation, say who can unblock it and what they need.
- Lead owner questions with one line stating the decision. Set it with
  `board ask --headline`. Give two or three key points in the body marked
  `(a)`, `(b)` and, if needed, `(c)`. Put longer context in its own paragraph
  before the points and use descriptive link labels for evidence.
- Record milestones as they happen. Start a log entry with “Approved after
  review” or “Release integration started” when that step actually happened.
  Use “Changes requested” when a review sends work back to the author. Work Board
  keeps the latest milestone available after older activity drops out of the log.
  Mark the deliverable done once its promised outcome is complete.

Open goals show **Active** when an open deliverable's owner was last known to be
running or initializing, then **Waiting on owner** for an actionable owner wait.
When all remaining work is scheduled, the goal shows **Scheduled** and the
earliest activation. Otherwise, blockers take precedence over **Idle**. Idle
hours use the latest known goal, deliverable, or open deliverable owner's
activity. Deliberately parked goals retain their reason.

The owner uses `--as-owner` directly. An orchestrator uses `--owner-approval`
with a reference to explicit approval and attribution from `PASEO_AGENT_ID` or
`--by`. Both record the configured owner's name. These flags are caller
assertions. Authority depends on who has access to the local account and board
files and on callers following the owner approval rules.

The first local goal read or successful board write upgrades an existing
board from version 1 to 2 in the same file under the repository lock with an
atomic replacement. Each legacy deliverable gets a saved implicit goal with its
original fields and timestamps. A standalone `board add` also creates a saved
implicit goal. Goal lists group implicit goals with the exact same title within
each repository. The oldest member supplies the group ID and other saved IDs
remain usable. Explicit goals have their own rows. Global reads project old
boards in memory with the same IDs. Listing a repository with no board creates
no state.

Local goal JSON has `repository_key`, `project`, `project_owner`, `cwd`,
`workspace_root` and `goals`. Global JSON wraps repository entries in
`repositories` and omits `workspace_root`. Identify a goal by the repository
key and its `id`. Each goal includes `title`, `implicit`, `status`, timestamps
`created_at`, `updated_at` and `done_at`, optional `about` points, `steps`, `remaining_steps`, the current
`closure`, `prior_closures`, and the last `parked` note. Grouped goals include
`aliases`. Scheduled goals report `activation_at`, and idle goals report
`idle_hours`. Step records have `id`, `text`, `created_at`, nullable
`completed_at`, an optional single-line `phase` label and an optional linked
`deliverable` slug. Each goal nests its board items in `deliverables`. `owner_waits`
contains waiting deliverable slugs, recipients (`for`), reasons and `since`
timestamps, even when a sibling is running. A question with the owner
includes its `question_id` and uses its routing time or activation time, whichever is later. A standalone owner wait or
checkpoint question can contribute a separate wait. `wait_since` is the
earliest wait or null. `running_status` reflects saved deliverable statuses,
with `in_progress` taking precedence over `in_review`. `live_running_status`
applies that precedence only to deliverables with current live agent evidence.

`board check --stale [--days N] [--idle-hours N] [--polling] [--all]` emits JSON with a
`lint_command` pointer. `board check stale` accepts the same flags and returns
the same JSON. Empty `goals` and `findings` lists are omitted. Use `--brief` for
a compact text report and `--json` to explicitly request JSON. The check sweeps stale [preview shares](docs/preview.md) and reconciles
conflicting owner questions. Freshness reporting itself leaves board records untouched.
With `--all`, results include a row per known repository and can be requested from
outside a Git checkout. The `goals` list includes unparked, open goals that have reached
the day threshold (default 2), or have remaining steps and no active work. Each result adds `stale` with `days_without_movement` (whole 24-hour days),
`reasons` (`no_movement`, `paused_with_steps`), `escalation` (null before day
two, `orchestrator` from day two, `owner` from day five), and `action`
(`restart_or_park` or `escalate_to_owner`). The goal's `updated_at` tracks
movement from saved goal or deliverable changes. Reads, checkpoint projections,
delivery receipts and parking notes leave that timestamp as stored.

The `findings` list for each repository includes these checks:

- `owner_archived`, `owner_stopped`, and `owner_idle` report the exact saved
  owner of a planned or in-progress deliverable using last-known Paseo
  records. Idle and closed owners require a known last activity older than
  `--idle-hours` (default 24).
- `--polling` adds `agent_polling` findings for running deliverable owners and
  their direct children. The check considers up to 16 distinct Paseo tool calls
  from the last 20 minutes and requires at least eight calls, with at least
  75% attributable to repeated waits or status observations of the same
  target. Each counted pattern must appear at least three times.
  Findings contain the agent, supervisor, counts and suggested notifier.
  Missing, oversized, or ambiguous evidence yields no finding. A child’s
  deliverable label selects its lane when its supervisor owns several. External
  supervisors can route the finding once per observed episode using the
  repository key, deliverable and agent as the deduplication key. The check
  sends no messages and never includes raw tool calls in its output.
- `next_already_merged` covers actions such as `Merge commit abc1234 into main`
  when local Git proves integration through the local `origin/HEAD` target or
  `origin/main`. PR-only actions and subject suffixes such as `(#PR_NUMBER)` do
  not prove a merge; squash merges need explicit commit evidence.
- `next_already_released` covers actions such as `Release v1.2.3`,
  `Ship commit abc1234`, or `Merged commit abc1234, release in next version`.
  Both commit forms require a locally recorded release tag containing that
  commit. A bare pending-release phrase is unverified. Git checks have a time
  budget and use local evidence without fetching.
- `goal_step_deliverable_mismatch` reports a goal with both steps and
  deliverables when one group is complete and the other has work remaining.

`agent-kit agents archive` warns on stderr about open deliverables that the
target owns across saved boards. A forced cascade also checks the descendants
listed by the archive guard. Warnings leave the archive exit status unchanged.

`board lint [--json] [--all]` reports board inconsistencies with suggested fix
commands. It reads legacy boards without migrating files or taking write locks.
JSON includes `findings` and `unavailable_pr_checks` per repository. Findings
leave the exit status at 0. Deliberately parked goals skip the no-work check.
Lint reports parked owner dependencies when a linked deliverable records an
owner wait or an unanswered question routed to the owner.
Goal reads project orphaned items under implicit goals. Use
`board goal attach OPEN_GOAL_ID DELIVERABLE` to repair the saved link.
Owner to-dos inferred from step text are low confidence. For exact links, use
`board waiting DELIVERABLE --reason "..." --question q-N` for an unanswered
question on that item, or `--pr N` for a PR on the GitHub `origin` remote.
Legacy reasons can reference a GitHub PR URL, `PR PR_NUMBER` or standalone `#PR_NUMBER`.
Explicit URLs can be checked across known boards even if a checkout has moved.
When `gh` cannot verify a PR, lint still performs the local checks.

Configure `[work_board].owner_aliases` in the project overlay as a list of
alternate owner names. `board waiting --for NAME` accepts the owner, an alias,
or a known outside person. Use `board person-request DELIVERABLE --name NAME`,
route the resulting question with `board with-owner`, and run
`board person-confirm DELIVERABLE QUESTION_ID` after the owner chooses **Create**.
Use display names for outside people and keep
contact details out of the Board. A linked answer moves the item to
**Answered, agent to act**. Resolving the question, starting the work, or
confirming that its linked PR merged clears the follow-up.
Include a PR URL or a reference such as `PR #42` in the wait reason when
that PR completes the work covered by the question.

Close replaced work with `board block DELIVERABLE --superseded-by REPLACEMENT
--reason "Why it was replaced"` or use `--superseded-by-question q-N` to reference
a recorded decision on the item. The Board retains the reason and reference
and rolls the item up as completed work.

Record outside waits with `board waiting DELIVERABLE --waiting-on NAME
--check-in 1d --reason "What you need"`. Once due, Queue asks the owner to
follow up. Record CI or time waits with `board block DELIVERABLE --wait-kind ci
--reason "What needs to finish" --check-in 4h` (use `time` for a time-based wait).
Use `--wait-kind dependency --depends-on OTHER_DELIVERABLE` for another item
or `--wait-kind dependency --pr N` for a PR on the repository’s GitHub origin.
Completed dependencies put the item back in the ready state and queue an
orchestrator check-in. When an interval is omitted, the Board uses 24 hours
and reports the default in lint.

Run `board waiting` again for the same recipient and linked question or PR to
update the reason or check-in while keeping the original start date and any
scheduled activation. Pass `--not-before` to change the activation, or use
`board start` before recording a new wait.
When guarding `board done` or `board defer` with `--if-owner-wait-since`, include
`--if-updated-at` from the same board read so the command detects a renewal.
Run `board block` again with the same wait kind and dependency, PR, or
unlinked reason to replace that blocker's check-in and retain its start date.
For both commands, the new interval starts at the time of the update or the
scheduled start, whichever is later.

Add `--not-before YYYY-MM-DD` or `--not-before YYYY-MM-DDTHH:MM` to
`board waiting` or `board ask` when the owner names an earliest date or time.
A date alone starts at local midnight. Set `[work_board].owner_timezone` to
an IANA time zone in the project overlay or in `machine.toml`. The project takes
precedence and the default is `Europe/Berlin`. During a daylight-saving overlap
the first occurrence is used. A time in a daylight-saving gap is rejected.
JSON records the UTC `not_before` and the original `not_before_input`.
Work Board shows scheduled entries in **Later** with a “from” date. It shows an
explicitly entered time, including midnight. Scheduled entries enter attention
counts and the `/o` agenda at activation if otherwise eligible. Linked waits and unanswered
questions activate at the later of their two dates. A goal with only scheduled
deliverables skips stale escalation until activation. Remaining goal steps and
independent deliverable work, including explicit next actions, retain normal
stale checks.

Older questions can use a short line from the saved text, with the original
wording available under the question's background.

Use `--choice-requires-note N` to ask for a reason with the Nth choice. A
design preview's **Revise** choice requires a note by default. Answer it with
`board answer DELIVERABLE QUESTION_ID --text Revise --note "What should change"`
or use the inline field on the card. **Accept** submits immediately when the
recipients are ready. **Iterate with orchestrator** queues the decision and its
context behind the orchestrator's current turn and opens that chat. Clicking
again opens the same chat. The question stays open until the owner answers or
a new question supersedes it.

Select **Work board goals** under **Settings → Sidebar → Sidebar view** to see
goals across the daemon's repositories. **Project goals** in an existing board
opens the scoped goal list. Each goal shows its About text when present,
completed steps and how many decisions need you. Open a goal to see steps
grouped by state and the deliverables working on them. Phase labels appear
on their steps. The project board also shows agents working or waiting in
that repository's checkout and worktrees.

Agents file owner decisions on Work Board and end the turn so other messages
can start new turns. A blocking question form is allowed only after the
question is filed and only on a turn started by the owner’s own chat message.

In Paseo 0.22 and later, owner-routed questions appear in the assigned agent’s
conversation history after that agent ends a turn. When someone else files the
question, or a daemon restart interrupts publication, the assigned agent’s next
turn end reconciles it. The Work Board sidebar and wait badge are available
before then. In the timeline, select a choice, add a note if needed, and use
**Send answer** to deliver it to the verified asking agent. The row stays in
history with the recorded answer and delivery status, including answers filed
from Work Board itself.

Queue can answer pending Claude `AskUserQuestion` and synchronous Codex
`request_user_input` forms visible in the selected host's agent directory.
Complete every question before submitting. Queue checks the exact request
again before dispatch and rechecks once if Paseo has yet to remove it. If the
response remains unconfirmed, use **Open chat** to check it. Use chat for
approvals, other providers, duplicate answer keys, form previews, secret Codex
fields, and multi-select options or custom answers with commas. Codex also
requires matching form data in the request and its metadata. Asynchronous Codex
questions that only surface in chat are handled there.

For a standalone owner to-do, **Start with orchestrator** sends the request to
the project’s orchestrator and opens their chat. Once started, **Open orchestrator
chat** returns to the discussion. **Later** schedules the to-do in the board
owner’s time zone, and **Mark done** completes it after confirmation.

On a project's goals or deliverables view, select **Walk me through open
items** to send `/o` and open the project orchestrator's chat. If the
orchestrator is busy, Paseo queues the prompt. When several active
orchestrators match the project, choose one from the list. When none match,
the button is disabled and the board shows why. The connected Paseo host must
support queueing prompts from plugins, as supplied by the Work Board's Paseo
0.20.0 minimum.

Use Markdown links such as `[Design](file:///path/to/repository/DESIGN.md)`
in Work Board text. Tap the label on desktop or mobile to read the host file
in Paseo. On question cards, web links open externally and you can select the
text to copy it, or use **Copy link** to copy a bare URL, a Markdown web link,
or a design preview destination. Open a shared tailnet preview from your device.
Loopback URLs can be copied for use on the Work Board host. **Review design**
opens the workspace browser where available. By default, the viewer can read
the board item's Git worktrees and common directory. Relative link destinations
resolve from the item's worktree. The viewer renders UTF-8 text, Markdown,
and PNG, JPEG or WebP images. Files above 256 KiB for text or 4 MiB for images
show metadata only, as do unsupported file types. For native clients, the Mac
host converts WebP using its built-in image tools. Linux hosts can use FFmpeg
for the same fallback. The viewer blocks credential filenames and paths outside
the allowed roots. The Git common directory exposes only agent-kit's generated
draft `PRODUCT.md` and `DESIGN.md` files at their direct paths.

For evidence stored elsewhere, add the project's evidence directories to the
daemon's `machine.toml`. Use the repository key from `agent-kit board identity --json`.
Each configured directory is a read-only preview root for that repository.

```toml
[work_board.file_roots]
"<repository-key>" = ["/path/to/project/evidence"]
```

The Paseo sidebar's **Work board** count matches **Waiting on you** in Queue.
Workspace badges count Board items in that checkout and live requests from its
agents. Zero counts are hidden. Toggle workspace badges under the sidebar's
**Show** menu. Queue keeps cached Board items visible when a host is offline and
enables actions after reconnecting.

The viewer defaults to `[work_board].owner_name` in `machine.toml`, then the
project overlay's `[orchestrator].owner`, then `Owner`. Use `--viewer` to
override it. A scoped `board list --json` includes the resolved `viewer`.

Leads and Orchestrators create and maintain items. Workers check their own
assigned checklist items, record questions on the source deliverable with
`agent-kit board ask DELIVERABLE "QUESTION"` and give the Lead the question ID.
`ask` uses the caller's `PASEO_AGENT_ID` in an agent session. Offline, supply
`--by AGENT_ID`. Leads forward their own and out-of-scope worker question IDs
to the Orchestrator, leaving the questions open. The Orchestrator uses
`board seen DELIVERABLE QUESTION_ID` to acknowledge receipt and
`board with-owner DELIVERABLE QUESTION_ID` when the decision requires the owner.
For owner questions, add `--headline "Short decision"` and keep the full context in
the question text. Add `--recommend-choice N` and repeat `--choice-consequence 'N=TEXT'`
to annotate the corresponding 1-based `--choice` entries. Existing choice strings
remain the submitted answer values.
Use `--blocks "Publish the guide"` to record the work a decision is holding up.
Route each independent owner decision with `board with-owner`. The item’s
`owner_waits` lists actionable routed questions and standalone waits. Answers
and schedules apply to each question independently. The singular `owner_wait`
continues to reflect the explicit `board waiting` record and existing checkpoint
behavior.

For the Board 1.0 contract, each question keeps its local `id` (`q-N`) and adds a
globally unique `global_id`. Use the exact lowercase local ID or custom ID in
CLI question references. Surrounding whitespace is ignored.
`asker_identity` records the originating agent and
`recipient_identity` records the intended recipient. The asker has `kind: "agent"`
and an `id`. The recipient has `kind: "owner"` or `kind: "outside"` and a `name`.
`origin_host` is an opaque
identifier for the local Board state. Legacy questions receive a stable ID on
read and have a null `origin_host`. These fields are displayed for reference.
Routing and delivery remain machine-local.

Routing also acknowledges receipt. Repeating either command preserves the first
timestamps. Use `board answer DELIVERABLE QUESTION_ID --text "ANSWER"` directly
when the decision is within your authority. If choices exist, `--text` requires an
exact choice. Record an off-list owner decision with
`board answer DELIVERABLE QUESTION_ID --other "ANSWER" --by "PROJECT OWNER"`.
It appears as **Other** in history and supports normal follow-up and resolution.
On questions with choices, `board ask --free-text` also enables **Other…** in Work Board.
Add context without changing a question’s state with
`board question-note DELIVERABLE QUESTION_ID --note "CONTEXT"`. The `notes`
entries retain their text, author (`by`), and timestamp (`at`).
Use `board withdraw DELIVERABLE QUESTION_ID --reason "REASON"` to close an
unanswered question and retain the reason, actor, and timestamp in `withdrawal`.
The `ask` command warns on stderr when a similar question is still open.

Use `board answer DELIVERABLE q-1 --also q-2 --text "ANSWER"` to record the
same answer for several questions. Repeat `--also` to add questions from the
same deliverable. All targets must accept the answer before the Board saves
the bundle. A bundled response adds `questions` in command order and retains
the first result in `question`.

For a question waiting on an outside person, use
`board ask DELIVERABLE "QUESTION" --waiting-on "PERSON" --check-in 3d`.
Use the same options on `board waiting DELIVERABLE --question q-N` for an
existing question. Omit `--question` to move an existing standalone owner wait
outside, or add `--reason "REASON"` to create a standalone wait. Check-in intervals
accept minutes (`m`), hours (`h`), days (`d`), or weeks
(`w`). The Board records the person, reason, start, interval and next check-in
in `outside_wait` as `person`, `reason`, `since`, `interval_seconds`, and
`next_check_in_at`. The item’s `waiting_on_others` lists active outside waits
with an optional `question_id`. Upcoming waits appear in **Waiting on others**.
Overdue check-ins count in **Waiting on you**. Use **Followed up** to record the
check-in and restart its interval, or **Later** to postpone it for one day.
When all remaining work is waiting outside, `derived.outside_only` is true
and the stale sweep skips the deliverable.

Record the reply with `board outside-answer DELIVERABLE q-N --text "REPLY"`.
Omit `q-N` for a standalone wait. You can also put the reply after the
deliverable or question ID. For a standalone reply that looks like a question ID,
use `--text`. Add `--handoff` to return the decision to the owner.
If a standalone owner wait already exists, the handoff creates an
independent owner question. Every reply keeps its person, text, recorder and time in
`outside_answers` as `person`, `text`, `by`, and `at`. The `answer` field
continues to record the owner decision.

At each due check-in, the Board queues one prompt for the assigned agent.
`last_check_in` records the attempt time (`at`) and `status` of `queued`,
`unconfirmed`, or `no_agent`. Check-ins resume on the configured cadence.
The Board also groups aged unanswered questions into one local digest per
owning orchestrator. Each question contributes once. A scheduled question
starts accruing age at activation, and time waiting outside is excluded.
The digest follows the assigned agent’s verified local orchestrator ancestry.
With no verified recipient, a question remains eligible for a later digest.

Set `[work_board].question_reminder_days` in `machine.toml` to change the
three-day threshold. A value of `0` disables the digest. The
`question_reminder_quiet_hours` setting defaults to `["20:00", "08:00"]` in
the project owner’s time zone. Use two local `HH:MM` times or an empty array
for all-day delivery. Quiet hours apply to digests. Outside check-ins follow
their explicit cadence. Board writes and the stale sweep start the local
reminder worker when pending work exists. `board reminders` processes due
notifications immediately, and `board reminders --wake` starts the worker.

Answered and resolved questions
are closed to triage. Board CLI question and claim commands record state.
After a successful CLI answer, send the asker or their Lead the question ID
and decision once.
Confirming an answer, claim or resume in Paseo also attempts delivery.

To file a decision directly in **Waiting on you**, use
`agent-kit board ask DELIVERABLE "QUESTION" --with-owner`. The question is
routed without changing the deliverable's status. If it has a future
`--not-before` date, it appears in **Later** until activation. Plain
`board ask` files a question for triage. To route an existing question, run
`agent-kit board with-owner DELIVERABLE q-N`.

In `board list --json` and `board show --json`, each question projects a
`state` of `open`, `seen`, `with_owner`, `answered` or `resolved` alongside
`asked_by`, `asked_at`, `answer`, and the optional ISO timestamps `seen_at`
and `with_owner_at`. Legacy unanswered questions start `open` and need explicit
triage. Only `with_owner` questions enter the owner question queue. A standalone
`owner_wait` still tracks an independent owner to-do. A checkpoint wait that
mirrors a board question retains its raw fields and sets
`derived.owner_wait_suppressed`. It stays out of the standalone owner queue.

When an owner wait links a different question on the same deliverable, other routed
questions appear under **Being checked** until the assigned agent confirms they are
still needed or resolves them. The Board queues one prompt per check when a relevant
write or the stale sweep detects the conflict. The agent can run
`board confirm DELIVERABLE QUESTION_ID` or `board resolve DELIVERABLE QUESTION_ID --note "REASON"`.
Use the command from the queued prompt to keep its check ID guard.
If the agent is unavailable or the deadline passes, the question returns to Queue
with its check outcome. Set `[board] question_check_minutes = 120` in the
machine-local `machine.toml` to change the default two-hour deadline.

When an answer arrives, use `agent-kit board ask <deliverable> "..." --follow-up q-N`
if you need to ask another question. This opens a linked question and closes
the answered one in the same write. When the answer is handled, use
`agent-kit board resolve <deliverable> q-N --note "..."` to close it and record
the outcome. Update the deliverable with `agent-kit board next <deliverable> --next "..."`
if the next action changes. Answers awaiting either action show a “Waiting for
agent” warning after two hours. Use `board ask DELIVERABLE "QUESTION" --supersedes q-N`
when the new question replaces an earlier one. This closes the old question and
leaves its resolution and the replacement ID in history.

Link an approved design with `board link DELIVERABLE --design SLUG`. Local
`list` and `show` also save a discovered `design/canvas.json` pointer and
artboard titles before worktree cleanup. Mockups and Designer chat appear when a
design is available. The project Done lane keeps completed items for one day.
The global Recently done list shows up to ten completions from the last week.

Global plugin actions require a unique Paseo project verified against the Git
repository key.
When the match is ambiguous or missing, open the work board from the intended
workspace's Command Center. Composer pills use the SDK's paginated agent
catalog and refresh every minute. A changing catalog can affect a page scan
until the next refresh.

Work Board locates `machine.toml` using the Paseo daemon process environment.
It uses `$AGENT_KIT_CONFIG_HOME/machine.toml` first, then
`$XDG_CONFIG_HOME/agent-kit/machine.toml`. The default is
`~/.config/agent-kit/machine.toml` under the daemon user's home. An override
exported only in your shell affects setup in that shell. Use matching overrides
in both environments so setup writes the file Work Board reads. You can also
merge these settings into the daemon's file manually.

```toml
[work_board]
send = true
agent_kit = "/absolute/path/to/agent-kit"
owner_name = "Configured Owner"
```

The plugin reads the file at the start of each request. Changes apply on the
next request without a plugin reload or daemon restart. Set `send = false` to
disable server-side delivery of board answers, claims and resumes, including when the daemon's legacy
`AGENT_KIT_WORK_BOARD_SEND=true` setting was present at plugin registration.
If `send` is absent, that legacy setting can opt in. Otherwise sends default
off. Omit `agent_kit` to search the absolute entries on the daemon's `PATH`.
An explicit path must identify the absolute path to the `agent-kit` launcher.
The daemon user must be able to read and execute it. Invalid settings cause an
error before a board action runs.

SDK 0.20.0 exposes no authenticated RPC caller principal, so every RPC-capable
client on an opted-in host is effectively the configured owner for board actions.
This describes the host's authorization equivalence, not the action's display
attribution. The parent orchestrator retains transport and deployment approval.

Action display attribution and saved answer/claim records resolve per repository:
`[orchestrator].owner` in the project overlay takes precedence over
`[work_board].owner_name` in the daemon's `machine.toml`; if neither is set, the
display name is `Owner`. The resolved name is sent with private action data over
stdin to the board CLI, never as an argument. Claim and resume messages use
singular-they wording, with delimiters in display names escaped.

The plugin checks project membership, recipient worktrees and parent routing.
If the confirmed recipient IDs or roles change, review the refreshed preview and
confirm again. An archived owner routes to the first live parent in the verified
chain, with an Orchestrator notice when available. The plugin rejects an
archived asker when preparing an answer. The plugin passes private action and
receipt data to the CLI as bounded JSON on stdin. The CLI saves the action and
intended deliveries together before the plugin sends.

The plugin rechecks each confirmed recipient immediately before dispatch and
skips the send if the recheck finds the recipient archived or cannot verify the
recipient. Paseo's SDK refresh and enqueue are separate calls, so a recipient
can still be archived between them. `Accepted by Paseo` means the SDK accepted
the send. Pending or uncertain outcomes, including a skipped send after the
action was saved, appear as `Delivery unconfirmed`. Check the recipient chat
before following up. The plugin never automatically replays a delivery.

### Owner walk-through (`/o`)

Type `/o` in the project orchestrator's chat or choose **Walk me through open
items** in Work Board. The orchestrator checks live state, fixes stale entries
and walks through one owner item per turn. The filed Board question appears as
an inline row in that chat when the turn ends. You can answer there or in Queue,
ask a follow-up in chat, or skip the item. Say `continue` after answering a
question filed by another agent. The orchestrator reads the recorded decision
before it advances. Informational items use plain chat, and
guided-setup consent stays in Queue. `/o <deliverable>` starts with that item.

Guided setup links the skill from `core/skills/o/SKILL.md` for the installed
providers. See the [manual setup steps](docs/onboarding.md#install-the-work-board-and-link-the-skills)
to link it yourself.

## Worktree cleanup

```sh
agent-kit worktrees /path/to/repo [--sizes] [--json] [--base origin/main] [--auto-only]
```

Inventory is read-only. Add `--auto-only` to see which worktrees pass automatic
archive checks. The repository overlay selects the scheduled cleanup mode.
When a repository-wide classification fails with `--json`, stdout contains an object with an
`error` message and empty `worktrees` and `warnings` arrays. The command exits
with a nonzero status. An individual worktree failure appears on its row so
callers can still inspect the other worktrees.

Use a keep-until marker to keep a linked worktree out of cleanup reports. Dates
expire at the start of the named day in UTC. A Board question marker expires
when the question is answered or closed.

```sh
agent-kit worktrees keep-until /path/to/worktree 2027-01-15
agent-kit worktrees keep-until /path/to/worktree example-deliverable/q-1
agent-kit worktrees keep-until /path/to/worktree --clear
```

```toml
[worktree_cleanup]
mode = "auto"
```

- `auto` is the default and permits automatic archive of eligible worktrees.
- `report-only` keeps classification and reporting active while leaving the
  checkout, its workspace, and agents in place.
- `off` skips worktree scanning and cleanup for the repository.

JSON reports the selected `cleanup_mode`. Explicit abandonment and evacuation
remain available in every mode.

```sh
agent-kit worktrees /path/to/repo --auto-only --json
agent-kit worktrees /path/to/repo --archive --dry-run --json
agent-kit worktrees archive /path/to/worktree --abandoned --reason "superseded by PR 42"
```

Automatic archive requires a named linked worktree, a clean Git index and
working tree, and ignored files limited to built-in regenerable tooling and
generated agent-kit files. The explicit-archive disposal overrides remain
available for manual review. Locked worktrees, the primary
checkout, the origin default branch checkout, detached HEADs, and open PRs stay
out. Hidden index entries (assume-unchanged or skip-worktree) block cleanup.
Tracked submodules require explicit review because they can hold independent
Git data.
A live origin lookup establishes the default branch and published branch refs
without fetching or updating local refs. HEAD must be in the default branch by
ancestry, or published to an origin branch and matched commit by commit against
the default branch using both Git cherry and whitespace-sensitive patch IDs.
A fresh origin tip that is unavailable locally needs manual review. A merged PR
alone is insufficient evidence.

An open Paseo terminal blocks by workspace ID or working directory. Running or
initializing agents, orchestrators, and agents with uncertain state or a
conflicting workspace and cwd also block cleanup. Idle or closed agents in the
workspace can be included in archive. Previews list persisted and user-visible
agents. Paseo manages its own ephemeral internal helpers.
An unarchived child outside the workspace blocks automatic archive, since Paseo
can detach or archive it when archiving its parent.
Unknown process, agent, terminal, or workspace state blocks automatic cleanup.
`lsof` checks for a process cwd in the worktree and scans shortlisted worktrees
for open files. These checks cover processes visible to the local cleanup user.
Worktrees on remote filesystems or containing a mountpoint stay blocked.

Non-auto worktrees quiet for three days enter `review`. Newer ones stay `keep`.
PR-bearing worktrees need 24 quiet hours. Those without a PR need seven days.
Tune these thresholds with `--auto-hours`, `--no-pr-days`, and `--review-days`.
JSON includes `lock_reason` and a disposable count that omits synced files.
Add `--disposable-details` to see the full disposable inventory.

`--archive` applies the automatic criteria with or without `--auto-only`. It
attempts up to 20 archives per run. On every scheduled run, including the first
after an upgrade, the runner writes and prints the exact worktree and agent
preview before archive actions. Automation should repeat
`--expect-worktree JSON` with each preview row's `path`, `head`, `branch`,
`workspace`, and optional `agent_ids` from `archive_agents`. A changed identity
or agent list blocks that attempt. `--only-worktree PATH` remains available for
filtering by path. Automatic cleanup rechecks the facts after creating
`refs/agent-kit/auto/<branch>-<UTC timestamp>`. Restore the recorded HEAD with
`git worktree add --detach /safe/new/path <recovery-ref>`. The Git branch stays.

Paseo-owned worktrees use workspace archive. Unmanaged worktrees use non-forced
Git worktree removal. If Paseo leaves the directory in place, the result records
a partial failure with the recovery ref. Automatic cleanup leaves ambiguous data
for review and skips broad worktree pruning.

The project orchestrator reviews new or changed findings from the scheduled
runner, commits/pushes/opens a PR for valuable work, and confirms abandoned work
with the command above. It asks the owner when it cannot judge. Explicit abandonment refuses blockers and unknown
ignored data. Use `--evacuate` to retain ignored data in the configured
`evidence_dir` with a SHA-256 manifest, or `--discard '<glob>'` for explicitly
approved deletion. Both can be used together. Evacuation saves data outside
the Git snapshot, and the snapshot excludes discarded ignored data.
Dirty/untracked files are saved using a temporary Git index to a snapshot commit
on `refs/agent-kit/abandoned/<branch-or-detached>-<UTC timestamp>`, without moving
HEAD or the branch. Detached HEADs receive a recovery ref too. The command prints
a recovery command; use `git worktree add -b rescue /safe/new/path <ref>` for a
snapshot, or use the surviving branch for clean work. Never reuse the removed path
until recovery is understood. No `git stash` is used.

The append-only audit at `~/.local/state/agent-kit/janitor/archive.jsonl` records
time, repository, path, branch, HEAD, decision/reason and `$PASEO_AGENT_ID`.
Automatic archive records also retain the workspace ID, affected agent IDs,
and the Git recovery command.

Use `disposable = ["qa-artifacts/**"]` to opt into regenerating ignored paths.
The ignored defaults match these directory or file names at any depth.

- Dependencies and tool state include `.venv`, `venv`, `node_modules`,
  `__pycache__`, `site-packages`, `__pypackages__`, `uv-cache`, `.uv-cache`,
  `.gradle`, `.swiftpm`, `.tox`, `.nox`, and `.dart_tool`.
- Caches include `.cache`, `.pytest_cache`, `.ruff_cache`, `.mypy_cache`,
  `.turbo`, `.vite`, `.parcel-cache`, `.sass-cache`, and `.zig-cache`.
- Build and coverage outputs include `.next`, `.nuxt`, `.svelte-kit`, `.build`,
  `DerivedData`, `dist`, `build`, `target`, `coverage`, `htmlcov`, `.coverage`,
  `*.tsbuildinfo`, and `.DS_Store`.

The root `.husky/_` generated launcher directory is also disposable. Use
`--no-default-discard` on explicit archive or evacuation to handle all those
paths as ignored data. Project-specific `disposable` policy still applies. Use
`preserve = ["apple/build/**"]` to treat ignored release evidence as data even
inside a default build directory or a path covered by `disposable` or a kit
exclusion. Use `disposable_if_identical = [".env.local"]` to compare an ignored
file by hash against the same path in the main checkout (the first Git worktree
entry). A missing, unreadable or differing copy is data even if a default or
`disposable` matches. `preserve` takes precedence over both disposal rules.
The comparison reports paths only and ignored contents stay out of snapshots.

Use nonempty repository-relative strings without `..` components. Keep globs
narrow and use exact paths for `disposable_if_identical`. Overlays require
project-orchestrator confirmation.

## Tools

* `agent-kit run-quiet [--tail N] [--log PATH] [--label NAME] -- <command> [args...]`
  (also `tools/run-quiet`): execute argv without a shell, streaming stdout and
  stderr to a private log (unique under `$TMPDIR/agent-kit-logs/` by default).
  Success prints one status line with duration and log path; failure prints the
  command exit code, last N lines (default 40) and log path. The command's exit
  code is preserved (signals use 128 + signal); launch failure returns 127.
  Logs can contain command secrets: choose commands carefully and inspect only
  relevant failure ranges. See [instruction sizes](docs/instruction-sizes.md).

* `agent-kit pr-watch --repo OWNER/REPO --pr 123` registers a detached watch
  for the current PR head when the invoking Paseo agent is known. Pass `--head
  FULL_SHA` to pin an already selected head. The command prints a registration
  ID and an `agent-kit pr-watch --recover ID` command, then returns. For
  detached events with an explicit recipient, pass `--events --notify AGENT_ID`. A linked native
  Claude or Codex session can identify its Paseo agent when `PASEO_AGENT_ID`
  is unavailable. Explicit `--notify AGENT_ID` keeps the synchronous final
  report. Add `--background` to that invocation for the legacy completion
  receipt and terminal callback. Inside an agent, `--foreground` selects
  the synchronous workflow with the implicit caller. `--dry-run` prints its
  report without sending.

  Detached watchers send updates for terminal CI, submitted reviews on the
  watched commit, exact-head Codex verdicts, and thread resolutions or reopenings
  on comments originally attached to that commit. Updates observed together in
  the same category share one notification. Watches stop on PR closure or
  merge, a superseded head, the CI timeout (default 3h), or the review window
  after terminal CI (default 30m). A CI rerun observed before the review
  window closes gets a CI deadline bounded by the original CI budget, the
  review window and one additional CI budget. Optional Codex request and
  carry-over policy runs after green CI. The watcher refreshes mutable
  blockers while relying on a carried review.
  Identical registrations for the same recipient and head share observations
  and suppress duplicate notices. A conflicting request reports the running
  registration and its recovery command. Five consecutive failures suspend the
  affected observation and report it once. Healthy checks continue while the
  head can be verified. `--recover ID` reads the saved observations
  and delivery receipts. `--snapshot --repo OWNER/REPO --pr 123 --head FULL_SHA`
  re-queries current state once without sending a notification or posting a
  review request. A snapshot of a superseded head exits with a nonzero status.

  Add `--head FULL_SHA --idle-workflow NAME` for a one-shot repository-wide
  workflow idle watch. See [PR watch notifications](docs/notifications.md#heavy-and-pr-watch-outbox).

  Regular watches observe all checks by default. `--required-only` selects
  protected-branch requirements. Empty checks wait until `--no-checks-grace`
  (default 10m) before reporting `no checks`. Failures notify promptly unless
  `--no-fail-fast` is set. The watcher follows newer replacements proven to
  match the cancelled workflow's head, source branch, repository and event.
  Optional review-event cancellations and skips can coexist with passing CI
  when GitHub confirms the required Actions checks on the same head, including
  a passing `push` or `pull_request` workflow. Reports list cancelled checks
  separately from failed checks. An unresolved cancellation yields
  `cancelled` when the remaining checks finish without failure. Detached
  events retain replacement tracking and its confirmation state across worker
  restarts.
  Background logs live under `$XDG_STATE_HOME/pr-watch` (fallback
  `~/.local/state/pr-watch`), overridable with `PR_WATCH_LOG_DIR`.
* `agent-kit heavy CLASS [--background --notify AGENT_ID] -- COMMAND ...`:
  resolves the scheduler from `HEAVY_SCHEDULER`, then `heavy_scheduler` in the
  machine-local `machine.toml` below the resolved config directory, then runs
  directly. An explicitly empty `HEAVY_SCHEDULER` forces direct execution even
  when machine configuration exists. Paths are executable names/paths, not shell
  text. Config values must be strings; malformed configuration fails visibly.
  Submit jobs directly to the chosen class. The scheduler's class slots are
  authoritative. Use `unit-test` for tests, typechecks and lint, `next-build`
  for builds, `install` for dependency installs and `batch` for multi-hour sweeps.
  `heavy status --json` emits JSON on stdout and sends warnings to stderr.
  `heavy status --ticket ID` explains a scheduler wait or running job. Add
  `--json` to parse the ticket report. With a scheduler that supports disk floors,
  pass `--min-free-disk-mib N` to delay an individual job when its working volume is low.
  `heavy status --human` includes the headroom trial summary on supporting hosts.
  `heavy adaptive-observe` and `heavy adaptive-report` delegate to the host
  scheduler's report-only trial commands. They leave admission to the host's
  static scheduler.

  Use `agent-kit heavy unit-test --share-result -- COMMAND ...` for explicitly
  shareable, noninteractive checks on a supporting host. Identical submissions
  from the same clean checkout can wait for and reuse the original exit code and
  private log. Pass `--share-result-ttl SECONDS` to bound reuse. Use normal
  execution when a job reads changing external inputs or produces required
  artifacts.
  `agent-kit doctor REPO` includes
  `heavy.mode`, `heavy.source` and `heavy.path`, and rejects an unusable configured
  scheduler. A machine file can contain:
  `heavy_scheduler = "/absolute/path/to/heavy-scheduler"`. Background
  mode logs under `$XDG_STATE_HOME/heavy/logs` (`HEAVY_LOG_DIR` overrides) and sends
  a durable completion notification, including command launch failures. Reports
  include exit code, wall duration (including queue wait), log path and bounded
  tail. Both heavy and pr-watch accept `--notify-fallback AGENT_ID`; absent that,
  the target’s parent is captured at submit time. Normal send restores closed persistent
  recipients; archived recipients are skipped. Failed probes retry before fallback
  and terminal parent escalation. `heavy status` warns about orphaned reports;
  `heavy notify-redeliver ID` retries a stored orphan report.
  `heavy notify-dismiss ID` hides a retained record; `heavy notify-dismiss
  --older-than 72` dismisses old orphans. See [notification recovery](docs/notifications.md) for
  delivery limits, archive precautions and manual orphan handling.
  No wrapper can send after its own SIGKILL or host failure. Commands are executed
  as argument arrays, never through an implicit shell.
* `agent-kit checkpoint schema` emits a JSON checkpoint skeleton (successor handoff or the
  living checkpoint a long-lived role re-reads after every compaction). Fill all fields and pipe
  it to `agent-kit checkpoint write FILE`; `agent-kit checkpoint validate FILE` checks it.
  Use `agent-kit checkpoint read FILE` to print the validated JSON,
  `agent-kit checkpoint append FILE findings '"New finding"'` to append one JSON value,
  or `printf '%s\n' '{"remaining":["Verify the result"]}' | agent-kit checkpoint update FILE`
  to replace selected fields. Writes are atomic, permissions private, and require a
  nonempty full safety prelude.

The machine scheduler is deliberately outside this repository. No scheduler or
Paseo installation is needed for foreground portable tools.

## Declared project gates

Define the ordered commands in the shared or private project overlay. Keep the
existing `gates` prose for instructions. The runner reads `[[gate.steps]]` tables
and passes each `argv` array directly to its scheduler class.

```toml
[[gate.steps]]
name = "Install dependencies"
class = "install"
argv = ["npm", "ci"]

[[gate.steps]]
name = "Test"
class = "unit-test"
argv = ["npm", "test"]

[[gate.steps]]
name = "Typecheck"
class = "unit-test"
argv = ["npm", "run", "typecheck"]

[[gate.steps]]
name = "Build"
class = "next-build"
argv = ["npm", "run", "build"]

[[gate.steps]]
name = "Browser smoke"
class = "browser-e2e"
argv = ["npm", "run", "smoke"]
```

Run `agent-kit gate run` in the worktree to verify. `--project NAME` keeps the
current worktree when it matches the name. Otherwise it selects the unique
registered checkout for that name. Check the target before submitting a gate
that modifies the checkout. The command requires a configured scheduler and
uses `PASEO_AGENT_ID` for the completion callback. Pass `--notify AGENT_ID`
when invoking it from an ordinary shell and `--notify-fallback AGENT_ID` to
choose an alternate recipient.

Use `share_result = true` on an individual check step to opt it into scheduler
result sharing. Its step log includes the shared command log path. Keep steps
that install dependencies or produce artifacts in normal execution mode.

The submission prints a receipt and returns while the detached worker runs.
Use `agent-kit gate status ID` to inspect the result. Private state under
`$XDG_STATE_HOME/agent-kit/gates` (default `~/.local/state/agent-kit/gates`)
holds an atomic status file, a worker log and one log per started step.
A failing step stops the gate and records the remaining steps as skipped.
The checkout can run one gate at a time. Leave its worktree available until
the callback. A host shutdown or forced worker death may interrupt the gate.
Use the notification receipt for recovery through `heavy status` and
`heavy notify-redeliver` when a completion report is orphaned.

## Gate an ordered PR batch

Configure the project overlay and its `[[gate.steps]]` before submitting a batch.

```toml
[integration]
base = "main"
approvers = ["reviewer-login"]
```

```sh
agent-kit integrate gate 17 23 19
agent-kit integrate status RUN_ID
```

The command uses the operator's Git and GitHub CLI authentication against one
canonical `github.com` origin. Each PR must be open, ready for review, target
the configured branch, and carry a current approval for its exact head from a
configured reviewer who did not author it. Blocking reviews, changed heads,
conflicts, and heads already contained in an earlier merge stop the batch.

The runner builds one merge commit per PR in argument order, then runs the gate
on the final detached checkout. Each step executes on that checkout even when
ordinary gate runs can share results. A tracked change or a checkout switch
fails the gate. Use the integration run ID from the submission or callback to
see the base and head SHAs, attributable merge commits, final tip and gate logs.
The runner removes the temporary checkout after the gate and retains the pinned
objects under `$XDG_STATE_HOME/agent-kit/integration` (default
`~/.local/state/agent-kit/integration`).

Gate submission and status leave remote refs untouched. A green result covers
the recorded candidate and gate plan. The gate executes reviewed PR code with the gate
account's access, so use a trusted gate host and keep deployment credentials
under the owner's control. Use the [merge train](docs/merge-train.md) when a
project needs hosted isolation.

### Publish the tested candidate

```sh
agent-kit integrate publish RUN_ID --dry-run
agent-kit integrate publish RUN_ID --request DELIVERABLE
agent-kit integrate publish RUN_ID --approval DELIVERABLE/q-N --apply
```

Request on an active Work Board deliverable. Answers route to the Paseo caller
or, from an ordinary shell, to the deliverable's assigned agent. The request
records the repository, base ref and SHA, run ID, ordered PR heads, tested
candidate SHA and plan digests. The project owner chooses **Approve** on that
question in Work Board. Use the returned `DELIVERABLE/q-N` reference on apply
or pass it to the dry run to check the approval. A dry run performs read-only
checks and leaves the board and remote refs untouched.

Apply rebuilds the ordered merges, checks the gate receipt and current plan,
and verifies that the live base, PR heads and reviews still match. It advances
the base once to the tested descendant with an exact lease on the old base SHA.
Reviews and PR heads can change between the final check and the push. The lease
protects the base, and the push remains pinned to the reviewed commits.

If GitHub rejects the update, check the branch rules or use the merge train.
The helper stops after the rejected push. It performs no force retry or
per-PR merge fallback.

## Deploy an approved SHA

Declare a target in the project's canonical, owner-managed overlay. A registered
private overlay takes precedence. A bare repository requires a verified
authoritative worktree, such as the registered checkout. The ref must be a full
GitHub branch or tag ref. The command uses an argument array and runs directly
from a clean, detached checkout at the approved commit.

```toml
[deploy.targets.production]
ref = "refs/heads/main"
argv = ["./ops/deploy"]
```

```sh
agent-kit deploy production --sha FULL_SHA --dry-run
agent-kit deploy production --sha FULL_SHA --request DELIVERABLE
agent-kit deploy production --sha FULL_SHA --approval DELIVERABLE/q-N --apply
```

The dry run prints the effective command, target, SHA and approval status.
The request uses the same owner confirmation flow as publication. Apply
requires the live ref, target, SHA and command plan to match the approval
exactly. The command runs in the operator's environment and can write to its
temporary checkout. Apply is unavailable inside a project gate. Keep
credentials outside agent-writable paths and out of overlay arguments.
The kit leaves credential management to the operator.

### Approval and recovery

Both helpers require the guarded Work Board answer and its matching receipt
for the exact typed request. Ordinary CLI answers, `--by` labels and chat
messages cannot grant this approval. This is a local release-level guard
against accidental actions. Anyone with the same OS user access can reproduce
the guarded input or edit local state. A separate owner-account boundary is
future work after 1.0.

Apply consumes the approval and records a started attempt in one Work Board
transaction before pushing or running the deploy command. The attempt shows
the recorded outcome and exit status under that question. An interrupted or
uncertain attempt keeps the approval consumed. For publication, check the live
base ref. For deploy, check the target system for effects from the interrupted
command. In the original clone, use `agent-kit board show DELIVERABLE --json`
to find the question's `approval_attempt.receipt_id`. Record what you observed
on that exact attempt.

```sh
agent-kit board reconcile-action DELIVERABLE q-N --attempt RECEIPT_ID \
  --outcome no-effect --note "Verified the target and observed no change"
```

Choose `completed`, `no-effect` or `partial-effect` based on what you observed.
Reconciliation requires the target execution lock. Generic question closure
has no effect on recovery. Once reconciliation is recorded, request and obtain
a fresh guarded owner approval. An earlier approval remains unusable even if
it was still unspent. Other local clones using the same private Work Board
state enforce the outstanding reconciliation for that GitHub repository and
target. The helpers never replay an attempt automatically.

## Verification

Run the fast default from the kit source checkout. Use the full Python suite
for changes to shared infrastructure or before release. The release gate
continues to discover every Python test module.

```sh
agent-kit heavy unit-test -- python3 tests/run.py
agent-kit heavy unit-test -- python3 tests/run.py --full -v
agent-kit heavy unit-test -- python3 tests/run.py --affected origin/main
agent-kit heavy unit-test -- sh tests/test-pr-watch.sh
```

`--affected BASE` checks the current tree against the Git base, including
staged, unstaged and unignored new files. It selects directly changed tests
and tests for explicitly mapped paths. Unmapped paths, shared changes and
deleted tests trigger full discovery. Add `--list` to see the selected modules.

The CLI docs checker validates command and flag names, leaving required positional arguments to the CLI parser.

Tests build tagged release fixtures and scratch clones in a private temporary
directory outside repositories. They check shared drift/idempotence, private
cleanliness/exclusions, plain worktrees and Husky chaining, release tampering,
conflict preservation, checkpoint safety and one-shot background notification.
Live no-tools instruction discovery probes are recorded in `docs/probes.md`.

When changing the release gate, run `python3 tests/run.py --full -q`
on Python 3.11, 3.12, 3.13 and 3.14. The fixture CLI and
gate worker use the unittest interpreter. On hosts with a scheduler, run each
check through `agent-kit heavy unit-test --`.

### Durable evidence (0.4.0)

Worktrees are disposable after merge. Commit durable reports or write logs,
receipts, proof JSON and lasting design scratch outside worktrees from the start:

```toml
evidence_dir = "${HOME}/agent-evidence"
auto_evacuate = false
never_evacuate = ["private/**"]
```

`evidence_dir` accepts an absolute path, `~/...`, or `${VAR}` expansion.
Unset variables are configuration errors. The resolved directory must be outside
all registered worktrees, including the main checkout. `never_evacuate` uses the
same repository-relative glob syntax as `preserve`.

```sh
agent-kit evidence path deliverable --run run-id --create
agent-kit worktrees evacuate /path/to/worktree --reason "retain run evidence" --dry-run
```

The evidence command prints `<evidence_dir>/<deliverable>/<run-id>/`; omitted run
IDs use UTC timestamps. With `--create`, the evidence root and every traversed
directory below it are set to mode 0700, including existing directories; parents
of the evidence root are not chmodded. Files agents write themselves should use
`umask 077`. Reference paths in PRs
and reports. Evacuation moves only non-disposable ignored data, including
`preserve` matches, retaining relative paths under
`_evacuated/<repo>/<branch-or-detached>-<UTC timestamp>/`. It does not archive.
Evacuated directories are set to 0700 and regular files to 0600, including
`MANIFEST.sha256`; symlinks are untouched and never followed.
`MANIFEST.sha256` contains hash, byte size and a JSON-quoted relative path per
file; verification compares content hashes and sizes, independent of modes.
Link hashes cover the link target text, never its referent. Same-device
moves use rename; cross-device copies require size plus 10% free space and are
hash-verified before source deletion. Secret-like paths (`.env`, `.env.*`,
`*.pem`, `*.key`, `*.p12`, `id_rsa*`, `id_dsa*`, `id_ecdsa*`, `id_ed25519*`, `*credentials*`, `*secret*`) and
`never_evacuate` matches refuse the whole evacuation and remain blocking.
Agents, processes, locks and uncertain discovery also block evacuation.

Use `worktrees archive --abandoned --evacuate` to archive a reviewed worktree
and retain its ignored data in one command. Existing `auto_evacuate` settings
are accepted for compatibility. Evacuation now requires an explicit command.

Never write caches or virtualenvs into the evidence
directory; leave `UV_CACHE_DIR` at its shared default. Evacuation leaves disposable
ignored trees in the worktree for archive deletion and records them under
`# discarded: reproducible environment` in the manifest, with byte sizes and the
nearest lockfile path and HEAD when available. Dry-run output includes discarded
bytes alongside moved bytes; a blocked dry run can estimate but cannot move data.

`.env.example`, `.env.sample` and `.env.template` are non-secret templates;
other `.env` and `.env.*` paths remain refused. Overlay `never_evacuate` still wins.

Built-in secret patterns match only regular file basenames, not directory
or symlink names. Symlinks move as links and are never followed. Overlay `never_evacuate` still applies to full relative paths and directories.

### PR size budgets (0.5.0)

Opt in by adding `[pr_size]` to the overlay (see the commented template).
`target = 400` is the soft goal. Above `split_above = 1000`, the Lead splits
the PR or records a concrete reason directly under `## Size` before requesting
review. The reviewer defers full review until the split or a valid reason.
Both thresholds count committed additions plus deletions. Keep mechanical
changes in their own PRs and identify them in `## Size` if they reach `split`.

Run `agent-kit pr-size` before opening or updating a PR. `--base REF` overrides
`--pr N`'s `origin/<baseRefName>`, then overlay `base`, then `origin/HEAD`.
With `--pr`, the CLI reads the PR body and compares the exact GitHub head commit.
The commit must be available locally. PR checks read attributes from its tree.
The CLI fetches no refs and prints no body text.
`--json` reports counts, exclusions by reason, file counts and the five largest
counted files. Status is `ok` at or below target, `large` through split_above,
`split` above it, or `exempt` for a configured head or base match. For `split`,
`size_justification` is `present` or `missing` with `--pr`, and `unknown`
without it. Other statuses report `not_required`. The CLI checks for reason
text and the reviewer judges it. Exit is warn-only (0). With `--strict`, every
`split` returns 1, even with a reason. Errors return 2.
Without the table the command uses defaults for reporting. Size rules are
added to project instructions only on opt-in.

`exclude` accepts repository-relative globs. Built-in exclusions always cover common
lockfiles, `**/__snapshots__/**`, `*.snap`, `*.min.js`, `*.min.css`, and paths
marked `linguist-generated` in `.gitattributes`. Binaries count zero.
`exempt_branches = ["release/*", "sync/*", "integration/*"]` exempts those branches.
Thresholds must be nonnegative integers and split_above must be at least target.

`separate = ["docs/**", "openspec/changes/**"]` reports a subtotal of counted
changes matching any of these globs (overlaps count once). These lines remain in
the total; excluded and binary files do not enter the subtotal. JSON exposes
`separate` with `patterns`, `lines`, and `files`; human output adds one subtotal line.

`exempt_bases` matches base branch names as an alternative to `exempt_branches`.
With `--pr`, exemptions use the PR's base and head names, even with a `--base`
comparison override. Locally the resolved base loses its `origin/` prefix.
For example, project-a can use `exempt_branches = ["staging", "project/*",
"feature/*-sync-*"]` and `exempt_bases = ["main"]`. Stars span hyphenated branch
names. Translation paths are configured per project; `messages/**` counts by default.


### Codex review evidence

The watcher reads formal reviews, inline review comments, and conversation
comments from `chatgpt-codex-connector[bot]`. Formal reviews use GitHub's full
`commit_id`, and inline findings use `original_commit_id` when available.
Conversation comments require a marker for the full watched SHA. Unstructured
receipts, timestamps, and prose cannot establish a verdict.

```html
<!-- codex-review-state:v1 {"code_review":{"commit_sha":"<full SHA>","status":"completed","has_any_findings":false,"has_unresolved_findings":false}} -->
```

The most recently updated applicable marker supplies the state. A marker on a
formal review must agree with the review's GitHub commit. Only `code_review`
is read. With `status: "completed"`, two JSON `false` flags mean no findings.
A JSON `true` for either flag establishes findings, except for the contradictory
combination of `has_any_findings: false` and `has_unresolved_findings: true`.
Missing, null, mistyped, or contradictory flags leave the verdict unknown
when there is no explicit positive finding. Exact-head inline findings and a
formal `CHANGES_REQUESTED` decision also establish findings. A formal
`APPROVED` decision can establish a clean review when no exact-head marker or
findings apply. `COMMENTED` alone supplies activity without a verdict.
Pending and dismissed formal reviews are excluded. Explicit revocation or a
terminal marker status of `failed`, `error`, `cancelled`, `canceled`, or
`skipped` carries that status. Other statuses still require completion.

### Optional PR review requests and carry-over

Run `agent-kit pr-watch` from the enrolled repository. Shared and private project
overlays can opt in with these independently optional keys (unknown keys and
invalid values are rejected):

```toml
[pr_watch]
codex_request = "on-demand" # default "off"
review_carryover_verifier = ["node", "--import", "tsx", "scripts/agent-work-routing/delivery.ts", "verify-refresh-carryover"]
```

Without these keys the watcher only reads check and review evidence.
The verifier argv runs without a shell, in the repository root, with
`--repository OWNER/REPO --pr N --head CURRENT_FULL_SHA --reviewed-source ORIGINAL_FULL_SHA`.
It runs only when the current head lacks a completed review and a previous head
has one; the most recently reviewed full SHA is the source. It must return
exit 0 and exactly one JSON object with `version: 1`, `eligible: true`,
`carried_from` equal to the source SHA, `original_review_provenance` containing
that same `reviewedHeadSha`, and `reason: null`. Exit 2 means verified ineligible;
exit 1 means invalid, unavailable or refused. Either exit, invalid evidence,
a missing executable or a 120-second timeout falls back to ordinary exact-head
review evidence and records the reason. Accepted carry-over reports the original
SHA and provenance, never a synthetic current-head review PASS or an exhaustive
protected-path guarantee. Current P1 findings, unresolved threads, revocations
and newer negative review state still block; unavailable blocker data declines
carry-over.

On-demand mode posts `@codex review` for an open, non-draft PR with no Codex review
and no earlier pr-watch request. It requests another review only after the PR's
own changes differ from its most recently reviewed head. Git fetches the PR head
and base into per-invocation `refs/agent-kit/pr-watch/N/<id>/` refs through an
existing remote, without applying its refmap or writing FETCH_HEAD. These refs
are deleted after success or failure; other refs and the working tree stay
unchanged. Per-file hashes of complete merge-base-to-head diffs compare own
changes, preserving every byte of added/deleted lines, including whitespace
inside code and strings. Hunk coordinates and blob IDs are excluded; paths,
modes and binary payloads are retained. Merge remerge-diffs detect changed
conflict resolutions. Clean base refreshes
and carry-over-eligible heads do not request reviews. Failed fetches, unavailable
old commits or unsupported comparisons report `codex request undetermined` and
do not post. Policy gh calls time out after 30 seconds, local git calls after
30 seconds and fetches after 120 seconds. Timeouts report an undetermined
request and release the request lock. Unavailable or malformed local config
discovery leaves remote-only legacy watching available; unrelated machine and
overlay settings are not validated by the watcher.

Each request has a hidden `pr-watch-codex-request:v1 {"head":"<sha>"}` marker.
A per-repository/PR host lock and a fresh marker read prevent duplicate posts
across watcher restarts and concurrent watchers **on the same host**. GitHub has
no atomic create-if-absent comment API, so separate hosts must coordinate
externally. Posts record repository, PR, head and reason in stderr and the report.
Use `--no-post` to suppress requests in tests and smoke runs; combine it with
`--dry-run` to print the report without delivering a notification.

### Specification contracts and hygiene

For Change- and Project-sized work, plans name acceptance scenarios with stable
IDs and each slice lists the scenarios it covers. With `[spec]`, implementers
name those IDs in the PR body and reviewers check the named scenarios. Patch
work is exempt from scenario requirements. Task lists contain only
implementation and verification work; commit, push, CI, deploy and publish are
delivery actions rather than tasks.

Projects can opt in with `[spec]` by naming their spec tool and change paths:

```toml
[spec]
tool = "openspec"
changes_dir = "openspec/changes"
archive_dir = "openspec/changes/archive"
tasks_file = "tasks.md"
```

Opted-in project guidance directs Change and Project work to that tool and
requires archiving as part of the PR that completes the change. Run
`agent-kit spec-hygiene [--json] [--ref REF]` to summarize task completion,
delivery-only tasks, last committed dates, and complete changes that remain
unarchived. The default reads the working tree; `--ref` reads committed content
without fetching refs. Archived changes are excluded. Without `[spec]`, default
OpenSpec paths are used and the command prints a note.

The command discovers shared, private and linked-worktree overlays through the
same registry discovery as other tools. Markdown tasks support `-`, `*`, `+`,
`1.` and `1)` list markers with `[ ]` or `[x]` checkboxes (case-insensitive).
Fenced code examples are ignored. Malformed or unsupported checkbox rows fail
with a file and line error instead of reporting completion.

Delivery detection matches only a leading action phrase, case-insensitively.
Defaults are open/create PR or pull request (with optional "a" or "the"), merge,
deploy, release, tag, push branch (or push the branch), run CI, wait for CI, and
request review. Override the list with `[spec] delivery_actions`, for example
`delivery_actions = ["Create pull request", "Run CI", "Publish artifact"]`;
an empty list disables delivery classification. Implementation text such as
"Implement deploy retries" is not a delivery action.

JSON exposes `last_committed`; human output labels the oldest complete changes
as "last committed". This is the last commit date for the change directory,
even when tasks have local edits; untracked directories have no committed date.
It does not measure the age of working-tree edits.
