# Durable completion notifications

## Paseo agent callbacks

Paseo's daemon owns callbacks for agent creation and `send_agent_prompt`.
In Paseo 0.21.1 it can coalesce a followed child's clean notification-only
interim turn and a turn that already reported to the caller near the end via
`send_agent_prompt`. Errors and permission requests take precedence. The first
interim callback can still wake the caller, and settled work can still wake it
when no explicit report was recorded. A work-board plugin sees events after
dispatch. Paseo exposes no plugin hook to filter these callbacks before the wake.

app friction `000000000001` concerns reviewer completion wakes and forwards
through the Lead to the Orchestrator. The shared delivery rule avoids producing
duplicate acknowledgments and unchanged interim forwards. Keep routine progress
and waiting status in the deliverable’s `board next` and `board log` entries.
Supervisors read those entries at decision points. Send new or changed blockers,
questions, permission needs, errors and completions promptly and once, including
on already-followed turns. Pure reports to a caller use `send_agent_prompt`
with `notifyOnFinish:false` or `paseo send --no-wait CALLER_ID "REPORT"` when
MCP is unavailable. Keep native callbacks enabled for delegated work.
Fleet-watch-managed heartbeats end blocked runs with one stable
`BLOCKED: <description>` line, report new or changed blockers, and route
human gates through the board.

## Heavy and PR watch outbox

Inside an agent, `agent-kit pr-watch --repo OWNER/REPO --pr NUMBER` registers an
exact-head subscription and immediately prints its recovery command. Use the
printed `agent-kit pr-watch --recover ID` to review past observations and their
delivery states. Use `agent-kit pr-watch --snapshot --repo OWNER/REPO --pr NUMBER
--head FULL_SHA` for a fresh read without dispatching callbacks. Exact-head
observations are committed before delivery. Each event gets a durable outbox ID
and uses the same bounded routing as heavy completion. An interrupted or
stopped worker can be restarted with the same registration command and head.
The worker holds its registration lease until it exits. Use
`--events --notify AGENT_ID` for a detached event watch with an explicit recipient.

For a one-shot workflow idle notice, add `--head FULL_SHA --idle-workflow NAME`
and repeat `--idle-workflow` for each exact Actions workflow name. The watch
sends a terminal notice when those workflows have no queued or in-progress runs
across the whole repository, including all branches and commits. This mode
watches workflow activity in place of PR checks and reviews. It verifies the
open PR's head before and after each activity observation and stops on a head
change, PR closure, or timeout. Missing workflow names and incomplete API
results keep the idle state unverified. Use `--snapshot` with the same arguments
to read `idle_workflows` (`idle`, `busy`, or `unknown`) and any polling errors
without sending.

Workflow activity is sampled from unfiltered run listings so queued and
in-progress statuses are checked together. The watcher repeats a clear sweep
when the first one spans multiple workflows or run pages. Complete run history
is needed because an older run can be retried. Large histories can take longer
to scan, and an API limit or timeout leaves the observation unknown. The
notice describes what GitHub returned during the poll. New runs can start
after a sample, and the watcher cannot reserve the merge window.

Identical live registrations share one notice. A new invocation after
completion starts a fresh observation, and `--recover` shows saved results
and delivery receipts.

`heavy --background --notify AGENT_ID` and `pr-watch --foreground --notify AGENT_ID`
register a completion report before work starts. Both tools accept
`--notify-fallback AGENT_ID`.
Without it, the target’s parent agent is inspected and recorded at submission;
a later parent change does not silently redirect ownership. Pass an explicit
orchestrator fallback for root agents or when ancestry cannot be inspected.
A leading `paseo:` is stripped from target and fallback IDs, including legacy
records when they are read; status normalizes only its in-memory view.

Records are private JSON files under `$HEAVY_STATE_DIR/notifications` when
`HEAVY_STATE_DIR` is set and nonempty. Otherwise they use
`$XDG_STATE_HOME/heavy/notifications`, with `~/.local/state/heavy/notifications`
as the default when `XDG_STATE_HOME` is unset or empty. They retain
worker PID, log path, report, recipient, each send attempt, routing and reason.
Writes are locked and atomically replaced. `heavy status` lists pending and
orphaned notifications, including dead workers. A warning on stderr lists the
orphan count and each recent id, target, age and reason; orphans aged 72 hours
or more are summarized in one line with a dismissal hint. JSON stdout still
contains every undismissed orphan. Status never changes saved records. Raw scheduler
status includes records in its configured state directory without probing Paseo.
Portable heavy additionally checks recipients.

