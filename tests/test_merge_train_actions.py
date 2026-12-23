"""Schema and local-only hosted workflow boundary tests."""
from dataclasses import replace
import json
from pathlib import Path
import subprocess
import tarfile
import tempfile
import tomllib
from test_isolation import IsolatedTestCase

import generate
from tools.merge_train_actions import GitHub, TrainError, gate_status, read_proposal, repository
from tools.merge_train_config import validate_merge_train


ROOT = Path(__file__).resolve().parents[1]
BASE, HEAD, TIP = 'a' * 40, 'b' * 40, 'c' * 40
IDENTITY = {'repository': 'example/project', 'run_id': 41, 'run_attempt': 2}
IMAGE = 'example/verification@sha256:' + 'd' * 64
ENABLED = {
    'enabled': True, 'branch_prefixes': ['queue/'], 'approvers': ['Reviewer'],
    'required_checks': {}, 'test_image': IMAGE, 'test_command': ['./test'],
}


class MergeTrainSchemaTests(IsolatedTestCase):
    def test_typed_defaults_and_explicit_enabled_settings(self):
        defaults = validate_merge_train({})
        self.assertEqual((defaults.enabled, defaults.min_batch, defaults.max_wait_hours,
                          defaults.batch_cap, defaults.bisect_runs), (False, 6, 24, 16, 4))
        config = validate_merge_train(ENABLED)
        self.assertEqual(config.branch_prefixes, ('queue/',))
        self.assertEqual(config.approvers, ('reviewer',))
        self.assertEqual(config.test_command, ('./test',))
        self.assertTrue(validate_merge_train({**ENABLED, 'branch_prefixes': [], 'authors': ['contributor']}).enabled)

    def test_invalid_or_incomplete_settings_fail_closed(self):
        for updates in ({'enabled': 'true'}, {'min_batch': True}, {'min_batch': 7, 'batch_cap': 6},
                        {'approvers': []}, {'required_checks': {'unit': True}},
                        {'test_image': 'verification:current'}, {'test_command': './test'},
                        {'branch_prefixes': [], 'authors': []}, {'unknown': 1}):
            with self.subTest(updates=updates), self.assertRaises(ValueError):
                validate_merge_train({**ENABLED, **updates})
        missing_checks = {key: value for key, value in ENABLED.items() if key != 'required_checks'}
        with self.assertRaisesRegex(ValueError, 'required_checks'):
            validate_merge_train(missing_checks)
        self.assertEqual(validate_merge_train({'pre_merge_hook': ['scripts/hold']}).pre_merge_hook,
                         ('scripts/hold',))

    def test_generate_overlay_and_optional_example(self):
        example = tomllib.loads((ROOT / 'core/templates/agent-kit.toml').read_text())
        generate.validate_overlay({**example, 'merge_train': ENABLED})
        with self.assertRaises(ValueError):
            generate.validate_overlay({**example, 'merge_train': {'enabled': True}})


