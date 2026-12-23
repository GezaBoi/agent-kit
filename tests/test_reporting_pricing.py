"""End-to-end pricing regressions with synthetic local usage records."""
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from test_isolation import IsolatedTestCase
from contextlib import closing

from tools.weekly_usage import summary


DAY = "2024-06-12"
STAMP = DAY + "T12:00:00Z"
RUNNER = Path(__file__).resolve().parents[1] / "sync.py"


def strict_json(data):
    def invalid(value):
        raise ValueError(f"Non-finite report value: {value}")
    return json.loads(data, parse_constant=invalid)


class ReportingPricingTests(IsolatedTestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.paseo = self.root / ".paseo"
        (self.paseo / "usage-limits").mkdir(parents=True)


    def write_json(self, path, value):
        path.write_text(json.dumps(value), encoding="utf-8")

    def rates(self, **rates):
        self.write_json(self.paseo / "usage-limits/model-rates.json", {"rates": rates})

    def transcript(self, source, session, records):
        path = self.root / source / (session + ".jsonl")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(dict(row, timestamp=STAMP)) + "\n" for row in records),
                        encoding="utf-8")

    def codex(self, model, *, session="fixture", calls=30, input_tokens=2,
              cached=0, writes=0, output=0, tool=False):
        records = []
        for i in range(calls):
            cached_tokens = cached if not tool or i else 0
            records.append(dict(type="token_usage_record", payload=dict(
                model=model, response_id=f"response-{i}", usage=dict(
                    input_tokens=input_tokens + cached_tokens + writes,
                    cached_input_tokens=cached_tokens, cache_write_input_tokens=writes,
                    output_tokens=output))))
            if not i and tool:
                records.extend([
                    dict(type="response_item", payload=dict(type="function_call",
                         name="Read", call_id="read", response_id="response-0")),
                    dict(type="response_item", payload=dict(type="function_call_output",
                         call_id="read", output="x" * 8)),
                ])
        self.transcript(".codex/sessions", session, records)

    def cli(self, command, *args):
        return subprocess.run(
            [sys.executable, str(RUNNER), "usage", command, "--home", str(self.root),
             "--since", DAY, "--until", DAY, *args], check=True, text=True,
            capture_output=True, timeout=15)

    def report(self):
        return strict_json(self.cli("report", "--format", "json").stdout)

    def audit(self, *args):
        path = self.root / "audit.json"
        markdown = self.cli("context-audit", "--out-json", str(path), *args).stdout
        return strict_json(path.read_text(encoding="utf-8")), markdown

    def weekly(self, report, audit):
        return summary(DAY, DAY, report, {"actionable_items": 0, "top": []}, audit)

    def test_configured_unlisted_and_builtin_rates_and_reviewer_proxy(self):
        self.rates(**{
            "codex/example-model": {"inputPerToken": 5},
            "codex/gpt-6.2-sol": {"inputPerToken": 4},
            "codex/codex-auto-review": {"inputPerToken": 0},
            "example/example-reviewer": {"outputPerToken": 3},
        })
        self.write_json(self.paseo / "config.json", {"daemon": {"agentProfiles": [
            {"name": "Code Reviewer", "provider": "example", "model": "example-reviewer"},
        ]}})
        self.codex("example-model", session="unlisted")
        self.codex("gpt-6.2-sol", session="comparison")
        self.codex("codex-auto-review", session="review", output=2)
        report = self.report()
        self.assertEqual(report["snapshot"]["totalCost"], 720)
        self.assertEqual(report["snapshot"]["pricingCoverage"]["estimatedCalls"], 30)
        audit, markdown = self.audit()
        by_model = {s["model"]: s for s in audit["sessions"]}
        for model, cost in (("example-model", 300), ("gpt-6.2-sol", 240), ("codex-auto-review", 180)):
            self.assertEqual(by_model[model]["ownCost"], cost)
        self.assertIn("estimated rates", markdown)

    def test_zero_and_missing_positive_write_rates_keep_cached_cost(self):
        self.rates(**{
            "zero-write": {"inputPerToken": 2, "cacheReadPerToken": 1, "cacheWritePerToken": 0},
            "missing-write": {"inputPerToken": 2, "cacheReadPerToken": 1},
        })
        self.codex("zero-write", session="zero", writes=3, cached=2, tool=True)
        self.codex("missing-write", session="missing", writes=3, cached=2, tool=True)
        self.codex("missing-write", session="unused", writes=0, cached=0)
        report = self.report()
        self.assertEqual(report["snapshot"]["totalCost"], 476)
        self.assertEqual(report["snapshot"]["unpricedModelCalls"], 30)
        self.assertEqual(report["snapshot"]["pricingCoverage"]["status"], "partial")
        self.assertIn("$476.00 known subtotal", report["markdown"])
        audit, _ = self.audit()
        session = next(s for s in audit["sessions"] if s["unpricedCalls"])
        self.assertEqual(session["ownCost"], 178)
        self.assertEqual(session["modelCalls"][1]["missingComponents"], ["cache_write"])
        self.assertEqual(session["modelCalls"][1]["ownCost"], None)
        self.assertEqual(session["carryCost"], 58)
        self.assertEqual(session["carryPricingCoverage"], "complete")
        self.assertTrue(audit["invariant"]["allSessionsPass"])

    def test_claude_short_and_long_writes_from_native_and_cache(self):
        self.rates(**{"claude-example": {"inputPerToken": 4}})
        self.transcript(".claude/projects/fixture", "native", [
            {"type": "assistant", "message": {"id": f"message-{i}", "model": "claude-example",
             "usage": {"cache_creation_input_tokens": 10, "cache_creation": {
                 "ephemeral_5m_input_tokens": 7, "ephemeral_1h_input_tokens": 3}}}}
            for i in range(30)
        ])
        self.write_json(self.paseo / "usage-limits/scan-cache.json", {"files": {
            "cached.jsonl": {"rows": [dict(providerId="claude", model="claude-example",
                timestamp=STAMP, messageId="cache-message", breakdown=dict(
                    cacheCreationTokens=7,
                    cacheCreationLongTtlTokens=3))]}
        }})
        report = self.report()
        self.assertEqual(report["snapshot"]["totalCost"], 31 * 59)
        self.assertEqual(report["snapshot"]["pricingCoverage"]["estimatedCalls"], 31)
        audit, _ = self.audit()
        self.assertEqual(audit["sessions"][0]["ownCost"], 30 * 59)
        self.assertEqual(audit["sessions"][0]["modelCalls"][0]["cacheCreateLong"], 3)

    def test_unsampled_unknown_session_still_affects_eligible_coverage(self):
        self.rates(known={"inputPerToken": 1, "cacheReadPerToken": 0})
        for i in range(30):
            self.codex("known", session=f"known-{i:02}", cached=2, tool=True)
        self.codex("unknown", session="unknown", cached=2, tool=True)
        audit, markdown = self.audit("--seed", "1")
        self.assertEqual(len(audit["sessions"]), 30)
        self.assertTrue(all(s["model"] == "known" for s in audit["sessions"]))
        self.assertEqual(audit["pricingCoverage"]["eligibleSessions"], 31)
        self.assertEqual(audit["pricingCoverage"]["unpricedCalls"], 30)
        self.assertIn("30 of 930 eligible calls", markdown)
        weekly = self.weekly(self.report(), audit)
        self.assertIn("30 of 930 eligible calls", weekly)
        self.assertIn("$1,800.00 known subtotal", weekly)

    def test_ranking_uses_partial_subtotal_and_prefers_known_zero_to_unavailable(self):
        self.rates(**{"codex/partial": {"inputPerToken": 5}, "complete": {"inputPerToken": 1},
                      "free": {"inputPerToken": 0}})
        self.codex("partial", session="partial", writes=3)
        self.codex("complete", session="complete")
        self.codex("free", session="free")
        self.codex("unknown", session="unknown")
        audit, _ = self.audit()
        self.assertEqual([s["model"] for s in audit["selection"]["top10"]],
                         ["partial", "complete", "free", "unknown"])
        self.assertEqual(audit["sessions"][0]["ownCost"], 300)
        self.assertEqual(audit["sessions"][0]["ownPricingCoverage"], "partial")
        self.assertEqual(audit["sessions"][2]["ownCost"], 0)
        self.assertIsNone(audit["sessions"][3]["ownCost"])

    def test_weekly_distinguishes_unavailable_partial_and_zero_carry(self):
        self.rates(free={"inputPerToken": 0, "cacheReadPerToken": 0})
        self.codex("unknown", session="unknown", cached=2, tool=True)
        audit, markdown = self.audit()
        group = audit["groups"]["top10"]
        self.assertIsNone(group["carryCost"])
        self.assertIsNone(audit["sessions"][0]["carryCost"])
        self.assertIn("Carry: unavailable", markdown)
        weekly = self.weekly(self.report(), audit)
        self.assertIn("list-price equivalents unavailable", weekly)
        self.assertIn("estimated tool-output carry unavailable", weekly)
        self.codex("free", session="free", cached=2, tool=True)
        audit, _ = self.audit()
        self.assertEqual(audit["groups"]["top10"]["carryCost"], 0)
        self.assertEqual(audit["groups"]["top10"]["carryPricingCoverage"], "partial")
        self.assertEqual(audit["sessions"][0]["carryPricingCoverage"], "complete")
        weekly = self.weekly(self.report(), audit)
        self.assertIn("$0.00 known subtotal (partial coverage) estimated tool-output carry", weekly)
        self.assertIn("$0.00 known subtotal (partial coverage) at list-price equivalents", weekly)

    def test_absurd_rates_and_products_keep_reports_finite(self):
        self.rates(huge={"inputPerToken": 1e308, "cacheReadPerToken": 1e308},
                   finite={"inputPerToken": 6e307})
        self.codex("huge", input_tokens=2, cached=2, tool=True)
        self.codex("finite", session="finite-product", input_tokens=1)
        report = self.report()
        self.assertEqual(report["snapshot"]["totalCost"], 6e307)
        self.assertEqual(report["snapshot"]["unpricedModelCalls"], 59)
        self.assertEqual(report["snapshot"]["pricingCoverage"]["overflowCalls"], 29)
        self.assertNotRegex(report["markdown"], r"(?i)(?:inf|nan)%")
        audit, _ = self.audit()
        self.assertEqual(audit["pricingCoverage"]["unpricedCalls"], 59)
        self.assertIsNone(next(s for s in audit["sessions"] if s["model"] == "huge")["carryCost"])
        self.assertTrue(audit["invariant"]["allSessionsPass"])

    def test_malformed_rate_and_reviewer_documents_leave_reports_available(self):
        self.codex("example-model")
        for config, rates in (
            (None, None),
            ([None], [None]),
            ({"daemon": None}, {"rates": None}),
            ({"daemon": [None]}, {"rates": [None]}),
            ({"daemon": {"agentProfiles": None}}, {"rates": {}}),
            ({"daemon": {"agentProfiles": [None, []]}}, {"rates": {}}),
        ):
            with self.subTest(config=config, rates=rates):
                self.write_json(self.paseo / "config.json", config)
                self.write_json(self.paseo / "usage-limits/model-rates.json", rates)
                report = self.report()
                self.assertEqual(report["snapshot"]["pricingCoverage"]["status"], "unavailable")
                audit, _ = self.audit()
                self.assertEqual(audit["pricingCoverage"]["unpricedCalls"], 30)

    def opencode(self, messages, *, cwd="/fixture"):
        path = self.root / ".local/share/opencode/opencode.db"
        path.parent.mkdir(parents=True)
        with closing(sqlite3.connect(path)) as con, con:
            con.executescript("CREATE TABLE session(id TEXT, directory TEXT);"
                              "CREATE TABLE message(session_id TEXT, time_created INTEGER, data TEXT);")
            con.execute("INSERT INTO session VALUES ('fixture', ?)", (cwd,))
            con.executemany("INSERT INTO message VALUES ('fixture', 1718193600000, ?)",
                            ((message,) for message in messages))

    def test_opencode_malformed_identifiers_use_safe_display_defaults(self):
        message = dict(role="assistant", modelID="\ud800", providerID="invalid\x00provider", tokens={"input": 1})
        self.opencode([b"\xff", json.dumps(message)], cwd="/fixture\x00suffix")
        report = self.report()
        self.assertEqual(report["calls"], 1)
        self.assertEqual(report["facts"][0]["provider"], "opencode/opencode")
        self.assertEqual(report["facts"][0]["model"], "unknown")
        self.assertNotIn("invalid", report["markdown"])
        report["markdown"].encode("utf-8")

    def test_opencode_ambiguous_reasoning_reaches_snapshot_and_weekly(self):
        self.rates(**{"example-model": {"inputPerToken": 2, "outputPerToken": 3}})
        self.opencode([
            json.dumps(dict(role="assistant", modelID="example-model", providerID="example", tokens=tokens))
            for tokens in ({"input": 5, "output": 2, "reasoning": 30}, {"reasoning": 30})
        ])
        report = self.report()
        self.assertEqual(report["snapshot"]["totalTokens"], 7)
        self.assertEqual(report["snapshot"]["totalCost"], 16)
        self.assertEqual(report["snapshot"]["pricingCoverage"]["ambiguousOpenCodeCalls"], 2)
        self.assertEqual(report["snapshot"]["unpricedModelCalls"], 0)
        self.assertIn("2 OpenCode calls with ambiguous reasoning counters", report["markdown"])
        audit, _ = self.audit()
        self.assertIn("$16.00 known subtotal", self.weekly(report, audit))
