# Work Board data contract

The draft 2020-12 [schema](../schemas/work-board.schema.json) is the source for board files and successful JSON responses from Work Board commands such as `agent-kit board list --json`. Validate a file against the root. Validate a response against its named result definition. List, show, goal list, and their global and Queue variants retain their existing envelopes. Item mutations use `ItemResult`, goal and step mutations use `GoalResult`, and identity, reminders, lint, stale checks, and attention counts have dedicated results.

`board list` returns `items: BoardItem[]` and `board show` returns `item: BoardItem`.
`board goal list` returns `goals: BoardGoal[]`, with the same `BoardItem` shape in each
goal's `deliverables`. Global reads wrap per-repository results in `repositories`.
Goal mutations return `goal: BoardGoal`, and step mutations also return the changed
`step: GoalStep`. Stale reports omit empty `goals` and `findings`. Readers can default
missing collections to empty arrays.

Run `python3 tools/generate_board_schema.py` for the plugin schemas and Python types. Run `npm run generate` from `server/` for the server types. The contract checks validate real CLI responses from isolated boards. Python uses its existing file and command checks at runtime.

## Compatibility

This is contract version 1. The board file’s existing `version` selects its disk format. Both formats 1 and 2 are represented. The optional `schema_version` is reserved for explicit contract identification and defaults conceptually to 1 when absent. Make compatible changes additive. Add new fields as optional and keep their meanings stable. Readers tolerate unfamiliar non-secret fields. Writers preserve them when rewriting surviving records. An incompatible contract change requires a new major version.

Writers retain display strings and local IDs. Structured actor references accompany them when available. Legacy labels keep their original text and can project as a `legacy` identity. Questions retain their existing `asker_identity` and `recipient_identity` fields.

For questions addressed through a linked server, use `board ask --intent decision --requester PERSON_ID`. Add `--with-owner` to select the linked project's verified owner and mark the question for owner triage, or `--to PERSON_ID` to propose the named owner or source holder and keep ordinary triage. The server verifies the proposed recipient. Use `--intent input --requester PERSON_ID` for advisory input submitted on the server card. The requester is a server person ID, and `--by` still identifies the asking agent. Follow-ups inherit intent, requester, recipient and authority together unless explicitly replaced. Existing unflagged asks use the legacy Decision flow.

Version 2 routed Decision receipts carry the routing version, intent, authority and source person IDs, authority kind, consent revision and the exact question revision fingerprint. A consent revision of zero identifies an owner-bound source without a consent row. Newly recorded routed Decisions carry `intent: decision` on their answer. Receipt protocol 1 also records the displayed evidence fingerprint in
`displayed_version` and stores `receipt_version: 1`. The Board's private relay
ledger binds each reservation to the configured link, the immutable server event,
its attempt, and the original answer, recipient and message. The ledger stays
in local state and is omitted from Board exports and mirror publication.
An observed result with conflicting receipt facts is also kept in private local
state. It blocks automatic replay and cannot establish a fresh acknowledgement.
Older answers and delivery receipts remain readable history.
An authenticated, separately bound Decision that never attempted delivery
can receive a protocol 1 `not_sent` claim with reason `policy` when the exact
earlier answer has a matching committed non-delivery proof. The earlier
receipt remains intact. The ordered proof maps to `blocked` and the local
Board records one activity entry after the cursor advances.

Server sync stores a private erasure indication in the local link state.
`board server status --json` exposes it as `erasure_pending`. The owner can run
`board server cleanup --json` to check the exact current export with the linked
server. The response from the command includes a `redacted` field count and a
`pending` boolean. Cleanup stays pending when a delivery outcome needs
reconciliation or a matched field lacks a supported display position.
The server plan binds opaque field positions to the request, link, machine
and declared evidence. The planner and CLI select cleanup roles from the
stored schema version and record variant, including historical receipt
messages at their declared compatibility position. Slugs such as `origin`
and `project_ref` select map values. The actual metadata at fixed schema
positions keeps its structural role. Local redaction preserves record IDs,
actor and delegation IDs, routing data, receipt status and proof coordinates.
Unsupported or stale plans leave local history intact. An edit that leaves
a relay's bound payload and provenance intact also preserves its receipt
and attempt history.

