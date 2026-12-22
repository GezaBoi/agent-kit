# Unreleased

- Pin Work Board server Decisions to the displayed question and its attachments, and record a bound receipt before advancing the source cursor.
- Preserve uncertain deliveries through interrupts and daemon changes. Review and resubmit outstanding Decisions from older relay versions.
- Withhold contact-bearing Work Board records and drafts from mirrors and requester inboxes.
- Keep withheld history private through account erasure, and recover ordered Decisions after temporary fetch failures.
- Keep erased Work Board fields withheld across mirror uploads. Advance past a second Decision when the first has a verified non-delivery receipt, and record the block on the local item.
- Let the owner run `agent-kit board server cleanup` to redact erased fields from local Work Board history after checking the current export and reconciling affected delivery receipts.
- Match erased labels with literal punctuation and preserve routing IDs and unrelated receipts during owner cleanup.
- Resolve owner cleanup against stored schema positions, and match punctuation-only erased labels and logical line breaks consistently.
- Require local approval for reserved actions, and send integration gate completion after candidate cleanup.

# 0.9.26

- Route Work Board server Decisions to the asking agent with verified authority and source consent, and return advisory Input privately to the requester.
- Show active workers, recorded prerequisites and the next milestone on Work Board goals. Group completed goals for owner review and let owners close or reopen them from Work Board.
- Keep owner attention consistent across Queue, Goals and workspace badges. Show when a recorded Next action is stale, refers to a shipped release or awaits an answer already recorded.
- Walk through one Work Board item per turn with `/o` from chat or the Work Board button. The filed question appears inline in the orchestrator’s chat and stays answerable after the turn ends.

# 0.9.25

- Publish owner-routed Work Board questions in the assigned agent’s timeline and keep answers and delivery receipts in conversation history.
- Select Work Board answers before sending, keep Queue drafts while navigating, and show saved answers with their delivery receipts.
- Make Work Board question text selectable on desktop and phone, and let owners open or copy bare URLs, Markdown web links, and design previews from question cards.
- Keep Work Board workspace badges and goal counts in sync for owner requests, including requests from claimed work.

# 0.9.24

- Honor current owner claims, flag missing local owners in the Work Board, and send each orphan reminder once to a different orchestrator in the same repository. Send automated reminders without inheriting the caller’s Paseo identity.
- Retry a transient file-creation error when concurrent friction writers initialize the directory index or project history.
- Keep the original start date and replace the check-in when renewing a Work Board wait or blocker.
- Keep healthy projects visible on the global Work Board and identify unreadable project boards.
- Hide empty owner-attention counts, remove repeated text in Queue Later, and show scheduled dates with a time only when one was entered.
- Let Work Board reads wait longer and retry quietly under load, and keep action failures tied to the action that failed.

# 0.9.23

- Fix Work Board plugin startup and reload on machines without a plugin-local `node_modules` directory.
- File owner decisions on Work Board and end the turn. Allow a blocking chat question only in an owner-started turn after filing the Board question.
- Show answerable Work Board questions in the chats of agents assigned to the work on Paseo 0.22 and later.

# 0.9.22

- Link a local Work Board to a server with per-project opt-in, scoped machine tokens, automatic snapshot updates through Paseo, and a manual CLI fallback.
- Answer mirrored questions from the server with local race protection and durable delivery through Paseo 0.21.6 or later.
- Record optional actor, recorder and source provenance on answers relayed from the Work Board server.
- Publish declared raster and HTML mock-ups with linked Work Boards and relay comments and pins through the existing answer delivery path.
- Keep resumable Paseo agents assigned on Work Board when their status is closed.

# 0.9.21

- Give Work Board waits typed reasons, fallback check-ins and dependency wake-ups. Surface overdue outside check-ins as owner to-dos and show deliverables that need an owner.
- Route a new Work Board question directly to the owner with `board ask --with-owner`.
- Keep manual sync writes in the requested Git checkout, including temporary and Paseo-linked worktrees. Keep doctor read-only when launched from a vendored kit.

# 0.9.20

- Add the Work Board server with verified sign-in and board import and export.

- Match Work Board owner waits against configured aliases, mark superseded deliverables as complete, and show answered owner waits as agent follow-up until resolved or their linked PR merges.
- Give the release unittest suite and each candidate check 75 minutes by default, with a bounded override and separate reporting for runtime and scheduler wait.

# 0.9.19

