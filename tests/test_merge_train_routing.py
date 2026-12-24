"""One-shot merge-train routing against fake GitHub and Paseo commands."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

from test_isolation import IsolatedTestCase
from unittest.mock import patch

from tools import merge_train_routing as routing

REPOSITORY = 'example-org/example-repository'
WRONG_REPOSITORY = 'example-org/other-repository'
NUMBER = 17
LATER_NUMBER = 18
HEAD = 'a' * 40
OTHER_HEAD = 'b' * 40
RUN = 7001
ATTEMPT = 2
PULL = f'https://github.com/{REPOSITORY}/pull/{NUMBER}'
ISSUE = f'https://api.github.com/repos/{REPOSITORY}/issues/{NUMBER}'

FAKE_CLI = r'''
import json
import os
from pathlib import Path
import sys
import time
from urllib.parse import parse_qs, urlsplit

command = Path(sys.argv[0]).name
args = sys.argv[1:]
data = json.loads(Path(os.environ['ROUTING_FIXTURE']).read_text())
with open(os.environ['ROUTING_CALLS'], 'a') as log:
    log.write(json.dumps([command, *args]) + '\n')

if command == 'gh':
    assert args[:5] == ['api', '--hostname', 'github.com', '--method', 'GET']
    endpoint = urlsplit(args[5])
    root = 'repos/' + data['repository']['full_name']
    query = parse_qs(endpoint.query)
    page = int(query.get('page', ['1'])[0]) - 1
    size = int(query.get('per_page', ['30'])[0])
    if endpoint.path.startswith('repos/') and endpoint.path.count('/') == 2:
        value = data['repository']
    elif endpoint.path == root + '/pulls':
        assert query['state'] == ['open'] and query['base'] == [data['repository']['default_branch']]
        value = data['pulls'][page * size:(page + 1) * size]
    elif endpoint.path.startswith(root + '/pulls/'):
        number = endpoint.path.rsplit('/', 1)[-1]
        value = data['pull'] if number == str(data['pull']['number']) else data['live_pulls'][number]
    elif endpoint.path.startswith(root + '/issues/') and endpoint.path.endswith('/comments'):
        number = endpoint.path.split('/')[-2]
        comments = data['comments'] if number == str(data['pull']['number']) else data['pr_comments'][number]
        if data.get('comment_read_failure') == [int(number), page + 1]:
            raise SystemExit(1)
        value = comments[page * size:(page + 1) * size]
    elif endpoint.path.startswith(root + '/actions/runs/'):
        run = int(endpoint.path.rsplit('/', 1)[-1])
        if data.get('report_read_failure') or data.get('failed_run') == run:
            print('non-public tool output placeholder', file=sys.stderr)
            raise SystemExit(1)
        value = {'attested': data.get('attested', True)}
    elif endpoint.path == root + '/actions/artifacts/9001/zip':
        sys.stdout.buffer.write(b'fake report archive')
        raise SystemExit(0)
    else:
        raise SystemExit(98)
    print(json.dumps(value))
elif command == 'paseo':
    assert '--home' in args and 'PASEO_HOST' not in os.environ
    if args[0] == 'ls':
        assert {'--global', '--all', '--label', '--json'}.issubset(args)
        key, value = args[args.index('--label') + 1].split('=', 1)
        print(json.dumps([row for row in data['agents'] if row['labels'].get(key) == value]))
    elif args[0] == 'inspect':
        assert '--json' in args
        row = next((row for row in data['agents'] if row['id'] == args[1]), None)
        if row is None:
            raise SystemExit(1)
        row.update(data.get('inspect_update', {}))
        if data.get('remove_cli_before_send'):
            Path(sys.argv[0]).unlink()
        print(json.dumps(row))
    elif args[0] == 'send':
        assert args[3:6] == ['--behavior', 'queue', '--no-wait']
        time.sleep(data.get('send_delay', 0))
        print(data.get('receipt', 'Message queued'))
        raise SystemExit(data.get('send_exit', 0))
    else:
        raise SystemExit(99)
'''


def comment(head=HEAD, reason='test-failure', run=RUN, attempt=ATTEMPT, number=NUMBER):
    fields = {'head': head, 'reason': reason, 'run_id': run, 'run_attempt': attempt}
    marker = '<!-- agent-kit-merge-train:v1 ' + json.dumps(fields, separators=(',', ':')) + ' -->'
    return {'user': {'login': 'github-actions[bot]', 'type': 'Bot'}, 'issue_url': f'https://api.github.com/repos/{REPOSITORY}/issues/{number}',
            'body': f'Untrusted comment prose.\n{marker}'}


class RoutingTest(IsolatedTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='merge-train-routing-')
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.bin = self.base/'bin'
        self.bin.mkdir()
        (self.bin/'git').symlink_to(shutil.which('git'))
        self.fixture = self.base/'fixture.json'
        self.calls_file = self.base/'calls.jsonl'
        environment = patch.dict(os.environ, {
            'PATH': str(self.bin), 'XDG_STATE_HOME': str(self.base/'state'),
            'PASEO_HOME': str(self.base/'paseo'), 'PASEO_HOST': 'unused',
            'ROUTING_FIXTURE': str(self.fixture), 'ROUTING_CALLS': str(self.calls_file),
            'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1',
        })
        environment.start()
        self.addCleanup(environment.stop)
        self.install_cli('gh')
        self.install_cli('paseo')
        self.repo = self.make_repo('checkout', REPOSITORY)
        self.foreign = self.make_repo('other-checkout', WRONG_REPOSITORY)
        self.linked = self.base/'linked'
        self.git(self.repo, 'worktree', 'add', '-q', '--detach', str(self.linked))
        self.info = {'id': 42, 'full_name': REPOSITORY, 'default_branch': 'main',
                     'html_url': f'https://github.com/{REPOSITORY}'}
        self.pull = {'number': NUMBER, 'state': 'open', 'html_url': PULL, 'head': {'sha': HEAD},
                     'base': {'ref': 'main', 'repo': self.info}}
        self.data = {'repository': self.info, 'pull': self.pull, 'pulls': [self.pull],
                     'comments': [comment()], 'agents': []}
        self.verifications = []

    def git(self, cwd, *args):
        return subprocess.check_output(['git', '-C', str(cwd), *args], text=True,
                                       stderr=subprocess.DEVNULL).strip()

    def make_repo(self, directory, remote):
        repo = self.base/directory
        repo.mkdir()
        self.git(repo, 'init', '-q', '-b', 'main')
        self.git(repo, '-c', 'user.name=Test', '-c', 'user.email=test@example.test',
                 'commit', '-qm', 'Fixture', '--allow-empty')
        self.git(repo, 'remote', 'add', 'origin', f'https://github.com/{remote}.git')
        return repo

    def install_cli(self, command):
        path = self.bin/command
        path.write_text(f'#!{sys.executable}\n' + FAKE_CLI)
        path.chmod(0o700)

    def agent(self, identifier, *, provider='codex', cwd=None, labels=None, **fields):
        return {'id': identifier, 'cwd': str(cwd or self.linked), 'provider': provider,
                'status': 'idle', 'labels': labels if labels is not None else {'pr': str(NUMBER)}, **fields}

    def board(self, owner, url=PULL, *, other_owner=None):
        directory = self.base/'state'/'agent-kit'/'board'
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        common = Path(self.git(self.repo, 'rev-parse', '--path-format=absolute', '--git-common-dir'))
        key = routing.board_store.repository_key(common.resolve())
        path = directory/(key + '.json')
        pr = {'number': NUMBER, 'url': url}
        items = {'work': {'owner': owner, 'pr': pr}}
        if other_owner is not None:
            items['other'] = {'owner': other_owner, 'pr': pr}
        path.write_text(json.dumps({'version': 2, 'repository': {'repository_key': key}, 'goals': {}, 'items': items}))
        path.chmod(0o600)

    def attest(self, *, read_json, read_bytes, **report):
        self.verifications.append(report)
        allowed_run = RUN if report['number'] == NUMBER else RUN + 2
        if report['run_id'] != allowed_run or report['run_attempt'] != ATTEMPT:
            return False
        run = read_json(f'repos/{REPOSITORY}/actions/runs/{allowed_run}')
        archive = read_bytes(f'repos/{REPOSITORY}/actions/artifacts/9001/zip')
        self.assertIsInstance(archive, bytes)
        return run == {'attested': True} and archive == b'fake report archive'

    def save_data(self):
        self.fixture.write_text(json.dumps(self.data))

    def poll(self, expected=0, cwd=None):
        self.save_data()
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(out):
            status = routing.poll(cwd or self.repo, attest_report=self.attest)
        self.assertEqual(status, expected, out.getvalue())
        return out.getvalue()

    def calls(self):
        return [json.loads(line) for line in self.calls_file.read_text().splitlines()] if self.calls_file.exists() else []

    def sends(self):
        return [args for prefix, *args in self.calls() if prefix == 'paseo' and args[0] == 'send']

    def records(self):
        return [json.loads(path.read_text()) for path in (self.base/'state').glob('agent-kit/merge-train/*/*.json')]

    def test_claude_only_uses_structured_board_owner_for_closed_recipient(self):
        self.board('assigned')
        self.data['agents'] = [self.agent('assigned', provider='claude', labels={}, capabilities={'Persistence': True})]
        self.data['agents'][0]['status'] = 'closed'
        self.assertIn('queued=1', self.poll(cwd=self.linked))
        self.assertEqual(self.sends()[0][1:3], ['assigned', f'Merge train for PR #{NUMBER} at {HEAD}. Tests failed. {PULL}'])
        self.assertEqual(self.verifications, [{'repository': REPOSITORY, 'default_branch': 'main',
                                              'number': NUMBER, 'head': HEAD, 'reason': 'test-failure',
                                              'run_id': RUN, 'run_attempt': ATTEMPT}])

    def test_codex_only_uses_exact_project_pr_label_and_dedupes_reposts(self):
        self.data['agents'] = [self.agent('assigned')]
        self.data['comments'] = [comment(run=RUN + 1), comment(), comment(), comment(attempt=ATTEMPT + 1)]
        self.assertIn('queued=1', self.poll())
        self.assertIn('recorded=', self.poll(cwd=self.linked))
        self.assertEqual(len(self.sends()), 1)
        self.assertEqual(self.records(), [{'recipient': 'assigned', 'state': 'queued',
                                          'reason': 'test-failure', 'run_id': RUN, 'run_attempt': ATTEMPT}])

    def test_same_head_dedupes_across_failure_reasons(self):
        self.data['agents'] = [self.agent('assigned')]
        self.assertIn('queued=1', self.poll())
        self.data['comments'] = [comment(reason='merge-conflict')]
        self.assertIn('recorded=1', self.poll(cwd=self.linked))
        self.assertEqual(len(self.sends()), 1)
        directory = self.base/'state'/'agent-kit'/'merge-train'/f'github-{self.info["id"]}'
        receipt = directory/f'{NUMBER}-{HEAD}.json'
        self.assertEqual(list(directory.glob('*.json')), [receipt])
        receipt.rename(directory/f'{NUMBER}-{HEAD}-test-failure.json')
        self.assertIn('recorded=1', self.poll())
        self.assertEqual(len(self.sends()), 1)

    def test_mixed_providers_prefer_unique_board_owner_over_labels(self):
        self.board('board-owner')
        self.data['agents'] = [self.agent('board-owner', provider='claude', labels={}),
                               self.agent('label-owner'), self.agent('controller', labels={'role': 'Orchestrator'})]
        self.assertIn('queued=1', self.poll())
        self.assertEqual(self.sends()[0][1], 'board-owner')

    def test_multiple_board_owners_block_label_and_fallback(self):
        self.board('first-owner', other_owner='second-owner')
        self.data['agents'] = [self.agent('first-owner'), self.agent('second-owner', labels={}),
                               self.agent('controller', labels={'role': 'Orchestrator'})]
        self.assertIn('unrouted=1', self.poll())
        self.assertEqual(self.sends(), [])

    def test_foreign_same_number_leaves_only_the_project_orchestrator(self):
        self.board('foreign-owner', PULL.replace(REPOSITORY, WRONG_REPOSITORY))
        self.data['comments'] = [comment(reason='merge-conflict')]
        self.data['agents'] = [
            self.agent('foreign-owner', cwd=self.foreign),
            self.agent('foreign-controller', cwd=self.foreign, labels={'role': 'Orchestrator'}),
            self.agent('global-controller', labels={'role': 'main-orchestrator'}),
            self.agent('controller', provider='claude', labels={'role': 'Orchestrator'}),
        ]
        self.assertIn('queued=1', self.poll())
        self.assertEqual(self.sends()[0][1:3], ['controller', f'Merge train for PR #{NUMBER} at {HEAD}. Merge conflict. {PULL}'])

    def test_unavailable_owner_blocks_fallback_and_inspect_revalidates(self):
        self.data['agents'] = [self.agent('assigned'), self.agent('controller', labels={'role': 'Orchestrator'})]
        self.data['inspect_update'] = {'archivedAt': '2025-01-01T00:00:00Z'}
        self.assertIn('unrouted=1', self.poll())
        self.data['inspect_update'] = {'labels': {}}
        self.assertIn('unrouted=1', self.poll())
        self.data['inspect_update'] = {'id': 'assigned-other'}
        self.assertIn('unrouted=1', self.poll())
        self.assertEqual(self.sends(), [])
        del self.data['inspect_update']
        self.assertIn('queued=1', self.poll())
        self.assertEqual(self.sends()[0][1], 'assigned')

    def test_absent_owner_requires_unique_project_fallback(self):
        self.assertIn('unrouted=1', self.poll())
        self.data['agents'] = [self.agent('first', labels={'role': 'Orchestrator'}),
                               self.agent('second', labels={'role': 'orchestrator'})]
        self.assertIn('unrouted=1', self.poll())
        self.assertEqual(self.sends(), [])

    def test_global_orchestrator_is_never_fallback_even_at_project_checkout(self):
        self.data['agents'] = [self.agent('global-controller', labels={'role': 'Main Orchestrator'})]
        self.assertIn('unrouted=1', self.poll())
        self.data['agents'] = [self.agent('controller', labels={'role': 'Orchestrator'})]
        self.data['inspect_update'] = {'labels': {'role': 'Main Orchestrator'}}
        self.assertIn('unrouted=1', self.poll())
        self.assertEqual(self.sends(), [])

    def test_only_exact_bot_marker_for_current_pr_and_head_is_parsed(self):
        valid = comment()
        line = valid['body'].split('\n')[-1]
        self.data['comments'] = [
            comment(head=OTHER_HEAD), comment(head='A' * 40), comment(reason='other'),
            comment(run=0), comment(attempt=-1), comment(run=1.5),
            {**valid, 'body': ' ' + line},
            {**valid, 'body': line + ' extra'},
            {**valid, 'body': f'{line}\n{line}'},
            {**valid, 'body': line.replace(f',"run_id":{RUN},"run_attempt":{ATTEMPT}', '')},
            {**valid, 'user': {'login': 'github-actions[bot]', 'type': 'User'}},
            {**valid, 'user': {'login': 'some-other[bot]', 'type': 'Bot'}},
            {**valid, 'issue_url': ISSUE.replace(REPOSITORY, WRONG_REPOSITORY)},
        ]
        self.data['agents'] = [self.agent('assigned')]
        self.assertIn('no applicable markers', self.poll())
        self.assertEqual(self.verifications, [])
        self.assertEqual(self.sends(), [])

    def test_live_pr_is_rechecked_before_send(self):
        self.data['agents'] = [self.agent('assigned')]
        for pull in ({**self.pull, 'head': {'sha': OTHER_HEAD}}, {**self.pull, 'state': 'closed'},
                     {**self.pull, 'base': {**self.pull['base'], 'ref': 'other'}},
                     {**self.pull, 'base': {**self.pull['base'], 'repo': {**self.info, 'id': 43}}}):
            with self.subTest(pull=pull):
                self.data['pull'] = pull
                self.assertIn('stale=1', self.poll())
        self.assertEqual(self.sends(), [])

    def test_wrong_github_identity_fails_before_contacting_paseo(self):
        self.data['repository'] = {**self.info, 'full_name': WRONG_REPOSITORY}
        self.assertIn('identity did not match', self.poll(expected=1))
        self.assertEqual([args[0] for args in self.calls()], ['gh'])

    def test_provenance_mismatch_and_transport_failure_are_retryable(self):
        self.data['agents'] = [self.agent('assigned')]
        self.data['attested'] = False
        self.assertIn('unverified=1', self.poll())
        self.assertFalse(any(args[0] == 'paseo' for args in self.calls()))
        self.data['report_read_failure'] = True
        self.assertNotIn('output placeholder', self.poll(expected=1))
        self.assertEqual(self.records(), [])
        self.data.update(attested=True, report_read_failure=False)
        self.assertIn('queued=1', self.poll())

    def test_github_reads_paginate_until_an_end_page(self):
        self.data['agents'] = [self.agent('assigned')]
        self.data['pulls'] = [{**self.pull, 'state': 'closed'}] * routing.PAGE_SIZE + [self.pull]
        self.data['comments'] = [{'body': 'ordinary prose'}] * routing.PAGE_SIZE + [comment()]
        self.assertIn('queued=1', self.poll())
        endpoints = [args[-1] for args in self.calls() if args[0] == 'gh']
        self.assertTrue(any('/pulls?' in path and 'page=2&' in path for path in endpoints))
        self.assertTrue(any('/comments?' in path and path.endswith('page=2') for path in endpoints))

    def set_later_pr(self):
        later = {**self.pull, 'number': LATER_NUMBER,
                 'html_url': f'https://github.com/{REPOSITORY}/pull/{LATER_NUMBER}'}
        self.data.update(pulls=[self.pull, later], live_pulls={LATER_NUMBER: later},
                         pr_comments={LATER_NUMBER: [comment(number=LATER_NUMBER, run=RUN + 2)]})
        self.data['agents'] = [self.agent('assigned'),
                               self.agent('later-owner', labels={'pr': str(LATER_NUMBER)}),
                               self.agent('foreign-owner', cwd=self.foreign, labels={'pr': str(LATER_NUMBER)})]

    def test_later_pr_page_is_reached_and_deduped_across_cycles(self):
        self.set_later_pr()
        later = self.data['pulls'][-1]
        earlier = {**self.pull, 'state': 'closed'}
        self.data['pulls'] = [earlier] * (routing.PAGE_SIZE * routing.MAX_PAGES) + [later]
        self.assertIn('pulls_deferred=1', self.poll(expected=1))
        self.assertEqual(self.sends(), [])
        self.assertIn('queued=1', self.poll(cwd=self.linked))
        self.assertIn('pulls_deferred=1', self.poll(expected=1))
        self.assertIn('recorded=1', self.poll())
        self.assertEqual([send[1] for send in self.sends()], ['later-owner'])

    def test_long_comment_history_defers_and_resumes_without_starving_later_pr(self):
        self.set_later_pr()
        self.data['comments'] = [{'body': 'ordinary prose'}] * (routing.PAGE_SIZE * routing.MAX_PAGES) + [comment()]
        self.assertIn('comment_deferred=1', self.poll(expected=1))
        self.assertEqual([send[1] for send in self.sends()], ['later-owner'])
        self.assertIn('queued=1', self.poll(cwd=self.linked))
        self.assertEqual([send[1] for send in self.sends()], ['later-owner', 'assigned'])
        early_pages = [args[-1] for args in self.calls() if args[0] == 'gh'
                       and f'/issues/{NUMBER}/comments?' in args[-1]]
        self.assertEqual([int(path.rsplit('page=', 1)[-1]) for path in early_pages],
                         list(range(1, routing.MAX_PAGES + 2)))

    def test_comment_read_failure_does_not_starve_later_pr_and_is_retried(self):
        self.set_later_pr()
        self.data['comment_read_failure'] = [NUMBER, 1]
        self.assertIn('comment_errors=1', self.poll(expected=1))
        self.assertEqual([send[1] for send in self.sends()], ['later-owner'])
        del self.data['comment_read_failure']
        self.assertIn('queued=1', self.poll())
        self.assertEqual([send[1] for send in self.sends()], ['later-owner', 'assigned'])

    def test_report_transport_failure_leaves_later_pr_routable_and_retries(self):
        self.set_later_pr()
        self.data['failed_run'] = RUN
        self.data['comments'].append(comment(run=RUN + 1))
        self.assertIn('marker_errors=1', self.poll(expected=1))
        self.assertEqual([report['run_id'] for report in self.verifications], [RUN, RUN + 1, RUN + 2])
        self.assertEqual([send[1] for send in self.sends()], ['later-owner'])
        self.assertEqual(len(self.records()), 1)
        del self.data['failed_run']
        self.assertIn('queued=1', self.poll())
        self.assertEqual([send[1] for send in self.sends()], ['later-owner', 'assigned'])

    def test_origin_requires_literal_local_git_config(self):
        self.data['agents'] = [self.agent('assigned')]
        global_config = self.base/'global.gitconfig'
        self.git(self.repo, 'config', '--file', str(global_config), 'remote.origin.url',
                 f'https://github.com/{WRONG_REPOSITORY}.git')
        self.git(self.repo, 'config', '--file', str(global_config),
                 f'url.https://github.com/{WRONG_REPOSITORY}.git.insteadOf',
                 f'https://github.com/{REPOSITORY}.git')
        with patch.dict(os.environ, {'GIT_CONFIG_GLOBAL': str(global_config)}):
            self.assertIn('queued=1', self.poll())
            self.git(self.repo, 'config', '--local', '--unset', 'remote.origin.url')
            self.assertIn('requires one unambiguous github.com origin', self.poll(expected=1))
        self.assertEqual(len(self.sends()), 1)

    def test_concurrent_poll_and_uncertain_send_never_replay(self):
        self.data['agents'] = [self.agent('assigned')]
        self.data.update(receipt='', send_delay=0.6, send_exit=1)
        self.save_data()
        with redirect_stdout(io.StringIO()), ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(routing.poll, self.repo, attest_report=self.attest)
            deadline = time.monotonic() + 8
            while not self.sends() and time.monotonic() < deadline and not first.done():
                time.sleep(0.01)
            self.assertEqual(len(self.sends()), 1)
            second = pool.submit(routing.poll, self.linked, attest_report=self.attest)
            self.assertEqual(second.result(timeout=8), 0)
            self.assertEqual(first.result(timeout=8), 1)
        self.assertEqual(self.records()[0]['state'], 'uncertain')
        self.data['comments'] = [comment(reason='merge-conflict')]
        self.assertIn('recorded=1', self.poll())
        self.assertEqual(len(self.sends()), 1)

    def test_cli_start_failure_is_clearly_unsent_and_can_retry(self):
        self.data['agents'] = [self.agent('assigned')]
        self.data['remove_cli_before_send'] = True
        self.assertIn('unsent=1', self.poll(expected=1))
        self.assertEqual(self.records(), [])
        self.assertEqual(self.sends(), [])
        self.install_cli('paseo')
        del self.data['remove_cli_before_send']
        self.assertIn('queued=1', self.poll())


if __name__ == '__main__':
    unittest.main()
