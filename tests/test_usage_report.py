#!/usr/bin/env python3
import datetime as dt
import json
import sqlite3
import subprocess
import tempfile
import unittest
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tools import quota_log, usage_report


class UsageReportTest(unittest.TestCase):
    def test_direct_codex_formats_and_replayed_history(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            directory = home / '.codex/sessions/2026/11/06'
            directory.mkdir(parents=True)
            u = dict(input_tokens=100, cached_input_tokens=60, output_tokens=5)
            def event(typ, payload, ts='2026-11-06T12:00:00Z'):
                return dict(type=typ, payload=payload, timestamp=ts)
            items = [event('session_meta', dict(id='original', cwd='/project')),
                     event('turn_context', dict(model='gpt-6.1-sol')),
                     event('token_usage_record', dict(response_id='response-1', thread_id='original', usage=u)),
                     event('event_msg', dict(type='token_count', info=dict(last_token_usage=u, total_token_usage=u)), '2026-11-06T12:00:24.200Z'),
                     event('compacted', dict(replacement_history=[event('token_usage_record', dict(usage=u))])),
                     event('event_msg', dict(type='token_count', info=dict(last_token_usage=u, total_token_usage=dict(input_tokens=200))), '2026-11-06T12:01:00Z')]
            text = ''.join(json.dumps(x)+'\n' for x in items)
            archive = home / '.codex/archived_sessions'
            archive.mkdir(parents=True)
            (archive / 'original.jsonl').write_text(text)
            fork_items = [dict(items[0], payload=dict(id='fork', cwd='/other-project'))] + items[1:]
            (directory / 'fork.jsonl').write_text(''.join(json.dumps(x)+'\n' for x in fork_items))
            rows, coverage = usage_report.read_codex(home / '.codex', dt.date(2026,11,6), dt.date(2026,11,6), [])
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]['tok'], (40,60,0,5))
            self.assertEqual(rows[0]['model'], 'gpt-6.1-sol')
            self.assertTrue(all(row['sid'] == 'original' for row in rows))
            self.assertTrue(all(row['cwd'] == '/project' for row in rows))
            self.assertEqual(coverage['filesScanned'], 2)

    def test_codex_weekly_quota_uses_window_duration_and_observation_time(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            self.setup_home(home)
            path = home / ".paseo/usage-limits/last-readings.json"
            weekly = dict(kind="quota", id="weekly", label="Weekly", percent=None)
            path.write_text(json.dumps(dict(providers=dict(codex=dict(readings=[weekly])))))
            directory = home / ".codex/sessions/2026/11/06"
            directory.mkdir(parents=True)

            reset = "2026-11-09T12:00:00Z"

            def event(timestamp, percent, minutes, slot="primary", limit_id="codex"):
                return dict(type="event_msg", timestamp=timestamp, payload=dict(
                    type="token_count", info=None, rate_limits={
                        "limit_id": limit_id, slot: dict(used_percent=percent, window_minutes=minutes,
                                                        resets_at=usage_report.epoch(reset))}))

            events = [
                event("2026-11-06T14:00:00Z", 0, 10080),
                event("2026-11-06T13:00:00Z", 23, 10080, slot="secondary"),
                event("2026-11-06T15:00:00Z", 50, 300),
                event("2026-11-06T16:00:00Z", 51, 10080, limit_id="other"),
                event("2026-11-07T01:00:00Z", 52, 10080),
            ]
            (directory / "rollout.jsonl").write_text("".join(json.dumps(item) + "\n" for item in events))
            with patch.object(usage_report, "merged_pr_counts", return_value={}):
                report, data = usage_report.build(self.args(home))
            self.assertIn("codex Weekly: 0% (Codex session log, 2026-11-06T14:00:00Z)", report)
            self.assertEqual(data["rows"], [])
            path.unlink()
            with patch.object(usage_report, "merged_pr_counts", return_value={}):
                report, _ = usage_report.build(self.args(home))
            self.assertIn("codex Weekly: 0% (Codex session log,", report)
            session = dict(kind="quota", id="session", label="Session", percent=0, window=dict(resetsAt=reset))
            path.write_text(json.dumps(dict(providers=dict(codex=dict(readings=[session, weekly])))))
            with patch.object(usage_report, "merged_pr_counts", return_value={}):
                report, _ = usage_report.build(self.args(home))
            self.assertIn("codex Session: unavailable (Paseo labeled the weekly reading as Session)", report)
            dual_window = event("2026-11-06T17:00:00Z", 44, 10080, slot="secondary")
            dual_window["payload"]["rate_limits"]["primary"] = dict(
                used_percent=12, window_minutes=300, resets_at=usage_report.epoch(reset))
            with (directory / "rollout.jsonl").open("a") as log:
                log.write(json.dumps(dual_window) + "\n")
            path.write_text(json.dumps(dict(providers=dict(codex=dict(
                readings=[dict(session, percent=12), dict(weekly, percent=44)])))))
            with patch.object(usage_report, "merged_pr_counts", return_value={}):
                report, _ = usage_report.build(self.args(home))
            self.assertIn("codex Session: 12%\n", report)
            self.assertIn("codex Weekly: 44%\n", report)

    def test_codex_weekly_quota_explains_missing_percentage(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            self.setup_home(home)
            path = home / ".paseo/usage-limits/last-readings.json"
            weekly = dict(kind="quota", id="weekly", label="Weekly", percent=None)
            path.write_text(json.dumps(dict(providers=dict(codex=dict(readings=[weekly])))))
            with patch.object(usage_report, "merged_pr_counts", return_value={}):
                report, _ = usage_report.build(self.args(home))
            self.assertIn("codex Weekly: unavailable (Paseo supplied no percentage and no Codex weekly reading was captured in this report window)", report)

    def test_codex_zero_row_day_warning(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td); self.setup_home(home)
            directory = home / '.codex/sessions/2026/11/06'
            directory.mkdir(parents=True)
            (directory / 'empty.jsonl').write_text('{}\n')
            with patch.object(usage_report, 'merged_pr_counts', return_value={}):
                report, data = usage_report.build(self.args(home))
            self.assertIn('ZERO rows on 2026-11-06', report)
            self.assertEqual(data['snapshot']['dataCoverage']['codex']['filesScanned'], 1)

    def test_archived_codex_does_not_add_stale_cache_path(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td); self.setup_home(home)
            sid = '01234567-1234-1234-1234-123456789abc'
            directory = home / '.codex/archived_sessions'
            directory.mkdir(parents=True)
            events = [dict(type='session_meta', payload=dict(id='archived-fork', cwd='/other-project')),
                      dict(type='turn_context', payload=dict(model='gpt-6.1-sol')),
                      dict(type='token_usage_record', timestamp='2026-11-06T12:00:00Z', payload=dict(response_id='r', thread_id=sid, usage=dict(input_tokens=100,cached_input_tokens=60,output_tokens=5)))]
            (directory / ('rollout-'+sid+'.jsonl')).write_text(''.join(json.dumps(x)+'\n' for x in events))
            stale = str(home / '.codex/sessions/2026/11/06' / ('rollout-'+sid+'.jsonl'))
            (home / '.paseo/usage-limits/scan-cache.json').write_text(json.dumps(dict(files={stale:dict(rows=[dict(providerId='codex', model='gpt-6.1-sol', timestamp='2026-11-06T12:00:00Z', breakdown=dict(uncachedInputTokens=100,cachedInputTokens=60,outputTokens=5))])})))
            with patch.object(usage_report, 'merged_pr_counts', return_value={}):
                report, data = usage_report.build(self.args(home))
            self.assertEqual(len(data['rows']), 1)
            self.assertEqual(data['rows'][0]['tok'], (40,60,0,5))

    def setup_home(self, home):
        for directory in (".paseo/usage-limits", ".paseo/agents", ".paseo/projects", ".claude/projects/proj"):
            (home / directory).mkdir(parents=True, exist_ok=True)
        (home / ".paseo/usage-limits/last-readings.json").write_text(json.dumps({"providers": {}}))
        (home / ".paseo/usage-limits/model-rates.json").write_text(json.dumps({"rates": {
            "sonnet": {"inputPerToken": .000001, "cacheReadPerToken": .0000001, "outputPerToken": .000002},
            "gpt-6.1-sol": {"inputPerToken": .000002, "cacheReadPerToken": .0000001, "cacheWritePerToken": .0000025, "outputPerToken": .00001}}}))
        (home / ".paseo/config.json").write_text(json.dumps({"daemon": {"agentProfiles": [
            {"id": "impl-id", "name": "Implementer", "provider": "codex", "model": "gpt-6.1-sol", "thinkingOptionId": "high"},
            {"id": "mini-id", "name": "MiniMax Implementer", "provider": "opencode", "model": "MiniMax-M3.1-Flash"}]}}))
        (home / ".paseo/projects/workspaces.json").write_text(json.dumps([{"mainRepoRoot": str(home / "repo"), "displayName": "repo"}]))
        (home / ".paseo/projects/projects.json").write_text(json.dumps([{"rootPath": str(home / "repo"), "displayName": "Fixture Project"}]))
        (home / "repo").mkdir()

    def write_agent(self, home, sid="session-id-123", role_label="implementer"):
        agent = {"id": "agent-1", "provider": "codex", "cwd": str(home / "repo"), "title": "Title should not classify", "labels": {"role": role_label},
                 "config": {"model": "gpt-6.1-sol", "thinkingOptionId": "high"}, "runtimeInfo": {"sessionId": sid, "provider": "codex"}}
        (home / ".paseo/agents/agent.json").write_text(json.dumps(agent))

    def args(self, home, **extra):
        return SimpleNamespace(home=str(home), since="2026-11-06", until="2026-11-06", compare=None, **extra)

    def test_fixture_cache_agent_rate_and_claude_dedupe(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td); self.setup_home(home)
            source = str(home / ".claude/projects/proj/session.jsonl")
            (home / ".paseo/usage-limits/scan-cache.json").write_text(json.dumps({"files": {source: {"rows": [{
                "providerId": "claude", "model": "sonnet", "timestampMs": 1793923200000, "dedupKey": "d1",
                "breakdown": {"uncachedInputTokens": 10, "cachedInputTokens": 20, "outputTokens": 3}}]}}}))
            (home / ".claude/projects/proj/session.jsonl").write_text(json.dumps({"timestamp": "2026-11-06T00:00:00Z", "message": {"model": "sonnet", "usage": {"input_tokens": 10, "cache_read_input_tokens": 20, "output_tokens": 3}, "content": "must not print"}})+"\n")
            report, data = usage_report.build(self.args(home))
            self.assertEqual(len(data["rows"]), 1)
            self.assertEqual(data["claude_log_rows"], 0)
            self.assertNotIn("must not print", report)

    def test_claude_distinct_messages_with_equal_usage_are_preserved(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            self.setup_home(home)
            source = home / ".claude/projects/proj/session.jsonl"
            def event(identifier, second):
                return {"timestamp": f"2026-11-06T12:00:{second:02}Z",
                        "message": {"id": identifier, "model": "sonnet",
                                    "usage": {"input_tokens": 10, "output_tokens": 3}}}
            entries = [event("fixture-first", 0), event("fixture-first", 1), event("fixture-second", 2)]
            source.write_text("".join(json.dumps(item) + "\n" for item in entries))
            _, data = usage_report.build(self.args(home))
            self.assertEqual(len(data["rows"]), 2)
            self.assertEqual(data["claude_log_rows"], 2)

    def test_claude_keeps_most_complete_snapshot_per_request(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            self.setup_home(home)
            source = home / ".claude/projects/proj/session.jsonl"

            def event(request, timestamp, output, input_tokens=10):
                return {"type": "assistant", "requestId": request, "timestamp": timestamp,
                        "message": {"id": "message", "model": "sonnet", "usage": {
                            "input_tokens": input_tokens, "output_tokens": output}}}

            partial = event("first", "2026-11-06T22:00:00", 1, input_tokens=5000)
            final = event("first", "2026-11-07T12:00:00", 1000)
            second = event("second", "2026-11-06T23:00:00", 1000)
            smaller_tie = event("first", "2026-11-07T12:00:01", 1000, input_tokens=5)
            entries = [partial, second, final, smaller_tie, partial]
            source.write_text("".join(json.dumps(item) + "\n" for item in entries))

            cache_path = home / ".paseo/usage-limits/scan-cache.json"
            for cache_case, cached in (("empty", None), ("complete", final), ("partial", partial)):
                with self.subTest(cache=cache_case):
                    cache_rows = []
                    if cached:
                        usage = cached["message"]["usage"]
                        cache_rows.append({
                            "providerId": "claude-code", "model": "sonnet",
                            "timestamp": cached["timestamp"], "dedupKey": "cached-call",
                            "breakdown": {"uncachedInputTokens": usage["input_tokens"],
                                          "outputTokens": usage["output_tokens"]},
                        })
                    cache_path.write_text(json.dumps({"files": {str(source): {"rows": cache_rows}}}))
                    args = self.args(home)
                    args.until = "2026-11-07"
                    _, data = usage_report.build(args)
                    self.assertEqual([row["tok"] for row in data["rows"]], [(10, 0, 0, 1000)] * 2)
                    self.assertEqual([row["ts"] for row in data["rows"]],
                                     [partial["timestamp"], second["timestamp"]])
                    self.assertEqual([row["day"] for row in data["rows"]], [dt.date(2026, 11, 6)] * 2)
                    self.assertEqual(data["claude_log_rows"], 1 if cached else 2)
                    self.assertAlmostEqual(data["snapshot"]["totalCost"], 0.00402)

                    _, first_day = usage_report.build(self.args(home))
                    self.assertEqual([row["tok"] for row in first_day["rows"]], [(10, 0, 0, 1000)] * 2)
                    args.since = "2026-11-07"
                    _, second_day = usage_report.build(args)
                    self.assertEqual(second_day["rows"], [])

    def test_codex_usage_attribution_uses_session_meta_or_cached_filename(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            self.setup_home(home)
            suffix = "00000000-0000-4000-8000-000000000001"
            source = home / ".codex/sessions" / f"rollout-2026-11-06T12-00-00-{suffix}.jsonl"
            source.parent.mkdir(parents=True)
            records = [
                {"type": "session_meta", "payload": {"id": "fixture-session"}},
                {"type": "turn_context", "payload": {"model": "gpt-6.1-sol"}},
                {"type": "token_usage_record", "timestamp": "2026-11-06T12:00:00",
                 "payload": {"usage": {"output_tokens": 10}}},
            ]
            source.write_text("".join(json.dumps(record) + "\n" for record in records))
            agent = {"provider": "codex", "sessionId": "fixture-session", "cwd": str(home / "repo"),
                     "labels": {"role": "implementer"}}
            agents = home / ".paseo/agents"
            (agents / "native.json").write_text(json.dumps(agent))
            (agents / "cached.json").write_text(json.dumps(dict(agent, sessionId=suffix)))
            cache = {"files": {str(source): {"rows": [{
                "providerId": "codex", "model": "gpt-6.1-sol", "timestamp": "2026-11-06T12:00:00",
                "breakdown": {"outputTokens": 10},
            }]}}}
            (home / ".paseo/usage-limits/scan-cache.json").write_text(json.dumps(cache))
            with patch.object(usage_report, "merged_pr_counts", return_value={}):
                _, native = usage_report.build(self.args(home))
                source.unlink()
                _, cached = usage_report.build(self.args(home))
            self.assertEqual(set(native["snapshot"]["roles"]), {"Implementer"})
            self.assertEqual(set(cached["snapshot"]["roles"]), {"Implementer"})
            self.assertEqual(set(native["snapshot"]["projects"]), {"Fixture Project"})
            self.assertEqual(set(cached["snapshot"]["projects"]), {"Fixture Project"})
            self.assertEqual([row["sid"] for row in native["rows"]], ["fixture-session"])
            self.assertEqual([row["sid"] for row in cached["rows"]], [suffix])

    def test_role_from_profile_labels_and_project_index(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td); self.setup_home(home); self.write_agent(home)
            profiles, roots, agents, *_ = usage_report.profile_project_maps(home, home / ".paseo")
            agent = next(iter(agents.values()))
            self.assertEqual(usage_report.role(agent, profiles), "Implementer")
            self.assertEqual(usage_report.project_for_cwd(str(home / "repo/src"), roots), "Fixture Project")

    def test_project_attribution_uses_git_and_archived_paseo_workspace(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            self.setup_home(home)
            repo = home / "repo"
            worktree = home / "unregistered-worktree"
            missing = home / ".paseo/worktrees/paseo-project/removed-worktree"
            registered_only = missing.with_name("removed-without-workspace")
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            subprocess.run(["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.com",
                            "-c", "commit.gpgsign=false", "commit", "-q", "--allow-empty", "-m", "Init"], check=True)
            subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", "--detach", str(worktree)], check=True)
            (worktree / "src").mkdir()
            nested = repo / "registered-subdirectory"
            nested.mkdir()
            paseo_projects = home / ".paseo/projects"
            (paseo_projects / "projects.json").write_text(json.dumps([
                {"projectId": "canonical", "projectKey": "remote:example.com/repo", "rootPath": str(repo),
                 "displayName": "Fixture Project"},
                {"projectId": "duplicate", "rootPath": str(missing), "displayName": "removed-worktree"},
                {"projectId": "registry-only", "projectKey": "remote:example.com/repo",
                 "rootPath": str(registered_only), "displayName": "removed-without-workspace"},
                {"projectId": "nested", "rootPath": str(nested), "displayName": "Nested Project"},
            ]))
            (paseo_projects / "workspaces.json").write_text(json.dumps([
                {"projectId": "duplicate", "cwd": str(missing), "worktreeRoot": str(missing),
                 "mainRepoRoot": str(repo), "archivedAt": "2026-11-06T14:00:00Z"},
            ]))
            self.assertEqual(usage_report.project_for_cwd(worktree / "src", {}), "repo")
            self.assertEqual(usage_report.project_for_cwd(repo, {}), "repo")
            self.assertEqual(usage_report.project_for_cwd(home, {}), "unknown")
            _, roots, _, _, _, git_projects, benchmarks = usage_report.profile_project_maps(home, home / ".paseo")
            self.assertEqual(usage_report.project_for_cwd(nested, roots, git_projects, benchmarks), "Nested Project")
            for name, cwd in (("current", worktree / "src"), ("archived", missing / "src"),
                              ("registry-only", registered_only / "src")):
                session = {"timestamp": "2026-11-06T10:00:00Z", "cwd": str(cwd),
                           "message": {"model": "sonnet", "usage": {"input_tokens": 10}}}
                (home / ".claude/projects/proj" / (name + ".jsonl")).write_text(json.dumps(session) + "\n")
            with patch.object(usage_report, "merged_pr_counts", return_value={}):
                _, data = usage_report.build(self.args(home))
            self.assertEqual(set(data["snapshot"]["projects"]), {"Fixture Project"})
            self.assertEqual({row["project"]: row["calls"] for row in data["snapshot"]["facts"]},
                             {"Fixture Project": 3})

    def test_profile_provider_model_thinking_precedes_title_fallback(self):
        defs = [
            {"id": "lead", "name": "Lead", "provider": "codex", "model": "m", "thinkingOptionId": "high"},
            {"name": "Implementer", "provider": "codex", "model": "other-model"},
            {"name": "Focused Worker", "provider": "codex", "model": "focus-model"},
            {"name": "Implementer", "provider": "codex", "model": "impl-model"},
            {"name": "Code Reviewer", "provider": "codex", "model": "review-model"},
            {"name": "Orchestrator", "provider": "claude", "model": "claude-opus"},
        ]
        profiles = usage_report.profile_maps({"daemon": {"agentProfiles": defs}})
        self.assertEqual(usage_report.role({"provider": "codex", "title": "Random title", "config": {"model": "m", "thinkingOptionId": "high"}}, profiles), "Lead")
        self.assertEqual(usage_report.role({"provider": "codex", "config": {"model": "m"}, "labels": {"role": "Orchestrator"}}, profiles), "Lead")
        self.assertEqual(usage_report.role({"provider": "codex", "config": {"model": "m"}, "labels": {"role": "Lead"}}, profiles), "Lead")
        self.assertEqual(usage_report.role({"provider": "codex", "config": {"model": "m"}, "labels": {"role": "Implementer"}}, profiles), "Implementer")
        self.assertEqual(usage_report.role({"provider": "codex", "config": {"model": "focus-model"}, "title": "Focused Worker: task"}, profiles), "Focused Worker")
        self.assertEqual(usage_report.role({"provider": "codex", "config": {"model": "impl-model"}, "title": "Agent v2 lane A: implementation"}, profiles), "Implementer")
        self.assertEqual(usage_report.role({"provider": "codex", "config": {"model": "impl-model"}, "title": "Release 0.18.0"}, profiles), "Implementer")
        self.assertEqual(usage_report.role({"provider": "codex", "config": {"model": "review-model"}, "title": "Review fixture change"}, profiles), "Code Reviewer")
        # Neither a role label nor a title can cross the provider/model boundary.
        self.assertEqual(usage_report.role({"provider": "codex", "title": "Orchestrator: task", "labels": {"role": "Orchestrator"}, "config": {"model": "gpt-6.1-sol"}}, profiles), "unknown")
        # Legacy model IDs with no matching profile can use title/label role hints,
        # while still respecting which provider families support each role.
        self.assertEqual(usage_report.role({"provider": "codex", "config": {"model": "gpt-5.6-sol"}, "title": "Build release task"}, profiles), "Implementer")
        self.assertEqual(usage_report.role({"provider": "codex", "config": {"model": "gpt-5.6-sol"}, "title": "Final review of fixture change"}, profiles), "Code Reviewer")
        self.assertEqual(usage_report.role({"provider": "codex", "config": {"model": "gpt-5.6-sol"}, "title": "Advisor: review plan"}, profiles), "unknown")
        mini_profiles = usage_report.profile_maps({"daemon": {"agentProfiles": [{"name": "MiniMax Implementer", "provider": "opencode", "model": "minimax/MiniMax-M3.1-Flash"}]}})
        self.assertEqual(usage_report.role_for_usage(None, {"provider": "opencode/minimax", "model": "MiniMax-M3.1-Flash"}, mini_profiles), "MiniMax Implementer")
        self.assertEqual(usage_report.role_for_usage(None, {"provider": "opencode/minimax", "model": "MiniMax-M3"}, mini_profiles), "unknown")
        self.assertEqual(usage_report.role_for_usage(None, {"provider": "codex", "model": "codex-auto-review"}, profiles), "Code Reviewer")
        self.assertEqual(usage_report.role_for_usage(None, {"provider": "claude-code", "model": "claude-opus"}, profiles), "Claude Code User")
        self.assertEqual(usage_report.role_for_usage(None, {"provider": "claude-code", "model": "claude-opus", "subagent": True}, profiles), "Claude Code Subagent (unlinked)")

    def test_deliverable_parent_keys_predecessor_cycle_and_orchestrator_stop(self):
        profiles = usage_report.profile_maps({"daemon": {"agentProfiles": [
            {"name": "Orchestrator", "provider": "claude", "model": "opus"},
            {"name": "Lead", "provider": "codex", "model": "sol"}]}})
        orch = {"id": "o", "provider": "claude", "config": {"model": "opus"}}
        a = {"id": "a", "provider": "codex", "config": {"model": "sol"}, "labels": {"paseo.parent-agent-id": "o"}}
        b = {"id": "b", "labels": {"parent": "a", "predecessor": "c"}}
        c = {"id": "c", "parentAgentId": "b"}
        ids = {x["id"]: x for x in (orch, a, b, c)}
        leads = usage_report.deliverable_roots(ids, profiles)
        self.assertIsNone(leads["o"])
        self.assertEqual(leads["a"]["id"], "a")
        self.assertEqual(leads["b"]["id"], "a")
        # The cycle terminates safely at the first repeated node.
        self.assertEqual(leads["c"]["id"], "a")
        self.assertEqual(usage_report.parent_id({"ParentAgentId": "upper"}), "upper")

    def test_deliverable_label_merge(self):
        self.assertEqual(usage_report.explicit_deliverable({"labels": {"deliverable": "ship-widget"}}), "ship-widget")
        old = {"id": "old", "labels": {}}
        successor = {"id": "new", "labels": {"predecessor": "old"}}
        merged_key, _ = usage_report.deliverable_key("repo", successor, successor, {"old": old})
        self.assertEqual(merged_key, ("repo", "root:new"))
        shared_a = {"id": "a", "labels": {"deliverable": "ship-widget"}}
        shared_b = {"id": "b", "labels": {"deliverable": "ship-widget"}}
        self.assertEqual(usage_report.deliverable_key("repo", shared_a, shared_a, {})[0], usage_report.deliverable_key("repo", shared_b, shared_b, {})[0])

    def test_deliverable_coverage_splits_single_and_multi_agent(self):
        stats = [
            {"agents": {"a", "b"}, "cost": 12.0, "rootLabeled": True},
            {"agents": {"c"}, "cost": 3.0, "rootLabeled": False},
        ]
        coverage = usage_report.deliverable_coverage(stats)
        self.assertEqual(coverage["multiAgentDeliverables"], {"count": 1, "cost": 12.0})
        self.assertEqual(coverage["singleAgentDeliverables"], {"count": 1, "cost": 3.0})
        self.assertEqual(coverage["explicitRootLabelCostPercent"], 80.0)

    def test_claude_subagent_inherits_parent_project_but_not_role(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td); self.setup_home(home); self.write_agent(home, "parent-session")
            folder = home / ".claude/projects/proj/parent-session/subagents"; folder.mkdir(parents=True)
            (folder / "child.jsonl").write_text(json.dumps({"timestamp": "2026-11-06T10:00:00Z", "message": {"model": "sonnet", "usage": {"input_tokens": 7, "output_tokens": 2}}})+"\n")
            report, data = usage_report.build(self.args(home))
            self.assertEqual(data["snapshot"]["roles"]["Claude Code Subagent (unlinked)"]["input"], 7)
            self.assertNotIn("Implementer", data["snapshot"]["roles"])
            self.assertIn("Fixture Project", report)

    def test_opencode_sqlite_usage_subscription_profile_and_project(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td); self.setup_home(home)
            db = home / ".local/share/opencode/opencode.db"; db.parent.mkdir(parents=True)
            con = sqlite3.connect(db)
            con.executescript("CREATE TABLE session(id TEXT,directory TEXT,parent_id TEXT,agent TEXT); CREATE TABLE message(id TEXT,session_id TEXT,time_created INTEGER,data TEXT);")
            con.execute("INSERT INTO session VALUES('s1',?,NULL,'build')", (str(home / "repo"),))
            msg = {"role": "assistant", "time": {"created": 1793923200000}, "tokens": {"input": 10, "output": 4, "reasoning": 2, "cache": {"read": 3, "write": 1}}, "modelID": "MiniMax-M3.1-Flash", "providerID": "minimax"}
            con.execute("INSERT INTO message VALUES('m1','s1',1793923200000,?)", (json.dumps(msg),)); con.commit(); con.close()
            rows = usage_report.read_opencode(db, dt.date(2026, 11, 6), dt.date(2026, 11, 6), [])
            self.assertEqual(rows[0]["tok"], (10, 3, 1, 4))
            self.assertEqual(usage_report.project_for_cwd(rows[0]["cwd"], usage_report.profile_project_maps(home, home / ".paseo")[1]), "Fixture Project")

    def test_minimax_list_rates_and_benchmark_temp_mapping(self):
        rates = {
            "MiniMax-M3.1-Flash": {"inputPerToken": .15e-6, "cacheReadPerToken": .015e-6, "cacheWritePerToken": .15e-6, "outputPerToken": .60e-6},
            "MiniMax-M3": {"inputPerToken": .30e-6, "cacheReadPerToken": .06e-6, "cacheWritePerToken": .30e-6, "outputPerToken": 1.20e-6},
        }
        self.assertAlmostEqual(usage_report.minimax_cost("MiniMax-M3.1-Flash", (1_000_000, 1_000_000, 0, 1_000_000), rates), .765)
        self.assertAlmostEqual(usage_report.minimax_cost("MiniMax-M3", (200_001, 0, 0, 0), rates), .1200006)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); benchmarks = root / "benchmarks"; temp = root / "tmp"
            (benchmarks / "minimax-pilot").mkdir(parents=True); (temp / "minimax-pilot-run42" / "flash").mkdir(parents=True)
            project_roots = usage_report.benchmark_roots(benchmarks, temp)
            self.assertEqual(usage_report.project_for_cwd(str(temp / "minimax-pilot-run42/flash"), project_roots), "minimax-pilot")

    def test_codex_auto_review_gets_estimate_and_snapshot_compare(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td); self.setup_home(home)
            rates_path = home / ".paseo/usage-limits/model-rates.json"
            rates_path.write_text(json.dumps({"rates": {"gpt-6.1-sol": {"inputPerToken": .000002, "outputPerToken": .00001}}}))
            (home / ".paseo/usage-limits/scan-cache.json").write_text(json.dumps({"files": {"review.json": {"rows": [{"providerId": "codex", "model": "codex-auto-review", "timestamp": "2026-11-06T00:00:00Z", "dedupKey": "x", "breakdown": {"uncachedInputTokens": 100, "outputTokens": 10}}]}}}))
            report, data = usage_report.build(self.args(home))
            self.assertIn("codex-auto-review (estimate)", report)
            self.assertGreater(data["snapshot"]["totalCost"], 0)
            self.assertIn("Role cost consistency by provider", report)
            self.assertIn("Impossible role/provider pairs: none", report)
            prev = dict(data["snapshot"]); prev["totalCost"] = 0
            self.assertTrue(any("Cost:" in x for x in usage_report.compare_snapshots(data["snapshot"], prev)))

    def test_facts_match_snapshot_cost_dimensions(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td); self.setup_home(home); self.write_agent(home, "abcdef12-1234-1234-1234-123456789abc")
            agent_path = home / ".paseo/agents/agent.json"
            agent = json.loads(agent_path.read_text()); agent["labels"]["deliverable"] = "fixture-work"
            agent_path.write_text(json.dumps(agent))
            (home / ".paseo/usage-limits/scan-cache.json").write_text(json.dumps({"files": {"abcdef12-1234-1234-1234-123456789abc.json": {"rows": [{
                "providerId": "codex", "model": "gpt-6.1-sol", "timestamp": "2026-11-06T12:00:00Z", "dedupKey": "fact-1",
                "breakdown": {"uncachedInputTokens": 10, "cachedInputTokens": 2, "outputTokens": 3}}]}}}))
            _, data = usage_report.build(self.args(home))
            snapshot = data["snapshot"]; facts = snapshot["facts"]
            self.assertEqual(len(facts), 1)
            self.assertRegex(facts[0]["deliverableName"], r"^deliverable-[0-9a-f]+$")
            self.assertEqual(facts[0]["day"], "2026-11-06")
            self.assertAlmostEqual(sum(f["cost"] for f in facts), snapshot["totalCost"], places=6)
            for dimension in ("roles", "projects"):
                actual = defaultdict(float)
                for fact in facts: actual[fact["role" if dimension == "roles" else "project"]] += fact["cost"]
                for name, total in snapshot[dimension].items():
                    self.assertAlmostEqual(actual[name], total["cost"], places=6)
            deliverable_costs = defaultdict(float)
            for fact in facts:
                if fact["deliverable"] is not None:
                    deliverable_costs[(fact["project"], fact["deliverableName"])] += fact["cost"]
            for deliverable in snapshot["deliverables"]:
                self.assertAlmostEqual(deliverable_costs[(deliverable["project"], deliverable["name"])], deliverable["totalCost"], places=6)
            with tempfile.TemporaryDirectory() as out:
                path = Path(out) / "2026-11-06.json"
                path.write_text(json.dumps(snapshot))
                self.assertEqual(json.loads(path.read_text())["facts"], facts)

    def test_agent_stats_and_waste_flags_use_own_sessions(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td); self.setup_home(home)
            parent_sid = "11111111-1111-1111-1111-111111111111"
            child_sid = "22222222-2222-2222-2222-222222222222"
            common = {"provider": "codex", "cwd": str(home / "repo"), "config": {"model": "gpt-6.1-sol"},
                      "labels": {"role": "Implementer"}}
            parent = dict(common, id="parent-agent", title="Parent", runtimeInfo={"provider": "codex", "sessionId": parent_sid})
            child = dict(common, id="child-agent", title="Child", parentAgentId="parent-agent",
                         runtimeInfo={"provider": "codex", "sessionId": child_sid})
            for name, agent in (("parent.json", parent), ("child.json", child)):
                (home / ".paseo/agents" / name).write_text(json.dumps(agent))
            parent_row = {"providerId": "codex", "model": "gpt-6.1-sol", "timestamp": "2026-11-06T12:00:00Z",
                          "dedupKey": "parent-call", "breakdown": {"uncachedInputTokens": 10, "outputTokens": 2}}
            child_rows = [{"providerId": "codex", "model": "gpt-6.1-sol", "timestamp": "2026-11-06T12:00:00Z",
                           "dedupKey": f"child-call-{i}", "breakdown": {"uncachedInputTokens": 300001 if i == 0 else 1}}
                          for i in range(301)]
            cache = {f"{parent_sid}.json": {"rows": [parent_row]}, f"{child_sid}.json": {"rows": child_rows}}
            (home / ".paseo/usage-limits/scan-cache.json").write_text(json.dumps({"files": cache}))
            report, _ = usage_report.build(self.args(home, private_metadata=True))
            parent_line = next(line for line in report.splitlines() if "| Parent |" in line)
            self.assertIn("| Parent |", parent_line)
            self.assertIn("| 1 |", parent_line)
            self.assertIn("| 10 |", parent_line)
            self.assertIn("| $0.00 |", parent_line)
            child_line = next((line for line in report.splitlines() if "| Child |" in line), None)
            self.assertIsNotNone(child_line)
            self.assertIn("| 301 |", child_line)
            self.assertIn("| 300001 |", child_line)
            self.assertIn("| $0.60 |", child_line)
            self.assertIn("Child: 301 calls", report)
            self.assertIn("Child: peak context 300001 tokens", report)
            self.assertNotIn("Parent: 301 calls", report)
            self.assertNotIn("Parent: peak context 300001 tokens", report)

    def test_snapshot_save_and_quota_log_shape(self):
        readings = {"providers": {"codex": {"readings": [{"kind": "quota", "label": "Weekly", "percent": 92, "window": {"label": "Weekly", "resetsAt": "2026-11-10T00:00:00Z"}}]}}}
        readings["providers"]["codex"]["fetchedAt"] = "2026-11-06T09:55:00Z"
        rows = quota_log.collect(readings, "2026-11-06T10:00:00+00:00")
        self.assertEqual(rows, [{"provider": "codex", "fetchedAt": "2026-11-06T09:55:00Z", "logged_at": "2026-11-06T10:00:00+00:00", "window": "Weekly", "percent": 92, "resetsAt": "2026-11-10T00:00:00Z"}])
        self.assertEqual(usage_report.quota_aggregates(rows)["codex"]["over90Readings"], 1)
        self.assertEqual(usage_report.percentile([1, 2, 3, 4, 5], .9), 4.6)
        self.assertEqual(quota_log.changed_rows(rows, {"codex": "2026-11-06T09:55:00Z"}), [])
        self.assertEqual(quota_log.changed_rows(rows, {}), rows)
        self.assertTrue(usage_report.is_subscription("opencode_go", "example-model"))
        self.assertTrue(usage_report.is_subscription("opencode", "token-plan-model"))
        self.assertTrue(usage_report.is_subscription("opencode/minimax", "MiniMax-M3.1-Flash"))

    def test_tokens(self):
        row = {"breakdown": {"uncachedInputTokens": 100, "cachedInputTokens": 200, "cacheCreationTokens": 50, "outputTokens": 10}}
        self.assertEqual(usage_report.tokens(row), (100, 200, 50, 10))


if __name__ == "__main__":
    unittest.main()