- Show Paseo compatibility notices and registered project kit versions in the CLI and Work Board.
- Check documented CLI examples in the test gate.
- Gate an ordered batch of reviewed GitHub PRs on one pinned integration candidate.
- Publish a tested integration candidate or run a declared deployment with one exact Work Board owner approval.

# 0.9.18

- Reserve Work Board identity, origin, lease, preview, extension and message fields while keeping existing boards compatible.
- Merge parallel release notes during preparation and flag branches that need the latest release merged in.
- Archive a linked worktree with a missing Git link using a recovery ref, while preserving other worktree registrations.
- Refresh the Work Board reminder worker after sync or release and stop isolated workers when smoke checks finish.
- Keep each owner question’s review status as the linked wait moves between open questions.
- Route guided-setup consent through one Work Board question, with chat linking to the card and `/o` skipping duplicate prompts for those cards.

# 0.9.17

- Start plain Work Board owner to-dos with the orchestrator, schedule them for Later, or mark them done from Queue and Waiting on you.
- Open Work Board design reviews in the current workspace when Paseo supplies its context on desktop. Global Queue uses the saved design workspace, and Paseo’s in-app browser tabs are unavailable on phone.

# 0.9.16

- Check installed role profiles weekly for same-family model upgrades, with price approval on Work Board and backup and rollback for eligible updates.
- Refresh shipped model routing, pricing and context limits, and report available models that need table or default updates.

- Define the Work Board file and CLI JSON contract in one schema, with generated plugin types and structured owner and answer attribution on reads.
- Load universal project rules and one assigned role skill in Claude Code and Codex. Existing shared and private projects get role routing on sync.
- Keep kit release sync results and shared-mode adoption reminders in the release operator's summary without waking project agents.
- Use explicit Lead reports for blockers, owner questions, scope changes, and completion. Keep routine progress on Work Board and use fleet-watch for stalls and errors.
- Keep a linked worktree out of cleanup reports until a UTC date or a Work Board question is answered or closed with `agent-kit worktrees keep-until`.
- Hide verified kit-generated and vendored changes from worktree cleanup reviews while retaining archive safety checks.
- Keep internal runner environment markers out of commands executed by `run-quiet`.
- Isolate the Python suite from the machine registry and fail the suite on attempted access.
- Preview stale entries with `agent-kit registry prune` and back up the registry before applying removals.
- Register the durable main checkout when syncing from a temporary or Paseo-managed worktree, and report missing checkouts or shared overlays in doctor.
- Return structured JSON and a nonzero exit status when a repository cannot be classified.
- Warn in doctor and kit-managed worktree setup when configured Git hooks are missing or none are executable.
- Send aging-question digests after three days by default and honor explicitly configured intervals.
- Update Dev Insights' locked `ws` and `terser` dependencies to address npm advisories.
- Add a one-shot exact-head PR watch for idle GitHub Actions workflows across all repository branches.
- Report cancelled checks separately from failed checks and recognize passing required push workflows when verifying optional review cancellations.
- Accept positional Work Board text before or after options, standardize text flags with aliases, and clarify asker attribution.
- Trim surrounding whitespace in Work Board question references and require explicit text for ambiguous standalone outside replies.
- Show the changed action, wait, question, or goal step in Work Board confirmations.
- Add compact Work Board list, ask, and stale reports with `--brief`, and omit empty stale JSON results.
- Keep parked goals out of active and stale goal reports.
- Require a recorded owner dependency before lint flags a parked goal, and suppress duplicate owner to-do suggestions for existing questions.
- Discard empty implicit goal shells after reattaching their last deliverable.
- Explain how to create a missing Work Board deliverable.
- List allowed targets for an invalid friction state transition.
- Share schema-defined records across Work Board list and show, including deliverables nested in goal list results.
- Read validated checkpoints, append to list fields, and update selected fields atomically.

# 0.9.15

