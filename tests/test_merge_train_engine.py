import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
import subprocess
import tempfile
from test_isolation import IsolatedTestCase
from unittest.mock import patch

from tools.merge_train_engine import (
    Candidate,
    GitBackend,
    InfrastructureError,
    Limits,
    MergeConflict,
    merge_prefix,
    publish_prefix,
    scan_batch,
    select_batch,
)


NOW = datetime(2026, 1, 2, tzinfo=timezone.utc)
BASE = "a" * 40


def candidate(number, *, hours=0, urgent=False, single_lane=False, sha=None):
    return Candidate(number, sha or f"{number:040x}", NOW - timedelta(hours=hours),
                     urgent, single_lane)


def numbers(batch):
    return tuple(entry.number for entry in batch)


class SelectionTests(IsolatedTestCase):
    def test_age_threshold_and_number_tie_break(self):
        young = [candidate(3, hours=23), candidate(1, hours=23)]
        self.assertEqual(select_batch(young, now=NOW), ())
        eligible = young + [candidate(2, hours=24)]
        self.assertEqual(numbers(select_batch(eligible, now=NOW)), (2, 1, 3))

    def test_minimum_and_batch_cap(self):
        queue = [candidate(number) for number in reversed(range(1, 22))]
        self.assertEqual(select_batch(queue[-5:], now=NOW), ())
        self.assertEqual(numbers(select_batch(queue[-6:], now=NOW)), tuple(range(1, 7)))
        self.assertEqual(numbers(select_batch(queue, now=NOW)), tuple(range(1, 17)))

    def test_urgent_opens_the_queue_without_reordering(self):
        old = candidate(3, hours=2)
        urgent = candidate(1, urgent=True)
        self.assertEqual(numbers(select_batch([urgent, old], now=NOW)), (3, 1))

    def test_single_lane_is_a_queue_barrier(self):
        first = candidate(3, hours=2)
        alone = candidate(2, hours=1, single_lane=True)
        last = candidate(1)
        self.assertEqual(select_batch([last, first, alone], now=NOW), ())
        self.assertEqual(
            numbers(select_batch([last, first, alone], now=NOW + timedelta(hours=23))),
            (3,),
        )
        self.assertEqual(
            numbers(select_batch([last, alone], now=NOW + timedelta(hours=23))),
            (2,),
        )

    def test_fresh_backlog_opens_a_single_lane_head(self):
        queue = [candidate(number, single_lane=number == 1) for number in range(7, 0, -1)]
        self.assertEqual(numbers(select_batch(queue, now=NOW)), (1,))

    def test_fresh_backlog_opens_a_short_lane_before_the_barrier(self):
        queue = [candidate(number, single_lane=number == 2) for number in range(7, 0, -1)]
        self.assertEqual(numbers(select_batch(queue, now=NOW)), (1,))

    def test_urgent_behind_a_barrier_opens_the_oldest_lane(self):
        queue = [candidate(3, urgent=True), candidate(2, single_lane=True), candidate(1)]
        self.assertEqual(numbers(select_batch(queue, now=NOW)), (1,))

    def test_empty_queue_is_skipped(self):
        self.assertEqual(select_batch([], now=NOW), ())

    def test_rejects_naive_timestamps_and_duplicate_numbers(self):
        with self.assertRaises(ValueError):
            Candidate(1, BASE, NOW.replace(tzinfo=None))
        with self.assertRaises(ValueError):
            select_batch([candidate(1), candidate(1, hours=1)], now=NOW)


class FakeGit:
    def __init__(self, *, conflict_at=None):
        self.conflict_at = conflict_at
        self.tips = {BASE: ()}
        self.base = BASE
        self.ancestry = True

    def require_commit(self, sha):
        pass

    def merge(self, tip, head):
        prefix = (*self.tips[tip], head)
        if len(prefix) == self.conflict_at:
            raise MergeConflict()
        new_tip = f"{int(head, 16) + 100:040x}"
        self.tips[new_tip] = prefix
        return new_tip

    def is_ancestor(self, base_sha, tip_sha):
        return self.ancestry and tip_sha in self.tips and base_sha in self.tips

    def push_lease(self, remote, base_ref, base_sha, tip_sha):
        if self.base != base_sha:
            return False
        self.base = tip_sha
        return True


