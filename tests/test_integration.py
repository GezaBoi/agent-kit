from contextlib import chdir, redirect_stderr
import hashlib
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
from unittest.mock import patch

from board_schema_validation import InvalidValue, Validator

from tools import deploy


ROOT = Path(__file__).resolve().parents[1]
NAME = 'alpha/beta'
URL = f'https://github.com/{NAME}.git'
GIT = shutil.which('git')


class IntegrationSchemaTests(unittest.TestCase):
    def test_integration_overlay_schema(self):
        overlay = json.loads((ROOT/'core/overlay.schema.json').read_text())
        validator = Validator({'$defs': {'Integration': overlay['properties']['integration']}})
        config = {'base': 'releases/main', 'approvers': ['reviewer-one', 'reviewer-two']}
        validator.validate(config, 'Integration')
        for invalid in (
            {'base': 'main'}, {'approvers': ['reviewer']}, {**config, 'extra': True},
            {**config, 'base': ''}, {**config, 'base': 'refs/heads/main'}, {**config, 'base': 'two words'},
            {**config, 'approvers': []}, {**config, 'approvers': ['alpha', 'alpha']},
            {**config, 'approvers': ['bad login']},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(InvalidValue):
                validator.validate(invalid, 'Integration')


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        fixture = tempfile.TemporaryDirectory(prefix='integration-test-')
        self.addCleanup(fixture.cleanup)
        self.path = Path(fixture.name)
        self.repo = self.path/'repo'
        self.remote = self.path/'remote.git'
        self.bin = self.path/'bin'
        self.bin.mkdir()
        self.env = {key: value for key, value in os.environ.items()
                    if not key.startswith(('GIT_', 'GH_', 'HEAVY_', 'PASEO_'))}
        self.env.update(
            HOME=str(self.path), GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull, GIT_ALLOW_PROTOCOL='file',
            GIT_AUTHOR_NAME='Fixture', GIT_COMMITTER_NAME='Fixture',
            GIT_AUTHOR_EMAIL='fixture@example.invalid', GIT_COMMITTER_EMAIL='fixture@example.invalid',
            AGENT_KIT_CONFIG_HOME=str(self.path/'config'), XDG_STATE_HOME=str(self.path/'state'),
            HEAVY_STATE_DIR=str(self.path/'heavy'), HEAVY_SCHEDULER=str(self.bin/'scheduler'),
            AGENT_KIT_NOTIFY_PROBE_WINDOW='0',
            PASEO_AGENT_ID='requester', FAKE_PROVIDER='codex',
            FIXTURE=str(self.path), PATH=str(self.bin)+os.pathsep+os.environ['PATH'],
        )
        self.git('init', '-q', '-b', 'main', str(self.repo), cwd=self.path)
        self.git('init', '-q', '--bare', str(self.remote), cwd=self.path)
        (self.repo/'base').write_text('base\n')
        self.git('add', 'base')
        self.git('commit', '-qm', 'base')
        self.base = self.git('rev-parse', 'HEAD')
        self.git('push', '-q', str(self.remote), 'main')
        self.git('remote', 'add', 'origin', URL)
        self.pulls = {}
        self.fake('git', f"""
args = sys.argv[1:]
if 'fetch' in args:
    assert Path.cwd().name in ('candidate.git', 'deploy.git') and args.count('origin') == 1
    args[args.index('origin')] = str(fixture/'remote.git')
elif 'ls-remote' in args:
    assert Path.cwd().is_relative_to(fixture.resolve()) and args.count('origin') == 1
    args[args.index('origin')] = str(fixture/'remote.git')
elif 'push' in args:
    assert Path.cwd().name == 'candidate.git' and args[args.index('--')+1] == {URL!r}
    with (fixture/'pushes').open('a') as log:
        log.write(json.dumps(args)+'\\n')
    if (fixture/'interrupt-publish').exists():
        raise SystemExit(128)
    args[args.index('--')+1] = str(fixture/'remote.git')
os.execv({GIT!r}, [{GIT!r}, *args])
""")
        self.fake('gh', """
args = sys.argv[1:]
if args[0:2] == ['pr', 'view']:
    assert args[3:5] == ['--repo', 'github.com/alpha/beta']
    kind, number = 'pull', args[2]
elif args[-1] == 'repos/alpha/beta':
    print(json.dumps({'id': 42, 'full_name': 'alpha/beta', 'default_branch': 'main',
                      'html_url': 'https://github.com/alpha/beta'}))
    raise SystemExit(0)
else:
    assert args[:5] == ['api', '--hostname', 'github.com', '--paginate', '--slurp']
    _, _, _, _, number, _ = args[-1].split('/')
    kind = 'reviews'
print((fixture/f'{kind}-{number}.json').read_text())
""")
        self.fake('scheduler', r"""
with (fixture/'calls').open('a') as log:
    log.write(json.dumps(sys.argv[1:])+'\n')
command = sys.argv[sys.argv.index('--')+1:]
os.execvp(command[0], command)
""")
        self.fake('paseo', """
if sys.argv[1] == 'inspect':
    print(json.dumps({'id': sys.argv[2], 'status': 'idle', 'provider': os.environ['FAKE_PROVIDER']}))
elif sys.argv[1] == 'send':
    (fixture/'message').write_text(sys.argv[3])
else:
    raise SystemExit(2)
""")

    def fake(self, name, body):
        script = self.bin/name
        script.write_text(f'#!{sys.executable}\nimport json, os, sys\nfrom pathlib import Path\n'
                          'fixture = Path(os.environ["FIXTURE"])\n'+body)
        script.chmod(0o700)

    def git(self, *args, cwd=None):
        return subprocess.check_output([GIT, *args], cwd=cwd or self.repo, env=self.env, text=True,
                                       stderr=subprocess.PIPE).strip()

    def run_cli(self, *args, code=0, input=None, cwd=None):
        proc = subprocess.run([sys.executable, str(ROOT/'sync.py'), *map(str, args)],
                              cwd=cwd or self.repo, env=self.env, capture_output=True, text=True, input=input, timeout=25)
        self.assertEqual(proc.returncode, code, proc.stderr)
        return proc

    def cli(self, *args, code=0):
        return self.run_cli('integrate', *args, code=code)

    def deliverable(self):
        self.run_cli('board', 'add', 'Fixture reserved actions', '--deliverable', 'work')

    def work_item(self):
        return json.loads(self.run_cli('board', 'show', 'work', '--json').stdout)['item']

    def owner(self):
        return json.loads(self.run_cli('board', 'list', '--json').stdout)['project_owner']

    def approve(self, reference, choice='Approve', *, remote=None, code=0):
        deliverable, question = reference.split('/')
        item = self.work_item()
        payload = {'by': self.owner(), 'text': choice, 'delivery_plan': [
            {'kind': 'primary', 'agentId': 'requester', 'workspaceId': 'fixture',
             'title': 'Asker', 'message': choice},
        ]}
        if remote:
            payload['remote'] = remote
        result = self.run_cli('board', 'answer', deliverable, question, '--payload-stdin',
                              '--repository-key', item['repository_key'], '--if-updated-at', item['updated_at'],
                              '--json', input=json.dumps(payload), code=code)
        if code:
            return result.stderr
        return json.loads(result.stdout)

    def reject_relayed_approval(self, reference, apply):
        item = self.work_item()
        key = item['repository_key']
        board_file = self.path/'state/agent-kit/board'/f'{key}.json'
        original = board_file.read_bytes()
        bindings = board_file.parent.parent/'board-server'
        bindings.mkdir(mode=0o700, exist_ok=True)
        binding = bindings/board_file.name
        actor = 'fixture-owner'
        source = '11111111-1111-4111-8111-111111111111'
        binding.write_text(json.dumps({
            'origin': 'https://board.example.test', 'org': 'fixture-org', 'project': 'fixture-project',
            'machine': 'fixture', 'source': source, 'server_person': actor,
            'account': 'a' * 64, 'storage': 'file', 'revision': 1,
        }))
        binding.chmod(0o600)
        question_id = reference.split('/')[1]
        fields = ('id', 'global_id', 'asked_by', 'asked_at', 'text', 'choices', 'free_text_allowed')
        question = next(row for row in item['questions'] if row['id'] == question_id)
        data = [question.get(field) for field in fields] + [[]]
        version = hashlib.sha256(json.dumps(data, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
        remote = {'source': source, 'actor': actor, 'version': version, 'event': 'b' * 64}
        self.assertIn('local approval workflow', self.approve(reference, remote=remote, code=2))
        self.assertEqual(board_file.read_bytes(), original)
        self.assertIn('current owner approval', apply(reference, 2).stderr)

        # A receipt written by an older CLI still cannot authorize an apply.
        self.approve(reference)
        approved = board_file.read_bytes()
        saved = json.loads(approved)
        work = saved['items']['work']
        row = next(question for question in work['questions'] if question['id'] == question_id)
        row['answer'].update(
            answered_by={'kind': 'person', 'id': actor}, recorded_by={'kind': 'agent', 'id': source},
            source={'channel': 'work-board-server', 'message_ref': remote['event']})
        binding_parts = [row['global_id'], row['approval_subject'], row['text'], row['answer']]
        work['delivery_receipts'][-1].update(
            id=remote['event'],
            approval_binding=hashlib.sha256(json.dumps(binding_parts, sort_keys=True,
                                                       separators=(',', ':')).encode()).hexdigest())
        board_file.write_text(json.dumps(saved))
        self.assertIn('current owner approval', apply(reference, 2).stderr)
        board_file.write_bytes(original)

        ordinary = json.loads(self.run_cli('board', 'ask', 'work', question['text'], '--with-owner',
                                          '--choice', 'Approve', '--choice', 'Decline', '--json').stdout)['question']
        data = [ordinary.get(field) for field in fields] + [[]]
        remote['version'] = hashlib.sha256(json.dumps(data, ensure_ascii=False,
                                                      separators=(',', ':')).encode()).hexdigest()
        answer = self.approve('work/'+ordinary['id'], remote=remote)['question']['answer']
        self.assertEqual(answer['source']['message_ref'], remote['event'])
        self.assertIn('exact action plan', apply('work/'+ordinary['id'], 2).stderr)
        board_file.write_bytes(original)

    def configure_deploy(self, command, names=('production',)):
        text = ''.join(f'\n[deploy.targets.{name}]\nref = "refs/heads/main"\n'
                       f'argv = {json.dumps([sys.executable, "-c", command])}\n' for name in names)
        (self.repo/'agent-kit.toml').write_text(text)

    def deploy_cli(self, *args, target='production', sha=None, code=0, cwd=None):
        return self.run_cli('deploy', target, '--sha', sha or self.base, *args, code=code, cwd=cwd)

    def reconcile(self, reference, *, code=0, receipt=None):
        deliverable, question = reference.split('/')
        if receipt is None:
            row = next(row for row in self.work_item()['questions'] if row['id'] == question)
            receipt = row['approval_attempt']['receipt_id']
        return self.run_cli('board', 'reconcile-action', deliverable, question, '--attempt', receipt,
                            '--outcome', 'no-effect', '--note', 'Checked the target in the fixture',
                            '--json', code=code)

    def second_checkout(self):
        root = self.path/'second'
        self.git('clone', '--quiet', '--branch', 'main', str(self.remote), str(root), cwd=self.path)
        self.git('remote', 'set-url', 'origin', URL, cwd=root)
        return root

    def register(self, git_dir, root, mode='shared'):
        config = Path(self.env['AGENT_KIT_CONFIG_HOME'])
        config.mkdir(exist_ok=True)
        table = json.dumps(str(git_dir.resolve()))
        (config/'repos.toml').write_text(f'[repos.{table}]\nmode = "{mode}"\nrepo = {json.dumps(str(root))}\n')
        return config

    def configure(self, command):
        (self.repo/'agent-kit.toml').write_text(
            '[integration]\nbase = "main"\napprovers = ["reviewer"]\n'
            '[[gate.steps]]\nname = "Combined check"\nclass = "unit-test"\nshare_result = true\n'
            f'argv = {json.dumps([sys.executable, "-c", command])}\n')

    def fixture_json(self, name, number, value):
        (self.path/f'{name}-{number}.json').write_text(json.dumps(value))

    def pull(self, number, file, content):
        self.git('checkout', '-q', '--detach', self.base)
        (self.repo/file).write_text(content)
        self.git('add', file)
        self.git('commit', '-qm', f'change {number}')
        head = self.git('rev-parse', 'HEAD')
        pull = {'number': number, 'url': f'https://github.com/{NAME}/pull/{number}', 'headRefOid': head,
                'state': 'OPEN', 'isDraft': False, 'baseRefName': 'main', 'reviewDecision': 'APPROVED',
                'author': {'login': 'author'}}
        review = {'state': 'APPROVED', 'submitted_at': '2026-01-01T00:00:00Z',
                  'user': {'login': 'reviewer'}, 'id': 1, 'commit_id': head}
        self.fixture_json('pull', number, pull)
        self.fixture_json('reviews', number, [[review]])
        self.git('push', '-q', str(self.remote), f'HEAD:refs/pull/{number}/head')
        self.git('checkout', '-q', 'main')
        self.pulls[number] = head
        return pull, review

    def status(self, submission):
        deadline = time.monotonic()+10
        while time.monotonic() < deadline:
            status = json.loads(self.cli('status', submission['run_id']).stdout)
            if status['gate']['state'] not in ('starting', 'running') and (self.path/'message').exists():
                return status
            time.sleep(.025)
        notification = status['gate']['notification']
        path = self.path/'heavy/notifications'/f'{notification}.json'
        delivery = json.loads(path.read_text()) if path.exists() else {}
        self.fail(f'integration gate did not finish: {status}\n'
                  f'notification {delivery.get("state")}: {delivery.get("attempts")}')

    def test_one_gate_for_the_ordered_pinned_tree(self):
        order = [17, 23, 19]
        for number in order:
            self.pull(number, str(number), str(number))
        self.configure('from pathlib import Path\nassert all(Path(str(n)).read_text() == str(n) for n in (17, 23, 19))')
        run = json.loads(self.cli('gate', *order).stdout)
        status = self.status(run)
        self.assertEqual(status['gate']['state'], 'passed')
        self.assertEqual(status['gate']['binding'], {key: status[key] for key in
                         ('run_id', 'candidate', 'gate_plan_digest')})
        cwd = Path(status['gate']['checkout'])
        self.assertFalse(cwd.exists())
        bare = cwd.parent/'candidate.git'
        tip = self.base
        for row, number in zip(status['merges'], order, strict=True):
            self.assertEqual((row['number'], row['head']), (number, self.pulls[number]))
            self.assertEqual(self.git('show', '-s', '--format=%P', row['merge'], cwd=bare),
                             f'{tip} {self.pulls[number]}')
            self.assertEqual(self.git('show', '-s', '--format=%s', row['merge'], cwd=bare), f'Merge PR #{number}')
            tip = row['merge']
        self.assertEqual(tip, status['candidate'])
        self.assertEqual(self.git('rev-parse', 'refs/agent-kit/candidate', cwd=bare), tip)
        calls = (self.path/'calls').read_text().splitlines()
        self.assertEqual(len(calls), 1)
        self.assertNotIn('--share-result', json.loads(calls[0]))
        self.assertEqual(self.git('rev-parse', 'refs/heads/main', cwd=self.remote), self.base)
        self.assertIn(run['run_id'], (self.path/'message').read_text())
        receipt_path = Path(run['gate']['status'])
        receipt = json.loads(receipt_path.read_text())
        receipt['binding']['gate_plan_digest'] = '0'*64
        receipt_path.write_text(json.dumps(receipt))
        self.assertIn('does not match', self.cli('status', run['run_id'], code=2).stderr)

    def test_gate_failure_and_tracked_mutation_hold_the_batch(self):
        self.pull(1, 'one', 'a')
        self.env['FAKE_PROVIDER'] = 'claude'
        for command, code in [('raise SystemExit(7)', 7), ('open("one", "w").write("changed")', 2)]:
            with self.subTest(command=command):
                (self.path/'message').unlink(missing_ok=True)
                self.configure(command)
                result = self.status(json.loads(self.cli('gate', 1).stdout))
                self.assertEqual((result['gate']['state'], result['gate']['exit_code']), ('failed', code))
                self.assertIn('requires a completed green',
                              self.cli('publish', result['run_id'], '--dry-run', code=2).stderr)
                self.assertEqual(self.git('rev-parse', 'refs/heads/main', cwd=self.remote), self.base)

    def test_conflict_contained_heads_and_duplicate_numbers_stop_before_gate(self):
        self.configure('raise AssertionError("unexpected gate")')
        self.pull(1, 'base', 'one')
        self.pull(2, 'base', 'two')
        self.assertIn('conflicts', self.cli('gate', 1, 2, code=2).stderr)
        self.assertIn('distinct', self.cli('gate', 1, 1, code=2).stderr)
        self.git('push', '-q', str(self.remote), f'+{self.pulls[1]}:refs/heads/main')
        self.assertIn('already contained', self.cli('gate', 1, code=2).stderr)
        self.assertFalse((self.path/'calls').exists())

    def test_invalid_reviews_moved_head_and_non_github_origin_hold(self):
        self.configure('raise AssertionError("unexpected gate")')
        pull, review = self.pull(1, 'one', 'one')
        for evidence in (
            [[{**review, 'commit_id': self.base}]],
            [[{**review, 'user': {'login': 'author'}}]],
            [[review, {**review, 'id': 2, 'state': 'DISMISSED'}]],
            [[review, {**review, 'id': 2, 'state': 'CHANGES_REQUESTED', 'user': {'login': 'other'}}]],
        ):
            self.fixture_json('reviews', 1, evidence)
            self.assertIn('lacks a current exact-head approval', self.cli('gate', 1, code=2).stderr)
        self.fixture_json('reviews', 1, [[review, {**review, 'state': 'DISMISSED'}]])
        self.assertIn('ambiguous', self.cli('gate', 1, code=2).stderr)
        self.fixture_json('reviews', 1, [[review]])
        for invalid in ({**pull, 'isDraft': True}, {**pull, 'reviewDecision': 'CHANGES_REQUESTED'}):
            self.fixture_json('pull', 1, invalid)
            self.assertIn('free of blocking reviews', self.cli('gate', 1, code=2).stderr)
        self.fixture_json('pull', 1, pull)
        self.git('push', '-q', str(self.remote), f'+{self.base}:refs/pull/1/head')
        self.assertIn('head changed', self.cli('gate', 1, code=2).stderr)
        self.git('remote', 'set-url', 'origin', 'https://example.invalid/alpha/beta.git')
        self.assertIn('only one canonical github.com origin', self.cli('gate', 1, code=2).stderr)
        self.assertFalse((self.path/'calls').exists())

    def test_publishes_only_the_ordered_approved_candidate(self):
        _, review = self.pull(1, 'one', 'one')
        self.pull(2, 'two', 'two')
        self.configure('from pathlib import Path\nassert Path("one").exists() and Path("two").exists()')
        self.deliverable()
        run = self.status(json.loads(self.cli('gate', 2, 1).stdout))
        self.assertEqual(run['gate']['state'], 'passed')
        self.assertFalse(Path(run['gate']['checkout']).exists())
        self.assertIn(run['run_id'], (self.path/'message').read_text())
        publish = ('publish', run['run_id'])
        dry = json.loads(self.cli(*publish, '--dry-run').stdout)
        self.assertEqual(dry['approval_status'], 'required')
        self.assertEqual(self.work_item()['questions'], [])
        self.assertIn('requires --approval', self.cli(*publish, '--apply', code=2).stderr)
        with (self.repo/'agent-kit.toml').open('a') as overlay:
            overlay.write('\n[deploy.targets.production]\nref = "refs/heads/main"\nargv = ["true"]\n')
        wrong = json.loads(self.deploy_cli('--request', 'work').stdout)['approval']
        self.approve(wrong)
        self.assertIn('exact action plan', self.cli(*publish, '--approval', wrong, '--apply', code=2).stderr)
        approval = json.loads(self.cli(*publish, '--request', 'work').stdout)['approval']
        self.reject_relayed_approval(approval,
                                    lambda ref, code: self.cli(*publish, '--approval', ref, '--apply', code=code))
        self.assertIn('current owner approval', self.cli(*publish, '--approval', approval, '--apply', code=2).stderr)
        self.assertIn('through Work Board', self.run_cli('board', 'answer', 'work', approval.split('/')[1],
                      '--text', 'Approve', code=2).stderr)
        approved = self.approve(approval)
        question = approved['question']
        self.assertEqual(question['approval_subject'], dry['plan'])
        schema = json.loads((ROOT/'schemas/work-board.schema.json').read_text())
        Validator(schema).validate(approved, 'ItemResult')
        self.assertIn('exact action plan', self.deploy_cli('--approval', approval, '--apply', code=2).stderr)

        overlay_file = self.repo/'agent-kit.toml'
        original_overlay = overlay_file.read_text()
        overlay_file.write_text(original_overlay.replace('assert Path', 'assert True and Path'))
        self.assertIn('effective gate plan changed', self.cli(*publish, '--approval', approval, '--apply', code=2).stderr)
        overlay_file.write_text(original_overlay)

        self.fixture_json('reviews', 1, [[review, {**review, 'id': 2, 'state': 'DISMISSED'}]])
        self.assertIn('lacks a current exact-head approval',
                      self.cli(*publish, '--approval', approval, '--apply', code=2).stderr)
        self.fixture_json('reviews', 1, [[review]])
        self.git('update-ref', 'refs/heads/main', self.pulls[2], cwd=self.remote)
        self.assertIn('live base or PR refs changed', self.cli(*publish, '--approval', approval, '--apply', code=2).stderr)
        self.git('update-ref', 'refs/heads/main', self.base, cwd=self.remote)
        self.git('config', 'remote.origin.pushurl', 'https://github.com/alpha/other.git')
        self.assertIn('exact GitHub fetch URL', self.cli(*publish, '--approval', approval, '--apply', code=2).stderr)
        self.git('config', '--unset', 'remote.origin.pushurl')
        self.assertFalse((self.path/'pushes').exists())

        result = json.loads(self.cli(*publish, '--approval', approval, '--apply').stdout)
        self.assertEqual(result['attempt']['state'], 'succeeded')
        self.assertEqual(self.git('rev-parse', 'refs/heads/main', cwd=self.remote), run['candidate'])
        self.assertEqual(self.git('log', '-2', '--first-parent', '--format=%s', 'refs/heads/main', cwd=self.remote),
                         'Merge PR #1\nMerge PR #2')
        self.assertIn(f'--force-with-lease=refs/heads/main:{self.base}',
                      json.loads((self.path/'pushes').read_text()))
        self.assertIn('already been consumed', self.cli(*publish, '--approval', approval, '--apply', code=2).stderr)
        self.assertEqual(len((self.path/'pushes').read_text().splitlines()), 1)

    def test_rejected_publication_attempt_is_spent_without_fallback(self):
        self.pull(1, 'one', 'one')
        self.configure('pass')
        self.deliverable()
        run = self.status(json.loads(self.cli('gate', 1).stdout))
        publish = ('publish', run['run_id'])
        approval = json.loads(self.cli(*publish, '--request', 'work').stdout)['approval']
        self.approve(approval)
        hook = self.remote/'hooks/pre-receive'
        hook.write_text('#!/bin/sh\nexit 1\n')
        hook.chmod(0o700)
        self.assertIn('use the merge train', self.cli(*publish, '--apply', '--approval', approval, code=2).stderr)
        self.assertEqual(self.work_item()['questions'][0]['approval_attempt']['state'], 'rejected')
        self.assertEqual(self.git('rev-parse', 'refs/heads/main', cwd=self.remote), self.base)
        self.assertIn('already been consumed', self.cli(*publish, '--apply', '--approval', approval, code=2).stderr)
        self.assertEqual(len((self.path/'pushes').read_text().splitlines()), 1)

    def test_deploy_requires_exact_unspent_owner_decision_and_receipt(self):
        self.deliverable()
        self.pull(1, 'one', 'one')
        command = ('import os, subprocess\nfrom pathlib import Path\n'
                   'assert Path("base").read_text() == "base\\n"\n'
                   f'assert subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip() == {self.base!r}\n'
                   'with (Path(os.environ["FIXTURE"])/"deployed").open("a") as log: log.write("ran\\n")')
        self.configure_deploy(command, ('production', 'staging'))
        self.assertEqual(json.loads(self.deploy_cli('--dry-run').stdout)['approval_status'], 'required')
        self.assertEqual(self.work_item()['questions'], [])
        self.assertFalse((self.path/'deployed').exists())
        caller = self.env.pop('PASEO_AGENT_ID')
        try:
            approval = json.loads(self.deploy_cli('--request', 'work').stdout)['approval']
        finally:
            self.env['PASEO_AGENT_ID'] = caller
        question = approval.split('/')[1]
        self.reject_relayed_approval(approval,
                                    lambda ref, code: self.deploy_cli('--approval', ref, '--apply', code=code))
        self.assertIn('through Work Board', self.run_cli('board', 'answer', 'work', question,
                      '--text', 'Approve', '--by', self.owner(), code=2).stderr)
        self.assertIn('current owner approval', self.deploy_cli('--apply', '--approval', approval, code=2).stderr)
        self.approve(approval)
        self.assertEqual(json.loads(self.deploy_cli('--dry-run', '--approval', approval).stdout)['approval_status'],
                         'approved')
        self.assertIn('exact action plan', self.deploy_cli('--apply', '--approval', approval, target='staging', code=2).stderr)
        self.assertIn('exact action plan', self.deploy_cli('--apply', '--approval', approval, sha='f'*40, code=2).stderr)
        self.configure_deploy(command+'\npass')
        self.assertIn('exact action plan', self.deploy_cli('--apply', '--approval', approval, code=2).stderr)
        self.configure_deploy(command)
        self.git('update-ref', 'refs/heads/main', self.pulls[1], cwd=self.remote)
        self.assertIn('live deploy ref does not resolve',
                      self.deploy_cli('--apply', '--approval', approval, code=2).stderr)
        self.git('update-ref', 'refs/heads/main', self.base, cwd=self.remote)
        self.env['AGENT_KIT_GATE_ACTIVE'] = '1'
        self.assertIn('cannot apply from a project gate',
                      self.deploy_cli('--apply', '--approval', approval, code=2).stderr)
        self.env.pop('AGENT_KIT_GATE_ACTIVE')
        board_file = (self.path/'state/agent-kit/board'/f'{self.work_item()["repository_key"]}.json')
        original = board_file.read_text()
        saved = json.loads(original)
        saved['items']['work']['delivery_receipts'][0].pop('approval_binding')
        board_file.write_text(json.dumps(saved))
        self.assertIn('no matching guarded', self.deploy_cli('--apply', '--approval', approval, code=2).stderr)
        board_file.write_text(original)
        self.assertFalse((self.path/'deployed').exists())
        result = json.loads(self.deploy_cli('--apply', '--approval', approval).stdout)
        self.assertEqual(result['attempt']['state'], 'succeeded')
        self.assertIn('already been consumed', self.deploy_cli('--apply', '--approval', approval, code=2).stderr)
        self.assertEqual((self.path/'deployed').read_text().splitlines(), ['ran'])
        revoked = json.loads(self.deploy_cli('--request', 'work').stdout)['approval']
        self.approve(revoked)
        self.run_cli('board', 'resolve', 'work', revoked.split('/')[1], '--note', 'Approval withdrawn in fixture')
        self.assertIn('needs a current owner approval', self.deploy_cli('--apply', '--approval', revoked, code=2).stderr)

    def test_deploy_holds_one_target_and_keeps_failed_or_uncertain_attempts(self):
        self.deliverable()
        self.configure_deploy('import os, time\nfrom pathlib import Path\n'
                              'root = Path(os.environ["FIXTURE"])\n'
                              '(root/"running").touch()\n'
                              'until = time.monotonic() + 15\n'
                              'while not (root/"finish").exists() and time.monotonic() < until: time.sleep(.025)\n'
                              'raise SystemExit(7)')
        first = json.loads(self.deploy_cli('--request', 'work').stdout)['approval']
        second = json.loads(self.deploy_cli('--request', 'work').stdout)['approval']
        self.approve(first)
        self.approve(second)
        command = [sys.executable, str(ROOT/'sync.py'), 'deploy', 'production', '--sha', self.base,
                   '--apply', '--approval', first]
        with subprocess.Popen(command, cwd=self.repo, env=self.env, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True) as running:
            try:
                deadline = time.monotonic()+10
                while not (self.path/'running').exists() and time.monotonic() < deadline:
                    time.sleep(.025)
                self.assertTrue((self.path/'running').exists())
                self.assertEqual(self.work_item()['questions'][0]['approval_attempt']['state'], 'started')
                self.assertIn('another attempt is active',
                              self.deploy_cli('--apply', '--approval', second, code=2).stderr)
                self.assertIn('another attempt is active', self.reconcile(first, code=2).stderr)
            finally:
                (self.path/'finish').touch()
            result, error = running.communicate(timeout=10)
        self.assertEqual(running.returncode, 7, error)
        self.assertEqual(json.loads(result)['attempt']['state'], 'failed')
        self.configure_deploy('import os, signal; os.kill(os.getpid(), signal.SIGTERM)')
        interrupted = json.loads(self.deploy_cli('--request', 'work').stdout)['approval']
        self.approve(interrupted)
        self.assertIn('interrupted', self.deploy_cli('--apply', '--approval', interrupted, code=2).stderr)
        self.assertEqual(self.work_item()['questions'][-1]['approval_attempt']['state'], 'uncertain')
        replacement = json.loads(self.deploy_cli('--request', 'work').stdout)['approval']
        self.approve(replacement)
        self.assertIn('reconcile the earlier attempt explicitly',
                      self.deploy_cli('--apply', '--approval', replacement, code=2).stderr)
        self.run_cli('board', 'resolve', 'work', interrupted.split('/')[1], '--note', 'Reconciled in fixture')
        self.assertIn('reconcile the earlier attempt explicitly',
                      self.deploy_cli('--apply', '--approval', replacement, code=2).stderr)
        self.assertIn('exact reserved-action attempt', self.reconcile(interrupted, receipt='other', code=2).stderr)
        recovered = json.loads(self.reconcile(interrupted).stdout)['question']['approval_attempt']
        self.assertEqual(recovered['reconciliation']['outcome'], 'no-effect')
        self.assertIn('after the earlier attempt was reconciled',
                      self.deploy_cli('--apply', '--approval', replacement, code=2).stderr)
        self.configure_deploy('pass')
        replacement = json.loads(self.deploy_cli('--request', 'work').stdout)['approval']
        self.approve(replacement)
        self.assertEqual(json.loads(self.deploy_cli('--apply', '--approval', replacement).stdout)['attempt']['state'],
                         'succeeded')

    def test_board_enumeration_failure_leaves_deploy_approval_unspent(self):
        self.deliverable()
        marker = self.path/'deployed'
        self.configure_deploy(f'from pathlib import Path\nPath({str(marker)!r}).touch()')
        approval = json.loads(self.deploy_cli('--request', 'work').stdout)['approval']
        self.approve(approval)
        directory = (self.path/'state/agent-kit/board').resolve()
        board_file = directory/f'{self.work_item()["repository_key"]}.json'
        before = board_file.read_bytes()

        def deny_board_scan(enumerate_directory):
            def enumerate_path(path='.'):
                if not isinstance(path, int) and Path(os.fsdecode(path)).resolve() == directory:
                    raise PermissionError('fixture directory enumeration denied')
                return enumerate_directory(path)
            return enumerate_path

        errors = io.StringIO()
        with (chdir(self.repo), patch.dict(os.environ, self.env, clear=True), redirect_stderr(errors),
              patch.object(os, 'listdir', deny_board_scan(os.listdir)),
              patch.object(os, 'scandir', deny_board_scan(os.scandir)), self.assertRaises(SystemExit) as refused):
            deploy.main(['production', '--sha', self.base, '--approval', approval, '--apply'])

        self.assertEqual(refused.exception.code, 2)
        self.assertIn('cannot enumerate Work Boards', errors.getvalue())
        self.assertEqual(board_file.read_bytes(), before)
        self.assertFalse(marker.exists())
        applied = json.loads(self.deploy_cli('--apply', '--approval', approval).stdout)
        self.assertEqual(applied['attempt']['state'], 'succeeded')
        self.assertTrue(marker.exists())

    def test_deploy_recovery_spans_clones_and_ignores_supersession(self):
        original = self.repo
        self.deliverable()
        self.configure_deploy('import os, signal; os.kill(os.getpid(), signal.SIGTERM)')
        prior = json.loads(self.deploy_cli('--request', 'work').stdout)['approval']
        self.approve(prior)
        self.deploy_cli('--apply', '--approval', prior, code=2)
        self.run_cli('board', 'ask', 'work', 'Superseding fixture text', '--supersedes', prior.split('/')[1])

        self.repo = self.second_checkout()
        self.deliverable()
        self.configure_deploy('pass')
        approval = json.loads(self.deploy_cli('--request', 'work').stdout)['approval']
        self.approve(approval)
        self.assertIn('reconcile the earlier attempt explicitly',
                      self.deploy_cli('--apply', '--approval', approval, code=2).stderr)
        self.assertIn('exact reserved-action attempt', self.reconcile(prior, receipt='other', code=2).stderr)
        second = self.repo
        self.repo = original
        self.reconcile(prior)
        self.repo = second
        self.assertIn('after the earlier attempt was reconciled',
                      self.deploy_cli('--apply', '--approval', approval, code=2).stderr)
        fresh = json.loads(self.deploy_cli('--request', 'work').stdout)['approval']
        self.approve(fresh)
        other_key = hashlib.sha256(os.fsencode((original/'.git').resolve())).hexdigest()
        other_board = self.path/'state/agent-kit/board'/f'{other_key}.json'
        intact = other_board.read_text()
        other_board.write_text('broken board')
        self.assertIn('cannot read another Work Board', self.deploy_cli('--apply', '--approval', fresh, code=2).stderr)
        other_board.write_text(intact)
        ambiguous = json.loads(intact)
        ambiguous['items']['work']['questions'][0]['approval_attempt']['reconciliation']['at'] = (
            self.work_item()['questions'][-1]['answer']['at'])
        other_board.write_text(json.dumps(ambiguous))
        self.assertIn('after the earlier attempt was reconciled',
                      self.deploy_cli('--apply', '--approval', fresh, code=2).stderr)
        other_board.write_text(intact)
        self.assertEqual(json.loads(self.deploy_cli('--apply', '--approval', fresh).stdout)['attempt']['state'],
                         'succeeded')

    def test_publish_recovery_spans_clones_and_ignores_followup(self):
        original = self.repo
        self.pull(1, 'one', 'one')
        self.configure('pass')
        self.deliverable()
        initial = self.status(json.loads(self.cli('gate', 1).stdout))
        publish = ('publish', initial['run_id'])
        prior = json.loads(self.cli(*publish, '--request', 'work').stdout)['approval']
        self.approve(prior)
        (self.path/'interrupt-publish').touch()
        self.assertIn('outcome is uncertain', self.cli(*publish, '--apply', '--approval', prior, code=2).stderr)
        (self.path/'interrupt-publish').unlink()
        self.run_cli('board', 'ask', 'work', 'Follow-up fixture text', '--follow-up', prior.split('/')[1])

        self.repo = self.second_checkout()
        self.deliverable()
        self.configure('pass')
        candidate = self.status(json.loads(self.cli('gate', 1).stdout))
        publish = ('publish', candidate['run_id'])
        approval = json.loads(self.cli(*publish, '--request', 'work').stdout)['approval']
        self.approve(approval)
        self.assertIn('reconcile the earlier attempt explicitly',
                      self.cli(*publish, '--apply', '--approval', approval, code=2).stderr)
        second = self.repo
        self.repo = original
        self.reconcile(prior)
        self.repo = second
        self.assertIn('after the earlier attempt was reconciled',
                      self.cli(*publish, '--apply', '--approval', approval, code=2).stderr)
        fresh = json.loads(self.cli(*publish, '--request', 'work').stdout)['approval']
        self.approve(fresh)
        self.assertEqual(json.loads(self.cli(*publish, '--apply', '--approval', fresh).stdout)['attempt']['state'],
                         'succeeded')
        self.assertEqual(len((self.path/'pushes').read_text().splitlines()), 2)

    def test_deploy_overlay_uses_authoritative_checkout_with_separate_git_dir(self):
        primary = self.path/'separate'
        git_dir = self.path/'metadata.git'
        linked = self.path/'separate-linked'
        self.git('clone', '--quiet', '--branch', 'main', '--separate-git-dir', str(git_dir),
                 str(self.remote), str(primary), cwd=self.path)
        self.git('remote', 'set-url', 'origin', URL, cwd=primary)
        self.git('worktree', 'add', '--detach', str(linked), 'main', cwd=primary)
        self.register(git_dir, primary)
        primary_overlay = '[deploy.targets.production]\nref = "refs/heads/main"\nargv = ["true"]\n'
        (primary/'agent-kit.toml').write_text(primary_overlay)
        (linked/'agent-kit.toml').write_text(primary_overlay.replace('true', 'false'))
        self.assertEqual(json.loads(self.deploy_cli('--dry-run', cwd=linked).stdout)['argv'], ['true'])

    def test_deploy_bare_backed_overlay_requires_verified_registration_and_prefers_private(self):
        bare = self.path/'bare.git'
        primary = self.path/'bare-primary'
        linked = self.path/'bare-linked'
        self.git('clone', '--quiet', '--bare', str(self.remote), str(bare), cwd=self.path)
        self.git('config', '--local', 'remote.origin.url', URL, cwd=bare)
        for checkout in (primary, linked):
            self.git('worktree', 'add', '--detach', str(checkout), 'main', cwd=bare)
        primary_overlay = '[deploy.targets.production]\nref = "refs/heads/main"\nargv = ["true"]\n'
        (primary/'agent-kit.toml').write_text(primary_overlay)
        (linked/'agent-kit.toml').write_text(primary_overlay.replace('true', 'false'))
        self.assertIn('verified primary or registered checkout', self.deploy_cli('--dry-run', cwd=linked, code=2).stderr)
        self.register(bare, primary)
        self.assertEqual(json.loads(self.deploy_cli('--dry-run', cwd=linked).stdout)['argv'], ['true'])
        config = self.register(bare, primary, mode='private')
        overlays = config/'overlays'
        overlays.mkdir()
        key = hashlib.sha256(os.fsencode(bare.resolve())).hexdigest()[:24]
        (overlays/f'{key}.toml').write_text(primary_overlay.replace('true', 'printf'))
        self.assertEqual(json.loads(self.deploy_cli('--dry-run', cwd=linked).stdout)['argv'], ['printf'])
