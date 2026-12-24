#!/bin/sh
set -eu
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
mkdir "$TMP/bin"
cat > "$TMP/bin/gh" <<'SH'
#!/bin/sh
case "$*" in
  "pr view 7 -R owner/repo --json headRefOid")
    n=0; [ -f "$STATE/head-count" ] && n=$(cat "$STATE/head-count")
    n=$((n+1)); echo "$n" > "$STATE/head-count"
    head=aaaaaaaa; [ "${MODE:-}" = superseded ] && [ "$n" -ge 2 ] && head=bbbbbbbb
    printf '{"headRefOid":"%s"}\n' "$head" ;;
  "pr checks 7 -R owner/repo --json name,state,bucket,link,workflow" | "pr checks 7 -R owner/repo --required --json name,state,bucket,link,workflow")
    if [ "${MODE:-}" = red ]; then
      printf '[{"name":"unit","bucket":"fail"},{"name":"slow","bucket":"pending"}]\n'
      exit 1
    fi
    printf '[{"name":"CI","state":"IN_PROGRESS","bucket":"pending","link":"https://example.test/run"}]\n' ;;
  *) echo "unexpected gh args: $*" >&2; exit 2 ;;
esac
SH
cat > "$TMP/bin/paseo" <<'SH'
#!/bin/sh
case "$1" in
  inspect) printf '{"Id":"agent","Status":"idle","Archived":false}\n' ;;
  send) echo "$*" >> "$STATE/paseo" ;;
  *) exit 2 ;;
esac
SH
chmod +x "$TMP/bin/gh" "$TMP/bin/paseo"
# Keep project discovery and notifier state inside the fixture, even when the
# release gate invokes this script from a registered worktree.
cd "$TMP"
mkdir "$TMP/home"
unset GIT_DIR GIT_WORK_TREE GIT_COMMON_DIR GIT_CONFIG_COUNT GIT_CONFIG_PARAMETERS
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1
export GIT_CEILING_DIRECTORIES="$(pwd -P)"
unset PASEO_HOST PASEO_SERVER_URL PASEO_AGENT_ID PASEO_WORKSPACE_ID PASEO_DAEMON_PASSWORD
export HOME="$TMP/home" XDG_CONFIG_HOME="$TMP/xdg-config"
export XDG_DATA_HOME="$TMP/xdg-data" XDG_STATE_HOME="$TMP/xdg-state"
export AGENT_KIT_CONFIG_HOME="$TMP/kit-config" PASEO_HOME="$TMP/paseo"
export PATH="$TMP/bin:$PATH" STATE="$TMP" HEAVY_STATE_DIR="$TMP/heavy-state"
export PR_WATCH_LOG_DIR="$TMP/pr-watch"

python3 "$ROOT/tools/pr-watch" --help >/dev/null
if python3 "$ROOT/tools/pr-watch" --repo owner/repo --pr x --notify agent >/dev/null 2>&1; then
  echo "invalid argument accepted" >&2; exit 1
fi

MODE=superseded python3 "$ROOT/tools/pr-watch" --repo owner/repo --pr 7 --notify agent \
  --timeout 0s --review-wait 0s --dry-run > "$TMP/superseded"
grep -q 'Overall: superseded head' "$TMP/superseded"

rm -f "$TMP/head-count"
MODE=red python3 "$ROOT/tools/pr-watch" --repo owner/repo --pr 7 --notify agent \
  --review-wait 30m --dry-run > "$TMP/red"
grep -q 'Overall: fail' "$TMP/red"
grep -q 'Remaining checks were not awaited: slow' "$TMP/red"
grep -q 'review phase skipped for red head' "$TMP/red"
MODE=red python3 "$ROOT/tools/pr-watch" --repo owner/repo --pr 7 --notify agent \
  --no-fail-fast --timeout 0s --review-wait 0s --dry-run > "$TMP/no-fail-fast"
grep -q 'Overall: timeout' "$TMP/no-fail-fast"

python3 "$ROOT/tools/pr-watch" --repo owner/repo --pr 7 --notify agent \
  --timeout 0s --review-wait 0s --dry-run > "$TMP/timeout"
grep -q 'Overall: timeout' "$TMP/timeout"

python3 - "$ROOT/tools/pr-watch" <<'PY'
import importlib.machinery, importlib.util, sys
loader = importlib.machinery.SourceFileLoader("watch", sys.argv[1])
spec = importlib.util.spec_from_loader(loader.name, loader)
mod = importlib.util.module_from_spec(spec); loader.exec_module(mod)
msg = mod.make_report("owner/repo", 7, "abc", "fail",
                      [{"name": "CI", "link": "https://x"}], skip_review=True)
assert "owner/repo#7" in msg and "Overall: fail" in msg
assert "Failing check: CI" in msg and "review phase skipped" in msg
assert len(msg.encode()) < 4000
PY
python3 "$ROOT/tools/pr-watch" --repo owner/repo --pr 7 --notify agent \
  --timeout 0s --review-wait 0s
[ "$(grep -c '^send agent ' "$STATE/paseo")" -eq 1 ]
grep -q -- '--no-wait' "$STATE/paseo"
echo "pr-watch tests passed"
