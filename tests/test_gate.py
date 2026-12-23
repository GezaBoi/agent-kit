import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from test_isolation import IsolatedTestCase

from tools.machine import gate_steps

ROOT = Path(__file__).resolve().parents[1]


class GateTests(IsolatedTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='gate-test-')
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.repo = self.base/'work tree'
        self.repo.mkdir()
        subprocess.run(['git', 'init', '-q', str(self.repo)], check=True)
        self.config = self.base/'config'
        self.config.mkdir()
        self.bin = self.base/'bin'
        self.bin.mkdir()
        self.received = self.base/'received'
        self.release = self.base/'continue'
        self.scheduler = self.executable('scheduler', """import json, os, sys
from pathlib import Path
with Path(os.environ['FAKE_CALLS']).open('a') as log:
    log.write(json.dumps(sys.argv[1:]) + '\\n')
if sys.argv[1] in ('adaptive-observe', 'adaptive-report'):
    print(json.dumps({'forwarded': sys.argv[1:]}))
elif sys.argv[1] == 'status':
    print('notification warning', file=sys.stderr)
    ticket = sys.argv[sys.argv.index('--ticket')+1] if '--ticket' in sys.argv and not os.getenv('FAKE_OLD_STATUS') else None
    print(json.dumps({'ticket': ticket, 'forwarded': sys.argv[2:]}))
else:
    command = sys.argv[sys.argv.index('--')+1:]
    os.execvp(command[0], command)
""")
        self.executable('paseo', """import json, os, sys
from pathlib import Path
if sys.argv[1] == 'inspect':
    print(json.dumps({'id': sys.argv[2], 'status': 'idle', 'provider': os.environ['FAKE_PROVIDER']}))
elif sys.argv[1] == 'send':
    with Path(os.environ['FAKE_RECEIPTS']).open('a') as log:
        log.write(json.dumps(sys.argv[2:]) + '\\n')
else:
    raise SystemExit(2)
""")
        self.env = {**os.environ, 'PATH': str(self.bin)+os.pathsep+os.environ['PATH'],
                    'HEAVY_SCHEDULER': str(self.scheduler), 'HEAVY_STATE_DIR': str(self.base/'heavy'),
                    'AGENT_KIT_CONFIG_HOME': str(self.config), 'XDG_STATE_HOME': str(self.base/'state'),
                    'PASEO_AGENT_ID': 'requesting-agent', 'FAKE_PROVIDER': 'codex',
                    'FAKE_RECEIPTS': str(self.received), 'FAKE_CALLS': str(self.base/'calls')}
        self.env.pop('HEAVY_PROJECT', None)

    def executable(self, name, script):
        path = self.bin/name
        path.write_text(f'#!{sys.executable}\n'+script)
        path.chmod(0o700)
        return path

    def cli(self, *args, cwd=None, code=0):
        proc = subprocess.run([sys.executable, str(ROOT/'sync.py'), *args],
                              cwd=cwd or self.repo, env=self.env, capture_output=True,
                              text=True, timeout=5)
        self.assertEqual(proc.returncode, code, proc.stderr)
        return proc

    def overlay(self, steps):
        text = 'project = "Gate fixture"\n[heavy]\nproject_max = 1\n'
        for name, cls, command in steps:
            text += (f'\n[[gate.steps]]\nname = {json.dumps(name)}\nclass = {json.dumps(cls)}\n'
                     f'argv = {json.dumps([sys.executable, "-c", *command])}\n')
        (self.repo/'agent-kit.toml').write_text(text)

    def until(self, receipt, predicate):
        path = Path(receipt['status'])
        deadline = time.monotonic()+10
        while time.monotonic() < deadline:
            status = json.loads(path.read_text())
            if predicate(status):
                return status
            time.sleep(.025)
        self.fail(f'gate did not reach expected state: {status}; {Path(receipt["log"]).read_text()}')

    def delivered(self, receipt):
        path = self.base/'heavy/notifications'/(receipt['notification']+'.json')
        return path.exists() and json.loads(path.read_text())['state'] == 'accepted'

    def test_detached_gate_forwards_exact_arguments_and_notifies(self):
        wait = ('import sys, time\nfrom pathlib import Path\n'
                'until = time.monotonic() + 8\n'
                'while not Path(sys.argv[1]).exists() and time.monotonic() < until: time.sleep(.025)\n'
                'assert Path(sys.argv[1]).exists()\nprint(repr(sys.argv[2:]))')
        self.overlay([('Install', 'install', [wait, str(self.release), 'two words', '$literal', '']),
                      ('Check', 'unit-test', ['print("checked")']),
                      ('Build', 'next-build', ['print("built")'])])
        receipt = json.loads(self.cli('gate', 'run').stdout)
        try:
            self.until(receipt, lambda status: status['steps'][0]['state'] == 'submitted')
            self.assertIn('already active', self.cli('gate', 'run', code=2).stderr)
        finally:
            self.release.touch()
        done = self.until(receipt, lambda status: status['state'] == 'passed' and self.delivered(receipt))
        self.assertEqual([step['state'] for step in done['steps']], ['passed']*3)
        self.assertEqual(Path(done['steps'][0]['log']).read_text().strip(), "['two words', '$literal', '']")
        calls = [json.loads(line) for line in (self.base/'calls').read_text().splitlines()]
        self.assertEqual([call[6] for call in calls], ['install', 'unit-test', 'next-build'])
        self.assertEqual(calls[0][:6], ['--project', str((self.repo/'.git').resolve()), '--project-name',
                                        'Gate fixture', '--project-max', '1'])
        recipient, message, *options = json.loads(self.received.read_text())
        self.assertEqual(recipient, 'requesting-agent')
        self.assertEqual(options, ['--no-wait', '--behavior', 'queue'])
        self.assertIn(receipt['status'], message)
        self.assertEqual(json.loads(self.cli('gate', 'status', receipt['id']).stdout)['state'], 'passed')

    def test_registered_project_and_failed_step_skip_remaining_steps(self):
        self.overlay([('Check', 'unit-test', ['raise SystemExit(7)']),
                      ('Build', 'next-build', ['raise AssertionError("unexpected build")'])])
        common = str((self.repo/'.git').resolve())
        key = json.dumps(common)
        path = json.dumps(str(self.repo.resolve()))
        (self.config/'repos.toml').write_text(f'[repos.{key}]\nrepo = {path}\nmode = "private"\n')
        directory = self.config/'overlays'
        directory.mkdir()
        overlay = directory/(hashlib.sha256(common.encode()).hexdigest()[:24]+'.toml')
        (self.repo/'agent-kit.toml').rename(overlay)
        self.env['FAKE_PROVIDER'] = 'claude'
        receipt = json.loads(self.cli('gate', 'run', '--project', 'Gate fixture', cwd=self.base).stdout)
        done = self.until(receipt, lambda status: status['state'] == 'failed' and self.delivered(receipt))
        self.assertEqual(done['exit_code'], 7)
        self.assertEqual([step['state'] for step in done['steps']], ['failed', 'skipped'])
        self.assertEqual(len((self.base/'calls').read_text().splitlines()), 1)
        self.assertIn('exit 7', self.received.read_text())

    def test_result_sharing_is_forwarded_for_an_explicit_step_and_heavy_command(self):
        self.overlay([('Check', 'unit-test', ['print("checked")'])])
        with (self.repo/'agent-kit.toml').open('a') as overlay:
            overlay.write('share_result = true\n')
        receipt = json.loads(self.cli('gate', 'run').stdout)
        self.until(receipt, lambda status: status['state'] == 'passed' and self.delivered(receipt))
        self.cli('heavy', 'unit-test', '--share-result', '--share-result-ttl', '25',
                 '--', sys.executable, '-c', 'pass')
        calls = [json.loads(line)[6:] for line in (self.base/'calls').read_text().splitlines()]
        self.assertEqual(calls[0][:3], ['--share-result', 'unit-test', '--'])
        self.assertEqual(calls[1][:5], ['--share-result', '--share-result-ttl', '25.0', 'unit-test', '--'])
        report = self.cli('heavy', 'adaptive-report', '--since-hours', '2', cwd=self.base)
        self.assertEqual(json.loads(report.stdout)['forwarded'], ['adaptive-report', '--since-hours', '2'])
        self.env['HEAVY_SCHEDULER'] = ''
        self.assertIn('requires scheduler mode',
                      self.cli('heavy', 'unit-test', '--share-result', '--', 'true', code=2).stderr)

    def test_invalid_overlay_and_ticket_output(self):
        for steps in ([], [{'name': 'check', 'class': 'invalid', 'argv': ['command']}],
                      [{'name': 'check', 'class': 'unit-test', 'argv': 'npm test'}]):
            with self.assertRaises(ValueError):
                gate_steps({'gate': {'steps': steps}})
        directory = self.base/'heavy/notifications'
        directory.mkdir(parents=True)
        (directory/'broken.json').write_text('[]')
        normal = self.cli('heavy', 'status', '--json')
        orphan = json.loads(normal.stdout)['notifications']['orphaned'][0]
        self.assertEqual(orphan['id'], 'broken')
        self.assertIn('notification warning', normal.stderr)
        ticket = self.cli('heavy', 'status', '--json', '--ticket', 'example')
        self.assertEqual(json.loads(ticket.stdout), {'ticket': 'example', 'forwarded': ['--ticket', 'example', '--json']})
        self.env['FAKE_OLD_STATUS'] = '1'
        old = self.cli('heavy', 'status', '--ticket', 'example', code=2)
        self.assertIn('scheduler with ticket status support', old.stderr)
        self.assertEqual(old.stdout, '')
