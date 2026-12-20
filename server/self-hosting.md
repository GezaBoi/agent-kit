# Self-host Work Board

Use a Git checkout and Docker Engine 28 or later. Set up a TLS reverse proxy for a dedicated hostname, such as `https://board.example.test`. Keep the application's upstream port off public interfaces. The Compose example publishes port 8080 on the host's IPv4 loopback interface and persists SQLite on a named volume.

## Configure login and start

1. Configure an OIDC application with callback `https://board.example.test/auth/oidc/callback` or a GitHub OAuth App with callback `https://board.example.test/auth/github/callback`.
2. Find the initial owner's exact provider subject. Use the OIDC `sub` from the configured issuer, or the GitHub account's numeric user ID. Ownership is assigned only when that identity completes login. A different first visitor receives no account.
3. Set the following in the host environment or an untracked, permission-restricted Compose environment file. Set the credential variables for the provider you configured.

   | Variable | Value |
   | --- | --- |
   | `AGENT_KIT_PUBLIC_ORIGIN` | Exact public HTTPS origin |
   | `AGENT_KIT_FIRST_OWNER_PROVIDER` | `oidc` or `github` |
   | `AGENT_KIT_FIRST_OWNER_SUBJECT` | Provider subject from step 2 |
   | `AGENT_KIT_OIDC_ISSUER`, `AGENT_KIT_OIDC_CLIENT_ID`, `AGENT_KIT_OIDC_CLIENT_SECRET` | OIDC issuer and client credentials |
   | `AGENT_KIT_GITHUB_CLIENT_ID`, `AGENT_KIT_GITHUB_CLIENT_SECRET` | GitHub OAuth client credentials |
   | `AGENT_KIT_TRUST_PROXY` | Optional comma-separated proxy IPs or CIDRs. Use the actual peer addresses seen by the app. |
   | `DATABASE_URL` | Optional PostgreSQL connection URL, reachable from the container. SQLite is the default. |

   A custom deployment can supply OAuth client secrets through the corresponding `_FILE` variables with a mounted secret file. The Compose example forwards the environment-variable form. Keep OAuth secrets and database URLs outside your image and source repository.

4. Direct the proxy to `127.0.0.1:8080`. For example, on a host already running Caddy, the optional Caddy site block is:

   ```caddyfile
   board.example.test {
       reverse_proxy 127.0.0.1:8080
   }
   ```

5. From `server/`, run `docker compose up --build -d` and open the configured HTTPS origin. Confirm that the login page is available through the proxy before sending an invite. The packaged application requires login and rejects direct fixture mode.

## Add members and import boards

After signing in, `GET /session` returns the person ID and the request CSRF value for that session. Authenticated mutations require the session cookie, an `Origin` header equal to the configured HTTPS origin and `X-CSRF-Token` with that value. Browser requests made from the application origin supply the Origin automatically.

- An owner or project admin can issue an invitation with `POST /invites` and JSON `{"name":"member"}`, or supply `{"person":"existing-person-id"}` to enroll an existing non-privileged person who has never signed in. Invitations cannot link an additional login to an owner, admin or already enrolled person. The app checks eligibility when the invite is issued and again when it is redeemed. Share the returned token privately. The recipient enters it on the login page and signs in through a configured provider. Invitations expire after one hour and can be used once.
- An owner can change a member's role with `PUT /members/<person-id>/role` and JSON `{"role":"admin"}` or `{"role":"member"}`.
- An owner or admin with project membership imports by sending `{"board":…}` to `PUT /orgs/work-board/projects/work-board/boards/<source>`. Preserve the source name on retries. GET at that path requires project membership and returns the normalized board. Use `POST /logout` with CSRF to revoke the session. Sessions expire after 30 minutes idle or 12 hours total.

## Backups and upgrades

For SQLite, stop the service before copying the named volume or use SQLite's online backup API with the app running. For PostgreSQL, use the database operator's consistent backup tooling. Verify restore into a separate instance before upgrades, preserving person and membership data along with boards. An exported board alone covers board data and references. Registry state and enrollment require a database backup.

To enable login on a database created before login support, set `AGENT_KIT_ORG` and `AGENT_KIT_PROJECT` to the stored IDs and set `AGENT_KIT_EXISTING_OWNER_ID` to the existing owner GlobalId. That person must already be an active org owner and a member of the configured project. The configured provider subject can bind to that person once after a successful login. Remove `AGENT_KIT_EXISTING_OWNER_ID` after the binding. Existing registry verification flags do not confer login. Previously issued provisional sessions and invites must be recreated, and eligible existing members enroll through a fresh invite. Existing admins can be temporarily changed to members for their enrollment and have their role restored after signing in. The application records provider-challenge enrollment separately from linked-account verification. A separate account-recovery procedure is required for changing the initial owner's login identity.

For an upgrade, stop writes, take a backup, check out the reviewed revision, then rebuild and restart with the same volume or database. Migrations run before the service starts. Restore the matching backup if a rollback requires the previous schema.

## Optional interactive mock-up origin

Without a viewer origin, the server provides raster feedback and static
HTML previews. To enable interactive HTML, set `AGENT_KIT_MOCKUP_ORIGIN`
to a dedicated HTTPS origin on a different registrable site from
`AGENT_KIT_PUBLIC_ORIGIN`, for example `https://viewer.preview.test` for
a dashboard at `https://board.example.test`. Route that host to the same
backend with its original Host header and allow only `/mockup-viewer/`.
Keep the viewer site dedicated to these routes. The dashboard owns the
session and authorizes each viewer launch.
