#!/bin/sh
set -eu
if [ -n "${AGENT_KIT_TEST_POSTGRES_URL:-}" ]; then
    exec npm test
fi
root=$(CDPATH= cd -- "$(dirname "$0")/.." && pwd)
cd "$root"
docker info --format '{{.ServerVersion}}' >/dev/null
db=
cleanup() {
    if [ -n "$db" ]; then docker rm -f "$db" >/dev/null; fi
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
db=$(docker run --detach --rm --publish 127.0.0.1::5432 \
    -e POSTGRES_USER=fixture -e POSTGRES_DB=fixture -e POSTGRES_HOST_AUTH_METHOD=trust postgres:18-alpine)
address=$(docker port "$db" 5432/tcp)
tries=0
while ! docker exec "$db" pg_isready -h 127.0.0.1 -U fixture -d fixture >/dev/null 2>&1; do
    tries=$((tries + 1))
    if [ "$tries" -ge 60 ]; then echo "PostgreSQL fixture did not become ready" >&2; exit 1; fi
    sleep 1
done
AGENT_KIT_TEST_POSTGRES_URL="postgresql://fixture@${address}/fixture" npm test