class FakeChecks:
    def __init__(self, git, green_through):
        self.git = git
        self.green_through = green_through
        self.checked = []

    def __call__(self, tip):
        length = len(self.git.tips[tip])
        self.checked.append(length)
        return 0 <= length <= self.green_through


class ScanTests(IsolatedTestCase):
    def setUp(self):
        self.batch = tuple(candidate(number) for number in range(1, 17))

    def test_green_batch_has_exact_tip_and_only_one_check(self):
        git = FakeGit()
        result = scan_batch(BASE, self.batch, git=git, check=FakeChecks(git, 16))
        self.assertEqual(result.selected, self.batch)
        self.assertEqual(result.green_count, 16)
        self.assertEqual(git.tips[result.green_tip], tuple(c.head_sha for c in self.batch))
        self.assertEqual([(p.prefix_length, p.outcome) for p in result.probes], [(16, "pass")])
        self.assertIsNone(result.culprit)

    def test_bisects_and_confirms_adjacent_evidence_within_four_extra_checks(self):
        git = FakeGit()
        check = FakeChecks(git, 1)
        result = scan_batch(BASE, self.batch[:8], git=git, check=check)
        self.assertEqual(check.checked, [8, 1, 4, 2, 2])
        self.assertEqual(result.green_count, 1)
        self.assertEqual(result.culprit, self.batch[1])
        self.assertEqual(result.culprit_reason, "check-failed")

    def test_early_first_prefix_makes_progress_with_one_extra_check(self):
        git = FakeGit()
        result = scan_batch(BASE, self.batch, git=git, check=FakeChecks(git, 9),
                            limits=Limits(bisect_runs=1))
        self.assertEqual(result.green_count, 1)
        self.assertEqual(git.tips[result.green_tip], (self.batch[0].head_sha,))
        self.assertIsNone(result.culprit)
        self.assertIsNone(result.culprit_reason)

    def test_exhausted_budget_with_adjacent_single_red_preserves_green_without_blame(self):
        git = FakeGit()
        check = FakeChecks(git, 1)
        result = scan_batch(BASE, self.batch[:8], git=git, check=check,
                            limits=Limits(bisect_runs=3))
        self.assertEqual(check.checked, [8, 1, 4, 2])
        self.assertEqual(result.green_count, 1)
        self.assertIsNone(result.culprit)
        self.assertIsNone(result.culprit_reason)

    def test_first_addition_of_sixteen_can_be_confirmed(self):
        git = FakeGit()
        check = FakeChecks(git, 0)
        result = scan_batch(BASE, self.batch, git=git, check=check)
        self.assertEqual(check.checked, [16, 1, 0, 1])
        self.assertEqual(result.culprit, self.batch[0])
        self.assertIsNone(result.green_tip)

    def test_first_addition_blame_requires_explicit_green_base(self):
        for green_through, budget, expected_checks, proved in (
            (0, 2, [1, 0, 1], True), (-1, 2, [1, 0], False),
            (0, 1, [1, 0], False), (0, 0, [1], False),
        ):
            with self.subTest(green_through=green_through, budget=budget):
                git = FakeGit()
                check = FakeChecks(git, green_through)
                result = scan_batch(BASE, self.batch[:1], git=git, check=check,
                                    limits=Limits(bisect_runs=budget))
                self.assertEqual(check.checked, expected_checks)
                self.assertEqual(result.culprit, self.batch[0] if proved else None)
                self.assertIsNone(result.green_tip)
                self.assertEqual(result.green_count, 0)

    def test_nonmonotone_checks_isolate_only_the_observed_boundary(self):
        git = FakeGit()

        # Prefix two fails, but prefix three passes and provides a clean boundary for four.
        def check(tip):
            return len(git.tips[tip]) in {0, 1, 3}

        result = scan_batch(BASE, self.batch[:5], git=git, check=check)
        self.assertEqual([(probe.prefix_length, probe.outcome) for probe in result.probes],
                         [(5, "fail"), (1, "pass"), (3, "pass"), (4, "fail"), (4, "fail")])
        self.assertEqual(result.culprit, self.batch[3])
        self.assertEqual(result.green_count, 3)

    def test_clean_prefix_survives_conflicting_results_on_its_successor(self):
        git = FakeGit()
        outcomes = iter((False, True, True))
        result = scan_batch(BASE, self.batch[:2], git=git, check=lambda tip: next(outcomes))
        self.assertEqual([(probe.prefix_length, probe.outcome) for probe in result.probes],
                         [(2, "fail"), (1, "pass"), (2, "pass")])
        self.assertEqual(git.tips[result.green_tip], (self.batch[0].head_sha,))
        self.assertIsNone(result.culprit)
        self.assertIsNone(result.culprit_reason)

    def test_flaky_first_addition_never_becomes_publishable_using_only_green_base(self):
        git = FakeGit()
        first_checks = iter((False, True))

        def check(tip):
            length = len(git.tips[tip])
            return next(first_checks, True) if length == 1 else length == 0

        result = scan_batch(BASE, self.batch, git=git, check=check)
        self.assertEqual([(probe.prefix_length, probe.outcome) for probe in result.probes],
                         [(16, "fail"), (1, "fail"), (0, "pass"), (1, "pass")])
        self.assertIsNone(result.green_tip)
        self.assertEqual(result.green_count, 0)
        self.assertIsNone(result.culprit)

    def test_merge_conflict_is_a_red_boundary_without_running_its_check(self):
        git = FakeGit(conflict_at=4)
        check = FakeChecks(git, 3)
        result = scan_batch(BASE, self.batch, git=git, check=check)
        self.assertEqual(check.checked, [1, 2, 3])
        self.assertEqual(result.probes[0].prefix_length, 4)
        self.assertEqual(result.probes[0].outcome, "merge-conflict")
        self.assertIsNone(result.probes[0].tip_sha)
        self.assertEqual(result.culprit, self.batch[3])
        self.assertEqual(result.culprit_reason, "merge-conflict")
        self.assertEqual(result.green_count, 3)

    def test_infrastructure_exception_never_becomes_red_evidence(self):
        def unavailable(tip):
            raise InfrastructureError("check unavailable")

        with self.assertRaisesRegex(InfrastructureError, "check unavailable"):
            scan_batch(BASE, self.batch, git=FakeGit(), check=unavailable)

    def test_nonboolean_check_result_is_infrastructure_failure(self):
        with self.assertRaises(InfrastructureError):
            scan_batch(BASE, self.batch, git=FakeGit(), check=lambda tip: None)