- Add a Work Board button that opens the project orchestrator chat without sending a message.
- Project independent owner waits and record optional question blockers. Reserve global question IDs, asker and recipient identity, and origin host in the Board 1.0 data contract.
- Add question notes, reasoned withdrawals, duplicate warnings, and atomic bundled answers.
- Show outside waits in Work Board and the CLI, queue local check-ins for their assigned agents, and send configurable quiet-hours digests for aging unanswered questions.
- Add `agent-kit release prepare TAG --branch BRANCH` to merge approved branches into a local candidate and run the complete combined gate. Keep a bounded private log and report failing unittest names. Run the gate on committed inputs so local overlays stay out of the test tree.
- Add `agent-kit release abort TAG` to back up an unpublished recovery record, restore the authorized release edits, and return local main to live origin/main before a release commit exists.
- Scheduled worktree cleanup applies repository modes and archives eligible worktrees with recovery refs. Archive verifies the actual origin default branch, published commits, workspace identity, agents, terminals, and processes. Review previews include affected agents, and explicit archive can evacuate ignored data with a manifest.
- Paseo agent archive recognizes closed descendants and can proceed when all descendants are closed.
- Use the stable agent-kit link for managed Impeccable hooks and discover Python from a portable entry point. Document macOS and Linux prerequisites and add an isolated setup smoke matrix.
- Preview moving routed topic sheets into `docs/rules`, with optional renames or an explicit option to retain their directory. Preserve byte ceilings and rebase supported Markdown links, images, and guide anchors. Block moves on Git-ignored destinations, unresolved path names in Git-visible text, or inbound paths that change after review. Approved moves leave the Git index untouched.
- Exclude shared managed blocks and private root overrides verified against their local sync receipts from project instruction checks. Check tracked, unverified, and modified overrides as project text.
- Run declared project gates with `agent-kit gate` and provide fast and full agent-kit test suites.
- Show report-only scheduler headroom and trial reports on supporting hosts, and let individual gate steps opt into sharing results.

# 0.9.14

- Keep global Work Board Queue cards actionable when linked worktrees are registered as separate Paseo projects. Route through the unique project rooted at the main Git checkout and verify recipients against that repository across its worktrees.
- Submit Work Board answers with Cmd+Enter (macOS) or Ctrl+Enter (Windows/Linux), matching the primary action. Plain Enter still inserts a newline, and the shortcut is ignored while an input method is composing.

# 0.9.13

- Release runs its full unittest gate through the configured heavy scheduler. The 30-minute timeout now starts when the suite starts, not while it waits in the queue. A timed-out suite's process group is terminated. Cancelling a release, whether queued or running, either withdraws its scheduler request or waits until the admitted gate worker has finished cleanup before the release journal is released.
- Make Work Board Queue scannable with project-first cards, matching attention counts, project filters, and a wide queue index while preserving one-tap answers and keyboard shortcuts.
- Keep cached owner waits visible and read-only when the host is offline. Recover live Queue requests after transient read and subscription failures.
- Add optional Board question headlines and choice annotations, and close replaced questions with `board ask --supersedes`. Route conflicting owner questions to the assigned agent for confirmation, with a visible queue fallback when the agent is unavailable or the check times out.
- Record off-list owner decisions with `board answer --other` and show them as Other in Work Board history.

# 0.9.12

- Usage reports and context audits: count each Claude Code, Codex and OpenCode call once by its immutable identity across replays and rollout formats, reconcile cached Codex usage per call, price usage with component-aware rates that report gaps instead of guessing, attribute tool output and context carry to the right calls, align weekly report windows, and read transcripts with bounded memory without exposing private content.
- Work Board queues owner answers behind the agent's current turn instead of steering it mid-turn, rechecks the recipient immediately before delivery and marks uncertain deliveries unconfirmed, and retries transient connection drops with backoff and refetches on reconnect instead of showing a sticky error.

# 0.9.11

- Work Board renders Markdown file links in questions, deliverables, goals and history as tappable links that open a read-only in-board viewer for text and images (PNG, JPEG, WebP), limited to the item's own repository and configured per-repository roots; secret stores and Git internals stay blocked.
- Agents are notified of PR, CI and board changes instead of polling: pr-watch events are delivered to the subscribing agent (queued, not steering), and `agent-kit board check stale --polling` flags agents that still poll.
- Add platform-aware Impeccable enrollment, design review, and adaptation for native apps. The design check scans web changes in mixed diffs and flags native changes for manual audit. Native Board approvals use simulator or device screenshots, with optional Expo web approximations.
- Add tailnet-only, read-only preview leases, Work Board design links that verify the shared page and sample its assets, and a client command and standalone script for Impeccable Live over SSH.
- Count each Claude Code message and request once using its most complete usage snapshot in usage reports and context audits, including when a partial snapshot is replayed.
- Match Codex context audits to Paseo session metadata using the session ID from the transcript or its filename.

# 0.9.10

