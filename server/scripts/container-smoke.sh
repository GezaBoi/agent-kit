#!/bin/sh
set -eu
root=$(CDPATH= cd -- "$(dirname "$0")/../.." && pwd)
cd "$root"
docker info --format '{{.ServerVersion}}' >/dev/null
suffix=$$
image="agent-kit-server-smoke:$suffix"
cloudron_image="agent-kit-server-cloudron-smoke:$suffix"
network="agent-kit-server-smoke-$suffix"
volume="$network"
workspace=$(mktemp -d)
db=
service=
provider=
cleanup() {
    if [ -n "$service" ]; then docker rm -f "$service" >/dev/null 2>&1 || :; fi
    if [ -n "$db" ]; then docker rm -f "$db" >/dev/null 2>&1 || :; fi
    if [ -n "$provider" ]; then docker rm -f "$provider" >/dev/null 2>&1 || :; fi
    docker volume rm "$volume" >/dev/null 2>&1 || :
    docker network rm "$network" >/dev/null 2>&1 || :
    docker image rm "$image" >/dev/null 2>&1 || :
    docker image rm "$cloudron_image" >/dev/null 2>&1 || :
    rm -rf "$workspace"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj '/CN=mock-oidc' \
    -addext 'subjectAltName=DNS:mock-oidc' -keyout "$workspace/key.pem" -out "$workspace/cert.pem" >/dev/null 2>&1
docker build --quiet -t "$image" -f server/Dockerfile .
docker build --quiet -t "$cloudron_image" -f server/Dockerfile.cloudron .
docker run --rm --entrypoint test "$image" -r /app/tools/board-contact.json
docker run --rm --entrypoint test "$cloudron_image" -r /app/code/tools/board-contact.json
docker network create "$network" >/dev/null
docker volume create "$volume" >/dev/null
if docker run --rm "$image"; then
    echo "Packaged server accepted no-login mode" >&2
    exit 1
fi
if docker run --rm -e AGENT_KIT_MODE=local "$image"; then
    echo "Packaged server accepted direct fixture mode" >&2
    exit 1
fi
provider=$(docker run --detach --rm --network "$network" --network-alias mock-oidc \
    --volume "$workspace:/tls:ro" --volume "$root/server/test/mock-provider.ts:/mock-provider.ts:ro" \
    -e NODE_EXTRA_CA_CERTS=/tls/cert.pem node:24-bookworm-slim node /mock-provider.ts --container)
count=0
until docker exec "$provider" node -e "fetch('https://mock-oidc:8443/keys').then(r=>{if(!r.ok)process.exitCode=1}).catch(()=>process.exitCode=1)" >/dev/null 2>&1; do
    count=$((count + 1))
    if [ "$count" -ge 60 ]; then docker logs "$provider"; exit 1; fi
    sleep 1
done

run() {
    target=$1
    shift
    # All requests stay inside the test network. No app, database, or OAuth port is published.
    service=$(docker run --detach --rm --network "$network" --volume "$volume:/app/data" \
        --volume "$workspace/cert.pem:/tls/cert.pem:ro" -e NODE_EXTRA_CA_CERTS=/tls/cert.pem \
        -e AGENT_KIT_PUBLIC_ORIGIN=https://board.example.test \
        -e AGENT_KIT_FIRST_OWNER_PROVIDER=oidc -e AGENT_KIT_FIRST_OWNER_SUBJECT=fixture-owner \
        -e AGENT_KIT_OIDC_ISSUER=https://mock-oidc:8443 -e AGENT_KIT_OIDC_CLIENT_ID=fixture-client \
        -e AGENT_KIT_OIDC_CLIENT_SECRET=fixture-client-secret "$@" "$target")
    count=0
    until docker exec "$service" node -e "fetch('http://127.0.0.1:8080/health').then(r=>{if(!r.ok)process.exitCode=1}).catch(()=>process.exitCode=1)" >/dev/null 2>&1; do
        count=$((count + 1))
        if [ "$count" -ge 60 ]; then docker logs "$service"; exit 1; fi
        sleep 1
    done
}

request() {
    node --input-type=module -e "import {fixture} from './server/test/fixture.ts'; process.stdout.write(JSON.stringify(fixture('kit')))" |
    docker exec -i "$service" node --input-type=module -e '
        import assert from "node:assert/strict";
        import { readFileSync } from "node:fs";
        const board = JSON.parse(readFileSync(0, "utf8"));
        const server = "http://127.0.0.1:8080";
        const origin = "https://board.example.test";
        const url = server + "/orgs/work-board/projects/work-board/boards/machine-alpha";
        const cookie = (response, name) => response.headers.getSetCookie().find(c => c.startsWith(name + "="))?.split(";")[0];
        assert.equal((await fetch(url)).status, 401);
        const start = await fetch(server + "/auth/oidc/start", { redirect: "manual" });
        assert.equal(start.status, 303);
        const authorized = await fetch(start.headers.get("location"), { redirect: "manual" });
        assert.equal(authorized.status, 302);
        const callback = await fetch(authorized.headers.get("location").replace(origin, server), {
            redirect: "manual", headers: { cookie: cookie(start, "__Host-agent-kit-oauth") },
        });
        assert.equal(callback.status, 303, await callback.text());
        const session = cookie(callback, "__Host-agent-kit-session");
        const identity = await (await fetch(server + "/session", { headers: { cookie: session } })).json();
        if (process.argv[1] === "import") {
            const response = await fetch(url, {
                method: "PUT",
                headers: { cookie: session, origin, "content-type": "application/json", "x-csrf-token": identity.csrf },
                body: JSON.stringify({ board }),
            });
            assert.equal(response.status, 200, await response.text());
        }
        const mirror = server + "/orgs/work-board/projects/work-board/mirrors/11111111-1111-4111-8111-111111111111";
        const manage = { cookie: session, origin, "content-type": "application/json", "x-csrf-token": identity.csrf };
        const issue = await fetch(server + "/mirror-grants", {
            method: "POST", headers: manage, body: JSON.stringify({ label: "fixture", projects: ["work-board"] }),
        });
        assert.equal(issue.status, 201);
        const grant = await issue.json();
        const bearer = { authorization: "Bearer " + grant.token, "content-type": "application/json" };
        if (process.argv[1] === "import") {
            const push = revision => fetch(mirror, {
                method: "PUT", headers: bearer, body: JSON.stringify({ board, machine: "fixture", revision }),
            });
            assert.equal((await (await push(0)).json()).revision, 1);
            assert.equal((await (await push(1)).json()).revision, 1);
            assert.equal((await push(0)).status, 409);
            const revoked = await fetch(server + "/mirror-grants/" + grant.id, {
                method: "DELETE", headers: { cookie: session, origin, "x-csrf-token": identity.csrf },
            });
            assert.equal(revoked.status, 204);
            assert.equal((await push(1)).status, 401);
        } else {
            const stored = await fetch(mirror, { headers: bearer });
            assert.equal(stored.status, 200);
            assert.deepEqual((await stored.json()).board, board);
        }
        const response = await fetch(url, { headers: { cookie: session } });
        assert.equal(response.status, 200);
        assert.deepEqual(await response.json(), board);
    ' "$1"
}

restart_case() {
    run "$@"
    request import
    docker stop "$service" >/dev/null
    service=
    run "$@"
    request export
    docker stop "$service" >/dev/null
    service=
}
restart_case "$image"
db=$(docker run --detach --rm --network "$network" --network-alias postgres \
    -e POSTGRES_USER=fixture -e POSTGRES_DB=fixture -e POSTGRES_HOST_AUTH_METHOD=trust postgres:18-alpine)
count=0
until docker exec "$db" pg_isready -h 127.0.0.1 -U fixture -d fixture >/dev/null 2>&1; do
    count=$((count + 1))
    if [ "$count" -ge 60 ]; then exit 1; fi
    sleep 1
done
restart_case "$image" -e DATABASE_URL=postgresql://fixture@postgres/fixture
run "$cloudron_image" -e CLOUDRON_POSTGRESQL_URL=postgresql://fixture@postgres/fixture \
    -e CLOUDRON_APP_ORIGIN=https://board.example.test \
    -e CLOUDRON_OIDC_ISSUER=https://mock-oidc:8443 -e CLOUDRON_OIDC_CLIENT_ID=fixture-client \
    -e CLOUDRON_OIDC_CLIENT_SECRET=fixture-client-secret
request export
