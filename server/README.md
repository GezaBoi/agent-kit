# Work Board server

The server reads and writes the Work Board JSON contract. It requires Node 24 or later. A direct run binds to 127.0.0.1 and can use synthetic fixture mode.

```sh
cd server
npm ci --ignore-scripts --no-audit --no-fund
AGENT_KIT_FIXTURES=1 npm start
```

The fixture project is `org-alpha/project-beta`. Send a JSON object with `fixture: true` and a `board` to `PUT /orgs/org-alpha/projects/project-beta/boards/machine-alpha`. GET at the same path returns normalized board JSON. The source name identifies the originating layout, and shared board record IDs deduplicate within a project. Conflicting imports return HTTP 409. Imports start disabled unless explicitly enabled as fixtures or authorized by login.

Run `npm test`, `npm run typecheck` and `npm run drift` in this directory. `npm run test:gate` runs the SQLite and PostgreSQL proof matrix and the SQLite-to-PostgreSQL transfer. It uses a disposable PostgreSQL container unless a dedicated fixture URL is supplied. Run the tests through the kit scheduler in a kit workspace.

From the repository root, `agent-kit heavy container -- sh server/scripts/container-smoke.sh`
builds the Docker and Cloudron packages, checks the tokenizer asset in both final
images, and starts them with fixture services on a private container network.

For a packaged server, follow the [self-hosting guide](self-hosting.md) or the [Cloudron guide](cloudron.md).

The server is available from a Git checkout. GitHub source archives, kit release snapshots and synced projects omit `server/`.

## Link a local Work Board

Sign in as the organization owner and open **Work Board mirrors**. Create a
machine token and select the projects it can read and publish. Copy it from the
confirmation screen, where it appears once. Revoking the token immediately
removes its access.

In the local repository, run:

```sh
agent-kit board server link https://board.example.test --org org-alpha --project project-beta --machine machine-alpha
agent-kit board server status
agent-kit board server push
```

Link prints what a push shares and prompts for the token without echoing it.
Push sends the persisted Board, including free text, extensions and local paths.
New outside-person entries pause automatic pushes until the owner reviews the
disclosure. Inspect the complete local payload with `agent-kit board export`.
On macOS, the CLI uses Keychain unless you pass `--credential-file`. Other
platforms use a mode-0600 file in private agent-kit state. Each repository
selects its own server. Tokens stay scoped to the origin and organization where
they were entered.

The Work Board plugin pushes changes for linked boards. When disconnected, it
continues to use the local board and retries the pending update. The CLI remains
available for a manual push. Every accepted update replaces that source's
snapshot, including local edits and removals. A stale revision reports a
conflict and pauses automatic pushes. Other sources keep their own records.
The server shows diverging global IDs and marks a source stale after 30 days.
`agent-kit board server unlink` offers to remove the published copy.
Use `--keep-remote` to leave it on the server.

To enable server Decisions, select **Receive server answers** when creating
the token. At link time pass `--server-person PERSON_ID` for the verified
server identity of the person who holds this source. The signed-in
`/session` response contains their person ID. The source holder can approve
sending a Decision question to its named decision-maker from the question
card. For a member's source, the server requires that consent before it will
accept a Decision. The named decision-maker must be the project owner or the
source holder, according to the question's route.

Use `agent-kit board ask` with `--intent input --requester PERSON_ID` for
advisory feedback. For a routed Decision use `--intent decision`,
`--requester PERSON_ID`, and either `--with-owner` or `--to PERSON_ID`.

A Decision goes to the asking agent and appears in the verified requester's
server inbox. Input and comments go to the requester through that inbox.
The project owner can provide Input in this version. Local answers can win
a race with a pending server Decision. In a combined reply the requester
still receives the separate feedback. Withdrawing consent stops new sends.
The plugin can still report a delivery accepted before withdrawal. Delivery works
with Claude, Codex, or both.

Upgrade the server, CLI and Work Board plugin together, then publish the linked
Board again. Receipt protocol 1 is negotiated separately from Decision routing
version 2. A peer with an older receipt protocol waits for compatible software.
The server keeps historical outcomes and presents outstanding unbound responses
as **Review and resubmit** in source order.

