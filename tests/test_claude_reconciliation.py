import datetime as dt
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tools import context_audit, usage_report
from tools.usage_records import ReadDiagnostics, transcript_streams


STAMP = "2024-06-12T12:00:00Z"


def assistant(message_id, output, *, request=None, timestamp=STAMP, usage=None, content=(), **metadata):
    return {
        "type": "assistant", "timestamp": timestamp, "requestId": request,
        "message": {"id": message_id, "model": "sonnet", "content": list(content),
                    "usage": {"output_tokens": output, **(usage or {})}},
        **metadata,
    }


def cached(key, output, *, timestamp=STAMP, provider="claude-code", breakdown=None, **metadata):
    return {
        "providerId": provider, "model": "sonnet", "timestamp": timestamp, "dedupKey": key,
        "breakdown": {"outputTokens": output, **(breakdown or {})}, **metadata,
    }


class ClaudeReconciliationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.project = self.home / ".claude/projects/example"
        self.paseo = self.home / ".paseo"
        self.args = SimpleNamespace(home=str(self.home), since="2024-06-12", until="2024-06-12", compare=None)

    def transcript(self, relative, *records):
        path = self.home / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
        return path

    def claude(self, relative, *records):
        return self.transcript(self.project / relative, *records)

    def write_json(self, relative, value):
        path = self.paseo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value), encoding="utf-8")

    def cache(self, entries):
        self.write_json("usage-limits/scan-cache.json", {
            "files": {str(path): {"rows": rows} for path, rows in entries.items()},
        })

    def report(self):
        return usage_report.build(self.args)[1]

    def audit(self):
        start = dt.date.fromisoformat(self.args.since)
        end = dt.date.fromisoformat(self.args.until)
        with patch.multiple(context_audit, START=start, END=end):
            return context_audit.parse_claude(
                transcript_streams(self.project.parent.parent, "projects"), {}, ReadDiagnostics(),
            )

    def test_codex_header_only_and_mixed_usage_preserves_cached_output(self):
        path = self.transcript(".codex/sessions/rollout.jsonl", {
            "type": "session_meta", "payload": {"id": "rollout"}, "timestamp": STAMP,
        })
        self.cache({path: [cached("cached-rollout", 20, provider="codex")]})
        self.assertEqual([(r["provider"], r["tok"][3]) for r in self.report()["rows"]], [("codex", 20)])
        self.claude("parent.jsonl", assistant("message", 2))
        self.assertCountEqual([(r["provider"], r["tok"][3]) for r in self.report()["rows"]],
                              [("codex", 20), ("claude-code", 2)])

    def test_native_parent_fork_and_copy_preserve_independent_requests(self):
        snapshots = [
            assistant("shared", 2, request="first", sessionId="parent"),
            assistant("shared", 3, sessionId="parent"),
        ]
        self.claude("parent.jsonl", *snapshots)
        self.claude("../another/parent.jsonl", *snapshots)
        self.claude("fork.jsonl", assistant("shared", 5, request="first", sessionId="parent"),
                    assistant("independent", 5, request="second", sessionId="fork"))
        self.assertEqual(sorted(r["tok"][3] for r in self.report()["rows"]), [5, 5])

    def test_audit_deduplicates_forks_exact_copies_and_missing_request_snapshots(self):
        snapshots = [
            assistant("shared", 2, request="first", sessionId="parent"),
            assistant("shared", 3, sessionId="parent"),
            assistant(None, 4),
            assistant(None, 4),
        ]
        self.claude("../another/parent.jsonl", *snapshots)
        self.claude("parent.jsonl", *snapshots)
        self.claude("fork.jsonl", assistant("shared", 5, request="first", sessionId="parent"),
                    assistant("independent", 6, request="second", sessionId="fork"))
        audit = self.audit()
        self.assertEqual([call["output"] for call in audit["parent"]["calls"]], [5, 4, 4])
        self.assertEqual([call["output"] for call in audit["fork"]["calls"]], [6])

    def test_report_deduplicates_exact_copies_without_collapsing_anonymous_calls(self):
        records = [assistant(None, 4), assistant(None, 4)]
        self.claude("parent.jsonl", *records)
        self.claude("../another/parent.jsonl", *records)
        self.assertEqual([r["tok"][3] for r in self.report()["rows"]], [4, 4])

    def test_cache_identity_merges_revisions_and_keeps_equal_independent_calls(self):
        path = self.claude("parent.jsonl", assistant("same", 9, request="first"),
                           assistant("different-native", 20, request="second"))
        self.cache({
            path: [cached("message:same", 12), cached("message:independent", 20)],
            self.project / "fork.jsonl": [cached("message:same", 20),
                                          cached("message:cache-only", 3),
                                          cached("message:cache-only", 7)],
        })
        data = self.report()
        self.assertEqual(sorted(r["tok"][3] for r in data["rows"]), [7, 20, 20, 20])
        self.assertEqual(data["claude_log_rows"], 1)

    def test_cache_keeps_explicit_requests_with_reused_message_id(self):
        path = self.claude("parent.jsonl", assistant("message", 9, request="first"),
                           assistant("message", 20, request="second"))
        self.cache({path: [
            cached("message:message", 12, requestId="first"),
            cached("message:message", 20, requestId="first"),
        ]})
        self.assertEqual([r["tok"][3] for r in self.report()["rows"]], [20, 20])

    def test_ambiguous_anonymous_cache_is_not_matched_by_counters(self):
        path = self.claude("parent.jsonl", assistant("first", 20), assistant("second", 20))
        self.cache({path: [cached("legacy-cache-key", 20)]})
        self.assertEqual([r["tok"][3] for r in self.report()["rows"]], [20, 20, 20])

    def test_cache_message_identity_matches_child_transcript(self):
        path = self.claude("parent/subagents/child.jsonl", assistant("child", 6, request="child-request"))
        self.cache({path: [cached("message:child", 8)]})
        row, = self.report()["rows"]
        self.assertEqual(row["tok"][3], 8)
        self.assertTrue(row["subagent"])

    def test_cache_sidechain_metadata_at_parent_path_preserves_child_role(self):
        for metadata in ({"isSidechain": True}, {"sidechain": True}, {"agentId": "child"}):
            with self.subTest(metadata=metadata):
                self.write_json("agents/example.json", {
                    "id": "parent-agent", "sessionId": "parent", "labels": {"role": "Implementer"},
                })
                path = self.claude("parent.jsonl", assistant("same", 3))
                self.cache({path: [cached("message:same", 3, **metadata)]})
                data = self.report()
                self.assertIn("Claude Code Subagent (unlinked)", data["snapshot"]["roles"])
                self.assertNotIn("Implementer", data["snapshot"]["roles"])
                self.assertFalse(data["agent_stats"])

    def test_audit_counts_distinct_tool_ids_once_across_snapshots(self):
        first = {"type": "tool_use", "name": "Read", "id": "tool-1", "input": {"file_path": "example.txt"}}
        second = dict(first, id="tool-2")
        partial = assistant("call", 3, content=[first])
        final = assistant("call", 6, content=[first])
        content_only = assistant("call", 6, content=[second])
        del content_only["message"]["usage"]
        results = {
            "type": "user", "timestamp": STAMP, "message": {"content": [
                {"type": "tool_result", "tool_use_id": "tool-1", "content": "x" * 40},
                {"type": "tool_result", "tool_use_id": "tool-2", "content": "x" * 60},
            ]},
        }
        later = [assistant(f"message-{index}", 2) for index in range(29)]
        self.claude("parent.jsonl", partial, final, content_only, results, *later)
        audit = self.audit()["parent"]
        self.assertEqual(len(audit["calls"]), 30)
        self.assertEqual([tool["size"] for tool in audit["tools"]], [10, 15])

        audit_file = self.home / "audit.json"
        runner = Path(__file__).resolve().parents[1] / "sync.py"
        self.write_json("usage-limits/model-rates.json", {"rates": {"sonnet": {"outputPerToken": 1}}})
        result = subprocess.run([
            sys.executable, str(runner), "usage", "context-audit", "--home", str(self.home),
            "--since", self.args.since, "--until", self.args.until, "--out-json", str(audit_file),
        ], capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        session, = json.loads(audit_file.read_text(encoding="utf-8"))["sessions"]
        self.assertEqual(session["calls"], 30)
        self.assertEqual([tool["size"] for tool in session["tools"]], [10, 15])

    def test_audit_scopes_tool_ids_and_results_to_reconciled_responses(self):
        block = {"type": "tool_use", "name": "Read", "id": "reused-tool"}

        def result(size, **metadata):
            return {
                "type": "user", "timestamp": STAMP, "message": {"content": [
                    {"type": "tool_result", "tool_use_id": "reused-tool", "content": "x" * (4 * size)},
                ]}, **metadata,
            }

        self.claude("parent.jsonl",
                    assistant("first", 2, content=[block]),
                    assistant("first", 3, content=[block], uuid="first-block"),
                    assistant("second", 4, content=[block]),
                    result(10, sourceToolAssistantUUID="first-block"), result(20))
        self.claude("other.jsonl",
                    assistant("third", 5, content=[block]), result(30),
                    assistant("fourth", 6, content=[block]))
        audit = self.audit()
        self.assertEqual([(t["callIndex"], t["size"]) for t in audit["parent"]["tools"]], [(0, 10), (1, 20)])
        self.assertEqual([(t["callIndex"], t["size"]) for t in audit["other"]["tools"]], [(0, 30), (1, 1)])

    def test_direct_and_paseo_cache_write_components_are_retained(self):
        direct = self.claude("parent.jsonl", assistant("direct", 2, usage={
            "cache_creation_input_tokens": 15,
            "cache_creation": {"ephemeral_5m_input_tokens": 4, "ephemeral_1h_input_tokens": 11},
        }))
        self.cache({direct: [cached("message:cache-only", 3, breakdown={
            "cacheCreationTokens": 6, "cacheCreationLongTtlTokens": 7,
        })]})
        self.assertCountEqual([(r["tok"], r.get("cache_create_long")) for r in self.report()["rows"]],
                              [((0, 0, 15, 2), 11), ((0, 0, 13, 3), 7)])
        call, = self.audit()["parent"]["calls"]
        self.assertEqual((call["cacheCreate"], call.get("cacheCreateLong")), (15, 11))


if __name__ == "__main__":
    unittest.main()