- Orchestrator rule: every owner decision is filed as a board question before it is raised in chat, so the Work Board queue shows it.
- Count each Claude Code assistant message and request once in context audits, using its final usage across content blocks. Repeated Codex usage records for the same response also count once. Call counts, costs, tool-output carry, and sample eligibility use the deduplicated calls.

# 0.9.9

- Add an opt-in merge train with pinned, isolated checks, exact-head approval, guarded publication, and operator guidance.
- Allow shared-mode upgrades from fresh Git worktrees by verifying existing generated files against the committed overlay and vendored release. Doctor recognizes matching shared worktrees before their first sync.
- Fix context audit cost and cache attribution for sessions that switch models. Both reports show pricing gaps and retain totals for priced calls when model rates are missing.

# 0.9.8

- Add opt-in instruction management for recurring project guidance, with role-specific proposal responsibilities, focused instruction sheets, provenance and owner review before changes are applied.
- Show projected goal states and group same-title implicit goals by repository in the CLI and Work Board. Queue summaries use the same goal states.
- Link goal steps to deliverables and reflect their completion or reopening automatically. Goals finish when all recorded work is complete, with explicit owner closure retaining precedence.
- Extend the read-only Work Board stale check with exact owner activity, locally verified merge and release follow-ups, and goal step completion mismatches. Add `board check --stale [--idle-hours N] [--all]` and warn before archiving agents with open deliverables.
- Add owner opt-in for Impeccable design review, shared or private product and design context, and explicit Work Board approval of live web mockups. Reviewers can run `agent-kit design check --base REF` over the review diff when provider hooks are unverified.

# 0.9.7

- Add agent-assisted setup from a public repository URL pasted into a Paseo agent chat, with local daemon preflight, one-question-at-a-time owner choices, per-step previews and approvals, and backups for machine-setting changes.
- Generate owner- and project-specific agent rules and role skills for Claude Code, Codex, or both, including provider-aware setup and routing overrides while preserving unrecognized local profiles.
- Add staged Main Orchestrator setup with a private control workspace and explicit approval to adopt an eligible top-level session or transfer the role to a new top-level session.
- Offer optional efficiency setup for Dev Insights, macOS quota collection, and a weekly Paseo usage schedule; the `agent-kit usage` command is available without installing those options.
- Require Leads to record dependencies before waiting and Orchestrators to verify that open dependencies have active owners when a Lead finishes.
- Open Work Board to Queue, with one owner question or wait at a time across projects. Answer with numbered choices or allowed free text, schedule items for Later, and see answer delivery and shipment alongside daily totals.
- Answer pending Claude AskUserQuestion and synchronous Codex request_user_input forms from Queue. Open chat for approvals and questions that need provider-specific controls.

# 0.9.6

- Schedule owner waits and questions with `board waiting` or `board ask --not-before`. Work Board shows them in a collapsed Later section until activation, when they enter the usual owner queues and reminder timing begins. Board lint flags distant activations and scheduled work on done deliverables.
- Match the Work Board’s sidebar waiting count to each workspace’s Git repository so linked worktrees show the same count as the main checkout.
- Release rollout skips shared repositories for owner-managed adoption, resolves legacy registry checkout paths through Git's primary worktree, and keeps registration roots stable across linked-worktree materialization.
- Use the configured board owner as the default viewer for owner waits and use neutral wording in Work Board claim and resume messages.

# 0.9.5

- Add **Walk me through open items** to project goals and deliverables in Work Board. It sends `/o` to the project orchestrator and opens the chat. Paseo queues the prompt if the orchestrator is busy.
- Show a **Waiting on you** count on Paseo sidebar workspace rows when the project has questions routed to the owner or standalone waits addressed to the board viewer.
- Add `agent-kit release` to preview and approve ordered fast-forwards, test and atomically publish a version, and update registered repositories with managed-file checks and doctor. Plugin releases require candidate-bound visual smoke evidence or an explicit override. Interrupted releases can resume from verified local progress.
- Reconcile exact-head Codex reviews and conversation markers with explicit findings flags, identify missing evidence when the review window expires, and follow replacement CI runs when GitHub cancels superseded runs.
- Add read-only `agent-kit board lint [--json] [--all]` with repair commands for inconsistent goal links, stalled owner waits, old questions and goals without work. Link waits to an item question with `board waiting --question q-N` or a repository PR with `--pr N`. Stale-check JSON points to lint.
- For opted-in PR size budgets, require a Lead's `## Size` reason before full review of an over-budget PR. `agent-kit pr-size --pr N` measures the exact GitHub head commit and checks for reason text without printing the body. Strict mode still fails at `split`.
- Work board questions now support acknowledgment and explicit owner routing. List and show JSON expose question state and triage timestamps. Owner queues and `/o` include questions routed to the owner alongside independent owner to-dos.
- Delivery rules avoid duplicate notification forwards while retaining meaningful reports and Paseo callbacks. Blocked heartbeat runs emit one stable final blocker line for fleet-watch.

