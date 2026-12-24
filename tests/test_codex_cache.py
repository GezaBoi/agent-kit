import datetime as dt
import json
import tempfile
import unittest

from test_isolation import IsolatedTestCase
from pathlib import Path

from tools import codex_usage


STAMP = "2026-01-02T12:00:00Z"
LATER = "2026-01-02T12:01:01.123456Z"
DAY = dt.date(2026, 1, 2)
SESSION = "00000000-0000-4000-8000-000000000001"
STEM = f"rollout-{SESSION}.jsonl"
ARCHIVE = f"archived_sessions/{STEM}"
SOURCE = f"sessions/2026/01/02/{STEM}"
MODEL = "fixture-model"
COUNTS = (40, 60, 0, 5)


def row(**overrides):
    return dict(dict(provider="codex", source=SOURCE, sid=SESSION, day=DAY,
                     ts=STAMP, model=MODEL, tok=COUNTS), **overrides)


class CodexCacheTests(IsolatedTestCase):
    def assert_reconciled(self, native, cached, expected):
        self.assertEqual(codex_usage.reconcile_cache(native, cached), expected)

    def test_prefers_native_and_preserves_unmatched_calls_on_same_session_day(self):
        native = row(cwd="fixture")
        duplicate = row(ts="2026-01-02T13:00:00+01:00")
        unmatched = [row(ts=LATER), row(model="other-model"), row(tok=(40, 60, 0, 6)),
                     row(source=f"elsewhere/{STEM}", sid="other-session")]
        self.assert_reconciled([native], [duplicate, *unmatched], [native, *unmatched])

    def test_legacy_inclusive_input_on_archived_session(self):
        native = row(source=ARCHIVE)
        stale = row(tok=(100, 60, 0, 5))
        self.assert_reconciled([native], [stale], [native])
        native_with_writes = row(source=ARCHIVE, tok=(40, 60, 10, 5))
        stale_with_writes = row(tok=(110, 60, 10, 5))
        self.assert_reconciled([native_with_writes], [stale_with_writes], [native_with_writes])

    def test_retains_cache_rows_without_native_calls(self):
        cached = [row(), row(ts=LATER)]
        self.assert_reconciled([], cached, cached)

    def test_response_id_beats_counter_evidence_and_preserves_distinct_ids(self):
        native = row(source=ARCHIVE, response_id="resp_fixture_a")
        revision = row(response_id="resp_fixture_a", ts=LATER, model="other-model", tok=(1, 2, 0, 3))
        distinct = row(response_id="resp_fixture_b")
        self.assert_reconciled([native], [revision, distinct], [native, distinct])

    def test_cache_response_identity_uses_explicit_response_fields(self):
        cases = [
            ({"responseId": "resp_fixture"}, "resp_fixture"),
            ({"response_id": "resp_fixture"}, "resp_fixture"),
            ({"responseId": "resp_a", "response_id": "resp_b"}, None),
            ({"dedupKey": f"{STAMP}|{MODEL}|100|60|0|5|0|105"}, None),
            ({"dedupKey": "response:resp_fixture", "turnId": "turn-fixture"}, None),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(codex_usage.cache_response_id(raw), expected)

    def test_ambiguous_evidence_preserves_cache_rows(self):
        # The same cache counters could be exact for one call or inclusive for another.
        inclusive = row(response_id="resp_fixture_a")
        exact = row(tok=(100, 60, 0, 5), response_id="resp_fixture_b")
        cached = row(tok=(100, 60, 0, 5))
        self.assert_reconciled([inclusive, exact], [cached], [inclusive, exact, cached])
        distinct_cache = [row(response_id="resp_fixture_a"), row(response_id="resp_fixture_b")]
        anonymous = row()
        self.assert_reconciled([anonymous], distinct_cache, [anonymous, *distinct_cache])

    def test_an_explicit_match_cannot_also_consume_anonymous_cache(self):
        native = row(response_id="resp_fixture")
        explicit = row(response_id="resp_fixture", ts=LATER)
        anonymous = row()
        self.assert_reconciled([native], [anonymous, explicit], [native, anonymous])

    def test_missing_time_or_model_is_not_per_call_evidence(self):
        for field in ("ts", "model"):
            with self.subTest(field=field):
                native = row(**{field: None})
                cached = row(**{field: None})
                self.assert_reconciled([native], [cached], [native, cached])

    def test_exact_timestamps_preserve_distinct_calls_within_a_millisecond(self):
        native = row(ts=LATER)
        cached = row(ts="2026-01-02T12:01:01.123789Z")
        self.assert_reconciled([native], [cached], [native, cached])

    def test_native_rows_expose_response_and_streamed_mirror_evidence(self):
        # The cache scanner reads the token_count mirror and records integer milliseconds.
        usage = dict(input_tokens=100, cached_input_tokens=60, output_tokens=5)
        events = [
            dict(type="session_meta", timestamp=STAMP, payload=dict(id="fixture-thread")),
            dict(type="turn_context", timestamp=STAMP, payload=dict(model="mirror-model")),
            dict(type="token_usage_record", timestamp=STAMP,
                 payload=dict(response_id="resp_fixture", model=MODEL, usage=usage)),
            dict(type="event_msg", timestamp=LATER, payload=dict(type="token_count",
                 info=dict(last_token_usage=usage, total_token_usage=usage))),
        ]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / ARCHIVE
            path.parent.mkdir()
            path.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
            native, _ = codex_usage.read_codex(root, DAY, DAY, lambda _: DAY, [])

        self.assertEqual(len(native), 1)
        self.assertEqual(native[0]["response_id"], "resp_fixture")
        self.assertEqual((native[0]["sid"], native[0]["model"], native[0]["tok"]),
                         ("fixture-thread", MODEL, COUNTS))
        cached = row(ts=1767355261123, model="mirror-model", tok=(100, 60, 0, 5))
        self.assert_reconciled(native, [cached], native)


if __name__ == "__main__":
    unittest.main()
