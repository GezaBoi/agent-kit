import datetime as dt
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import tracemalloc
from types import SimpleNamespace
import unittest

from test_isolation import IsolatedTestCase
from unittest.mock import Mock, patch

from tools import context_audit, usage_report
from tools.usage_pricing import ReportCostBudget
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


class ClaudeReconciliationTests(IsolatedTestCase):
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

    def audit(self, attribute=None):
        start = dt.date.fromisoformat(self.args.since)
        end = dt.date.fromisoformat(self.args.until)
        with patch.multiple(context_audit, START=start, END=end):
            return context_audit.parse_claude(
                transcript_streams(self.project.parent.parent, "projects"), attribute, ReadDiagnostics(),
            )

    def run_context_report(self):
        audit_file = self.home / "audit.json"
        runner = Path(__file__).resolve().parents[1] / "sync.py"
        self.write_json("usage-limits/model-rates.json", {"rates": {
            "sonnet": {"inputPerToken": 1, "cacheReadPerToken": 1,
                       "cacheWritePerToken": 1, "outputPerToken": 1},
        }})
        result = subprocess.run([
            sys.executable, str(runner), "usage", "context-audit", "--home", str(self.home),
            "--since", self.args.since, "--until", self.args.until, "--out-json", str(audit_file),
        ], capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(audit_file.read_text(encoding="utf-8"))

    def test_sparse_final_inherits_missing_components_and_model_but_keeps_zero(self):
        first = assistant("response", 1, usage={
            "input_tokens": 100, "cache_read_input_tokens": 200, "cache_creation_input_tokens": 30,
            "cache_creation": {"ephemeral_5m_input_tokens": 20, "ephemeral_1h_input_tokens": 10},
        })
        final = assistant("response", 9, timestamp="2024-06-13T12:00:00Z",
                          usage={"cache_read_input_tokens": 0})
        del final["message"]["model"]
        self.claude("session.jsonl", first, final)
        row, = self.report()["rows"]
        self.assertEqual((row["tok"], row["model"], row["cache_create_long"]),
                         ((100, 0, 30, 9), "sonnet", 10))
        call, = self.audit()["session"]["calls"]
        self.assertEqual(list(call[k] for k in ("input", "cached", "cacheCreate", "output", "model")),
                         [100, 0, 30, 9, "sonnet"])

    def test_partial_cache_identity_matches_counter_evidence_or_reports_ambiguity(self):
        path = self.claude("session.jsonl", assistant("message", 2, request="first"),
                           assistant("message", 4, request="second"))
        self.cache({path: [cached("message:message", 4)]})
        report, data = usage_report.build(self.args)
        self.assertEqual([row["tok"][3] for row in data["rows"]], [2, 4])
        self.assertNotIn("ambiguous Claude", report)
        self.cache({path: [cached("message:message", 6)]})
        report, data = usage_report.build(self.args)
        self.assertEqual([row["tok"][3] for row in data["rows"]], [2, 4])
        self.assertIn("ambiguous Claude", report)

    def test_renamed_anonymous_copy_and_explicit_replay_keep_original_owner(self):
        original_cwd = self.home / "origin"
        clone_cwd = self.home / "clone"
        record = assistant(None, 3, uuid="original-record", sessionId="parent", cwd=str(original_cwd))
        anonymous = assistant(None, 4, sessionId="parent", cwd=str(original_cwd))
        self.claude("parent.jsonl", record, anonymous)
        self.claude("renamed.jsonl", record, anonymous)
        self.claude("child/subagents/agent-copy.jsonl", dict(record, cwd=str(clone_cwd)))
        rows = self.report()["rows"]
        self.assertEqual([(r["tok"][3], r["sid"], r["cwd"], r["subagent"]) for r in rows],
                         [(3, "parent", str(original_cwd), False), (4, "parent", str(original_cwd), False)])
        self.assertEqual({sid: [call["output"] for call in group["calls"]]
                          for sid, group in self.audit().items()}, {"parent": [3, 4]})

    def test_unmarked_replay_under_own_session_keeps_parent_owner(self):
        record = assistant("m", 4, request="r", sessionId="parent", cwd="/a")
        self.claude("parent.jsonl", record)
        self.claude("parent/subagents/agent-child.jsonl", dict(record, cwd="/b"))
        rates = {"sonnet": {"outputPerToken": 1}}
        self.write_json("usage-limits/model-rates.json", {"rates": rates})

        with self.subTest(entry_point="usage report"):
            data = self.report()
            row, = data["rows"]
            self.assertEqual((row["sid"], row["cwd"], row["subagent"]), ("parent", "/a", False))
            self.assertEqual(data["snapshot"]["totalCost"], 4)

        with self.subTest(entry_point="context audit"):
            attribute = Mock(return_value=(None, "Claude Code User", "example"))
            sessions = self.audit(attribute)
            self.assertEqual(list(sessions), ["parent"])
            attribute.assert_called_once_with({
                "provider": "claude-code", "sid": "parent", "cwd": "/a",
                "subagent": False, "model": "sonnet",
            })
            session = sessions["parent"]
            call, = session["calls"]
            context_audit.price_calls(session["calls"], session["provider"], rates, ReportCostBudget(), {})
            self.assertEqual((call["output"], call["ownCost"]), (4, 4))

    def test_marked_and_standalone_child_keep_child_owner(self):
        record = assistant("m", 4, request="r", sessionId="parent", cwd="/a")
        for marked in (False, True):
            with self.subTest(marked_child_with_parent_copy=marked):
                child = dict(record, cwd="/b")
                if marked:
                    self.claude("parent.jsonl", record)
                    child["isSidechain"] = True
                self.claude("parent/subagents/agent-child.jsonl", child)
                row, = self.report()["rows"]
                self.assertEqual((row["sid"], row["cwd"], row["subagent"]), ("parent", "/b", True))
                self.assertEqual(list(self.audit()), [("parent", "child")])

    def test_metadata_empty_and_synthetic_rows_do_not_count_toward_sample(self):
        user = dict(assistant("user", 9), type="user")
        role_user = assistant("role-user", 9)
        role_user["message"]["role"] = "user"
        empty = assistant("empty", 0)
        empty["message"]["usage"] = {}
        synthetic = assistant("synthetic", 0, usage={"input_tokens": 0})
        synthetic["message"]["model"] = "<synthetic>"
        self.claude("session.jsonl", user, role_user, empty, synthetic,
                    *(assistant(f"message-{i}", 1) for i in range(29)))
        self.assertEqual(len(self.report()["rows"]), 29)
        self.assertEqual(self.run_context_report()["sessions"], [])

    def test_partial_sidechain_file_and_inline_calls_meet_sample_threshold(self):
        rows = [assistant(f"message-{i}", 1, sessionId="parent", agentId="branch", isSidechain=True)
                for i in range(30)]
        self.claude("parent.jsonl", *rows)
        self.claude("parent/subagents/agent-branch.jsonl", *rows[:15])
        sessions = self.run_context_report()["sessions"]
        self.assertEqual([session["calls"] for session in sessions], [30])

    def test_cross_file_chronology_and_replayed_compaction_bound_carry(self):
        start = assistant("source", 1, sessionId="session", timestamp="2024-06-12T10:00:00Z",
                          content=[{"type": "tool_use", "name": "Read", "id": "tool"}])
        result = {"type": "user", "sessionId": "session", "timestamp": "2024-06-12T10:30:00Z",
                  "message": {"content": [{"type": "tool_result", "tool_use_id": "tool", "content": "x" * 40}]}}
        boundary = {"type": "system", "sessionId": "session", "subtype": "compact_boundary",
                    "timestamp": "2024-06-12T12:00:00Z", "uuid": "boundary"}
        later = assistant("carry", 2, sessionId="session", timestamp="2024-06-12T11:00:00Z",
                          usage={"cache_read_input_tokens": 10})
        other = [assistant(f"message-{i}", 3, sessionId="session") for i in range(28)]
        self.claude("a.jsonl", later, boundary, *other)
        self.claude("z.jsonl", start, result, boundary)
        session, = self.run_context_report()["sessions"]
        with self.subTest("chronology"):
            self.assertEqual([call["output"] for call in session["modelCalls"][:2]], [1, 2])
            self.assertEqual(session["carryCost"], 10)
        with self.subTest("replayed boundary"):
            self.assertEqual(session["compactions"], 1)

    def test_delayed_claude_result_starts_carry_on_next_call(self):
        def message(name, minute, tokens, **fields):
            return assistant(name, 1, timestamp=f"2024-06-12T12:{minute:02}:00Z",
                             usage={"cache_read_input_tokens": tokens}, **fields)

        source = message("source", 0, 0, content=[{"type": "tool_use", "name": "Read", "id": "tool"}])
        receipt = {"type": "user", "timestamp": "2024-06-12T12:02:00Z",
                   "message": {"content": [{"type": "tool_result", "tool_use_id": "tool", "content": "x" * 40}]}}
        # Place later calls beyond an epoch boundary so the oracle isolates the delayed result.
        boundary = {"type": "system", "subtype": "compact_boundary", "timestamp": "2024-06-12T12:04:00Z"}
        self.claude("session.jsonl", source, message("before", 1, 10), receipt, message("after", 3, 20),
                    boundary, *(message(f"filler-{i}", 5, 20) for i in range(27)))
        session, = self.run_context_report()["sessions"]
        self.assertEqual(session["carryCost"], 10)
        tool, = session["tools"]
        self.assertFalse({"invocationOrder", "outputOrder", "invocationTs", "outputTs"} & tool.keys())

    def test_delayed_codex_result_starts_carry_on_next_call(self):
        def record(kind, minute, payload):
            return dict(type=kind, timestamp=f"2024-06-12T12:{minute:02}:00Z", payload=payload)

        def call(name, minute, tokens):
            return record("token_usage_record", minute, {
                "response_id": name, "model": "sonnet",
                "usage": {"cached_input_tokens": tokens, "input_tokens": tokens, "output_tokens": 1},
            })

        invocation = record("response_item", 0, {
            "type": "function_call", "name": "Read", "call_id": "tool", "response_id": "source",
        })
        receipt = record("response_item", 2, {"type": "function_call_output", "call_id": "tool", "output": "x" * 40})
        self.transcript(".codex/sessions/session.jsonl", call("source", 0, 0), invocation, call("before", 1, 10),
                        receipt, call("after", 3, 20), record("compacted", 4, {}),
                        *(call(f"filler-{i}", 5, 20) for i in range(27)))
        session, = self.run_context_report()["sessions"]
        self.assertEqual(session["carryCost"], 10)
        tool, = session["tools"]
        self.assertFalse({"invocationOrder", "outputOrder", "invocationTs", "outputTs"} & tool.keys())

    def test_mixed_read_output_does_not_count_as_reread(self):
        def read(name, command, size, tokens):
            return (
                assistant(name, 1, cwd=str(self.home), usage={"cache_read_input_tokens": tokens},
                          content=[{"type": "tool_use", "id": name, "name": "Bash", "input": {"command": command}}]),
                {"type": "user", "timestamp": STAMP, "message": {"content": [
                    {"type": "tool_result", "tool_use_id": name, "content": "x" * size},
                ]}},
            )

        self.claude("session.jsonl", *read("first", "cat a.txt", 0, 0),
                    *read("second", "cat a.txt b.txt", 400, 0),
                    *(assistant(f"after-{i}", 1, usage={"cache_read_input_tokens": 100}) for i in range(28)))
        group = self.run_context_report()["groups"]["top10"]
        self.assertGreater(group["carryCost"], 0)
        self.assertEqual(group["rereadCarryCost"], 0)

    def test_large_ambiguous_anonymous_match_has_bounded_memory_and_preserves_unique_match(self):
        count = 800
        path = self.claude("session.jsonl", *(assistant(None, 7) for _ in range(count)),
                           assistant(None, 11))
        self.cache({path: [cached(f"cache-{i}", 7) for i in range(count)] + [cached("unique", 11)]})
        tracemalloc.start()
        try:
            rows = self.report()["rows"]
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertEqual(len(rows), 2 * count + 1)
        self.assertLess(peak, 12 * 1024**2)

    def test_large_external_history_bounds_memory_and_keeps_predecessor_evidence(self):
        old = "2024-06-01T12:00:00Z"
        self.claude("session.jsonl", *(assistant(f"old-{i}", 1, timestamp=old) for i in range(15000)))
        tracemalloc.start()
        try:
            self.assertEqual(self.audit(), {})
            _, audit_peak = tracemalloc.get_traced_memory()
            tracemalloc.reset_peak()
            self.assertEqual(self.report()["rows"], [])
            _, report_peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        with self.subTest("context audit"):
            self.assertLess(audit_peak, 6 * 1024**2)
        with self.subTest("usage report"):
            self.assertLess(report_peak, 6 * 1024**2)

        self.claude("parent.jsonl", {"type": "user", "timestamp": old, "sessionId": "parent",
                                    "cwd": str(self.home)}, assistant("old-1", 5), assistant("active", 5))
        self.assertEqual(self.audit().keys(), {"parent"})
        row, = self.report()["rows"]
        self.assertEqual((row["tok"][3], row["cwd"]), (5, str(self.home)))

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