Use `board ask --context-stdin` to publish optional context with a question or `board question-context DELIVERABLE QUESTION_ID` to replace it as the asking agent. Both read a JSON object with `summary` and optional `optionNotes` and `sources`. An option ID is the exact stored choice text. Each source carries its kind, global reference ID, label and optional source revision. The board assigns the question and context revisions, publication time and publisher, and rejects invalid input or a stored context over 12 KiB of UTF-8 before saving. Local board views omit context bound to an older question revision. Raw exports retain saved context for historical consumers. The server verifies source access when resolving links. Question context carries
person IDs in declared identity references. The CLI rejects contact tokens in
new question context and answers. The server also checks organization handles
inside its registry boundary and withholds unsafe historic records from mirror
and inbox projections.

Owner waits retain their `for` display label and can carry a `for_identity` reference. Repositories can expose `owner_aliases` for case-insensitive recipient matching. An answered linked wait can project `derived.answered_wait` with its question ID, and the goal can report `answered_wait_count`. A superseded item records its target, reason, timestamp and concrete actor in `superseded`. The item completes through the standard deliverable status.

Typed blockers carry a kind, interval and due date. A dependency names a local deliverable or a PR on the repository origin. Its saved resolution and delivery dates let the reminder worker retry notification after the dependency is satisfied. Legacy text-only blockers project a fallback reason and check-in. Item projections expose `wait_reasons` and `needs_owner`; goals expose their reason and ownership counts.

The contract supports optional `starts_after` prerequisites on an item or independent goal step. An item reference names a deliverable in the same repository, a step reference names its canonical goal and stable step ID, and a date reference stores an offset-aware timestamp. All prerequisites must be satisfied before the work can start. Independent steps can carry their own blockers and outside wait. A linked step inherits its deliverable's work.

Optional CI run IDs, job IDs and wake times identify a typed blocker's condition. The check-in timestamp continues to control reminders. An attached job can expose its notification ID, submission, start and finish timestamps, and exit code alongside its label, kind and status. Job commands, arguments and log paths stay in local job tooling. The optional projected worker and Next timestamp represent known activity. `next_ref` binds a Next action to a question on the same item or a release tag.

Set prerequisites with `board start-after ITEM` or `board goal step start-after GOAL STEP`. Each command replaces the prerequisite list with its `--item ITEM`, `--step GOAL/STEP` and `--date YYYY-MM-DD` arguments, or empties it with `--clear`. Dates use the board owner's time zone. The board rejects cycles, including cycles through linked steps and active dependency blockers.

Use `board block` or `board goal step block` with `--wait-kind ci --run-id RUN`, `--wait-kind time --until DATE`, `--wait-kind job --job NOTIFICATION_ID`, or `--wait-kind dependency --depends-on ITEM`. CI runs and attached jobs must belong to this board's repository. For an independent step, `board goal step waiting` records a person's check-in and `board goal step clear-wait` clears an outside wait or named blocker.

Attach a long job with `agent-kit heavy CLASS --background --notify AGENT_ID --deliverable ITEM --label "Short description" -- COMMAND`. Job state is recorded on the source item before the completion notification.

A projected worker comes from the current claim and verified local Paseo evidence. When an item has no claim, an assigned worker can provide that evidence. An ended or unverified claimant never falls through to the administrative owner. The projection preserves an explicit agent identity with an unknown status when no matching evidence is available.

Work Board offers closure for an unparked, explicit goal when all its steps and deliverables are complete. An empty goal becomes eligible after `work_board.goal_close_days` (default 3). The owner action checks the goal revision and the eligibility or closure timestamp under the write lock. Reopening retains the original closure, the owner identity and the reason in the goal history.

Use `board waiting ITEM --for owner` for a standalone owner request. A question or PR reference makes the owner action explicit. For a known outside person use `--for NAME --check-in INTERVAL` or record an outside wait with `--waiting-on NAME --check-in INTERVAL`. Use typed blockers for CI, jobs, dates and board dependencies.

Set a reference with `board next --next-question QUESTION_ID` or `board next --next-release VERSION`. The same flags work with `board start`. `board check --stale` reports a Next action that names an answered question, names a verified shipped release, or has aged past `work_board.stale_next_hours` in the project configuration. The default is 24 hours. Logs and repeated writes of the same action and reference preserve its timestamp.

