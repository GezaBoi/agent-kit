#!/usr/bin/env python3
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from tools import context_audit as audit


RATES = {
    "cheap": {
        "inputPerToken": 0.0002, "cacheReadPerToken": 0.0005,
        "cacheWritePerToken": 0.001, "outputPerToken": 0.003,
    },
    "expensive": {
        "inputPerToken": 0.002, "cacheReadPerToken": 0.005,
        "cacheWritePerToken": 0.01, "outputPerToken": 0.03,
    },
}


def write_transcript(home, provider, models, *, claude_blocks=False, codex_duplicates=False):
    records = []
    timestamp = "2024-06-12T12:00:00Z"
    output = "x" * 80
    for i, model in enumerate(models):
        # The first call costs the same as the others but leaves 30 tokens of
        # context growth on the next call for the 20-token tool output.
        uncached, generated = (70, 12) if i == 0 else (100, 10)
        if provider == "claude":
            content = [{"type": "tool_use", "name": "Read", "id": "read"}] if i == 0 else []
            records.append({"type": "assistant", "message": {
                "model": model, "content": content,
                "usage": {"input_tokens": uncached, "cache_read_input_tokens": 40,
                          "cache_creation_input_tokens": 40, "output_tokens": generated},
            }})
            if claude_blocks:
                first = records[-1]
                # Two requests share a message ID and have identical usage.
                first["message"]["id"] = f"message-{1 if i == 2 else i}"
                if i in (1, 2):
                    first["requestId"] = f"request-{i}"
                final = dict(first, message=dict(first["message"], content=[
                    {"type": "text", "text": "Done"},
                ]))
                if i == 0:
                    first["message"]["usage"] = dict(first["message"]["usage"], output_tokens=1)
                records.append(final)
                if i == 0:
                    records.append(dict(final, message=dict(final["message"], content=[], usage=dict(
                        final["message"]["usage"], input_tokens=1))))
                    records.append(dict(first, message=dict(first["message"], content=[])))
            if i == 0:
                records.append({"type": "user", "message": {"content": [
                    {"type": "tool_result", "tool_use_id": "read", "content": output},
                ]}})
        else:
            records.extend([
                {"type": "turn_context", "payload": {"model": model}},
                {"type": "token_usage_record", "payload": {"usage": {
                    "input_tokens": uncached + 80, "cached_input_tokens": 40,
                    "cache_write_input_tokens": 40, "output_tokens": generated,
                }}},
            ])
            if codex_duplicates:
                usage = records[-1]
                usage["payload"]["response_id"] = f"response-{i}"
                records.append(usage)
            if i == 0:
                records.extend([
                    {"type": "response_item", "payload": {
                        "type": "function_call", "name": "Read", "call_id": "read",
                    }},
                    {"type": "response_item", "payload": {
                        "type": "function_call_output", "call_id": "read", "output": output,
                    }},
                ])
    path = home / (".claude/projects/demo" if provider == "claude" else ".codex/sessions") / "session.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text("".join(json.dumps(dict(record, timestamp=timestamp)) + "\n" for record in records),
                    encoding="utf-8")
    return path


