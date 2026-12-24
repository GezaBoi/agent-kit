import datetime as dt
import io
import json
import sqlite3
import tempfile
from test_isolation import IsolatedTestCase
from contextlib import closing, redirect_stderr
from pathlib import Path

from tools import usage_report


DAY = dt.date(2026, 1, 15)
CREATED = int(dt.datetime.combine(DAY, dt.time(12)).timestamp() * 1000)


def assistant(tokens, **fields):
    return json.dumps({"role": "assistant", "tokens": tokens, **fields})


class OpenCodeUsageTest(IsolatedTestCase):
    def read_messages(self, messages, *, legacy_session=False):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "opencode.db"
            with closing(sqlite3.connect(path)) as con, con:
                # The older SQLite session layout has no agent column.
                agent_column = "" if legacy_session else ", agent TEXT"
                con.execute(f"CREATE TABLE session(id TEXT, directory TEXT, parent_id TEXT{agent_column})")
                con.execute("INSERT INTO session(id, directory) VALUES ('session-fixture', '/fixture')")
                con.execute("CREATE TABLE message(id TEXT, session_id TEXT, time_created INTEGER, data TEXT)")
                con.executemany(
                    "INSERT INTO message VALUES (?, 'session-fixture', ?, ?)",
                    ((f"message-{i}", CREATED, payload) for i, payload in enumerate(messages)),
                )
            diagnostics = io.StringIO()
            missing = []
            with redirect_stderr(diagnostics):
                rows = usage_report.read_opencode(path, DAY, DAY, missing)
        return rows, missing, diagnostics.getvalue()

    def test_reconciled_split_and_cache_only_sum_to_52(self):
        rows, missing, notice = self.read_messages([
            assistant({"input": 5, "output": 2, "reasoning": 30, "total": 37}),
            assistant({"cache": {"read": 10, "write": 5}, "total": 15}),
        ])
        self.assertEqual([row["tok"] for row in rows], [(5, 0, 0, 32), (0, 10, 5, 0)])
        self.assertEqual(sum(sum(row["tok"]) for row in rows), 52)
        self.assertEqual(missing, [])
        self.assertEqual(notice, "")

    def test_legacy_session_accepts_inclusive_output_without_double_counting(self):
        rows, missing, notice = self.read_messages([
            assistant({"input": 5, "output": 32, "reasoning": 30, "cache": {"read": 10, "write": 5}, "total": 52}),
            assistant({"input": 5, "output": 32, "reasoning": 30}),
        ], legacy_session=True)
        self.assertEqual([row["tok"] for row in rows], [(5, 10, 5, 32), (5, 0, 0, 32)])
        self.assertEqual([row["cwd"] for row in rows], ["/fixture", "/fixture"])
        self.assertEqual(missing, [])
        self.assertIn("1 message(s)", notice)

    def test_unreconciled_reasoning_keeps_subtotal_and_reports_coverage(self):
        rows, missing, notice = self.read_messages([
            assistant({"input": 5, "output": 2, "reasoning": 30}),
            assistant({"input": 5, "output": 2, "reasoning": 30, "total": 99}),
            assistant({"input": 5, "output": 2, "reasoning": 30, "total": 7}),
            assistant({"reasoning": 30}),
            assistant({"input": 5, "output": 2, "reasoning": 30}, time={"created": CREATED - 86400000}),
        ])
        self.assertEqual([row["tok"] for row in rows], [(5, 0, 0, 2)] * 3 + [(0, 0, 0, 0)])
        self.assertEqual(missing, [])
        self.assertIn("OpenCode usage coverage", notice)
        self.assertIn("4 message(s)", notice)
        self.assertIn("stored subtotal", notice)
        self.assertNotIn("session-fixture", notice)
        self.assertNotIn("/fixture", notice)

    def test_malformed_rows_do_not_hide_valid_usage_or_leak_data(self):
        rows, missing, notice = self.read_messages([
            "malformed-payload-marker",
            "[]",
            assistant({"input": 1}, time=[CREATED]),
            assistant({"input": 1}, time={"created": True}),
            assistant(["malformed-payload-marker"]),
            assistant({"cache": ["malformed-payload-marker"]}),
            assistant({"input": "malformed-payload-marker"}),
            assistant({"input": True}),
            assistant({"input": -1}),
            assistant({"input": 1.5}),
            assistant({"input": float("inf")}),
            assistant({"output": 2}, modelID=["malformed-payload-marker"], providerID={}),
            json.dumps({"role": "user"}),
        ])
        self.assertEqual([row["tok"] for row in rows], [(0, 0, 0, 2)])
        self.assertEqual(rows[0]["model"], "unknown")
        self.assertEqual(rows[0]["provider"], "opencode/opencode")
        self.assertEqual(missing, ["OpenCode SQLite reader skipped 11 malformed message row(s)"])
        self.assertEqual(notice, "")

    def test_unreadable_database_diagnostic_omits_path(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "database-fixture.db"
            path.write_text("malformed-payload-marker")
            missing = []
            self.assertEqual(usage_report.read_opencode(path, DAY, DAY, missing), [])
        self.assertEqual(missing, ["OpenCode SQLite database could not be read"])
