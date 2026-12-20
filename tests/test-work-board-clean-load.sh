#!/bin/sh
set -eu

scratch=$(mktemp -d)
daemon_pid=
cleanup() {
    if [ -n "$daemon_pid" ]; then
        kill -TERM "$daemon_pid" 2>/dev/null || true
        wait "$daemon_pid" || true
    fi
    rm -rf "$scratch"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
umask 077

# Copy the candidate's committed plugin only, even if its checkout has already
# run npm ci. An isolated daemon exercises the same compiler as a user reload.
git archive --output="$scratch/plugin.tar" HEAD plugins/work-board
tar -xf "$scratch/plugin.tar" -C "$scratch"
plugin="$scratch/plugins/work-board"
test ! -e "$plugin/node_modules"

unset PASEO_AGENT_ID PASEO_HOST PASEO_SERVER_URL PASEO_WORKSPACE_ID PASEO_DAEMON_PASSWORD NODE_PATH
unset AGENT_KIT_STATE_HOME AGENT_KIT_BOARD_HOME
export PASEO_HOME="$scratch/daemon" PASEO_LISTEN=127.0.0.1:0 PASEO_RELAY_ENABLED=false
export XDG_STATE_HOME="$scratch/state" XDG_CONFIG_HOME="$scratch/xdg-config"
export AGENT_KIT_CONFIG_HOME="$scratch/kit-config" AGENT_KIT_BOARD_REMINDER_AUTOSTART=0
mkdir -p "$PASEO_HOME"

python3 - "$plugin" "$PASEO_HOME/config.json" <<'PY'
import json
from pathlib import Path
import sys

plugin, config = sys.argv[1:]
Path(config).write_text(json.dumps({
    'version': 1,
    'pluginsEnabled': True,
    'plugins': {'work-board': {'source': 'directory', 'path': plugin, 'enabled': True}},
    'daemon': {'relay': {'enabled': False}},
}))
PY

paseo daemon run --home "$PASEO_HOME" >"$scratch/daemon.log" 2>&1 &
daemon_pid=$!
for attempt in $(seq 1 50); do
    if paseo plugin ls work-board --home "$PASEO_HOME" --json >"$scratch/plugin.json" 2>/dev/null; then
        break
    fi
    if ! kill -0 "$daemon_pid" 2>/dev/null; then
        cat "$scratch/daemon.log" >&2
        exit 1
    fi
    sleep 0.3
done
if ! paseo plugin reload work-board --home "$PASEO_HOME" --json; then
    cat "$scratch/plugin.json" "$scratch/daemon.log" >&2
    exit 1
fi
paseo plugin ls work-board --home "$PASEO_HOME" --json >"$scratch/plugin.json"
python3 - "$scratch/plugin.json" <<'PY'
import json
from pathlib import Path
import sys

result = json.loads(Path(sys.argv[1]).read_text())
assert isinstance(result, list) and len(result) == 1 and result[0]['status'] == 'running', result
PY
test ! -e "$plugin/node_modules"
