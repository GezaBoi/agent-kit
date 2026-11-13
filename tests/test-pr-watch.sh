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
export PATH="$TMP/bin:$PATH" STATE="$TMP" HEAVY_STATE_DIR="$TMP/heavy-state"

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
msg = mod.make_report("owner/repo", 7, "abc", "fail", [{"name":"CI", "link":"https://x"}], [("Issue", "P1")], 1800)
assert "owner/repo#7" in msg and "Overall: fail" in msg
assert "Failing check: CI" in msg and "Codex reviews: 1 finding(s)" in msg and "P1" in msg
assert len(msg.encode()) < 4000
head = "a" * 40
def comment(status, sha=head, login="chatgpt-codex-connector[bot]"):
    return {"user": {"login": login}, "body": 'Codex review\n<!-- codex-review-state:v1 {"code_review":{"commit_sha":"%s","has_any_findings":false,"has_unresolved_findings":false,"status":%s},"security_review":{}} -->' % (sha, status)}
running = mod.review_state([comment('"running"')], head)
assert running[0] and running[1]["status"] == "running"
# A running summary is not completion, even though the old summary heuristic would have stopped.
assert not mod.review_done([("Codex review", "summary")], running)
assert not mod.review_done([], mod.review_state([comment('"completed"', sha="b" * 40)], head))
assert mod.review_state([comment('"completed"', login="someone")], head) == (False, None)
done = mod.review_state([comment('"completed"')], head)
assert mod.review_done([], done)
assert mod.review_done([("x", "summary")], (False, None)) and not mod.review_done([], (False, None))
assert "still running" in mod.make_report("o/r", 7, head, "pass", [], [], 1800, running)
assert "Codex review: completed — any findings: False, unresolved: False" in mod.make_report("o/r", 7, head, "pass", [], [], 1800, done)
assert "no state for this head" in mod.make_report("o/r", 7, head, "pass", [], [], 1800, (True, None))
PY
python3 "$ROOT/tools/pr-watch" --repo owner/repo --pr 7 --notify agent \
  --timeout 0s --review-wait 0s
[ "$(grep -c '^send agent ' "$STATE/paseo")" -eq 1 ]
grep -q -- '--no-wait' "$STATE/paseo"
echo "pr-watch tests passed"