class PublicationTests(IsolatedTestCase):
    def setUp(self):
        self.git = FakeGit()
        self.batch = tuple(candidate(number) for number in range(1, 5))
        self.result = scan_batch(BASE, self.batch, git=self.git, check=FakeChecks(self.git, 2))

    def publish(self, revalidate, result=None):
        return publish_prefix(result or self.result, git=self.git, remote="origin",
                              base_ref="refs/heads/main", revalidate=revalidate)

    def test_checks_all_pinned_heads_and_publishes_only_exact_green_prefix(self):
        def revalidate(base, selected):
            return base == BASE and selected == self.batch

        self.assertTrue(self.publish(revalidate))
        self.assertEqual(self.git.base, self.result.green_tip)
        self.assertEqual(self.git.tips[self.git.base], tuple(c.head_sha for c in self.batch[:2]))

    def test_stale_metadata_and_non_ancestry_preserve_original_base(self):
        self.assertFalse(self.publish(lambda base, selected: False))
        self.assertEqual(self.git.base, BASE)
        self.git.ancestry = False
        self.assertFalse(self.publish(lambda base, selected: True))
        self.assertEqual(self.git.base, BASE)

    def test_base_change_during_revalidation_is_not_overwritten(self):
        def change_base(base, selected):
            self.git.base = "b" * 40
            return True

        self.assertFalse(self.publish(change_base))
        self.assertEqual(self.git.base, "b" * 40)

    def test_exact_green_probe_and_reconstruction_are_required(self):
        from dataclasses import replace

        self.assertFalse(self.publish(lambda base, selected: True,
                                      replace(self.result, probes=())))
        wrong_tip = "b" * 40
        wrong_probes = tuple(replace(p, tip_sha=wrong_tip) if p.outcome == "pass" else p
                             for p in self.result.probes)
        self.assertFalse(self.publish(lambda base, selected: True,
                                      replace(self.result, green_tip=wrong_tip, probes=wrong_probes)))
        self.assertEqual(self.git.base, BASE)

    def test_flaky_green_tip_is_rejected_at_publication(self):
        from dataclasses import replace

        green = next(probe for probe in self.result.probes if probe.outcome == "pass"
                     and probe.prefix_length == self.result.green_count)
        inconsistent = replace(self.result, probes=(*self.result.probes,
                                                    replace(green, outcome="fail")))
        self.assertFalse(self.publish(lambda base, selected: True, inconsistent))
        self.assertEqual(self.git.base, BASE)


