import datetime as dt
import json
import subprocess
import sys
import tempfile
import tracemalloc
from test_isolation import IsolatedTestCase
from itertools import chain
from pathlib import Path
from unittest.mock import patch

from tools import codex_usage, context_audit, usage_report
from tools.usage_records import ReadDiagnostics, transcript_streams


DAY = dt.date(2026, 1, 2)
TIMESTAMP = "2026-01-02T12:00:00"


def event(kind, timestamp=TIMESTAMP, **payload):
    return dict(type=kind, timestamp=timestamp, payload=payload)


def direct(response, usage=None, timestamp=TIMESTAMP, **payload):
    return event("token_usage_record", timestamp, response_id=response,
                 usage=usage if usage is not None else dict(output_tokens=10), **payload)


def snapshot(total, last=None, timestamp=TIMESTAMP, **payload):
    def usage(counts):
        return dict(output_tokens=counts) if isinstance(counts, int) else counts

    return event("event_msg", timestamp, type="token_count",
                 info=dict(total_token_usage=usage(total), last_token_usage=usage(last)), **payload)


class CodexUsageTests(IsolatedTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()

    def write(self, records, name="session", folder="sessions"):
        path = self.root / folder / f"{name}.jsonl"
        path.parent.mkdir(exist_ok=True)
        path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")

    def readers(self, start=DAY, end=DAY):
        report_notes, audit_notes = ReadDiagnostics(), ReadDiagnostics()
        rows, _ = usage_report.read_codex(self.root, start, end, [], report_notes)
        with patch.multiple(context_audit, START=start, END=end):
            streams = (stream for folder in ("archived_sessions", "sessions")
                       for stream in transcript_streams(self.root, folder))
            sessions = context_audit.parse_codex(streams, {}, audit_notes)
        return rows, sessions, report_notes, audit_notes

    def assert_counts(self, expected, **window):
        rows, sessions, _, _ = self.readers(**window)
        with self.subTest(reader="report"):
            self.assertEqual([row["tok"] for row in rows], expected)
        with self.subTest(reader="audit"):
            self.assertEqual([tuple(call[key] for key in ("input", "cached", "cacheCreate", "output"))
                              for session in sessions.values() for call in session["calls"]], expected)

    def test_cache_reads_and_writes_partition_input(self):
        self.write([direct("response-1", dict(input_tokens=100, cached_input_tokens=40,
                                             cache_write_input_tokens=60, output_tokens=10,
                                             total_tokens=110))])
        self.assert_counts([(0, 40, 60, 10)])

    def test_delayed_mirror_and_repeated_snapshot(self):
        self.write([direct("response-1"), snapshot(10, 10, "2026-01-02T12:01:01"),
                    snapshot(10, 10, "2026-01-02T12:02:00")])
        self.assert_counts([(0, 0, 0, 10)])

    def test_equal_usage_with_distinct_response_ids_counts_both(self):
        self.write([direct("response-1"), snapshot(10, 10, "2026-01-02T13:00:00",
                                                    response_id="response-2")])
        self.assert_counts([(0, 0, 0, 10)] * 2)

    def test_response_id_joins_mirror_logged_before_direct(self):
        self.write([snapshot(10, 10, response_id="response-1"),
                    direct("response-1", timestamp="2026-01-02T13:00:00", model="explicit")])
        self.assert_counts([(0, 0, 0, 10)])
        rows, sessions, _, _ = self.readers()
        self.assertEqual(rows[0]["model"], "explicit")
        self.assertEqual(sessions["session"]["calls"][0]["model"], "explicit")

    def test_equal_usage_in_different_turns_counts_both(self):
        self.write([event("turn_context", turn_id="turn-1"), direct("response-1"),
                    event("turn_context", turn_id="turn-2"),
                    snapshot(10, 10, "2026-01-02T12:00:01", turn_id="turn-2")])
        self.assert_counts([(0, 0, 0, 10)] * 2)

    def test_next_day_quota_repeat_uses_prior_snapshot(self):
        tomorrow = DAY + dt.timedelta(days=1)
        self.write([snapshot(10, 10), snapshot(10, 10, "2026-01-03T12:00:00",
                    rate_limits=dict(primary=dict(window_minutes=10080, used_percent=25)))])
        self.assert_counts([], start=tomorrow, end=tomorrow)
        self.assert_counts([(0, 0, 0, 10)], end=tomorrow)
        _, coverage = usage_report.read_codex(self.root, tomorrow, tomorrow, [])
        self.assertEqual(coverage["weeklyQuota"]["percent"], 25)

    def test_counter_reset_starts_new_epoch(self):
        self.write([snapshot(10, 10), snapshot(20, 10), event("compacted"), snapshot(10, 10)])
        self.assert_counts([(0, 0, 0, 10)] * 3)

    def test_cumulative_only_uses_deltas(self):
        self.write([snapshot(10), snapshot(20), snapshot(20)])
        self.assert_counts([(0, 0, 0, 10)] * 2)

    def test_incomplete_cumulative_coverage_is_reported(self):
        self.write([snapshot(dict(input_tokens=20, output_tokens=10)),
                    snapshot(dict(input_tokens=10, output_tokens=20))])
        rows, _, *notes = self.readers()
        self.assertEqual([row["tok"] for row in rows], [(20, 0, 0, 10)])
        for diagnostics in notes:
            self.assertTrue(any("Codex usage coverage is incomplete" in note
                                for note in diagnostics.summary()))

    def test_disjoint_files_for_same_session(self):
        self.write([event("session_meta", id="origin"), snapshot(10)], "part-1", "archived_sessions")
        self.write([event("session_meta", id="origin"), snapshot(20, timestamp="2026-01-02T13:00:00")],
                   "part-2")
        self.assert_counts([(0, 0, 0, 10)] * 2)
        _, sessions, _, _ = self.readers()
        self.assertEqual(list(sessions), ["origin"])

    def test_replay_preserves_origin_and_fork_continuation(self):
        records = [direct("response-1", thread_id="origin"), snapshot(10, 10),
                   snapshot(20, 10, "2026-01-02T12:01:00")]
        self.write([event("session_meta", id="origin", cwd="/origin")] + records,
                   "origin", "archived_sessions")
        self.write([event("session_meta", id="fork", cwd="/fork")] + records +
                   [snapshot(30, 10, "2026-01-02T13:00:00")], "fork")
        rows, sessions, _, _ = self.readers()
        self.assertEqual([(row["sid"], row["cwd"]) for row in rows],
                         [("origin", "/origin"), ("origin", "/origin"), ("fork", "/fork")])
        self.assertEqual({sid: len(rec["calls"]) for sid, rec in sessions.items()},
                         {"origin": 2, "fork": 1})

    def test_explicit_model_precedes_turn_context(self):
        self.write([direct("response-1", model="native"),
                    event("turn_context", model="stale"),
                    snapshot(10, 10, model="legacy", response_id="response-2")])
        rows, sessions, _, _ = self.readers()
        self.assertEqual([row["model"] for row in rows], ["native", "legacy"])
        self.assertEqual([c["model"] for c in sessions["session"]["calls"]], ["native", "legacy"])

    def test_native_tool_origin_resolved_independently_of_output_order(self):
        self.write([event("turn_context", turn_id="turn-1"),
                    event("response_item", type="function_call_output", call_id="tool-1", output="x" * 80),
                    event("response_item", type="function_call", call_id="tool-1",
                          name="exec_command", arguments='{"cmd":"pytest -q"}', response_id="response-1"),
                    event("response_item", type="function_call", call_id="tool-2",
                          name="exec_command", arguments='{"cmd":"pytest -q"}', turn_id="turn-1"),
                    direct("response-1", turn_id="turn-1"),
                    event("turn_context", turn_id="turn-2"),
                    snapshot(20, 10, response_id="response-2", turn_id="turn-2"),
                    event("response_item", type="function_call_output", call_id="tool-2", output="x" * 40)])
        _, sessions, _, _ = self.readers()
        tools = sessions["session"]["tools"]
        self.assertCountEqual([(t["category"], t["callIndex"], t["size"]) for t in tools],
                              [("test:pytest", 0, 20), ("test:pytest", 0, 10)])

    def test_native_tool_with_multiple_responses_in_one_turn(self):
        self.write([event("turn_context", turn_id="turn-1"),
                    event("response_item", type="function_call", call_id="tool-1",
                          name="exec_command", arguments='{"cmd":"pytest -q"}'),
                    direct("response-1", turn_id="turn-1"),
                    direct("response-2", turn_id="turn-1"),
                    event("response_item", type="function_call_output", call_id="tool-1", output="x" * 80)])
        _, sessions, _, _ = self.readers()
        tool, = sessions["session"]["tools"]
        self.assertEqual((tool["category"], tool["callIndex"], tool["size"]), ("test:pytest", 0, 20))

    def test_native_turn_id_can_match_snapshot_with_no_turn_id(self):
        self.write([event("turn_context", model="fixture"), direct("response-1", turn_id="turn-1"),
                    snapshot(10, 10, "2026-01-02T12:02:00")])
        self.assert_counts([(0, 0, 0, 10)])

    def test_compaction_without_counter_reset_keeps_pending_usage(self):
        self.write([snapshot(10, 10), direct("response-2"), event("compacted"), snapshot(20, 10)])
        self.assert_counts([(0, 0, 0, 10)] * 2)

    def test_origin_metadata_wins_when_fork_is_archived(self):
        records = [snapshot(10, 10), snapshot(20, 10, "2026-01-02T12:01:00")]
        self.write([event("session_meta", id="origin", cwd="/origin")] + records, "origin")
        self.write([event("session_meta", id="fork", cwd="/fork", forked_from_id="origin")] + records,
                   "fork", "archived_sessions")
        rows, sessions, _, _ = self.readers()
        self.assertEqual([(row["sid"], row["cwd"]) for row in rows], [("origin", "/origin")] * 2)
        self.assertEqual({sid: len(rec["calls"]) for sid, rec in sessions.items()}, {"origin": 2})

    def test_fork_without_origin_log_keeps_its_continuation(self):
        self.write([event("session_meta", id="fork", cwd="/fork"),
                    direct("response-1", thread_id="origin"), snapshot(10, 10),
                    direct("response-2", thread_id="fork", timestamp="2026-01-02T13:00:00"),
                    snapshot(20, 10, "2026-01-02T13:00:00")], "fork")
        rows, sessions, _, _ = self.readers()
        self.assertEqual([(row["sid"], row["cwd"]) for row in rows], [("origin", ""), ("fork", "/fork")])
        self.assertEqual({sid: len(rec["calls"]) for sid, rec in sessions.items()}, {"origin": 1, "fork": 1})

    def test_explicit_mirror_keeps_other_pending_native_response(self):
        self.write([direct("response-1"), direct("response-2"),
                    snapshot(10, 10, response_id="response-1"), snapshot(20, 10)])
        self.assert_counts([(0, 0, 0, 10)] * 2)

    def test_rollup_reconciles_pending_sum_before_last_only_gap(self):
        self.write([direct("response-1"), snapshot(10, 10),
                    direct("response-2", thread_token_usage=dict(output_tokens=20)),
                    direct("response-3", thread_token_usage=dict(output_tokens=30)),
                    snapshot(30, 10)])
        self.assert_counts([(0, 0, 0, 10)] * 3)
        _, _, *notes = self.readers()
        self.assertTrue(all(note.incomplete_codex == 0 for note in notes))

    def test_rollup_response_id_marks_end_of_pending_sum(self):
        self.write([snapshot(10, 10), direct("response-2"), direct("response-3"),
                    snapshot(30, 10, response_id="response-3")])
        self.assert_counts([(0, 0, 0, 10)] * 3)
        _, _, *notes = self.readers()
        self.assertTrue(all(note.incomplete_codex == 0 for note in notes))

    def test_anonymous_mirror_can_precede_native_with_same_thread_total(self):
        self.write([event("turn_context", turn_id="turn-1"), snapshot(10, 10),
                    direct("response-1", thread_token_usage=dict(output_tokens=10))])
        self.assert_counts([(0, 0, 0, 10)])

    def test_rollup_bills_only_residual_validated_by_last_usage(self):
        self.write([snapshot(10, 10), direct("response-2", thread_token_usage=dict(output_tokens=20)),
                    snapshot(30, 10)])
        self.assert_counts([(0, 0, 0, 10)] * 3)

    def cache_row(self, source, timestamp=TIMESTAMP):
        return dict(provider="codex", sid="session", source=str(self.root / source / "session.jsonl"),
                    ts=timestamp, day=dt.date.fromisoformat(timestamp[:10]), tok=(0, 0, 0, 10),
                    model="fixture", response_id="response-1")

    def test_identified_cache_only_archive_copy_counts_once(self):
        cache = [self.cache_row(folder) for folder in ("sessions", "archived_sessions")]
        self.assertEqual(len(codex_usage.reconcile_cache([], cache)), 1)

    def test_generic_cache_stem_does_not_prove_shared_session(self):
        cache = [dict(self.cache_row(folder), cache_session_id=None)
                 for folder in ("sessions", "archived_sessions")]
        self.assertEqual(len(codex_usage.reconcile_cache([], cache)), 2)

    def test_cache_only_copies_across_midnight_keep_first_day(self):
        tomorrow = DAY + dt.timedelta(days=1)
        cache = [self.cache_row("archived_sessions", "2026-01-03T00:01:00"),
                 self.cache_row("sessions", "2026-01-02T23:59:00")]
        for start, expected in ((DAY, [DAY]), (tomorrow, [])):
            with self.subTest(start=start):
                rows, _ = usage_report.read_codex(self.root, start, tomorrow, [], cache_rows=cache)
                self.assertEqual([row["day"] for row in rows], expected)

    def test_next_day_cache_reconciles_to_earlier_native_across_files(self):
        tomorrow = DAY + dt.timedelta(days=1)
        mirror_time = "2026-01-03T12:00:00"
        self.write([event("session_meta", id="session"), direct("response-1", model="fixture")],
                   "native", "archived_sessions")
        self.write([event("session_meta", id="session"),
                    snapshot(10, 10, mirror_time, response_id="response-1", model="fixture")])
        for start, expected in ((DAY, [DAY]), (tomorrow, [])):
            for response in ("response-1", None):
                with self.subTest(start=start, response=response):
                    cache = dict(self.cache_row("sessions", mirror_time), response_id=response)
                    rows, _ = usage_report.read_codex(self.root, start, tomorrow, [], cache_rows=[cache])
                    self.assertEqual([row["day"] for row in rows], expected)

    def test_cache_candidate_loads_otherwise_inactive_native_session(self):
        tomorrow = DAY + dt.timedelta(days=1)
        mirror_time = "2026-01-03T12:00:00"
        self.write([event("session_meta", id="session"), direct("response-1", model="fixture")],
                   "native", "archived_sessions")
        rows, _ = usage_report.read_codex(
            self.root, tomorrow, tomorrow, [], cache_rows=[self.cache_row("sessions", mirror_time)])
        self.assertEqual(rows, [])

    def test_nested_fork_replay_resolves_original_legacy_snapshot(self):
        records = [snapshot(10, 10)]
        for sid, parent, folder in (("origin", None, "sessions"),
                                    ("fork", "origin", "archived_sessions"),
                                    ("nested", "fork", "sessions")):
            self.write([event("session_meta", id=sid, forked_from_id=parent), *records], sid, folder)
        rows, _, _, _ = self.readers()
        self.assertEqual([row["sid"] for row in rows], ["origin"])
        tomorrow = DAY + dt.timedelta(days=1)
        self.write([event("session_meta", id="nested", forked_from_id="fork"), *records,
                    snapshot(16, timestamp="2026-01-03T12:00:00")], "nested")
        rows, _, _, _ = self.readers(start=tomorrow, end=tomorrow)
        self.assertEqual([(row["sid"], row["tok"]) for row in rows], [("nested", (0, 0, 0, 6))])

    def test_cyclic_fork_metadata_does_not_establish_a_snapshot_owner(self):
        for sid, parent in (("fork-a", "fork-b"), ("fork-b", "fork-a")):
            self.write([event("session_meta", id=sid, forked_from_id=parent), snapshot(10, 10)], sid)
        rows, _, _, _ = self.readers()
        self.assertEqual([row["sid"] for row in rows], ["fork-a", "fork-b"])

    def test_old_history_with_no_cache_candidate_has_bounded_memory(self):
        old = "2026-01-01T12:00:00"
        self.write((direct(f"response-{i}", timestamp=old) for i in range(20_000)), "historical")
        self.write([direct("active-response")])
        tracemalloc.start()
        try:
            rows, _ = usage_report.read_codex(self.root, DAY, DAY, [])
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertEqual([row["response_id"] for row in rows], ["active-response"])
        self.assertLess(peak, 5 * 1024 * 1024)

    def assert_active_history_peak(self, history, active, expected, *, cache_rows=None):
        self.write(chain(history, active))
        tracemalloc.start()
        try:
            rows, _ = usage_report.read_codex(self.root, DAY, DAY, [], cache_rows=cache_rows)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertEqual([(row["response_id"], row["tok"]) for row in rows], expected)
        self.assertLess(peak, 5 * 1024 * 1024, f"{peak / 1024**2:.2f} MiB peak")

    def test_active_native_history_has_bounded_memory(self):
        old = "2026-01-01T12:00:00"
        self.assert_active_history_peak(
            (direct(f"response-{i}", timestamp=old) for i in range(20_000)),
            [direct("active-response")], [("active-response", (0, 0, 0, 10))])

    def test_active_history_with_cumulative_baseline_has_bounded_memory(self):
        old = "2026-01-01T12:00:00"
        history = chain([snapshot(100, timestamp=old)],
                        (direct(f"response-{i}", timestamp=old, turn_id="previous-turn",
                                thread_token_usage=dict(output_tokens=110 + 10 * i))
                         for i in range(20_000)))
        self.assert_active_history_peak(
            history, [event("turn_context", turn_id="active-turn"), snapshot(106)],
            [(None, (0, 0, 0, 6))])

    def test_active_legacy_only_history_has_bounded_memory(self):
        old = "2026-01-01T12:00:00"
        reset = "2026-01-01T12:01:00"
        history = chain((snapshot(10 * i, 10, timestamp=old) for i in range(1, 20_001)),
                        [event("compacted", reset), snapshot(10, 10, reset, model="fixture")])
        cache = [dict(self.cache_row("sessions", reset), response_id=None),
                 dict(self.cache_row("sessions"), sid="cache-only-session",
                      source=str(self.root / "sessions" / "cache-only.jsonl"), response_id="cache-only-response")]
        self.assert_active_history_peak(
            history, [snapshot(16)], [(None, (0, 0, 0, 6)), ("cache-only-response", (0, 0, 0, 10))],
            cache_rows=cache)

    def test_active_native_replay_uses_pre_window_response(self):
        old = "2026-01-01T12:00:00"
        self.write([direct("copied", timestamp=old, model="original"),
                    direct("copied", model="replay"), direct("active-response")])
        rows, _, _, _ = self.readers()
        self.assertEqual([row["response_id"] for row in rows], ["active-response"])

    def test_active_tool_receipts_keep_historical_origin_with_bounded_memory(self):
        old = "2026-01-01T12:00:00"

        def invocation(call_id, timestamp, response):
            return event("response_item", timestamp, type="function_call", call_id=call_id,
                         name="exec_command", response_id=response)

        def output(call_id, timestamp):
            return event("response_item", timestamp, type="function_call_output", call_id=call_id,
                         output="x" * 40)

        def history():
            for i in range(20_000):
                response, call_id = f"response-{i}", f"tool-{i}"
                yield invocation(call_id, old, response)
                yield direct(response, timestamp=old)
                if i:
                    yield output(call_id, old)

        self.write(chain(history(), [output("tool-0", TIMESTAMP),
                                     invocation("active-tool", TIMESTAMP, "active-response"),
                                     direct("active-response"), output("active-tool", TIMESTAMP)]))
        tracemalloc.start()
        try:
            decoded = codex_usage.decode(transcript_streams(self.root, "sessions"),
                                         DAY, DAY, usage_report.iso_day, ReadDiagnostics(),
                                         safe_tool=context_audit.safe_tool)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        call, = decoded.calls
        (origin, _, receipt), = decoded.tools
        self.assertIs(origin, call)
        self.assertEqual(origin.event.response, "active-response")
        self.assertLess(receipt["invocationOrder"], origin.event.sequence)
        self.assertLess(origin.event.sequence, receipt["outputOrder"])
        self.assertLess(peak, 5 * 1024 * 1024, f"{peak / 1024**2:.2f} MiB peak")

    def test_only_dated_historical_invalid_counters_are_excluded_from_diagnostics(self):
        invalid = dict(output_tokens="invalid")
        self.write([direct("historical", invalid, "2026-01-01T12:00:00"),
                    direct("undatable", invalid, "unknown"),
                    direct("active", invalid)])
        _, _, *notes = self.readers()
        self.assertEqual([note.invalid_counters for note in notes], [2, 2])

    def test_tool_receipt_order_compares_across_rollout_files(self):
        invocation = "2026-01-02T12:00:00"
        receipt = "2026-01-02T12:02:00"
        meta = event("session_meta", id="session")
        self.write([meta, event("response_item", invocation, type="function_call", call_id="tool",
                                name="exec_command", response_id="origin"),
                    direct("origin"), direct("before", timestamp="2026-01-02T12:01:00")], "a")
        self.write([meta, event("response_item", receipt, type="function_call_output", call_id="tool",
                                output="x" * 40),
                    direct("after", timestamp=receipt)], "b")
        decoded = codex_usage.decode(transcript_streams(self.root, "sessions"),
                                     DAY, DAY, usage_report.iso_day, ReadDiagnostics(),
                                     safe_tool=context_audit.safe_tool)
        (origin, _, tool), = decoded.tools
        self.assertEqual((tool["invocationTs"], tool["outputTs"]),
                         tuple(dt.datetime.fromisoformat(value).timestamp() for value in (invocation, receipt)))
        self.assertEqual(origin.event.response, "origin")
        self.assertLess(tool["invocationOrder"], origin.event.sequence)
        self.assertLess(decoded.calls[1].event.sequence, tool["outputOrder"])
        self.assertLess(tool["outputOrder"], decoded.calls[2].event.sequence)

    def test_mixed_rollout_through_both_commands(self):
        runner = Path(__file__).resolve().parents[1] / "sync.py"
        home = self.root
        self.root = home / ".codex"
        self.root.mkdir()
        usage = dict(input_tokens=100, cached_input_tokens=40, cache_write_input_tokens=60, output_tokens=10)
        records = [event("turn_context", model="fixture"), direct("response-1", usage),
                   snapshot(usage, usage, "2026-01-02T12:02:00"),
                   snapshot(usage, usage, "2026-01-02T12:03:00")]
        records.extend(snapshot(dict(usage, output_tokens=10 * count), timestamp="2026-01-02T12:04:00")
                       for count in range(2, 31))
        self.write(records)

        common = ["--home", str(home), "--since", str(DAY), "--until", str(DAY)]
        report = subprocess.run([sys.executable, str(runner), "usage", "report", *common, "--format", "json"],
                                capture_output=True, text=True, timeout=15, check=True)
        report = json.loads(report.stdout)
        self.assertEqual(report["calls"], 30)
        self.assertEqual(report["snapshot"]["totalTokens"], 400)
        audit_file = home / "audit.json"
        audited = subprocess.run([sys.executable, str(runner), "usage", "context-audit", *common,
                                  "--out-json", str(audit_file)], capture_output=True, text=True, timeout=15)
        self.assertEqual(audited.returncode, 0, audited.stderr)
        audit = json.loads(audit_file.read_text())
        session, = audit["sessions"]
        self.assertEqual(session["calls"], 30)
        self.assertEqual(sum(call["context"] + call["output"] for call in session["modelCalls"]), 400)
        self.assertTrue(any("cumulative advances as mirrors" in note for note in audit["limitations"]))
