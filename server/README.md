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

To enable server answers, select **Receive server answers** when creating the
token and pass `--server-person PERSON_ID` at link time. The owner can read
the verified person ID from the signed-in `/session` response. The plugin
matches that ID to the configured local project owner and applies the answer
through the local Work Board. Local answers and withdrawals take precedence.
The companion plugin handles receiving independently of Claude or Codex.

Paseo 0.21.6 and later use durable message IDs to deduplicate retried answer
delivery. On older daemons, an interrupted send can leave delivery uncertain.
The owner can explicitly choose **Send again**, which records a new delivery
attempt. An uncertain attempt may have already reached the agent.
