"""Synthetic regressions for report input, attribution, and weekly coverage."""
import datetime as dt
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from test_isolation import IsolatedTestCase
from types import SimpleNamespace
from unittest.mock import patch

from tools import context_audit, usage_report, weekly_usage
from tools.usage_pricing import price_call


ROOT = Path(__file__).resolve().parents[1]
DAY = "2024-06-12"
STAMP = DAY + "T12:00:00Z"


class ReportingCorrectionsTests(IsolatedTestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.paseo = self.root / ".paseo"
        self.limits = self.paseo / "usage-limits"
        self.limits.mkdir(parents=True)
        self.env = {**os.environ, "XDG_STATE_HOME": str(self.root / "state"),
                    "AGENT_KIT_CONFIG_HOME": str(self.root / "config")}
        self.env.pop("AGENT_KIT_FRICTION_DIR", None)

    def cli(self, *args):
        return subprocess.run([sys.executable, str(ROOT / "sync.py"), *args],
                              cwd=self.root, env=self.env, capture_output=True,
                              text=True, timeout=3)

    def report(self, *args, format="json"):
        result = self.cli("usage", "report", "--home", str(self.root), "--since", DAY,
                          "--until", DAY, "--format", format, *args)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout) if format == "json" else result.stdout

    def write_json(self, path, value):
        path.write_text(json.dumps(value), encoding="utf-8")

    def cache(self, *rows):
        self.write_json(self.limits / "scan-cache.json", {"files": {"session.jsonl": {"rows": rows}}})

    def claude(self, *rows):
        path = self.root / ".claude/projects/example/session.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(dict(timestamp=STAMP) | row) + "\n" for row in rows),
                        encoding="utf-8")

    def friction(self, *args):
        return self.cli("friction", *args)

    def weekly(self, usage, friction=None):
        return weekly_usage.summary(
            DAY, DAY, usage, friction or {"actionable_items": 0, "top": []},
            {"invariant": {"sessionsChecked": 0}, "groups": {
                name: {"carryCost": None} for name in ("top10", "random20")}},
        )

    def test_quota_rejects_malformed_documents_and_nested_readings(self):
        path = self.limits / "last-readings.json"
        quota = {"kind": "quota", "id": "session", "label": "Session"}
        for document, rejected in [
            ([1], 1),
            (None, 1),
            ({"providers": None}, 1),
            ({"providers": {"codex": {"readings": [None]}, "claude": [], "other": {"readings": {}}}}, 3),
            ({"providers": {"codex": {"readings": [
                *(dict(quota, percent=value) for value in ("QUOTA_CANARY", True, -1, 101, float("inf"), float("nan"))),
                dict(quota, percent=4, window=["WINDOW_CANARY"]),
                dict(quota, percent=4, label=["LABEL_CANARY"]),
                dict(quota, percent=0),
            ]}}}, 8),
        ]:
            with self.subTest(rejected=rejected):
                self.write_json(path, document)
                markdown = self.report(format="md")
                self.assertEqual(markdown, self.report()["markdown"])
                self.assertIn(f"Malformed current quota entries skipped: {rejected}.", markdown)
                self.assertNotIn("CANARY", markdown)
                self.assertIn("codex Weekly: unavailable", markdown)
                if rejected == 8:
                    self.assertIn("codex Session: 0%", markdown)

    def test_usage_cache_rejects_fifo_and_symlink(self):
        path = self.limits / "scan-cache.json"
        self.cache(dict(providerId="claude", timestamp=STAMP, breakdown={"outputTokens": 1}))
        self.assertEqual(self.report()["calls"], 1)
        target = self.limits / "external.json"
        path.rename(target)
        with self.subTest(kind="symlink"):
            path.symlink_to(target)
            self.assertEqual(self.report()["calls"], 0)
        path.unlink()
        with self.subTest(kind="fifo"):
            os.mkfifo(path)
            self.assertEqual(self.report()["calls"], 0)

    def test_friction_rejects_fifo_index_store_and_preliminary_probe(self):
        directory = self.root / "state/agent-kit/friction"
        directory.mkdir(parents=True)
        for name, args in (
            (".directories", ("digest", "--all-projects")),
            ("example.jsonl", ("digest", "--all-projects")),
            ("example.jsonl", ("--project", "example", "--new-project", "list")),
        ):
            with self.subTest(name=name, args=args):
                path = directory / name
                os.mkfifo(path)
                try:
                    result = self.friction(*args)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("regular file", result.stderr)
                finally:
                    path.unlink()

    def test_friction_probe_rejects_file_symlink(self):
        directory = self.root / "state/agent-kit/friction"
        directory.mkdir(parents=True)
        target = self.root / "external.jsonl"
        target.write_text(json.dumps({"item": {"project": "EXAMPLE"}}) + "\n")
        (directory / "example.jsonl").symlink_to(target)
        result = self.friction("--project", "example", "--new-project", "list")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("regular file", result.stderr)

    def test_weekly_reports_ingestion_failures_with_unchanged_rate_coverage(self):
        self.cache()
        self.claude({"type": "assistant", "message": {"usage": {"output_tokens": "COUNTER_CANARY"}}})
        report = self.report()
        self.assertEqual(report["snapshot"]["pricingCoverage"]["status"], "complete")
        summary = self.weekly(report)
        self.assertIn("0 recorded calls", summary)
        self.assertIn("Usage-source coverage is incomplete", summary)
        self.assertIn("1 invalid token counter", summary)
        self.assertNotIn("COUNTER_CANARY", summary)

    def test_friction_missing_indexed_root_fails_visibly(self):
        directory = self.root / "override"
        self.env["AGENT_KIT_FRICTION_DIR"] = str(directory)
        result = self.friction("--new-project", "--project", "example", "add", "--what", "Repeated delay")
        self.assertEqual(result.returncode, 0, result.stderr)
        directory.rename(self.root / "moved")
        self.env.pop("AGENT_KIT_FRICTION_DIR")
        result = self.friction("digest", "--all-projects", "--format", "json")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("indexed friction storage directory", result.stderr)

    def test_weekly_friction_marks_known_subtotal_and_filters_all_links(self):
        entries = [
            {"what": "Queue delay", "at": STAMP, "lost_minutes": 3,
             "agent_ids": ["in-week"], "links": {"prs": ["1"], "other": ["weekly-reference"]}},
            {"what": "Queue delay", "at": STAMP},
            {"what": "Queue delay", "at": "2024-06-01T12:00:00Z", "lost_minutes": 20,
             "agent_ids": ["outside-week"], "links": {"prs": ["2"], "commits": ["outside-commit"]}},
        ]
        for number, entry in enumerate(entries):
            path = self.root / f"event-{number}.json"
            self.write_json(path, [dict(entry, id="fixture-delay")])
            result = self.friction("--new-project", "--project", "example", "import-json", str(path))
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        result = self.friction("digest", "--all-projects", "--week", "2024-W24", "--format", "json")
        self.assertEqual(result.returncode, 0, result.stderr)
        digest = json.loads(result.stdout)
        item, = digest["top"]
        self.assertEqual(item["links"], {"agent_ids": ["in-week"], "prs": ["1"], "commits": [],
                                         "other": ["weekly-reference"]})
        self.assertEqual(item["lost_minutes"], 3)
        markdown = self.friction("digest", "--all-projects", "--week", "2024-W24").stdout
        self.assertIn("3 (known subtotal)", markdown)
        self.assertIn("3 known minutes lost (duration missing for 1 occurrence)", self.weekly(self.report(), digest))

    def test_weekly_friction_distinguishes_partial_known_and_unknown_durations(self):
        def summarize(minutes, unknown):
            return self.weekly({"calls": 0, "snapshot": {"totalCost": 0}}, {
                "actionable_items": 1, "top": [{"count": 2, "human_interruptions": 0,
                    "lost_minutes": minutes, "unknown_lost_minutes_occurrences": unknown}],
            })

        self.assertIn("3 known minutes lost (duration missing for 1 occurrence)", summarize(3, 1))
        self.assertIn("0 minutes lost.", summarize(0, 0))
        self.assertIn("time lost unavailable", summarize(None, 2))

    def test_context_day_rejects_unrepresentable_offsets(self):
        self.addCleanup(time.tzset)
        with patch.dict(os.environ, {"TZ": "UTC"}):
            time.tzset()
            for stamp in ("0001-01-01T00:00:00+14:00", "9999-12-31T23:59:59-12:00"):
                with self.subTest(stamp=stamp):
                    self.assertIsNone(context_audit.day(stamp))

    def test_provider_equivalent_rates_survive_native_claude_reconciliation(self):
        self.write_json(self.limits / "model-rates.json", {"rates": {"claude/Sonnet": {"outputPerToken": 1}}})
        self.cache(dict(providerId="claude", model="Sonnet", timestamp=STAMP,
                        sessionId="session", messageId="message", breakdown={"outputTokens": 4}))
        self.assertEqual(self.report()["snapshot"]["totalCost"], 4)
        self.claude({"type": "assistant", "sessionId": "session",
                     "message": {"id": "message", "model": "Sonnet", "usage": {"output_tokens": 4}}})
        report = self.report()
        self.assertEqual(report["calls"], 1)
        self.assertEqual(report["snapshot"]["totalCost"], 4)
        self.assertEqual(report["snapshot"]["pricingCoverage"]["status"], "complete")
        rates = {"claude/Sonnet": {"outputPerToken": 1}, "claude-code/Sonnet": {"outputPerToken": 0},
                 "Sonnet": {"inputPerToken": 2}, "claude/sonnet": {"outputPerToken": 3}}
        self.assertEqual(price_call("CLAUDE-CODE", "Sonnet", (2, 0, 0, 4), rates).total, 4)
        self.assertEqual(price_call("claude", "sonnet", (0, 0, 0, 4), rates).total, 12)

    def test_claude_qualified_rate_beats_bare_rate_before_and_after_native_reconciliation(self):
        self.write_json(self.limits / "model-rates.json", {"rates": {
            "claude/sonnet": {"outputPerToken": 1},
            "sonnet": {"outputPerToken": 0.5},
        }})
        self.cache(dict(providerId="claude-code", model="sonnet", timestamp=STAMP,
                        messageId="message", breakdown={"outputTokens": 4}))
        for native in (False, True):
            with self.subTest(native=native):
                if native:
                    self.claude({"type": "assistant", "sessionId": "session", "message": {
                        "id": "message", "model": "sonnet", "usage": {"output_tokens": 4},
                    }})
                report = self.report()
                self.assertEqual(report["calls"], 1)
                self.assertEqual(report["snapshot"]["totalCost"], 4)
                self.assertEqual(report["snapshot"]["pricingCoverage"]["status"], "complete")

    def test_private_report_keeps_explicit_custom_role_with_safe_default_category(self):
        self.claude({"type": "assistant", "message": {"model": "example", "usage": {"output_tokens": 1}}})
        agents = self.paseo / "agents"
        agents.mkdir()
        self.write_json(agents / "example.json", {
            "id": "fixture-agent", "title": "Review changes", "provider": "claude",
            "runtimeInfo": {"sessionId": "session", "model": "example"},
            "labels": {"role": "Example Reviewer"},
        })
        default = self.report()
        private = self.report("--private-metadata")
        self.assertEqual(default["facts"][0]["role"], "Code Reviewer")
        self.assertNotIn("Example Reviewer", json.dumps(default))
        self.assertEqual(private["facts"][0]["role"], "Example Reviewer")
        self.assertEqual(private["facts"][0]["roleCategory"], "Code Reviewer")
        profiles = usage_report.profile_maps({"daemon": {"agentProfiles": [
            {"name": "Example Reviewer", "provider": "claude", "model": "example"},
        ]}})
        self.assertEqual(usage_report.role({"provider": "claude", "model": "example"}, profiles), "Example Reviewer")

    def test_subscription_tags_only_the_provider_with_plan_evidence(self):
        self.cache(*[
            dict(providerId=provider, model="MiniMax-M3", timestamp=STAMP, breakdown={"outputTokens": 4})
            for provider in ("opencode/openrouter", "opencode/opencode-go", "opencode/minimax")
        ])
        markdown = self.report()["markdown"]
        for provider in ("openrouter", "minimax", "opencode-go"):
            row, = [line for line in markdown.splitlines() if line.startswith(f"| opencode/{provider} |")]
            self.assertEqual("subscription" in row, provider == "opencode-go")
        self.assertFalse(usage_report.is_subscription("opencode/openrouter", "token-plan-model"))
        self.assertTrue(usage_report.is_subscription("opencode/minimax-token-plan", "MiniMax-M3"))

    def test_validated_codex_cache_reaches_direct_reader_before_windowing(self):
        def row(timestamp, **values):
            return dict(providerId="codex", model="example", timestamp=timestamp,
                        sessionId="fixture-session", responseId="fixture-response",
                        breakdown={"outputTokens": 4}) | values
        self.cache(row(STAMP), row("2024-06-11T12:00:00Z"),
                   row(STAMP, breakdown={"outputTokens": "invalid"}),
                   row("2024-06-10T12:00:00Z", breakdown={"outputTokens": "invalid"}))
        args = SimpleNamespace(home=self.root, since=DAY, until=DAY, compare=None)
        coverage = {"filesScanned": 0, "diskDays": set()}
        with patch.object(usage_report, "read_codex", return_value=([], coverage)) as reader:
            _, data = usage_report.build(args)
        reader.assert_called_once()
        (root, start, end, missing, diagnostics), kwargs = reader.call_args
        self.assertEqual(root, self.root / ".codex")
        self.assertEqual((start, end), (dt.date.fromisoformat(DAY),) * 2)
        self.assertEqual(
            [(cached["day"].isoformat(), cached["cache_session_id"], cached["response_id"], cached["tok"])
             for cached in kwargs["cache_rows"]],
            [(date, "fixture-session", "fixture-response", (0, 0, 0, 4)) for date in (DAY, "2024-06-11")],
        )
        self.assertEqual(diagnostics.invalid_counters, 1)
        self.assertEqual(data["rows"], [])

    def test_codex_cache_only_copy_does_not_move_call_into_report_window(self):
        row = dict(providerId="codex", model="example", sessionId="fixture-session",
                   responseId="fixture-response", breakdown={"outputTokens": 4})
        self.write_json(self.limits / "scan-cache.json", {"files": {
            "sessions/rollout.jsonl": {"rows": [dict(row, timestamp="2024-06-11T12:00:00Z")]},
            "archived_sessions/rollout.jsonl": {"rows": [dict(row, timestamp=STAMP)]},
        }})
        self.assertEqual(self.report()["calls"], 0)
        self.assertEqual(self.report("--since", "2024-06-11")["calls"], 1)
