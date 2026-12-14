# Preview shares

Run `agent-kit preview share --port 8401` from the host with a loopback HTTP preview. The command prints both the tailnet URL and the local URL, or explains why tailnet sharing is unavailable. Link an existing Board question with `--deliverable SLUG --question q-N` from its repository. For a new question, `board ask --preview-port PORT` creates the share and records a reference. Work Board checks the lease and current Serve route when displaying the preview in the question or design link. If either is unavailable, the question shows the loopback link and the reason.

Before publishing a share, the kit loads the page through its HTTPS URL and fetches up to five same-origin scripts and stylesheets referenced in the HTML. If a request fails or an asset has the wrong media type, the kit reports the failed resource and falls back to loopback. Repeat `preview share` to renew an older lease with the current verification. When attaching an HTTPS design link with `board waiting --design-url`, the kit verifies that exact path and query over HTTPS. If the check fails, the Board leaves the wait unchanged. Before handing the link to the owner, open the exact shared URL in a browser and confirm the page renders and works. Capture review screenshots from that URL.

For blocked development assets, add only the specific tailnet hostname to the appropriate project setting. The kit prints a hint when it identifies these frameworks and leaves project configuration to the operator. See [Next.js `allowedDevOrigins`](https://nextjs.org/docs/app/api-reference/config/next-config-js/allowedDevOrigins) and [Vite `server.allowedHosts`](https://vite.dev/config/server-options#server-allowedhosts).

The host needs Tailscale Serve with HTTPS and access to `lsof` and `ps`. Sharing checks the local Tailscale status for a running client, one visible user and no shared devices. The local view reflects the users and devices visible under the tailnet policy. Use this on a personal tailnet where you control access. See [Tailscale Serve](https://tailscale.com/docs/reference/tailscale-cli/serve).

In `machine.toml`, the defaults are:

```toml
[preview]
tailnet = "auto"  # Set to "off" to use loopback only.
max_lifetime_hours = 24
helper_port = 8400
```

Serve points to a separate kit-owned loopback proxy. The proxy and Work Board check the full Serve configuration for exactly one route to the proxy, on the registered HTTPS port and path, with Funnel disabled for that route. A second route to the reserved proxy port blocks forwarding and makes Work Board use loopback. The proxy forwards GET and HEAD, rejects upgrades, and removes Impeccable’s injected live script and token from HTML. It accepts a single relative `Location` header that stays on the preview origin. Other locations return HTTP 502. Port 8400, the configured helper port, and any explicitly supplied live helper port are reserved. A failed helper probe stops sharing.

The worker stops at expiry, when the lease is revoked, or when the backend listener’s PID or process start time changes. Switching `preview.tailnet` to `off` stops existing workers and schedules route cleanup. The kit keeps the proxy port reserved while a stale route may still point to it. `agent-kit preview list` shows lease age, expiry, and conflicts. Repeat `preview share` on the same port to renew it. `preview unshare --port PORT` revokes the lease and attempts to remove its route. Share, list, and Board stale checks sweep expired leases and closed or answered work. Board answer, resolve, and done also schedule cleanup.

A mixed Serve configuration or Funnel on an owned port is a conflict. The kit revokes forwarding and keeps the ledger entry and reservation while a route to that proxy exists. Resolve the external conflict before retrying cleanup.

## Accepted limits for live previews

- A foreign change on the same Serve port can land between the kit’s final check and the Tailscale CLI write. Make changes to that port one at a time. The CLI has its own revision check, and there is no supported way for the kit to pass in the revision it inspected earlier. See [the LocalAPI client contract](https://github.com/tailscale/tailscale/blob/main/client/local/serve.go).
- After a host restart or forced termination of the port guard, a restored Serve route can reach whatever later binds the proxy port until the next sweep. Run `agent-kit preview list` after Tailscale starts to sweep stale routes.
- A live-edit token may appear in JavaScript or in the page’s initial application state. The token can be used only with loopback access to the live helper. The HTTPS link provides no access to that helper.
- A GET request can trigger side effects in the development server. Use test data for shared previews.

## Live editing over SSH

If the live script is injected only on a subpage, pass its `serverPort` with `board ask --preview-helper-port PORT` or `preview share --helper-port PORT`. The kit checks that the helper is active on loopback. HTTPS stays view only. When the host’s Remote Login is reachable over the tailnet, the question prints a client command and a manual SSH alternative. If Remote Login is unavailable, live editing is host-only.

On the review device, run `agent-kit preview connect --host owner@host.example.ts.net`. Add `--port PORT` to choose a preview directly. The client discovers the active shares, forwards only the chosen preview and its helper, and opens `http://localhost:PORT/`. Use `--all` to forward every listed preview and helper. If you omit `--host`, the client uses `AGENT_KIT_PREVIEW_HOST` or prompts for the Remote Login account. It checks for local port conflicts and closes the tunnel on Ctrl-C.

If the review device has Python 3 and SSH, copy [the standalone client](../tools/preview_connect.py) or fetch its source using the command in the Board question. Save it as `preview-connect.py` and run `python3 preview-connect.py --host owner@host.example.ts.net`. The client initiates SSH from the review device and binds the forwards to its loopback interface.