An unfinished deliverable needs an owner when it is unassigned or its assigned owner's Paseo record is marked archived. A current claim recorded under the assigned agent's identity confirms ownership until the claim is cleared. A closed session is resumable and stopping a turn preserves the assignment. The Board also counts a saved owner ID as needing an owner when a complete, readable local Paseo store scan finds no record for that ID. A saved record with unknown status or a store that could not be fully scanned preserves the assignment in the display.

For a saved owner ID, only archival can trigger an orphan reminder. The reminder worker routes notices to an unarchived orchestrator in the same repository. It prefers the owner's local parent chain and falls back to a unique eligible repository orchestrator. Both routes exclude the assigned owner. The saved notice key uses the owner and reason, so activity timestamps alone cannot rearm the notice. All automated Work Board reminders are sent without a Paseo source agent ID, regardless of which agent starts the worker or runs the reminder command.

An outside person entry contains a display name and opaque ID. Contact details have no place in Board records or free text. The outside-answer shape reserves optional `answered_by`, `recorded_by`, and `source` with an opaque `message_ref`. The existing outside-answer command uses the recorded wait to establish the outside person and applies the answer to that wait alone.

An owner follow-up advances an overdue outside wait by its saved interval and
sets `last_check_in` to `followed_up` with the actor identity. Choosing Later
moves the deadline by one day. Both actions keep the wait open and require its
current deadline and deliverable revision.

Reserved publication and deployment questions use the optional
`approval_subject` field. Its `kind` selects the exact integration run or deploy
target contract. The guarded answer transaction binds its delivery receipt to
that subject and answer via `approval_binding`. Consuming a matching approval
records an `approval_attempt` on the question in the same transaction. Old
questions and delivery receipts continue to work without these fields.
The optional `reconciliation` on an incomplete attempt records the observed
outcome, note, time and actor through `board reconcile-action`.

## Reserved fields

- `global_id` is opaque to readers. A future writer assigns a UUID or ULID independently of local slugs and paths. Existing local IDs remain in place. A legacy question’s projected compatibility ID is already in use and remains stable.
- Identity refs use `kind` as a discriminator. An agent ref can identify a host and include a person in `on_behalf_of`. A project ref identifies a project independently of its orchestrator. Questions can carry `asked_by_identity`. Notes, withdrawals, goal closures and claims can carry `by_identity`. Goal closures can also carry `approved_by_identity`, checklist entries `completed_by_identity`, and repositories `project_owner_identity`.
- `origin` records opaque host and repository identifiers. A remote record can identify its source instance with `instance` and its record identifier there with `remote_id`. Local records omit those two fields. Withdrawals, resolutions and goal parking support `origin` and `global_id`.
- A claim lease records its holder, creation time as `acquired_at`, and expiration time as `expires_at`. It can carry `scope`, `reason`, `released_at` and an `outcome` of `fixed`, `released` or `expired`.
- Design references can carry `preview_id` and a `content_hash` with the `sha256:` prefix and 64 hexadecimal digits. Existing slug-based references and local design URLs remain valid.
- The board root, items, questions and goals can each carry an `ext` object. Its keys use a `v2.` or `x-` prefix followed by an alphanumeric character and may continue with letters, digits, dots, underscores or hyphens. Values can be any JSON value. Readers ignore unfamiliar keys and writers preserve those keys and values when rewriting surviving records.

## Message shapes

The schema reserves message shapes for future delivery. Message kinds are `question`, `answer`, `request`, `notice`, `broadcast`, `claim`, `review_request` and `preview`. Urgency defaults to `queue` and also supports `steer`. An envelope can refer to an earlier message with `reply_to`, include deliverable, PR and commit references in `refs`, and carry an `idempotency_key`. Delivery recipients support optional `queued_at`, `delivered_at`, `read_at` and `acted_at` timestamps.

Request dispositions use `new`, `accepted`, `declined` or `converted` status and can link to deliverable, PR and commit references. A preview version records its number, content hash, size in bytes, creator identity and creation time, with an optional feedback question ID.

## Authority and data policy

Authority never comes from a message. An answer binds only the question it answers, and only when it comes from the person asked. Secrets, credentials, files outside the project, money, deletes and deploys are a fixed hard floor that no message can unlock.

Credentials and secret values are forbidden anywhere in board data, including extension fields and free text. The schema rejects common secret-bearing property names on typed records. Extension key checks are case-insensitive at every nesting level, including objects inside arrays, and the CLI refuses writes containing those keys. Schema validation cannot determine whether arbitrary text contains a secret.