Before delivery the notifier inspects the target through `paseo inspect --json`.
Probe errors (CLI failure, timeout or invalid JSON) retry with exponential backoff
in a shared 600-second retry window (`AGENT_KIT_NOTIFY_PROBE_WINDOW` overrides it).
Each recipient still gets an initial probe bounded to 15 seconds, even if that
window is exhausted. Every skipped or attempted route records its reason and
probe count, including the last probe error. Archived recipients are never sent
to, even when persistent: normal send can revive archived agents.
Subscription events use `paseo send ID REPORT --no-wait --behavior queue`
so they wait for an active turn to finish. Heavy-job and synchronous or legacy
background PR completion reports use Paseo's default send behavior. A PR
watcher retains the verified caller ID separately from its chosen recipient
and carries that identity to the send process.
After queue acknowledgement it checks for an active recipient, allowing ten
seconds for recovery (`AGENT_KIT_NOTIFY_RESUME_WAIT` overrides this worker wait).
Unavailable/nonpersistent recipients, failed sends or unconfirmed recovery route
once to the recorded fallback, which follows the same checks. Terminal failures
then walk up to three parent hops from that fallback (or target when absent),
skipping already tried recipients. Escalated reports carry an ORPHANED prefix.
Interim updates use probe retries and fallback but never parent escalation.

Each recipient gets at most one attempt, reserved durably before sending. A queue
acknowledgement plus active status is **not** a model-delivery receipt. If primary
recovery is uncertain, both primary and fallback may eventually receive the report.
Interrupted attempts are not automatically retried; a crash after reservation has
an uncertain outcome. No extra daemon or token-spending polling agent is created.
SIGKILL/host failure cannot execute completion handling: the pending report/log
remains visible as orphaned. After reviewing `heavy status`, an orchestrator can
inspect the saved report/log and run `heavy notify-redeliver ID`. This resets a
persisted `orphaned` report to pending and runs delivery once, retaining prior
attempts in redelivery history. Accepted reports cannot be redelivered. Status
also warns about dead workers and interrupted sends whose persisted state is
`pending` or `sending`; those require manual inspection and delivery, since an
interrupted send may already have reached its recipient.
`heavy notify-dismiss ID` marks that record `dismissed` with `dismissed_at`,
retaining its report and attempts. Dismissed records disappear from status and
cannot deliver or redeliver. Repeating a dismissal leaves the timestamp intact.
`heavy notify-dismiss --older-than HOURS` dismisses orphans at least that old
(by creation time), including dead-worker and interrupted-send records; accepted
reports and live pending workers remain untouched. Each record is checked and
updated under its lock. Unknown ages remain visible for manual review.
Do not delete active state or infer that a queued send completed the original job.

## Archive investigation: Project-c, 2026-11-09

The daemon log records an explicit archive request for agent
`00000000-0000-4000-8000-000000000001` at **16:58:00.651Z**, from a desktop
client (`origin=paseo://app`). That client issued several separate per-agent
archive requests around 16:57:55–16:58:14. The earlier f000000d archive at
16:57:09.008Z came from a different loopback client. The request handler operates
on the specified agent; these records support independent client archive actions,
not a cascade from f000000d. They do not establish which human/UI gesture initiated
the desktop requests.

Project-c’s workspace registry had `autoArchivedChangeRequestUrl=null`; no automatic
merge-archive event appeared in this interval. The machine’s configuration omitted
`autoArchiveAfterMerge`, whose installed default is false. Installed source checks
that setting explicitly before merge-triggered workspace cleanup. Thus neither
merge auto-archive nor idle cleanup explains this observed explicit request.
Evidence: local daemon.log, workspace registry, CLI help/inspect and installed
`@getpaseo/server` archive/session, agent-prompt and message-delivery implementations.
No agents, workspace records or Paseo configuration were changed for investigation.

Keep a waiting lane and its workspace unarchived until pending jobs finish, and
always record an orchestrator fallback. If merge auto-archive is enabled, defer
merging the lane’s PR until background jobs complete. Paseo’s top-level
`autoArchiveAfterMerge=false` disables that automatic merge rule; it does not
prevent explicit agent/workspace archive actions. Changing live Paseo settings is
a separate orchestrator operation, not part of agent-kit installation.