# 0.9.4

- Add optional `[agents_md] guide_header` for compact mode. Its text goes at the top of `.agent-kit-guide.md`, right after the generated marker, for projects whose documentation validators require header lines such as a lifecycle marker.

# 0.9.3

- Add `agent-kit setup` for first-time onboarding. Preview changes with `--dry-run` or `--json`, then use the wizard to approve machine setup, install the Work Board, link the `/o` owner walk-through and the new `/tour` skill, and optionally pin, check and launch a first project. Agent-kit commands on a machine without setup print a one-line hint.
- The project orchestrator starts the tour on first launch, taking the owner through the Work Board and their first goal one question at a time. `/tour` replays it.
- Add the `/o` owner walk-through skill: the orchestrator checks the board against live state, fixes stale entries, then asks about each item needing the owner one question at a time, records decisions and owner to-dos on the board.
- Add opt-in `[agents_md] mode = "compact"` for shared and private sync. The short instruction block keeps the essentials and links to a guide with full rules, role skills, and any safety prelude too long to inline. Doctor validates the guide and its targets.
- `board goal reopen` also clears a goal's parked state.
- Orchestrator rule: goals waiting on the owner stay open with a `board ask` on a deliverable; park only work deliberately on hold.
- Add a stable `agent-kit` PATH link that selects the current repository's
  private pin or shared vendored copy. Generated rules, skills and kickoffs use
  the stable command for the kit tools. Guided setup previews link placement and
  asks before creating the link.
- Rule: reports reference files as `file://` markdown links with full absolute paths, so they are clickable in Paseo.
- Suggest nearby commands on CLI typos and show the correct `--text` form
  when a board answer is supplied positionally.

# 0.9.2

- The Board composer pill and `/board` open the work board beside the agent chat when splits are available. Orchestrators see their project’s goals and can open goal details in the pane. Leads and workers see their scoped deliverable. The plugin requires Paseo 0.20.0 or later.
- The Board pill appears on orchestrator chats while counts load, including when a project has no deliverables.
- The cross-project board batches repository identity checks across Paseo workspaces.

# 0.9.1

- The Work board sidebar folds parked goals into an expandable footer per project. Empty parked implicit goals are hidden from the sidebar and skipped by `board check stale`. They remain in `board goal list` and saved board state.
- The Work board opens the cross-project goals overview from the sidebar and the current project's goals from the Command Center and `/board`. The goals overview links to All deliverables.

# 0.9.0

- Work board goals: durable goals in plain words with remaining steps (optional phase labels) that pause instead of closing when the last deliverable ends; only an explicit owner decision closes a goal. Legacy boards migrate in place to v2 on first goal read or write (each item becomes an implicit goal); v0.8 kits cannot read v2 boards.
- `board check stale` (JSON): open goals without movement for two days and paused goals with steps; orchestrator restarts or parks at day two, escalates to the owner at day five.
- Orchestrator rule and kickoff: the board is the orchestrator's memory; read goals at session start and after every compaction; create a goal with remaining steps for every multi-step request.
- Work board sidebar: cross-project goals-only overview with a per-ask "Waiting on you" queue, project pointers and goal detail (steps, deliverables, existing question and claim actions). No work-in-progress cap.

# 0.8.4

- Model routing rule: provider refusal fallback. Dispatch to the configured profile even for security-adjacent work; only on a safety/cyber-risk refusal re-dispatch once to the fallback provider (`fallback=refusal` label) and record friction.

# 0.8.3

- Machine setup writes `env.CLAUDE_CODE_AUTO_COMPACT_WINDOW` for current Claude Code versions and retains `autoCompactWindow` for older versions.

# 0.8.2

- Work board question threads: `board ask --follow-up q-N` links and closes the parent, `board resolve q-N --note` records the outcome, delivered answers end with board reply instructions, open-only question counts, and a two-hour "waiting for agent" warning. Rules: a board answer gets a board reply.