class BareGitTests(IsolatedTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.remote = self.init_bare("remote.git")
        self.check_repo = self.init_bare("check.git")
        self.publish_repo = self.init_bare("publish.git")
        self.base = self.commit(self.remote, None, {"base": "base"})
        self.head = self.commit(self.remote, self.base, {"base": "base", "addition": "new"})
        self.other = self.commit(self.remote, self.base, {"base": "different", "addition": "other"})
        self.git(self.remote, "update-ref", "refs/heads/main", self.base)
        self.git(self.remote, "update-ref", "refs/pull/1/head", self.head)
        self.git(self.remote, "update-ref", "refs/pull/2/head", self.other)

    def init_bare(self, name):
        repo = self.root / name
        self.git(self.root, "init", "--quiet", "--bare", "--template=", "--object-format=sha1", str(repo))
        return repo

    def git(self, repo, *argv, data=None):
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                   GIT_AUTHOR_NAME="Fixture", GIT_AUTHOR_EMAIL="fixture@example.invalid",
                   GIT_COMMITTER_NAME="Fixture", GIT_COMMITTER_EMAIL="fixture@example.invalid",
                   GIT_AUTHOR_DATE="@1 +0000", GIT_COMMITTER_DATE="@1 +0000")
        return subprocess.run(["git", "-C", str(repo), *argv], input=data, text=True,
                              capture_output=True, check=True, env=env).stdout.strip()

    def commit(self, repo, parent, files):
        entries = []
        for path, contents in files.items():
            blob = self.git(repo, "hash-object", "-w", "--stdin", data=contents)
            entries.append(f"100644 blob {blob}\t{path}\n")
        tree = self.git(repo, "mktree", data="".join(entries))
        parents = ("-p", parent) if parent else ()
        return self.git(repo, "commit-tree", tree, *parents, "-m", "Fixture")

    def pins(self, git):
        self.assertTrue(git.fetch_pin(str(self.remote), "refs/heads/main", self.base))
        self.assertTrue(git.fetch_pin(str(self.remote), "refs/pull/1/head", self.head))
        self.assertTrue(git.fetch_pin(str(self.remote), "refs/pull/2/head", self.other))

    def test_pin_checks_fetched_ref_even_if_expected_object_already_exists(self):
        git = GitBackend(self.check_repo)
        self.pins(git)
        self.git(self.remote, "update-ref", "refs/pull/1/head", self.other)
        self.assertFalse(git.fetch_pin(str(self.remote), "refs/pull/1/head", self.head))
        self.assertFalse(git.fetch_pin(str(self.remote), "refs/pull/3/head", self.head))
        self.assertEqual(self.git(self.check_repo, "for-each-ref"), "")

    def test_exact_commit_reproduces_and_publishes_between_bare_repositories(self):
        check_git = GitBackend(self.check_repo)
        publish_git = GitBackend(self.publish_repo)
        self.pins(check_git)
        self.pins(publish_git)
        batch = (candidate(1, sha=self.head),)
        result = scan_batch(self.base, batch, git=check_git, check=lambda tip: True)
        commit = self.git(self.check_repo, "cat-file", "commit", result.green_tip)
        self.assertEqual([line for line in commit.splitlines() if line.startswith("parent ")],
                         [f"parent {self.base}", f"parent {self.head}"])
        self.assertIn(" 0 +0000", commit)
        self.assertEqual(
            self.git(self.check_repo, "show", f"{result.green_tip}:addition"), "new",
        )
        self.assertTrue(publish_prefix(result, git=publish_git, remote=str(self.remote),
                                       base_ref="refs/heads/main",
                                       revalidate=lambda base, selected: (base, selected) == (self.base, batch)))
        self.assertEqual(self.git(self.remote, "rev-parse", "refs/heads/main"), result.green_tip)

    def test_real_conflict_keeps_previous_prefix(self):
        git = GitBackend(self.check_repo)
        self.pins(git)
        batch = (candidate(1, sha=self.head), candidate(2, sha=self.other))
        result = scan_batch(self.base, batch, git=git, check=lambda tip: True)
        self.assertEqual(result.green_count, 1)
        self.assertEqual(result.culprit, batch[1])
        self.assertEqual(result.culprit_reason, "merge-conflict")

    def test_unrelated_history_is_an_infrastructure_error(self):
        git = GitBackend(self.check_repo)
        self.pins(git)
        unrelated = self.commit(self.remote, None, {"independent": "different root"})
        self.git(self.remote, "update-ref", "refs/pull/2/head", unrelated)
        self.assertTrue(git.fetch_pin(str(self.remote), "refs/pull/2/head", unrelated))
        with self.assertRaises(InfrastructureError):
            merge_prefix(self.base, (candidate(2, sha=unrelated),), git=git)

    def test_real_lease_keeps_changed_or_already_updated_base(self):
        git = GitBackend(self.check_repo)
        self.pins(git)
        result = scan_batch(self.base, (candidate(1, sha=self.head),), git=git,
                            check=lambda tip: True)
        self.git(self.remote, "update-ref", "refs/heads/main", self.other)
        args = (str(self.remote), "refs/heads/main", self.base, result.green_tip)
        self.assertFalse(git.push_lease(*args))
        self.assertEqual(self.git(self.remote, "rev-parse", "refs/heads/main"), self.other)
        self.git(self.remote, "update-ref", "refs/heads/main", self.base)
        self.assertTrue(git.push_lease(*args))
        self.assertFalse(git.push_lease(*args))

    def test_exact_lease_never_overwrites_a_nonancestor(self):
        git = GitBackend(self.check_repo)
        self.pins(git)
        self.git(self.remote, "update-ref", "refs/heads/main", self.head)
        self.assertFalse(git.push_lease(str(self.remote), "refs/heads/main", self.head, self.other))
        self.assertEqual(self.git(self.remote, "rev-parse", "refs/heads/main"), self.head)

    def test_invalid_remote_diagnostic_excludes_remote_text(self):
        git = GitBackend(self.check_repo)
        with self.assertRaises(ValueError) as error:
            git.fetch_pin("https://fixture／invalid.example", "refs/heads/main", self.base)
        self.assertNotIn("fixture", str(error.exception))

    def test_hooks_and_inherited_git_config_do_not_run(self):
        hook = self.check_repo / "hooks" / "pre-push"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        with patch.dict(os.environ, {"GIT_CONFIG_COUNT": "1",
                                     "GIT_CONFIG_KEY_0": "remote.origin.uploadpack",
                                     "GIT_CONFIG_VALUE_0": "false"}):
            self.git(self.check_repo, "remote", "add", "origin", str(self.remote))
            git = GitBackend(self.check_repo)
            self.assertTrue(git.fetch_pin("origin", "refs/heads/main", self.base))
            self.assertTrue(git.fetch_pin("origin", "refs/pull/1/head", self.head))
            result = scan_batch(self.base, (candidate(1, sha=self.head),), git=git,
                                check=lambda tip: True)
            self.assertTrue(git.push_lease("origin", "refs/heads/main", self.base, result.green_tip))

    def test_rejects_remote_commands_refs_and_executable_merge_drivers(self):
        git = GitBackend(self.check_repo)
        for ref in ("--upload-pack=false", "refs/heads/a:refs/heads/b", "refs/heads/a^{}"):
            with self.subTest(ref=ref), self.assertRaises(ValueError):
                git.fetch_pin(str(self.remote), ref, self.base)
        with self.assertRaises(ValueError):
            git.fetch_pin("ext::false", "refs/heads/main", self.base)
        self.git(self.check_repo, "config", "merge.named.driver", "false")
        with self.assertRaises(InfrastructureError):
            GitBackend(self.check_repo)