The CLI checks fresh server authority for the exact offered Decision before it
reserves a send. It compares the saved question and displayed context, preview
and attachments with what the author reviewed. The CLI holds a per-event lease
from reservation through the daemon reply and terminal receipt. It releases
the link and Board locks before it dispatches the message. The event binding
uses UTF-8 compact JSON with sorted object keys. The displayed evidence includes
the question revision, headline, choice requirements, preview, sorted published
attachment references and input and manifest fingerprints, linked review flag,
and revision-matched published context.

Paseo 0.21.6 and later can deduplicate an interrupted send using its saved durable
message ID and identical payload. Each replay requires matching current
authority, evidence, link generation, receipt lineage and daemon capability.
Long question text is excerpted in the agent message. The saved question and its
evidence binding still use the full text. An interrupted legacy send, a daemon
downgrade or a withdrawn grant leaves the attempt uncertain. **Send again** is a
new authorized event with the same original answer and recipient. An uncertain
earlier attempt may have reached the agent.

The server acknowledges the next event for each source and verifies its binding
or ordered tombstone. Identical acknowledgement retries return the saved proof.
The CLI checks that proof before advancing its local cursor. The proof carries
event coordinates and a receipt binding without answer or message text.
A conflicting local receipt keeps the observed send outcome in private state and
prevents replay. A previously committed server proof can still be recovered in
order. A temporary fetch failure retries from the same cursor on the open stream.
A fresh second Decision for a question with a verified earlier non-delivery
receipt receives its own blocked proof. The first answer and receipt stay on
the Board. The item activity records the block after the proof is committed,
and later Decisions continue in source order. A potentially attempted event
with missing or contradictory evidence remains on hold for review.

Mirror views, answer forms and the requester inbox withhold historic records
or rejected drafts containing contact details. Contact accounts are stored in the
person registry. Work Board routing uses person IDs and displays validated names
after access checks. The CLI and server use the same contact token grammar for
new content, and the server also checks registered handles before projecting
records and authorizing delivery.
Person erasure removes matching historic mirror and inbox content. The server
keeps protected organization-scoped fingerprints and uses them on later
uploads, imports and submissions. Affected question evidence is withheld
while a separate clean question can keep its own reference to the same asset.
Ordered Decision proofs and the safe coordinates of withdrawn or review-required
events remain available. Linked Work Boards check for erasure on unchanged
syncs as well as uploads. `agent-kit board server status` reports pending local
history cleanup. Automatic sync leaves local history intact. To check the
current local export and redact matching fields, run
`agent-kit board server cleanup` from the linked repository as its owner.
The command preserves record IDs, actor routing data, and receipt outcomes.
Cleanup stays pending when a matching value lacks a supported schema position
or an affected Decision still needs its delivery outcome reconciled. Each run
checks a fresh export with the server. Contact checks use the same text rules
in the CLI and server, including logical line breaks and punctuation spans.
The server keeps erased label fingerprints private and supports older
fingerprints.

## Share mock-ups and collect feedback

Link a deliverable to a local design with `agent-kit board link work --design layout`.
In the deliverable's checkout, declare the files to publish in
`design/layout/design.json`. The keys under `mockups` are question IDs.

```json
{
  "mockups": {
    "layout-question": [
      "layout.png",
      {
        "files": ["index.html", "screen.css", "screen.js"],
        "screens": { "main": "index.html" }
      }
    ]
  }
}
```

Files must be regular files relative to that design directory. Images must
be PNG, JPEG or WebP. HTML bundles use declared local HTML, CSS, JavaScript,
raster images and Web fonts. The server validates the bundle and rewrites
its local resource references. For script-driven states in static mode,
include a pre-rendered HTML or raster fixture.

The owner reviews the destination and newly disclosed material before the
first upload. Attachments are published with the snapshot and follow project
access. The owner can comment, place pins, or leave feedback alongside a
Decision. Comments and pins appear in the verified requester's server
inbox. A pin identifies the published attachment and position. HTML pins
also include the screen and viewport, and an element path when the viewer
could identify one.

With a dedicated viewer origin, new links use interactive HTML by default.
The owner can choose `--mockups static` to remove author scripts or
`--mockups off` to leave mock-up files on the machine. To change the policy
for an existing link, run `agent-kit board server mockups static` or
`agent-kit board server mockups interactive`. Interactive mode requires
a fresh disclosure when switching from static. A policy change reaches
the server when the next snapshot succeeds.

Interactive JavaScript runs in an opaque sandbox on a separate site.
It can navigate its own frame, which can expose already-published mock-up
data, the viewer's IP address and the time of viewing. Use static mode
when the project needs to prevent that disclosure.