class ContextAuditTests(unittest.TestCase):
    def run_audit(self, rates, *, claude_blocks=False, codex_duplicates=False,
                  codex_session=None, **sessions):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name).resolve()
            home, paseo = root / "home", root / "paseo"
            for provider, models in sessions.items():
                path = write_transcript(home, provider, models, claude_blocks=claude_blocks,
                                        codex_duplicates=codex_duplicates)
                if provider == "codex" and codex_session:
                    stem, payload, session_id = codex_session
                    records = path.read_text(encoding="utf-8")
                    header = json.dumps({"type": "session_meta", "payload": payload})
                    path.unlink()
                    path.with_stem(stem).write_text(header + "\n" + records, encoding="utf-8")
                    agent = paseo / "agents/fixture.json"
                    agent.parent.mkdir(parents=True)
                    agent.write_text(json.dumps({
                        "sessionId": session_id, "title": "Session title", "projectName": "Fixture project",
                        "labels": {"role": "Implementer"},
                    }), encoding="utf-8")
            rate_file = paseo / "usage-limits/model-rates.json"
            rate_file.parent.mkdir(parents=True)
            rate_file.write_text(json.dumps({"rates": rates}), encoding="utf-8")
            markdown, snapshot = root / "audit.md", root / "audit.json"
            runner = Path(__file__).resolve().parents[1] / "sync.py"
            result = subprocess.run([
                sys.executable, str(runner), "usage", "context-audit",
                "--home", str(home), "--paseo-home", str(paseo),
                "--until", "2024-06-12", "--out-md", str(markdown), "--out-json", str(snapshot),
            ], capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(snapshot.read_text(encoding="utf-8")), markdown.read_text(encoding="utf-8")

    def test_claude_counts_each_message_and_request_once_with_most_complete_usage(self):
        report, _ = self.run_audit(RATES, claude=["cheap"] * 30, claude_blocks=True)
        session, = report["sessions"]
        self.assertEqual(session["calls"], 30)
        self.assertEqual(session["ownCost"], 3.30)
        self.assertEqual([call["output"] for call in session["modelCalls"]], [12] + [10] * 29)

    def test_claude_tool_carry_spans_deduplicated_calls(self):
        report, _ = self.run_audit(RATES, claude=["cheap"] * 30, claude_blocks=True)
        session, = report["sessions"]
        tool, = session["tools"]
        self.assertEqual(tool["attributedSize"], 20)
        self.assertAlmostEqual(tool["carryCost"], 0.29)
        self.assertEqual(session["carryCost"], 0.29)

    def test_claude_sampling_threshold_uses_deduplicated_calls(self):
        report, _ = self.run_audit(RATES, claude=["cheap"] * 15, claude_blocks=True)
        self.assertEqual(len(report["sessions"]), 0)
        self.assertEqual(report["selection"], {"top10": [], "random20": []})

    def test_codex_counts_each_response_once_even_with_identical_usage(self):
        report, _ = self.run_audit(RATES, codex=["cheap"] * 30, codex_duplicates=True)
        session, = report["sessions"]
        self.assertEqual(session["calls"], 30)
        self.assertEqual(session["ownCost"], 3.30)
        self.assertEqual(session["carryCost"], 0.29)

    def test_codex_rollout_uses_session_id_for_metadata(self):
        suffix = "00000000-0000-4000-8000-000000000001"
        rollout = f"rollout-2024-06-12T12-00-00-{suffix}"
        payload_id = "00000000-0000-4000-8000-000000000002"
        for stem, payload, session_id in (
            (rollout, {"id": payload_id}, payload_id),
            (rollout, {}, suffix),
            ("session", {}, "session"),
        ):
            with self.subTest(stem=stem, payload=payload):
                report, _ = self.run_audit(
                    RATES, codex=["cheap"] * 30,
                    codex_session=(stem, dict(payload, cwd="/fallback"), session_id),
                )
                session, = report["sessions"]
                self.assertEqual(session["calls"], 30)
                self.assertRegex(session["title"], r"^session-[0-9a-f]+$")
                self.assertEqual((session["project"], session["role"]), ("Fixture project", "Implementer"))

    def test_unpriced_claude_session_without_message_ids_writes_both_reports(self):
        report, markdown = self.run_audit({}, claude=["unpriced"] * 30)
        session, = report["sessions"]
        self.assertEqual(session["calls"], 30)
        self.assertEqual(session["unpricedCalls"], 30)
        self.assertIsNone(session["ownCost"])
        self.assertTrue(all(call["ownCost"] is None for call in session["modelCalls"]))
        self.assertEqual(report["groups"]["top10"]["carryShareOfSessionCostPercent"], 0)
        self.assertEqual(report["sampleToolCalls"]["total"], 1)
        self.assertTrue(report["invariant"]["allSessionsPass"])
        self.assertIn("Unknown", markdown)
        self.assertIn("30 sampled calls with missing model rates", markdown)

    def test_codex_prices_each_models_calls_and_tool_carry(self):
        report, markdown = self.run_audit(RATES, codex=["cheap"] * 15 + ["expensive"] * 15)
        session, = report["sessions"]
        self.assertEqual(session["ownCost"], 18.15)
        self.assertEqual(session["cachedInputCost"], 3.3)
        self.assertEqual(session["carryCost"], 1.64)
        self.assertEqual(session["baseContextCost"], 1.66)
        self.assertAlmostEqual(session["tools"][0]["carryCost"], 1.64)
        self.assertEqual([call["ownCost"] for call in session["modelCalls"]], [0.11] * 15 + [1.1] * 15)
        self.assertTrue(report["invariant"]["allSessionsPass"])
        self.assertIn("$18.1500", markdown)

    def test_mixed_inventory_keeps_priced_calls_when_a_model_is_unpriced(self):
        report, markdown = self.run_audit(RATES, claude=["cheap"] * 15 + ["unpriced"] * 15,
                                          codex=["expensive"] * 30)
        claude = next(session for session in report["sessions"] if session["role"] == "Claude Code User")
        self.assertEqual(len(report["sessions"]), 2)
        self.assertEqual(claude["unpricedCalls"], 15)
        self.assertEqual(claude["ownCost"], 1.65)
        self.assertEqual(claude["cachedInputCost"], 0.3)
        self.assertEqual(claude["carryCost"], 0.14)
        self.assertEqual([call["ownCost"] for call in claude["modelCalls"]], [0.11] * 15 + [None] * 15)
        self.assertEqual(report["groups"]["top10"]["sessionCost"], 34.65)
        self.assertEqual(report["groups"]["top10"]["unpricedCalls"], 15)
        self.assertTrue(any("missing model rates" in note for note in report["limitations"]))
        self.assertIn("$1.6500 (priced subtotal)", markdown)
        self.assertIn("15 sampled calls with missing model rates", markdown)

    def test_category_classifier(self):
        self.assertEqual(audit.classify("shell","pytest -q"),"test:pytest")
        self.assertEqual(audit.classify("Bash","git diff --stat"),"git:diff")
        self.assertEqual(audit.classify("Read"),"read:cat/sed")
        self.assertEqual(audit.classify("Edit"),"patch")
        self.assertEqual(audit.classify("Bash","rg TODO src"),"search:rg")
        self.assertEqual(audit.classify("Bash","bash -lc 'cd repo && npm run test:e2e'"),"test:npm")
        self.assertEqual(audit.classify("Bash","zsh -lc 'cd repo && pnpm exec vitest run'"),"test:vitest")
        self.assertEqual(audit.classify("Bash","swift test"),"test:swift")
        self.assertEqual(audit.classify("Bash","unrecognized-tool --flag"),"shell:command")

    def test_carry_cost_arithmetic(self):
        self.assertAlmostEqual(audit.carry_cost(120,3,0.000001),0.00036)
        self.assertEqual(audit.carry_cost(-3,10,1),0)
        self.assertEqual(audit.carry_cost(10,-2,1),0)

    def test_observed_carry_respects_cached_input_invariant(self):
        calls=[
            {"input":100,"cached":0,"cacheCreate":0,"epoch":0},
            {"input":100,"cached":40,"cacheCreate":0,"epoch":0},
            {"input":100,"cached":40,"cacheCreate":0,"epoch":0},
            {"input":20,"cached":0,"cacheCreate":0,"epoch":1},
        ]
        tools=[{"callIndex":0,"epoch":0,"size":70,"category":"read:cat/sed"}]
        for call in calls:
            call["cacheReadRate"] = 0.01
        carried,cached_cost=audit.attribute_carry(calls,tools)
        self.assertEqual(tools[0]["attributedSize"],40)
        self.assertAlmostEqual(carried,0.8)
        self.assertAlmostEqual(cached_cost,0.8)
        self.assertLessEqual(carried,cached_cost)


if __name__=="__main__": unittest.main()
