# Cloudron package

The manifest declares the `oidc`, `postgresql` and `localstorage` addons. Cloudron supplies its HTTPS origin and OIDC client settings. The server requires these settings and the PostgreSQL URL at startup. Cloudron sign-in goes through the OIDC addon, and enrollment in Work Board still follows the first-owner subject and invitation rules in the [self-hosting guide](self-hosting.md). Cloudron's reverse proxy and TLS protect ingress. An optional outer proxyAuth layer can be added by an operator who controls the manifest.

## Local build

From the repository root, build the image from the Git checkout.

```sh
docker build --platform linux/amd64 -t work-board-cloudron:local -f server/Dockerfile.cloudron .
```

The app runs as `cloudron` with a read-only application filesystem. PostgreSQL holds the app state and Cloudron includes the database in its app backups. `/app/data` is available for app storage.

## First installation after publication approval

After the operator approves publication, tag and push the reviewed image to a registry Cloudron can read. Authenticate the Cloudron CLI using your instance, and run from `server/` so it uses `CloudronManifest.json`.

```sh
cloudron login
cloudron install --image registry.example.test/work-board:reviewed-version \
  --location board.example.test \
  --env AGENT_KIT_FIRST_OWNER_PROVIDER=oidc AGENT_KIT_FIRST_OWNER_SUBJECT=OWNER_SUBJECT
```

Replace `OWNER_SUBJECT` with the exact OIDC subject of the approved first owner. Cloudron login alone does not grant application membership. For a pre-login database, supply the existing org, project and owner settings described in the self-hosting guide before the first sign-in. Run the initial import using a synthetic board and the authenticated instructions in the self-hosting guide.

Use Cloudron's app backup and restore workflow for PostgreSQL and app storage. Test restoration into an isolated location before promoting real data. Back up before replacing the image and keep the previous reviewed image available.

Raster and static HTML mock-up feedback work on the dashboard origin.
Interactive HTML requires the separate HTTPS site and routing described
in the [self-hosting guide](self-hosting.md#optional-interactive-mock-up-origin).
