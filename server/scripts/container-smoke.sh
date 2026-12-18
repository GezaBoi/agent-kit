#!/bin/sh
set -eu
root=$(CDPATH= cd -- "$(dirname "$0")/../.." && pwd)
cd "$root"
docker info --format '{{.ServerVersion}}' >/dev/null
suffix=$$
image="agent-kit-server-smoke:$suffix"
network="agent-kit-server-smoke-$suffix"
volume="$network"
db=
service=
cleanup() {
    if [ -n "$service" ]; then docker rm -f "$service" >/dev/null 2>&1 || :; fi
    if [ -n "$db" ]; then docker rm -f "$db" >/dev/null 2>&1 || :; fi
    docker volume rm "$volume" >/dev/null 2>&1 || :
    docker network rm "$network" >/dev/null 2>&1 || :
    docker image rm "$image" >/dev/null 2>&1 || :
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
docker build --quiet -t "$image" -f server/Dockerfile .
docker network create "$network" >/dev/null
docker volume create "$volume" >/dev/null
if docker run --rm "$image"; then
    echo "Packaged server accepted no-login mode" >&2
    exit 1
fi

run() {
    # The app port is deliberately not published. Requests run inside the test namespace.
    service=$(docker run --detach --rm --network "$network" --volume "$volume:/app/data" \
        -e AGENT_KIT_MODE=proxy -e AGENT_KIT_AUTH_PROXY=1 -e AGENT_KIT_FIXTURES=1 "$@" "$image")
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
        const url = "http://127.0.0.1:8080/orgs/org-alpha/projects/project-beta/boards/machine-alpha";
        if (process.argv[1] === "import") {
            const response = await fetch(url, {
                method: "PUT",
                headers: { "content-type": "application/json" },
                body: JSON.stringify({ fixture: true, board }),
            });
            assert.equal(response.status, 200, await response.text());
        }
        const response = await fetch(url);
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
restart_case
db=$(docker run --detach --rm --network "$network" --network-alias postgres \
    -e POSTGRES_USER=fixture -e POSTGRES_DB=fixture -e POSTGRES_HOST_AUTH_METHOD=trust postgres:18-alpine)
count=0
until docker exec "$db" pg_isready -h 127.0.0.1 -U fixture -d fixture >/dev/null 2>&1; do
    count=$((count + 1))
    if [ "$count" -ge 60 ]; then exit 1; fi
    sleep 1
done
restart_case -e DATABASE_URL=postgresql://fixture@postgres/fixture
