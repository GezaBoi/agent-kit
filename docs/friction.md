# Friction history contract (v0.2)

The approved feature uses stdlib Python and an append-only JSONL event log. Each
event contains a complete item snapshot, so replay requires no mutable sidecar or
service. A file lock covers reading, deduplication, lifecycle changes and appends;
writes flush and fsync before unlock. Concurrent writers cannot lose increments.
Files are mode 0600, new directories 0700. Reads also hold the lock. A malformed
or unterminated record stops processing visibly and is preserved for explicit
repair/restore; the tool never silently truncates diagnostic history.

`core/friction-event.schema.json` defines event version 1 and item/episode fields.
Each event has `schema_version`, `event_id`, event `at`, action, evidence, and item.
Each item has stable id/project; first/last episode timestamps; what; lost minutes;
optional estimated tokens/USD; agent ids; one-off/systemic kind; project/kit scope;
suspected cause/confidence; fix idea; count; human interruptions; owner; links;
occurrences; state; and solved/watch/archive dates. Empty cause, owner or fix idea
means unknown/unassigned, not fabricated evidence. Confidence is unknown/low/
medium/high. Numeric estimates must be finite and nonnegative. Unknown estimates
are JSON null, never inferred as zero; known subtotals can coexist with unknown
occurrences, visible in the retained episodes. Tokens/USD are estimates, not bills.

Every add retains an occurrence with its own id, date, what/cause/confidence,
counts, costs, agent ids, links and optional source note. Lifetime totals sum known
values. Rough imported multi-occurrence totals are one dated group with `count>1`;
the tool cannot reconstruct missing dates or allocate costs more precisely. Keep
agent ids for the Dev usage report to join measured usage at report time. Do not
add a fake episode merely to fill in a price or claim estimates are measured.

Explicit `--id` selects or creates that item, skipping fuzzy matching. Otherwise
normalized what similarity >=0.86 and cause similarity >=0.80 merge into the first
matching item. With either cause empty, both normalized strings must match exactly.
Inspect ambiguous matches and use explicit ids for distinct causes. Reusing an
occurrence id on the same item is a no-op, retaining original evidence/costs.
Use the same episode id across retries/resumes and distinct ids for real recurrence.

Use `friction amend <id> --occurrence <occ> --lost-minutes N` to correct an episode. `--estimated-tokens`, `--estimated-usd` and `--note` are also available. Corrections are audited on the episode and refresh record totals.

Lifecycle: open → fix-agreed → solved → archived. `set-state` requires explicit
nonempty authorization evidence for fix-agreed and verification evidence for solved.
Invalid state transitions report the allowed targets for the current state.
It cannot grant or verify authority itself. Solved starts a 14-day watch; an add to
solved/archived reopens the same item. A late historical episode predating the
verified fix adds provenance/counts without reopening that fixed item. A completed watch auto-archives. A one-off
with exactly one occurrence archives after 30 days only while open; agreed fixes
and unresolved systemic/recurrent items never auto-expire. State reads/writes apply
these lazy transitions and append their evidence; there is no timer. Archived
history remains, and no lifecycle action cancels approved delivery work.

Storage defaults to `$XDG_STATE_HOME/agent-kit/friction/<project>.jsonl` (fallback
`~/.local/state/agent-kit/friction/`). The overlay project label supplies the logical
project across worktrees/clones; `--project` can select it explicitly. Labels unsafe
as filenames are sanitized with a collision-resistant hash suffix. Labels should
be unique across unrelated projects. Both shared/private overlays are discovered
through the existing machine registry; nothing about visibility changes storage.
Override the directory with `AGENT_KIT_FRICTION_DIR`, then `[friction].storage_dir`.
All directories must be absolute and outside Git repositories, including Git metadata.
No log is written, exported, staged or committed inside a project automatically.

The default state directory holds a locked `.directories` index of storage roots
used on this machine, including overrides. `digest --all-projects` scans default
and indexed roots, even when invoked outside a project. Keep XDG_STATE_HOME stable
for that aggregator; a different XDG state home is an independent machine state.
Moved logs/indexes need explicit reconciliation, with old copies removed by their
owner to avoid duplicate reports. Unavailable/corrupt indexed roots fail visibly.
This index is machine-local, never project registry or approval state.

