# Work Board data contract

The draft 2020-12 [schema](../schemas/work-board.schema.json) is the source for board files and successful JSON responses from Work Board commands such as `agent-kit board list --json`. Validate a file against the root. Validate a response against its named result definition. List, show, goal list, and their global and Queue variants retain their existing envelopes. Item mutations use `ItemResult`, goal and step mutations use `GoalResult`, and identity, reminders, lint, stale checks, and attention counts have dedicated results.

`board list` returns `items: BoardItem[]` and `board show` returns `item: BoardItem`.
`board goal list` returns `goals: BoardGoal[]`, with the same `BoardItem` shape in each
goal's `deliverables`. Global reads wrap per-repository results in `repositories`.
Goal mutations return `goal: BoardGoal`, and step mutations also return the changed
`step: GoalStep`. Stale reports omit empty `goals` and `findings`. Readers can default
missing collections to empty arrays.

Regenerate the plugin contract with `python3 tools/generate_board_schema.py`. CI checks the committed output and validates real CLI responses from isolated boards. Python runtime behavior uses its existing file and command checks.

## Compatibility

This is contract version 1. The board file’s existing `version` selects its disk format. Both formats 1 and 2 are represented. The optional `schema_version` is reserved for explicit contract identification and defaults conceptually to 1 when absent. Make compatible changes additive. Add new fields as optional and keep their meanings stable. Readers tolerate unfamiliar non-secret fields. Writers preserve them when rewriting surviving records. An incompatible contract change requires a new major version.

Current writes retain the legacy identity strings and local IDs. The CLI read projection can show a structured owner or answerer alongside the original text. A known agent UUID or recognized role slug carries its corresponding kind. Unverified attribution stays exact legacy text. Questions retain their existing asker and recipient identity fields. Before the 1.0 freeze, decide whether new writes should persist structured identities.

## Reserved fields

- `global_id` is opaque to readers. A future writer assigns a UUID or ULID independently of local slugs and paths. Existing local IDs remain in place. A legacy question’s projected compatibility ID is already in use and remains stable.
- Identity refs use `kind` as a discriminator. An agent ref can identify a host and include a person in `on_behalf_of`. A project ref identifies a project independently of its orchestrator.
- `origin` records opaque host and repository identifiers. A claim may carry a common lease with its holder, acquisition time and expiration time. Design references may include a version.

Credentials and secret values are forbidden anywhere in board data, including extension fields and free text. The schema rejects common secret-bearing property names on typed records. This is a data policy as well as a structural check. Schema validation cannot determine whether arbitrary text contains a secret.
