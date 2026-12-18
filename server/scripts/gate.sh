#!/bin/sh
set -eu
if [ -n "${AGENT_KIT_TEST_POSTGRES_URL:-}" ]; then
    exec npm test
fi
exec agent-kit heavy container -- sh scripts/postgres-test.sh
