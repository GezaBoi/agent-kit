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
