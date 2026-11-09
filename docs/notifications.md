# Durable completion notifications

`heavy --background --notify AGENT_ID` and `pr-watch --notify AGENT_ID`
register a report before work starts. Both accept `--notify-fallback AGENT_ID`.
Without it, the target’s parent agent is inspected and recorded at submission;
a later parent change does not silently redirect ownership. Pass an explicit
orchestrator fallback for root agents or when ancestry cannot be inspected.

Records are private JSON files under `$HEAVY_STATE_DIR/notifications` (default
`~/.local/state/heavy/notifications`), alongside scheduler state. They retain
worker PID, log path, report, recipient, each send attempt, routing and reason.
Writes are locked and atomically replaced. `heavy status` lists pending and
orphaned notifications, including dead workers. Raw scheduler status includes the
same records without probing Paseo; portable heavy additionally checks recipients.

Before delivery the notifier inspects the target through `paseo inspect --json`.
Normal `paseo send ID REPORT --no-wait` can load persistent closed runtimes and
unarchive persistent agents in the installed Paseo 0.15.3. There is no standalone
CLI unarchive command. The notifier uses normal send, preserving agent provenance;
it does not restart providers with reload or impersonate a human sender.
After queue acknowledgement it checks for an active recipient, allowing ten
seconds for recovery (`AGENT_KIT_NOTIFY_RESUME_WAIT` overrides this worker wait).
Unavailable/nonpersistent recipients, failed sends or unconfirmed recovery route
once to the recorded fallback, which follows the same checks.

Each recipient gets at most one attempt, reserved durably before sending. A queue
acknowledgement plus active status is **not** a model-delivery receipt. If primary
recovery is uncertain, both primary and fallback may eventually receive the report.
Interrupted attempts are not automatically retried; a crash after reservation has
an uncertain outcome. No extra daemon or token-spending polling agent is created.
SIGKILL/host failure cannot execute completion handling: the pending report/log
remains visible as orphaned. After reviewing `heavy status`, an orchestrator can
inspect the saved report/log and explicitly deliver it to the appropriate owner.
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
