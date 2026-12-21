# Work Board server

The server reads and writes the Work Board JSON contract. It requires Node 24 or later. A direct run binds to 127.0.0.1 and can use synthetic fixture mode.

```sh
cd server
npm ci --ignore-scripts --no-audit --no-fund
AGENT_KIT_FIXTURES=1 npm start
```

The fixture project is `org-alpha/project-beta`. Send a JSON object with `fixture: true` and a `board` to `PUT /orgs/org-alpha/projects/project-beta/boards/machine-alpha`. GET at the same path returns normalized board JSON. The source name identifies the originating layout, and shared board record IDs deduplicate within a project. Conflicting imports return HTTP 409. Imports start disabled unless explicitly enabled as fixtures or authorized by login.

Run `npm test`, `npm run typecheck` and `npm run drift` in this directory. `npm run test:gate` runs the SQLite and PostgreSQL proof matrix and the SQLite-to-PostgreSQL transfer. It uses a disposable PostgreSQL container unless a dedicated fixture URL is supplied. Run the tests through the kit scheduler in a kit workspace.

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
The plugin can still report delivery it already recorded. Delivery works
with Claude, Codex, or both.

Upgrade the server and Work Board plugin together. The server keeps
acknowledged legacy responses as history and marks outstanding pending or
uncertain legacy deliveries **Review and resubmit**. Review those responses
before submitting a new Decision or Input. The new plugin waits for a
compatible server before accepting server Decisions.

Paseo 0.21.6 and later use durable message IDs to deduplicate retried answer
delivery. The Work Board plugin uses the host's Paseo client at runtime, so
plugin reloads require no plugin-local npm install. On older daemons, an
interrupted send can leave delivery uncertain.
The uncertain outcome persists across daemon upgrades.
The owner can explicitly choose **Send again**, which records a new delivery
attempt. An uncertain attempt may have already reached the agent.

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