# 0.8.1

- Work board: the Board pill and `/board` work for Main Orchestrator chats (`role=main-orchestrator`) and show for orchestrator and Lead chats before a project has board items; worker access requires an existing parent deliverable.
- Work board: answers and claims are attributed to the overlay `[orchestrator] owner`, then `machine.toml` `[work_board] owner_name`, then "Owner" (was a fixed name).

# 0.8.0

- Add `agent-kit board`: a machine-local work board (state outside worktrees, keyed by repository) that Orchestrators and Leads maintain: deliverables, checklist, next step, blockers, owner questions (`board ask`), claims, design links. Project, owner agent, role and deliverable are filled in automatically.
- Add the Work board Paseo plugin (`plugins/work-board`): cross-project overview with owner questions first, project board, role-aware agent panel, Board composer pill, Command Center item and `/board`, Open chat, Mockups row. Answers, "I'll take this" and "Done, resume" are delivered to the owning agent with an orchestrator notice; sending is off unless `[work_board] send = true` in machine.toml (read per request, no restart).
- Rules: when Orchestrators and Leads update the board; workers only check their own items.

# 0.7.0

- Add `agent-kit machine-setup`: discovers Paseo providers, proposes role profiles (presets `auto`, `claude`, `codex`, `mixed`) plus compaction and tool-output limits sized to the Orchestrator/Lead model window. Dry-run by default; `--apply --expect-plan ID` applies an approved plan with backups; `--rollback STAMP` restores; `--json` for agents.
- Add `[orchestrator] audience = "non-technical"` and `owner`: a profile-free kickoff that talks to the owner in plain words, runs machine setup with one approval, and routes kit problems to the owner. Add `docs/onboarding.md` for fresh-start onboarding.

# 0.6.13

- Add `friction amend` for audited episode estimate corrections and prompt for missing minutes when a new episode merges into a record.

# 0.6.12

- `sync`: skip Git-prunable worktrees when materializing a private install (no more exit 2 on stale temp worktrees).

# 0.6.11

