"""Synthetic regressions for the local reporting commands."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from test_isolation import IsolatedTestCase


RUNNER = Path(__file__).resolve().parents[1] / "sync.py"
TIMESTAMP = "2024-06-12T12:00:00Z"


class ReportingPrivacyTests(IsolatedTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.home = self.root / "home"
        self.paseo = self.home / ".paseo"
        self.claude = self.home / ".claude/projects/example"
        self.codex = self.home / ".codex/sessions"
        for path in (self.claude, self.codex, self.paseo / "agents", self.paseo / "usage-limits"):
            path.mkdir(parents=True)
        self.session = "00000000-0000-4000-8000-000000000001"
        self.claude_log = self.claude / f"{self.session}.jsonl"
        self.codex_log = self.codex / "rollout.jsonl"

    def run_report(self, command, *args):
        output = self.root / "audit.json"
        options = ["--out-json", str(output)] if command == "context-audit" else ["--format", "json"]
        result = subprocess.run(
            [sys.executable, str(RUNNER), "usage", command, "--home", str(self.home),
             "--since", "2024-06-12", "--until", "2024-06-12", *options, *args],
            capture_output=True, text=True, timeout=3,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = output.read_text() if command == "context-audit" else result.stdout
        return json.loads(payload), result.stdout + result.stderr + payload

    def write_rows(self, path, rows):
        path.write_text("".join(json.dumps(dict(row, timestamp=TIMESTAMP)) + "\n" for row in rows))

    def claude_rows(self, *, tools=()):
        for index in range(30):
            yield dict(type="assistant", message=dict(
                id=f"message-{index}", model="example-claude",
                usage=dict(input_tokens=12, output_tokens=4), content=tools if index == 0 else []))

    def codex_rows(self):
        for index in range(30):
            yield dict(type="token_usage_record", payload=dict(
                response_id=f"response-{index}", usage=dict(input_tokens=12, output_tokens=4)))

    def test_audit_exports_fixed_tool_categories_without_shell_text(self):
        tools = [
            dict(type="tool_use", id="shell", name="Bash",
                 input=dict(command="cat config.json | rg setting.password=SYNTHETIC_CANARY")),
            dict(type="tool_use", id="path", name="Read",
                 input=dict(file_path="odd\npath.PATH_CANARY")),
            dict(type="tool_use", id="custom", name="TOOL_CANARY"),
        ]
        self.write_rows(self.claude_log, self.claude_rows(tools=tools))
        report, output = self.run_report("context-audit")
        for canary in ("synthetic_canary", "path_canary", "tool_canary"):
            self.assertNotIn(canary, output.casefold())
        self.assertEqual([tool["category"] for tool in report["sessions"][0]["tools"]],
                         ["read:cat/sed", "read:cat/sed", "other"])

    def test_prompt_metadata_uses_opaque_ids_by_default(self):
        self.write_rows(self.claude_log, self.claude_rows())
        agent = dict(id="synthetic-agent-id", title="TITLE_CANARY", provider="claude",
                     runtimeInfo=dict(provider="claude", sessionId=self.session),
                     labels=dict(deliverable="DELIVERABLE_CANARY"))
        (self.paseo / "agents/agent.json").write_text(json.dumps(agent))
        report, output = self.run_report("report")
        audit, audit_output = self.run_report("context-audit")
        for canary in ("TITLE_CANARY", "DELIVERABLE_CANARY", "synthetic-agent-id", self.session):
            self.assertNotIn(canary, output + audit_output)
        snapshot = report["snapshot"]
        self.assertRegex(snapshot["agents"][0]["id"], r"^agent-[0-9a-f]+$")
        self.assertEqual(snapshot["agents"][0]["id"], snapshot["agents"][0]["title"])
        self.assertRegex(audit["sessions"][0]["title"], r"^session-[0-9a-f]+$")
        deliverable, = snapshot["deliverables"]
        self.assertRegex(deliverable["name"], r"^deliverable-[0-9a-f]+$")
        self.assertEqual({row["deliverable"] for row in snapshot["facts"]}, {deliverable["name"]})
        self.assertEqual(self.run_report("report")[0]["snapshot"]["agents"], snapshot["agents"])
        _, private = self.run_report("report", "--private-metadata")
        self.assertIn("TITLE_CANARY", private)
        self.assertIn("DELIVERABLE_CANARY", private)
        del agent["labels"]["deliverable"]
        (self.paseo / "agents/agent.json").write_text(json.dumps(agent))
        report, output = self.run_report("report")
        self.assertNotIn("TITLE_CANARY", output)
        self.assertRegex(report["snapshot"]["deliverables"][0]["name"], r"^deliverable-[0-9a-f]+$")

    def test_malformed_transcript_rows_are_skipped_without_echoing_content(self):
        for command in ("report", "context-audit"):
            for provider in ("claude", "codex"):
                for bad in (b"null", b"[]", b'{"value":"\xff"}'):
                    with self.subTest(command=command, provider=provider, bad=bad):
                        path = self.claude_log if provider == "claude" else self.codex_log
                        other = self.codex_log if provider == "claude" else self.claude_log
                        other.unlink(missing_ok=True)
                        self.write_rows(path, self.claude_rows() if provider == "claude" else self.codex_rows())
                        path.write_bytes(bad + b"\n" + path.read_bytes())
                        report, output = self.run_report(command)
                        calls = report["calls"] if command == "report" else report["sessions"][0]["calls"]
                        self.assertEqual(calls, 30)
                        self.assertIn("Malformed rows skipped: 1", output)

    def test_invalid_counters_are_skipped_without_echoing_content(self):
        self.write_rows(self.claude_log, [
            dict(type="assistant", message=dict(model="example-claude", usage=dict(output_tokens=value)))
            for value in ("COUNTER_CANARY", -1, True, 1.5)
        ] + list(self.claude_rows()))
        self.write_rows(self.codex_log, [
            dict(type="token_usage_record", payload=dict(usage=dict(output_tokens="COUNTER_CANARY")))
        ] + list(self.codex_rows()))
        for command in ("report", "context-audit"):
            with self.subTest(command=command):
                report, output = self.run_report(command)
                calls = report["calls"] if command == "report" else sum(s["calls"] for s in report["sessions"])
                self.assertEqual(calls, 60)
                self.assertNotIn("COUNTER_CANARY", output)
                self.assertIn("Invalid token counters skipped: 5", output)

    def test_invalid_cached_counter_is_skipped_without_echoing_content(self):
        self.write_rows(self.claude_log, self.claude_rows())
        row = dict(providerId="claude", model="example-claude", timestamp=TIMESTAMP,
                   breakdown=dict(outputTokens="COUNTER_CANARY"))
        cache = self.paseo / "usage-limits/scan-cache.json"
        cache.write_text(json.dumps(dict(files={"synthetic.jsonl": dict(rows=[row, None, []])})))
        report, output = self.run_report("report")
        self.assertEqual(report["calls"], 30)
        self.assertNotIn("COUNTER_CANARY", output)
        self.assertIn("Malformed rows skipped: 2", output)
        self.assertIn("Invalid token counters skipped: 1", output)

    def test_transcript_symlinks_outside_source_roots_are_ignored(self):
        outside = self.root / "outside"
        outside.mkdir()
        target = outside / "external.jsonl"
        self.write_rows(target, self.claude_rows())
        self.claude_log.symlink_to(target)
        (self.claude / "linked-directory").symlink_to(outside, target_is_directory=True)
        codex_target = outside / "codex.jsonl"
        self.write_rows(codex_target, self.codex_rows())
        self.codex_log.symlink_to(codex_target)
        (self.codex.parent / "archived_sessions").symlink_to(outside, target_is_directory=True)
        for command in ("report", "context-audit"):
            with self.subTest(command=command):
                report, _ = self.run_report(command)
                self.assertEqual(report["calls"] if command == "report" else report["sessions"],
                                 0 if command == "report" else [])

    def test_transcript_fifos_do_not_block_either_report(self):
        os.mkfifo(self.claude_log)
        os.mkfifo(self.codex_log)
        for command in ("report", "context-audit"):
            with self.subTest(command=command):
                report, _ = self.run_report(command)
                self.assertEqual(report["calls"] if command == "report" else report["sessions"],
                                 0 if command == "report" else [])

    def test_quota_history_only_reads_regular_files(self):
        path = self.home / ".local/state/agent-kit/usage/quota.jsonl"
        path.parent.mkdir(parents=True)
        outside = self.root / "external-quota.jsonl"
        self.write_rows(outside, [dict(provider="codex", percent=99)])
        for kind in ("symlink", "fifo"):
            with self.subTest(kind=kind):
                if kind == "symlink":
                    path.symlink_to(outside)
                else:
                    os.mkfifo(path)
                try:
                    report, _ = self.run_report("report")
                    self.assertEqual(report["snapshot"]["quota"], {})
                finally:
                    path.unlink()
        self.write_rows(path, [dict(provider="codex", percent=42)])
        report, _ = self.run_report("report")
        self.assertEqual(report["snapshot"]["quota"]["codex"]["maxPercent"], 42)

    def test_content_timestamps_win_over_restored_file_mtimes(self):
        self.write_rows(self.claude_log, self.claude_rows())
        self.write_rows(self.codex_log, self.codex_rows())
        for path in (self.claude_log, self.codex_log):
            with path.open("a") as stream:
                row = (next(self.claude_rows()) if path == self.claude_log else next(self.codex_rows()))
                if path == self.claude_log:
                    del row["message"]["id"]
                else:
                    del row["payload"]["response_id"]
                for timestamp in ("2024-06-11T12:00:00Z", "2024-06-13T12:00:00Z"):
                    stream.write(json.dumps(dict(row, timestamp=timestamp)) + "\n")
            os.utime(path, (1, 1))
        report, _ = self.run_report("report")
        audit, _ = self.run_report("context-audit")
        self.assertEqual(report["calls"], 60)
        self.assertEqual(sorted(session["calls"] for session in audit["sessions"]), [30, 30])
