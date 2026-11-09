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
export PATH="$TMP/bin:$PATH" STATE="$TMP" HEAVY_STATE_DIR="$TMP/heavy-state"

python3 "$ROOT/tools/pr-watch" --help >/dev/null
if python3 "$ROOT/tools/pr-watch" --repo owner/repo --pr x --notify agent >/dev/null 2>&1; then
  echo "invalid argument accepted" >&2; exit 1
fi

MODE=superseded python3 "$ROOT/tools/pr-watch" --repo owner/repo --pr 7 --notify agent \
  --timeout 0s --review-wait 0s --dry-run > "$TMP/superseded"
grep -q 'Overall: superseded head' "$TMP/superseded"

rm -f "$TMP/head-count"
python3 "$ROOT/tools/pr-watch" --repo owner/repo --pr 7 --notify agent \
  --timeout 0s --review-wait 0s --dry-run > "$TMP/timeout"
grep -q 'Overall: timeout' "$TMP/timeout"

python3 - "$ROOT/tools/pr-watch" <<'PY'
import importlib.machinery, importlib.util, sys
loader = importlib.machinery.SourceFileLoader("watch", sys.argv[1])
spec = importlib.util.spec_from_loader(loader.name, loader)
mod = importlib.util.module_from_spec(spec); loader.exec_module(mod)
msg = mod.make_report("owner/repo", 7, "abc", "fail", [{"name":"CI", "link":"https://x"}], [("Issue", "P1")], 1800)
assert "owner/repo#7" in msg and "Overall: fail" in msg
assert "Failing check: CI" in msg and "Codex reviews: 1 finding(s)" in msg and "P1" in msg
assert len(msg.encode()) < 4000
PY
python3 "$ROOT/tools/pr-watch" --repo owner/repo --pr 7 --notify agent \
  --timeout 0s --review-wait 0s
[ "$(grep -c '^send agent ' "$STATE/paseo")" -eq 1 ]
grep -q -- '--no-wait' "$STATE/paseo"
echo "pr-watch tests passed"
