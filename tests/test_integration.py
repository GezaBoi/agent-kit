import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

from board_schema_validation import InvalidValue, Validator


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
    assert Path.cwd().name == 'candidate.git' and args.count('origin') == 1
    args[args.index('origin')] = str(fixture/'remote.git')
elif 'push' in args or 'ls-remote' in args:
    raise SystemExit('unexpected integration transport')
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

    def cli(self, *args, code=0):
        proc = subprocess.run([sys.executable, str(ROOT/'sync.py'), 'integrate', *map(str, args)],
                              cwd=self.repo, env=self.env, capture_output=True, text=True, timeout=15)
        self.assertEqual(proc.returncode, code, proc.stderr)
        return proc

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
        self.fail(f'integration gate did not finish: {status}')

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