`digest --week` selects the current UTC ISO week; `--week 2026-W46` selects another.
Without --week it ranks all-time actionable items. Solved/archived items are excluded.
Week totals use episodes in that week and retain lifetime_count; missing older
source dates cannot be inferred. Ranking is descending human interruptions,
occurrences, lost minutes, USD estimate, token estimate, then stable project/id.
Output contains up to three entries, total actionable count and ranking metadata.
It sends no messages and maintains no delivered-week marker. The orchestrator owns
once-weekly publication within existing authorized supervision.

# Import

`friction import-md /path/to/FRICTION.md` accepts the Sophie-tabs table columns
`# | First seen | What | Cost | Kind | Cause | Fix idea | Count | State`, including
escaped pipes. Systemic/watch labels map to systemic, one-off labels to one-off.
Fix agreed and solved/watch dates are retained. Undated solved rows start a watch
at import time. Parseable minutes/hours and dollar figures become rough estimates;
ranges use the lower bound, explicit multipliers are applied, and the original
cost and row text are retained. Unknown costs stay null. Numeric row ids are
namespaced by absolute source path. Reimporting the same row is a no-op; moving
that source changes its identity. This is a one-time migration, not two-way sync.

For memory-held records, dump an array of observations or a wrapper
`{"project":"PROJECT","exported":"DATE","items":[...]}` and run
`agent-kit friction --project PROJECT import-json /private/path/items.json`:

```json
[
  {
    "id": "review-full-gates",
    "what": "Reviewer reran full gates every round",
    "kind": "systemic",
    "scope": "kit",
    "cause": "Review brief did not set a round budget",
    "confidence": "high",
    "fix_idea": "Use targeted checks and a two-round cap",
    "owner": "Main Orchestrator",
    "first_seen": "2026-11-06T12:00:00Z",
    "last_seen": "2026-11-09T12:00:00Z",
    "count": 3,
    "lost_minutes": 120,
    "estimated_tokens": null,
    "estimated_usd": null,
    "agent_ids": ["source-agent-id"],
    "links": {"prs": ["https://github.com/owner/repo/pull/123"]},
    "state": "fix-agreed"
  }
]
```

Preview with `import-json FILE --dry-run`: it reports every row’s mappings,
coercions, retained extra fields and rejection reason, without creating stores or
changing existing logs. A wrapper supplies project selection; conflicting explicit
or per-row projects are rejected. Unknown/unregistered projects require
`--new-project`; existing nonnumeric stores and registry overlay names are accepted.
All option names are exact: `--pr` only supplies PR links, never project selection.

Aliases: `occurrences` maps to count (episode lists sum their counts), `details`
appends to notes, and `source` appends to links.other. Lists/objects become JSON
text where text is required. Numeric strings are parsed; unknown counts become
one reported episode, with the unknown source value preserved. Unknown kinds
conservatively become systemic, so unclassified imports do not expire.
`fix-applied`/`fixed` becomes fix-agreed, requiring verification before solved.
Missing cost stays unknown; prose estimates are not inferred. Unknown fields,
wrapper metadata and original coerced values remain in `extra`. Notes/extra are
optional additions to schema v1, compatible with existing logs.

Accepted fields are the add fields plus notes/extra and optional first_seen/last_seen, state,
solved_at and watch_until. Dates cannot be future; counts/costs are aggregate
observations, not target totals. `project`, if supplied, must match the selection.
State on a new imported id is trusted historical evidence, not new approval; on
an existing id, an actual new episode follows normal recurrence behavior. Supply
stable ids and occurrence_id when available. Otherwise row content generates a
stable replay id, so identical reimports do not double-count; changing content
creates a new episode. Multi-row imports commit one row at a time, so retry after
an error is safe for unchanged prior rows. JSON export includes derived snapshots
and is intended for reporting; restore raw JSONL backups rather than feeding that
export back into this observation importer.

Digests default to top three; `digest --all-projects --week --limit 5 --format json`
provides a larger weekly report without changing stored evidence.