class MergeTrainWorkflowTests(IsolatedTestCase):
    def test_proposal_validation_bounds_cross_job_output(self):
        proposal = {**IDENTITY, 'base_sha': BASE, 'selected': [{'number': 7, 'head_sha': HEAD}],
                    'green_tip': TIP, 'green_count': 1, 'culprit': None, 'culprit_reason': None,
                    'probes': [{'prefix_length': 1, 'tip_sha': TIP, 'outcome': 'pass'}]}
        self.assertEqual(read_proposal(json.dumps(proposal), IDENTITY)['base_sha'], BASE)
        for bad in (
            {'base_sha': 'HEAD'}, {'repository': 'example/other'}, {'run_attempt': 1}, {'run_id': 77}, {'selected': proposal['selected'] * 2},
            {'green_count': True}, {'green_count': 2}, {'green_tip': None}, {'probes': []},
            {'probes': [{'prefix_length': 1, 'tip_sha': HEAD, 'outcome': 'pass'}]},
            {'culprit': 7, 'culprit_reason': 'test-failure'},
            {'selected': [{'number': '7; command', 'head_sha': HEAD}]},
        ):
            with self.subTest(bad=bad), self.assertRaises(TrainError):
                read_proposal(json.dumps({**proposal, **bad}), IDENTITY)
        with self.assertRaises(TrainError):
            read_proposal(' ' * 9000, IDENTITY)

    def test_status_age_and_disabled_snapshot(self):
        from datetime import datetime, timezone
        from types import SimpleNamespace
        now = datetime(2026, 1, 2, 5, tzinfo=timezone.utc)
        member = SimpleNamespace(waiting_since=now.replace(hour=0))
        config = validate_merge_train(ENABLED)
        waiting = gate_status(config, [member] * 3, now, False)
        self.assertEqual(waiting, {'schema_version': 1, 'enabled': True, 'eligible_count': 3,
                                   'oldest_wait_hours': 5.0, 'max_wait_hours': 24, 'min_batch': 6,
                                   'reason': 'waiting', 'observed_at': '2026-01-02T05:00:00Z'})
        self.assertEqual(gate_status(replace(config, enabled=False), [], now, False)['reason'], 'disabled')

    def test_paginated_gh_errors_hide_response_and_arguments(self):
        from unittest.mock import patch
        api = GitHub('example/project')
        output = json.dumps([[{'id': 1}], [{'id': 2}]])
        with patch('tools.merge_train_actions.subprocess.run',
                   return_value=subprocess.CompletedProcess([], 0, stdout=output)) as run:
            self.assertEqual(api.pages('reviews', 'pulls/7/reviews'), [{'id': 1}, {'id': 2}])
            self.assertIn('--paginate', run.call_args.args[0])
        with patch('tools.merge_train_actions.subprocess.run',
                   return_value=subprocess.CompletedProcess([], 1, stdout='private output')):
            with self.assertRaisesRegex(TrainError, '^GitHub reviews failed$'):
                api.pages('reviews', 'pulls/7/reviews')

    def test_missing_attestation_is_distinct_from_transport_error(self):
        from unittest.mock import patch
        api = GitHub('example/project')
        path = 'repos/example/project/actions/runs/41/attempts/2'
        for status, expected in ((404, None), (200, {'id': 41})):
            raw = f'HTTP/2.0 {status} Status\r\nX-Test: value\r\n\r\n{{"id":41}}'.encode()
            with patch('tools.merge_train_actions.subprocess.run',
                       return_value=subprocess.CompletedProcess([], int(status != 200), stdout=raw)):
                self.assertEqual(api.read_json(path), expected)
        with patch('tools.merge_train_actions.subprocess.run',
                   return_value=subprocess.CompletedProcess([], 1, stdout=b'')):
            with self.assertRaisesRegex(TrainError, '^GitHub report attestation returned invalid HTTP data$'):
                api.read_json(path)

    def test_exact_snapshot_overrides_pr_export_attributes(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            tree = root / 'source'
            tree.mkdir()
            def git(*args):
                return subprocess.run(['git', '-C', tree, *args], check=True,
                                      text=True, capture_output=True).stdout.strip()

            git('init')
            (tree / 'nested').mkdir()
            (tree / 'nested' / 'input').write_text('nested test input\n')
            (tree / '.gitattributes').write_text('nested export-ignore\nhidden export-ignore\nversion export-subst\n')
            (tree / 'hidden').write_text('test input\n')
            (tree / 'version').write_text('$Format:%H$\n')
            git('add', '.')
            git('-c', 'user.name=Test', '-c', 'user.email=test@example.test', 'commit', '-m', 'Fixture')
            sha = git('rev-parse', 'HEAD')
            with repository(root / 'train.git') as repo:
                repo.git('fetch', '--no-tags', str(tree), sha)
                with repo.snapshot(sha) as raw, tarfile.open(fileobj=raw) as archive:
                    self.assertEqual(archive.extractfile('hidden').read(), b'test input\n')
                    self.assertEqual(archive.extractfile('version').read(), b'$Format:%H$\n')
                    self.assertEqual(archive.extractfile('nested/input').read(), b'nested test input\n')
                    self.assertNotIn('.git', archive.getnames())

    def test_required_actions_check_binds_workflow_pr_suite_and_attempt_job(self):
        from types import SimpleNamespace
        from tools.merge_train_actions import HostedTrain
        from tools.merge_train_config import RequiredCheck

        repository = {'id': 87, 'full_name': 'example/project'}
        linked = {'number': 7, 'head': {'sha': HEAD}, 'base': {'ref': 'main', 'repo': {'id': 87}}}
        workflow_run = {'id': 50, 'run_attempt': 2, 'workflow_id': 42, 'check_suite_id': 9,
                        'head_sha': HEAD, 'path': '.github/workflows/ci.yml', 'event': 'pull_request',
                        'repository': repository, 'pull_requests': [linked]}
        job = {'run_id': 50, 'run_attempt': 2, 'status': 'completed', 'conclusion': 'success',
               'check_run_url': 'https://api.github.com/repos/example/project/check-runs/31'}

        class API:
            repository = 'example/project'
            run = workflow_run
            attempt_job = job

            def object(self, operation, suffix=''):
                if operation == 'repository':
                    return repository
                return {'id': 42, 'path': '.github/workflows/ci.yml'}

            def pages(self, operation, suffix, *, key):
                if operation == 'required workflow runs':
                    return [self.run]
                if suffix == 'actions/runs/50/attempts/2/jobs':
                    return [self.attempt_job]
                return []

        api = API()
        repo = SimpleNamespace(git=lambda *args: b'100644 blob matching trusted file')
        train = HostedTrain(api, repo, None, None)
        train.base_branch = 'main'
        check = {'app': {'slug': 'github-actions'}, 'check_suite': {'id': 9}, 'id': 31}
        candidate = SimpleNamespace(number=7, head_sha=HEAD)
        required = RequiredCheck(11, 'ci.yml')
        self.assertFalse(train.workflow_check(RequiredCheck(11), check, candidate))
        for changes in ({'workflow_id': 43}, {'event': 'push'}, {'check_suite_id': 11},
                        {'pull_requests': [{**linked, 'number': 8}]},
                        {'pull_requests': [{**linked, 'base': {'ref': 'stable', 'repo': {'id': 87}}}]},
                        {'pull_requests': [{**linked, 'head': {'sha': BASE}}]},
                        {'pull_requests': [linked, {**linked, 'number': 8}]}, {'pull_requests': []}):
            with self.subTest(changes=changes):
                api.run = {**workflow_run, **changes}
                self.assertFalse(train.workflow_check(required, check, candidate))
        api.run = workflow_run
        api.attempt_job = {**job, 'check_run_url': job['check_run_url'].replace('/31', '/35')}
        self.assertFalse(train.workflow_check(required, check, candidate))
        api.attempt_job = job
        self.assertTrue(train.workflow_check(required, check, candidate))
        train.policy_sha = BASE
        repo.git = lambda command, sha, *paths: b'100644 blob ' + sha.encode()
        self.assertFalse(train.workflow_check(required, check, candidate))

    def test_fresh_write_job_replays_tip_and_retains_original_hook_after_push(self):
        from datetime import datetime
        from unittest.mock import patch
        from tools.merge_train_actions import HostedTrain, proposal_for
        from tools.merge_train_engine import GitBackend, merge_prefix, scan_batch, select_batch

        with tempfile.TemporaryDirectory() as temporary, patch.dict('os.environ', {'GITHUB_REF': 'refs/heads/main'}):
            root = Path(temporary)
            tree, remote = root / 'source', root / 'remote.git'
            tree.mkdir()

            def git(*args):
                return subprocess.run(['git', '-C', tree, *args], check=True,
                                      text=True, capture_output=True).stdout.strip()

            def commit(label):
                git('add', '.')
                git('-c', 'user.name=Test', '-c', 'user.email=test@example.test', 'commit', '-m', label)
                return git('rev-parse', 'HEAD')

            git('init', '-b', 'main')
            git('init', '--bare', str(remote))
            config = '[merge_train]\nenabled = true\nbranch_prefixes = ["queue/"]\napprovers = ["reviewer"]\n'
            config += f'required_checks = {{}}\ntest_image = "{IMAGE}"\ntest_command = ["./test"]\n'
            config += 'min_batch = 2\nsingle_lane_label = "single"\napproval_hook = ["python3", "approval.py"]\n'
            (tree / 'agent-kit.toml').write_text(config)
            (tree / 'approval.py').write_text('print("true")\n')
            base = commit('Default policy')
            git('push', str(remote), 'HEAD:refs/heads/main')

            (tree / 'agent-kit.toml').write_text(config.replace('enabled = true', 'enabled = false'))
            (tree / 'approval.py').write_text('print("false")\n')
            first = commit('Change future policy')
            git('push', str(remote), 'HEAD:refs/pull/7/head')

            git('switch', '-c', 'second', base)
            (tree / 'sample').write_text('candidate change')
            second = commit('Second change')
            git('push', str(remote), 'HEAD:refs/pull/8/head')
            heads = {7: first, 8: second}

            class LocalAPI:
                repository = 'example/project'
                revoked = False
                late_change = None
                earlier_changed = False
                single_lane = False

                def object(self, operation, suffix=''):
                    if operation == 'repository':
                        return {'full_name': 'example/project', 'default_branch': 'main'}
                    if operation == 'default branch':
                        return {'ref': 'refs/heads/main', 'object': {'sha': self.base_sha()}}
                    number = int(suffix.rsplit('/', 1)[-1])
                    labels = [{'name': 'single'}] if self.single_lane and number == 7 else []
                    if self.earlier_changed and self.late_change == 'label' and number == 7:
                        labels.append({'name': 'late-label'})
                    return {'number': number, 'state': 'open', 'draft': False, 'labels': labels,
                            'base': {'ref': 'main'}, 'head': {'ref': 'queue/sample', 'sha': heads[number]},
                            'user': {'login': 'contributor'}, 'created_at': f'2026-01-02T03:04:{number:02d}Z'}

                def pages(self, operation, suffix):
                    if operation == 'pull request reviews':
                        number = int(suffix.split('/')[1])
                        if self.late_change and number == 8:
                            self.earlier_changed = True
                        dismissed = (self.revoked and number == 8) or (
                            self.earlier_changed and number == 7 and self.late_change == 'review'
                        )
                        return [{'id': number, 'user': {'login': 'reviewer'}, 'commit_id': heads[number],
                                 'state': 'DISMISSED' if dismissed else 'APPROVED',
                                 'submitted_at': '2026-01-02T04:05:06Z'}]
                    return []

                def base_sha(self):
                    return git(f'--git-dir={remote}', 'rev-parse', 'refs/heads/main')

            api = LocalAPI()

            def train_for(repo):
                train = HostedTrain(api, repo, GitBackend(repo.path), root)
                train.remote = str(remote)
                return train

            api.single_lane = True
            with repository(root / 'single-scan.git') as repo:
                scan = train_for(repo)
                self.assertTrue(scan.load_base())
                pool = (scan.fresh_candidate(7, first), scan.fresh_candidate(8, second))
                lone = select_batch(pool, now=datetime.fromisoformat('2026-01-02T03:05:00+00:00'),
                                    limits=scan.limits())
                self.assertEqual(tuple(member.number for member in lone), (7,))
                result = scan_batch(base, lone, git=scan.git, check=lambda _: True)
                lone_proposal = read_proposal(proposal_for(result, IDENTITY), IDENTITY)
            with repository(root / 'single-write.git') as repo:
                api.revoked = True
                self.assertTrue(train_for(repo).publish(lone_proposal))
                self.assertEqual(api.base_sha(), lone_proposal['green_tip'])
            git(f'--git-dir={remote}', 'update-ref', 'refs/heads/main', base, lone_proposal['green_tip'])
            api.revoked = api.single_lane = False

            with repository(root / 'scan.git') as repo:
                scan = train_for(repo)
                self.assertTrue(scan.load_base())
                selected = (scan.fresh_candidate(7, first), scan.fresh_candidate(8, second))
                green = merge_prefix(base, selected[:1], git=scan.git)
                result = scan_batch(base, selected, git=scan.git, check=lambda sha: sha in (base, green))
                proposal = read_proposal(proposal_for(result, IDENTITY), IDENTITY)
                self.assertEqual(proposal['culprit_reason'], 'test-failure')
                self.assertEqual(proposal['culprit'], 8)

            with repository(root / 'write.git') as repo:
                write = train_for(repo)
                api.revoked = True
                self.assertFalse(write.publish(proposal))
                self.assertEqual(api.base_sha(), base)
                api.revoked = False
                for late_change in ('review', 'label'):
                    api.late_change, api.earlier_changed = late_change, False
                    with self.subTest(late_change=late_change):
                        self.assertFalse(write.publish(proposal))
                        self.assertEqual(api.base_sha(), base)
                api.late_change, api.earlier_changed = None, False
                self.assertTrue(write.publish(proposal))
                self.assertEqual(api.base_sha(), green)

            with repository(root / 'report.git') as repo:
                report = train_for(repo)
                self.assertEqual(report.fresh_report(proposal), {
                    'schema_version': 1, 'repository': 'example/project', 'number': 8,
                    'head': second, 'reason': 'test-failure', 'run_id': 41, 'run_attempt': 2,
                })
                self.assertEqual(report.policy_sha, base)
                self.assertEqual(report.base_sha, green)
