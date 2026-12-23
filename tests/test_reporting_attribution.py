"""End-to-end regressions for reporting attribution using synthetic transcripts."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from test_isolation import IsolatedTestCase


RUNNER = Path(__file__).resolve().parents[1] / "sync.py"
DAY = "2024-06-12"
STAMP = DAY + "T12:00:00Z"


def event(kind, **payload):
    return dict(type=kind, timestamp=STAMP, payload=payload)


def codex_call(index, *, context=10, cached=0, written=0, output=1):
    return event("token_usage_record", response_id=f"response-{index}", model="codex-fixture",
                 usage=dict(input_tokens=context, cached_input_tokens=cached,
                            cache_write_input_tokens=written, output_tokens=output))


def claude_call(index, *, context=10, cached=0, written=0, output=1, **fields):
    return dict(type="assistant", timestamp=STAMP, message=dict(
        id=f"message-{index}", model="claude-fixture", usage=dict(
            input_tokens=context - cached - written, cache_read_input_tokens=cached,
            cache_creation_input_tokens=written, output_tokens=output), **fields))


class ReportingAttributionTests(IsolatedTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.home = self.root / "home"
        self.paseo = self.home / ".paseo"
        self.project = self.root / "project"
        self.project.mkdir()
        self.write_json("projects/projects.json", [dict(
            rootPath=str(self.project), displayName="Fixture Project")])
        rates = dict(inputPerToken=0.0000001, outputPerToken=0.0000001,
                     cacheReadPerToken=0.00001, cacheWritePerToken=0.0000001)
        self.write_json("usage-limits/model-rates.json", dict(rates={
            "codex-fixture": rates, "claude-fixture": rates,
        }))

    def write_json(self, relative, value):
        path = self.paseo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value), encoding="utf-8")
        return path

    def write_log(self, relative, rows):
        path = self.home / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        return path

    def agent(self, filename, sid, **fields):
        return self.write_json(f"agents/{filename}.json", dict(
            sessionId=sid, cwd=str(self.project), **fields))

    def run_report(self, command="report", *extra):
        output = self.root / "audit.json"
        options = ["--out-json", str(output)] if command == "context-audit" else ["--format", "json"]
        result = subprocess.run(
            [sys.executable, str(RUNNER), "usage", command, "--home", str(self.home),
             "--since", DAY, "--until", DAY, *options, *extra],
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = output.read_text() if command == "context-audit" else result.stdout
        return json.loads(payload), payload + result.stdout

    def test_token_components_reconcile_and_context_includes_all_input(self):
        self.write_log(".codex/sessions/session.jsonl", [
            codex_call(0, context=15, cached=9, written=5, output=6),
        ])
        self.write_log(".claude/projects/fixture/session.jsonl", [
            claude_call(0, context=15, cached=9, written=5, output=6),
        ])
        report, _ = self.run_report()
        snapshot = report["snapshot"]
        self.assertEqual(snapshot["peakContextByRole"], {
            "Claude Code User": {"p50": 15, "p90": 15}, "unknown": {"p50": 15, "p90": 15},
        })
        self.assertEqual(snapshot["models"]["codex-fixture"]["tokens"], 15)
        self.assertEqual(snapshot["totalTokens"], 42)
        for dimension in ("models", "providers", "roles", "projects", "days"):
            with self.subTest(dimension=dimension):
                self.assertEqual(sum(row["cacheCreate"] for row in snapshot[dimension].values()), 10)
                self.assertEqual(sum(row["totalTokens"] for row in snapshot[dimension].values()), 42)
        self.assertEqual(sum(row["tokens"] for row in report["facts"]), 42)
        self.assertEqual(sum(row["cacheCreate"] for row in report["facts"]), 10)

    def test_predecessor_components_link_successors_chains_and_cycles(self):
        roots = {
            "z": {"deliverable": "original-fixture"},
            "a": {"predecessor": "z", "deliverable": "successor-fixture"},
            "b": {"predecessor": "a"},
            "c": {"predecessor": "d"},
            "d": {"predecessor": "e"},
            "e": {"predecessor": "c"},
            "y": {},
            "x": {"predecessor": "y"},
        }
        def write_agents(order):
            for index, aid in enumerate(order):
                self.agent(str(index), aid, id=aid, labels=roots[aid])

        for aid in roots:
            self.write_log(f".codex/sessions/{aid}.jsonl", [codex_call(0)])
        write_agents(roots)
        report, _ = self.run_report("report", "--private-metadata")
        facts = report["facts"]
        self.assertEqual({row["deliverable"]: row["calls"] for row in facts}, {
            "Fixture Project|label:original-fixture": 3,
            "Fixture Project|root:c": 3,
            "Fixture Project|root:x": 2,
        })
        write_agents(reversed(roots))
        self.assertEqual(self.run_report("report", "--private-metadata")[0]["facts"], facts)

    def test_orchestrator_and_missing_deliverable_cost_are_distinct(self):
        # The subtotals are smaller than the former display rounding step.
        self.write_json("config.json", {"daemon": {"agentProfiles": [
            {"name": "Implementer", "provider": "codex", "model": "codex-fixture"},
        ]}})
        self.agent("known", "known", provider="codex", labels={"role": "Implementer"})
        self.agent("project", "project", labels={"role": "Project Orchestrator"})
        self.agent("main", "main", provider="claude", labels={"role": "Main Orchestrator"})
        self.agent("linked", "linked", id="linked", labels={"role": "Lead"})
        for sid in ("known", "project", "linked", "unlinked"):
            self.write_log(f".codex/sessions/{sid}.jsonl", [codex_call(0, context=1)])
        self.write_log(".claude/projects/fixture/main.jsonl", [claude_call(0, context=1)])
        report, _ = self.run_report()
        snapshot = report["snapshot"]
        coverage = snapshot["coverage"]
        self.assertAlmostEqual(coverage["orchestratorCost"], 4e-7, places=14)
        self.assertEqual(coverage["missingDeliverableCalls"], 1)
        self.assertAlmostEqual(coverage["missingDeliverableCost"], 2e-7, places=14)
        self.assertAlmostEqual(coverage["unattributedCost"], 2e-7, places=14)
        self.assertAlmostEqual(snapshot["deliverables"][0]["totalCost"], 2e-7, places=14)
        self.assertAlmostEqual(snapshot["totalCost"], 1e-6, places=14)

    def test_runtime_session_attribution_project_and_roles_match_in_both_reports(self):
        self.agent("claude", "stale-session", id="fixture-agent", title="TITLE_CANARY",
                   runtimeInfo={"sessionId": "current-session"}, config=["invalid"],
                   labels={"role": "Lead"})
        self.agent("stale", "codex-session", labels=["invalid"],
                   runtimeInfo={"sessionId": "other-session"})
        self.agent("codex", "codex-session", runtimeInfo=["invalid"], labels={"role": "Implementer"})
        self.agent("z-legacy", "current-session", labels={"role": "Scout"})
        outside = self.write_json("external.json", dict(sessionId="codex-session", labels={"role": "Scout"}))
        (self.paseo / "agents/z-link.json").symlink_to(outside)
        external_dir = self.paseo / "external"
        external_dir.mkdir()
        (external_dir / "agent.json").write_text(outside.read_text())
        (self.paseo / "agents/z-folder").symlink_to(external_dir, target_is_directory=True)
        self.write_json("agents/malformed.json", ["INVALID_METADATA_CANARY"])
        self.write_log(".claude/projects/fixture/filename.jsonl", [
            dict(claude_call(0), sessionId="current-session"),
            *(claude_call(index) for index in range(1, 30)),
        ])
        self.write_log(".codex/sessions/rollout.jsonl", [
            event("session_meta", id="codex-session"), *(codex_call(index) for index in range(30)),
        ])
        self.write_log(".claude/projects/fixture/stale-session.jsonl", [
            claude_call(index + 30) for index in range(30)
        ])
        wanted = {("Fixture Project", "Lead"), ("Fixture Project", "Implementer"),
                  ("unknown", "Claude Code User")}
        audit, audit_output = self.run_report("context-audit")
        report, report_output = self.run_report()
        self.assertEqual({(row["project"], row["role"]) for row in audit["sessions"]}, wanted)
        self.assertEqual({(row["project"], row["role"]) for row in report["facts"]}, wanted)
        for canary in ("TITLE_CANARY", "fixture-agent", "INVALID_METADATA_CANARY", "codex-session"):
            self.assertNotIn(canary, audit_output + report_output)
        for command in ("report", "context-audit"):
            self.assertIn("TITLE_CANARY", self.run_report(command, "--private-metadata")[1])

    def test_carry_receipt_stops_at_compaction_even_when_context_grows(self):
        invocation = dict(type="tool_use", id="tool", name="Read", input=dict(file_path="fixture.txt"))
        self.write_log(".claude/projects/fixture/session.jsonl", [
            claude_call(0, content=[invocation]),
            dict(type="system", subtype="compact_boundary", timestamp=STAMP),
            dict(type="user", timestamp=STAMP, message=dict(content=[
                dict(type="tool_result", tool_use_id="tool", content="x" * 80)])),
            *(claude_call(index, context=100, cached=90) for index in range(1, 30)),
        ])
        self.write_log(".codex/sessions/session.jsonl", [
            event("response_item", type="function_call", response_id="response-0",
                  call_id="tool", name="exec_command", arguments={"cmd": "cat fixture.txt"}),
            codex_call(0),
            event("response_item", type="function_call", response_id="response-1",
                  call_id="delayed", name="exec_command", arguments={"cmd": "cat fixture.txt"}),
            event("compacted"),
            event("response_item", type="function_call_output", call_id="tool", output="x" * 80),
            event("response_item", type="function_call_output", call_id="delayed", output="x" * 80),
            codex_call(1, context=100, cached=90),
            *(codex_call(index, context=200, cached=190) for index in range(2, 30)),
        ])
        audit, _ = self.run_report("context-audit")
        self.assertEqual(len(audit["sessions"]), 2)
        for session in audit["sessions"]:
            with self.subTest(model=session["model"]):
                self.assertEqual(session["compactions"], 1)
                self.assertEqual(len(session["tools"]), 2 if session["model"] == "codex-fixture" else 1)
                self.assertTrue(all(tool["attributedSize"] == 0 for tool in session["tools"]))
                self.assertEqual(session["carryCost"], 0)

    def test_rereads_resolve_literal_paths_within_each_session(self):
        cwd = str(self.project)
        workdir = "subdirectory"
        content = "x" * 80
        claude_rows, codex_rows = [], [event("session_meta", cwd=cwd)]
        for index in range(30):
            blocks = []
            if index < 3:
                name, path = [("Read", "PATH_CANARY"), ("Read", cwd + "/PATH_CANARY"),
                              ("Write", "PATH_CANARY")][index]
                blocks = [dict(type="tool_use", id=f"tool-{index}", name=name, input=dict(file_path=path))]
            elif index == 3:
                blocks = [dict(type="tool_use", id="tool-3", name="Bash",
                               input=dict(command="cat PATH_CANARY | sed -n '1p'"))]
            claude_rows.append(dict(claude_call(index, context=100 + index * 30, cached=index * 30,
                                               content=blocks), cwd=cwd if index == 0 else None))
            if blocks:
                claude_rows.append(dict(type="user", timestamp=STAMP, message=dict(content=[
                    dict(type="tool_result", tool_use_id=f"tool-{index}", content=content)])))
            if index < 3:
                command = ["cat PATH_CANARY", "cat ../PATH_CANARY", "cat ../PATH_CANARY"][index]
                args = dict(cmd=command, workdir=cwd if index == 0 else workdir)
                if index == 2:
                    # An explicit different workdir makes this the first read of a different file.
                    args["workdir"] = str(self.root / "other" / "subdirectory")
                codex_rows.extend([
                    event("response_item", type="function_call", response_id=f"response-{index}",
                          call_id=f"tool-{index}", name="exec_command", arguments=json.dumps(args)),
                    event("response_item", type="function_call_output", call_id=f"tool-{index}",
                          output=content),
                ])
            codex_rows.append(codex_call(index, context=100 + index * 30, cached=index * 30))
        self.write_log(".claude/projects/fixture/session.jsonl", claude_rows)
        self.write_log(".codex/sessions/session.jsonl", codex_rows)
        # A first read of the same absolute identity in another session adds no reread.
        self.write_log(".claude/projects/fixture/independent.jsonl", [
            dict(claude_rows[0], message=dict(claude_rows[0]["message"], id="independent")),
            claude_rows[1],
            *(claude_call(index + 30, context=130, cached=30) for index in range(1, 30)),
        ])
        audit, output = self.run_report("context-audit")
        self.assertEqual(len(audit["sessions"]), 3)
        repeated_cost = sum(session["tools"][1]["carryCost"]
                            for session in audit["sessions"] if len(session["tools"]) > 1)
        self.assertGreater(repeated_cost, 0)
        self.assertEqual(audit["groups"]["top10"]["rereadFiles"], 2)
        self.assertAlmostEqual(audit["groups"]["top10"]["rereadCarryCost"], repeated_cost, places=6)
        self.assertNotIn("PATH_CANARY", output)
        self.assertNotIn("fileHash", output)

    def test_codex_partial_same_day_cache_keeps_independent_calls_and_dedupes_archive(self):
        sid = "00000000-0000-4000-8000-000000000001"
        filename = f"rollout-{sid}.jsonl"
        self.agent("native", sid, labels={"role": "Implementer"})
        self.agent("cached", "cache-session", labels={"role": "Lead"})
        stale = self.home / ".codex/sessions" / filename
        duplicate = dict(providerId="codex", model="codex-fixture", timestamp=STAMP,
                         breakdown=dict(uncachedInputTokens=100, cachedInputTokens=60, outputTokens=5))
        fallback = dict(duplicate, timestamp=DAY + "T12:01:00Z", sessionId="cache-session",
                        dedupKey="fingerprint", breakdown=dict(outputTokens=9))
        # Equal fingerprints can describe different calls.
        independent = dict(fallback, responseId="cache-response-two")
        fallback["responseId"] = "cache-response-one"
        same_session = dict(independent, sessionId=sid, responseId="cache-response-three")
        self.write_json("usage-limits/scan-cache.json", dict(files={
            str(stale): dict(rows=[duplicate, fallback, independent, same_session]),
        }))
        for folder in ("sessions", "archived_sessions"):
            with self.subTest(folder=folder):
                source = self.write_log(f".codex/{folder}/{filename}", [
                    event("session_meta", id=sid), codex_call(0, context=100, cached=60, output=5),
                ])
                report, _ = self.run_report()
                self.assertEqual(report["calls"], 4)
                self.assertEqual({row["role"]: (row["calls"], row["tokens"]) for row in report["facts"]},
                                 {"Implementer": (2, 114), "Lead": (2, 18)})
                source.unlink()