- `worktrees`: report Git-prunable worktrees as verdict `prunable` (with git's reason) instead of an error.

# 0.6.10

- Pass `heavy hold` and `heavy release` through in scheduler mode and check active holds before headed UI work.

# 0.6.9

- token-policy: a turn started by a heavy/pr-watch notice must report to the parent itself; Paseo finish callbacks are one-shot and not armed by CLI sends.

# 0.6.8

- token-policy: waits must use a durable notifier (`heavy --background --notify`); polling exec cells die with idle runtime collection.

# 0.6.7

- Find Python 3.11+ when entry points start with an older Python (child tools too), or report how to configure it.

# 0.6.6

- Normalize `paseo:` recipient IDs for new and legacy notifications.
- Add `heavy notify-dismiss ID` and `heavy notify-dismiss --older-than HOURS`; preserve dismissed records, hide them from status, and summarize orphans aged 72 hours or more.

# 0.6.5

- Retry failed completion probes with bounded backoff, record every recipient outcome, never send to archived agents, and escalate terminal failures up to three parents.
- Warn prominently about orphaned notifications in read-only heavy status; add `heavy notify-redeliver ID` to retry stored orphan reports.

# 0.6.4

- Add shared guidance to use declared repository entry points instead of ad-hoc source imports, and validate heavy-job inputs and arguments before queueing.

# 0.6.3

- Filter pr-watch failure excerpts to bounded diagnostics, omitting Actions run/env/shell preambles; redact stray secret assignments and URL credentials, including in fallback output.

# 0.6.2

- Fail fast on failed/cancelled PR checks, report remaining checks, and skip review work for red heads; `--no-fail-fast` restores waiting for all checks.
- The review phase (wait, on-demand Codex request, carry-over verification) now runs only after green CI; `no checks`, `timeout` and `polling failed` skip it.
- Notify immediately when green CI enters the review phase, then send the final report; durable interim attempts reuse recovery/fallback routing without consuming terminal delivery.
- Bound pr-watch gh/git calls, retry transient polling failures with a five-consecutive-error limit, and log flushed UTC progress for both phases.

# 0.6.1

- Exclude archived changes, discover private and linked-worktree spec overlays, and classify configurable leading delivery actions without matching implementation keywords.
- Parse mixed Markdown task markers, ignore fenced examples, reject malformed checkbox rows, and label dates as last committed. Gate scenario-ID rules on `[spec]` and exempt Patch work.
- Add acceptance-scenario rules, optional spec-tool guidance, and read-only `agent-kit spec-hygiene [--json] [--ref REF]` reporting.

# 0.6.0

- Add opt-in pr-watch on-demand Codex requests (`[pr_watch] codex_request = "on-demand"`): one request when a PR is open, ready and unreviewed, then only when the PR's own diff or conflict resolution changes. Per-host idempotency, `--no-post`, undetermined change detection never posts.
- Add repository-verified review carry-over (`[pr_watch] review_carryover_verifier`): only verifier exit 0 with matching version-1 provenance carries a review; current blockers are re-read; everything else falls back to exact-head review.
- Own-diff detection hashes raw per-file diffs (whitespace preserved); fetches use private per-invocation refs (`--refmap=`, no FETCH_HEAD) that are always removed; gh/git/verifier calls are time-bounded. Repositories without `[pr_watch]` keep the legacy path, independent of local configuration.

# 0.5.2

- When GitHub's bulk PR list is truncated, look up unmatched worktree branches individually (up to 50) so older PRs still inform classification.

# 0.5.1

- Add heavy class `batch` for multi-hour sweeps and backtests (scheduler: one slot, not memory-heavy-exclusive, background QoS). Memory-heavy classes would block Xcode, browser-e2e and container jobs machine-wide for the whole run.

# 0.5.0

- Add opt-in `[pr_size]` budgets and `agent-kit pr-size [--base REF] [--pr N] [--json] [--strict]`.
- Exclude lockfiles, snapshots, minified assets, binary files, generated attributes and overlay globs; render size guidance only for opted-in projects.
- Add base-branch exemptions (`exempt_bases`) and counted path subtotals (`separate`); translation exclusions remain project-configured.
- Batch generated-file attribute checks into one Git call per comparison.

# 0.4.2

- Enforce private evidence directories (0700) and evacuated regular files and manifests (0600), without following symlinks or chmodding evidence-root parents.

# 0.4.0

- Keep durable evidence outside disposable worktrees; add evidence paths and guarded ignored-data evacuation with manifests, audit and opt-in janitor integration.

# Changelog

## 0.4.1 — 2026-11-11

Fix: private-mode sync and the post-checkout hook failed when an overlay set
`evidence_dir`, because validation ran `git worktree list` in a temporary copy
outside any repository. Validation now checks the path only; the worktree check
runs where the directory is used.

## 0.3.1 — 2026-11-10

Workspace janitor: preserve ignored data inside regenerable paths, allow
conditional disposal of files matching the main checkout, require pushed or
integrated commits for no-PR auto cleanup, and block archives when a live
process uses the worktree or process verification fails.

## 0.3.0 — 2026-11-10

Workspace janitor: GitHub-aware auto/review/keep/error classification, configurable
disposable ignored paths and quiet periods, bounded archives with immediate safety
checks and JSONL audits, and confirmed abandonment with recoverable snapshot refs.
Idle agents no longer block cleanup; errors stay isolated to their worktrees.
Orchestrators own weekly rescue decisions and archive merged deliverables.

## 0.2.12 — 2026-11-10

`agent-kit worktrees <repo>` classifies linked worktrees as removable or keep
(merged, clean, only kit/regenerable ignored files, no live/orchestrator/parent/
recent agent) and suggests removal commands without running them.

## 0.2.11 — 2026-11-10

Orchestrator and lead rules: a heartbeat that finds an unchanged blocker escalates
it once (owner for human gates, otherwise the orchestrator) instead of re-recording
it; delete heartbeats when done and before handoffs; archiving the target stops them.

## 0.2.10 — 2026-11-10

`agent-kit orchestrator --launch` removes `PASEO_AGENT_ID` from the `paseo run`
environment: Paseo otherwise labels the launching agent as parent.

## 0.2.9 — 2026-11-10

`agent-kit orchestrator <repo>` renders a project orchestrator kickoff from the
enrolled overlay and, with `--launch`, creates it in the repository's root Paseo
workspace (`role=Orchestrator`, optional `predecessor=`, no parent label). A
predecessor's children are adopted via `agents reparent` instead of reading its
transcript. Launch defaults come from `[orchestrator]` in machine.toml.

## 0.2.8 — 2026-11-10

pr-watch: when Codex publishes `codex-review-state:v1` markers (edited in place),
finish only on a marker for the full head SHA with a terminal status and report
has_any_findings/has_unresolved_findings; a running summary is no longer a PASS.
Repositories without markers keep the previous summary/inline heuristic.

## 0.2.7 — 2026-11-10

Friction: when an existing history file matches the project name only up to case
(case-insensitive filesystems map `Project-c.jsonl` and `project-c.jsonl` to one file), adopt
the stored spelling instead of rejecting every event as a project mismatch.

## 0.2.6 — 2026-11-10

Document Paseo closed-agent semantics for orchestrators and leads: idle agents
close after 60 minutes and resume their thread on any normal send, so routine
reloads are unnecessary and can cancel active work; check `heavy status` for
orphaned callbacks.

## 0.2.5 — 2026-11-10

Replace context-size successor handoffs with automatic compaction plus a living
checkpoint re-read after every compaction; successors remain for role/model
changes, persistent confusion and orchestrator replacement. Orchestrators stop
tracking worker context sizes. Add the bounded focused-worker lane (checklist,
one correction round, escalate to an implementer) from the project-a replay
benchmark.

## 0.2.4 — 2026-11-09

Load portable context hygiene in every tool-running role and restate it in briefs.
Add argv-only run-quiet with full private logs, bounded failure tails and command
exit-code passthrough. Measure generated instruction surfaces and per-role totals
without trimming existing rules; regenerate/check all adapters in isolated fixtures.

## 0.2.3 — 2026-11-09

Guard Paseo archiving against cascading child shutdown: list unarchived children
and descendants, reparent direct children with record verification, and refuse
parent archiving unless descendants are moved or force-cascade is explicit.
Require safe archive and reparent commands in succession rules and generated
adapters; cover all Paseo mutations with isolated fixture/stub tests.

## 0.2.2 — 2026-11-09

Require exact Paseo profile role labels and explicit creation ancestry, with
optional inherited deliverable and PR labels. Preserve predecessor and deliverable
attribution across every role handover. Cover shared/private instructions and all
generated role skills and commands with attribution regression checks.

## 0.2.1 — 2026-11-09

Accept wrapped orchestrator JSON exports, aliases and text coercions; preserve
unknown/original fields in extra and details in notes. Add a write-free import
preview with row rejection diagnostics and configurable digest length. Disable
option abbreviation throughout friction and separate PR/project destinations;
require explicit new-project selection or a recognized registry/store name.
Persist heavy/pr-watch notifications with submit-time fallback ownership, normal
Paseo send recovery, bounded fallback attempts and pending/orphan status. Document
archive precautions and the verified Project-c explicit-client archive incident.

## 0.2.0 — 2026-11-09

Add core friction tracking: versioned machine-local JSONL events and item states,
flock-safe deduplication and episode replay protection, proposal thresholds,
authorized/verified lifecycle transitions, recurrence and lazy watch/expiry.
Ship the friction CLI and agent-kit entry point, weekly cross-project JSON
digests, Markdown exports, Sophie-tabs table and JSON observation importers.
Shared/private overlays configure thresholds and outside-repository storage.
Lead/Orchestrator rules require boundary reports and normal-supervision triage;
no project rollout, writer commits, new daemon or automatic publication.

## 0.1.2 — 2026-11-09

Repository identity and overlay/machine-default project caps are passed to the
scheduler; worktrees share identity and private overlays stay machine-local.
Add the memory-heavy container class. Private installation is explicitly a
human/orchestrator step and materializes all existing worktrees, with a summary
and conflict preservation. New worktrees are handled by the installed hook.
The companion scheduler adds round-robin project admission, per-project
status and inherited project leases.

## 0.1.1 — 2026-11-09

Heavy runner and doctor discover machine-local scheduler configuration, with
explicit environment precedence and direct fallback. Config/registry and release
locations respect XDG directories; explicit agent-kit overrides still win.
Doctor reports the resolved heavy mode and unusable scheduler configurations.
The companion machine scheduler now bridges memory-heavy work to legacy lockf
callers during migration (implementation lives in the Dev repository).

## 0.1.0 — 2026-11-09

Initial portable rules, overlay validation, deterministic adapters, pinned sync,
shared/private visibility, common-directory registry and worktree hook chaining,
doctor, PR notifier, heavy runner and safety-prelude checkpoint tool. No project
rollout, daemon installation or profile changes.
