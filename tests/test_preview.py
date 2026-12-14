"""Public preview and board commands with isolated state and a fake Tailscale CLI."""
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Thread
import time
import unittest
from unittest.mock import patch

from tools import preview, preview_live

CLI = Path(__file__).resolve().parents[1] / 'agent-kit'
HOST = 'host.example.ts.net'

FAKE_TAILSCALE = """
import json
import os
from pathlib import Path
import sys

home = Path(os.environ['PREVIEW_TEST_HOME'])
config = home / 'serve.json'
args = sys.argv[1:]
with (home / 'calls').open('a') as log:
    print(json.dumps(args), file=log)
if args == ['status', '--json']:
    print((home / 'status.json').read_text())
elif args == ['serve', 'status', '--json']:
    print(config.read_text())
elif args[:2] == ['serve', '--bg'] and args[2].startswith('--https='):
    port = args[2].split('=')[1]
    authority = f'host.example.ts.net:{port}'
    data = json.loads(config.read_text())
    if args[-1] == 'off':
        assert args[3:] == ['--set-path=/', 'off']
        del data['TCP'][port]
        del data['Web'][authority]
    else:
        assert len(args) == 4
        data.setdefault('TCP', {})[port] = {'HTTPS': True}
        data.setdefault('Web', {})[authority] = {'Handlers': {'/': {'Proxy': args[-1]}}}
    config.write_text(json.dumps(data))
    if args[-1] != 'off' and os.environ.get('PREVIEW_FAIL_AFTER_SERVE'):
        sys.exit(1)
else:
    sys.exit('unexpected tailscale arguments')
"""


class Page(BaseHTTPRequestHandler):
    script = ''
    helper = False

    def do_GET(self):
        if self.path == '/health' and self.helper:
            body = json.dumps({'status': 'ok', 'mode': 'variant', 'port': self.server.server_port})
        elif self.path == '/':
            body = '<html>' + self.script + '</html>'
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.end_headers()
        self.wfile.write(body.encode())

    def log_message(self, *_):
        pass


class PreviewTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.bin = self.base / 'bin'
        self.bin.mkdir()
        self.config = self.base / 'config'
        self.config.mkdir()
        self.env = {**os.environ, 'PATH': str(self.bin) + os.pathsep + os.environ['PATH'],
                    'AGENT_KIT_PYTHON': sys.executable, 'XDG_STATE_HOME': str(self.base / 'state'),
                    'AGENT_KIT_CONFIG_HOME': str(self.config), 'PREVIEW_TEST_HOME': str(self.base),
                    'PASEO_HOME': str(self.base / 'paseo'), 'PASEO_AGENT_ID': '',
                    'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1'}
        self.binary('tailscale', FAKE_TAILSCALE)
        self.binary('curl', """
import os
import sys
assert '--head' in sys.argv and sys.argv[-1].startswith('https://host.example.ts.net:')
sys.exit(int(os.environ.get('PREVIEW_HEAD_EXIT', '0')))
""")
        self.status = {'BackendState': 'Running', 'Self': {'DNSName': HOST + '.', 'UserID': 101},
                       'User': {'101': {}}, 'Peer': {'nodekey:fixture': {
                           'DNSName': 'device.example.ts.net.', 'UserID': 101}}}
        self.status_file = self.base / 'status.json'
        self.status_file.write_text(json.dumps(self.status))
        self.serve = self.base / 'serve.json'
        self.serve.write_text('{}')
        self.repo = self.base / 'repo'
        subprocess.run(['git', 'init', '-q', str(self.repo)], env=self.env, check=True)
        self.server = self.listen(Page)
        self.port = self.server.server_port
        self.url = f'https://{HOST}:{self.port}'

    def binary(self, name, script):
        binary = self.bin / name
        binary.write_text(f'#!{sys.executable}\n' + script)
        binary.chmod(0o700)

    def listen(self, handler):
        server = ThreadingHTTPServer(('127.0.0.1', 0), handler)
        Thread(target=server.serve_forever, kwargs={'poll_interval': 0.02}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def cli(self, *args, success=True):
        result = subprocess.run([CLI, *map(str, args), '--json'], cwd=self.repo, env=self.env,
                                text=True, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0 if success else 2, result.stderr)
        return json.loads(result.stdout) if success else result.stderr

    def preview(self, verb, *args, **kwargs):
        return self.cli('preview', verb, '--port', self.port, *args, **kwargs)

    def mutations(self):
        calls = self.base / 'calls'
        return [args for line in calls.read_text().splitlines() if (args := json.loads(line))[:2]
                == ['serve', '--bg']] if calls.exists() else []

    def test_detection_refuses_stopped_multiple_users_shared_nodes_and_off(self):
        scenarios = [
            ({'BackendState': 'Stopped'}, 'not running'),
            ({'User': {'101': {}, '102': {}}}, 'single user'),
            ({'Peer': {'nodekey:fixture': {'UserID': 101, 'ShareeNode': True}}}, 'shared'),
            ({'Peer': {'nodekey:fixture': {'UserID': 101, 'AltSharerUserID': 102}}}, 'shared'),
            ({'Peer': {'nodekey:fixture': {'UserID': 101, 'DNSName': 'device.foreign.ts.net.'}}}, 'shared'),
        ]
        for change, reason in scenarios:
            with self.subTest(change=change):
                self.status_file.write_text(json.dumps(self.status | change))
                result = self.preview('share')
                self.assertIsNone(result['tailnet_url'])
                self.assertIn(reason, result['reason'])
        (self.config / 'machine.toml').write_text('[preview]\ntailnet = "off"\n')
        self.assertIn('off', self.preview('share')['reason'])
        self.assertEqual(self.mutations(), [])

    def test_share_renew_list_and_unshare(self):
        result = self.preview('share')
        self.assertEqual(result['tailnet_url'], self.url)
        self.assertEqual(result['local_url'], f'http://127.0.0.1:{self.port}')
        self.assertEqual(self.preview('share')['tailnet_url'], self.url)
        shares = self.cli('preview', 'list')['shares']
        self.assertEqual(len(shares), 1)
        self.assertGreaterEqual(shares[0]['age_seconds'], 0)
        self.assertIn('expires_at', shares[0])
        self.assertIn('reason', shares[0])
        self.preview('unshare')
        self.preview('unshare')
        self.assertEqual(self.cli('preview', 'list')['shares'], [])
        self.assertEqual([args[-1] for args in self.mutations()], [result['local_url'], 'off'])

    def test_foreign_serve_and_funnel_are_untouched(self):
        port = str(self.port)
        authority = f'{HOST}:{port}'
        for config in ({'TCP': {port: {'HTTPS': True}}},
                       {'Foreground': {'session': {'TCP': {port: {'HTTPS': True}}}}},
                       {'AllowFunnel': {authority: True}}):
            with self.subTest(config=config):
                self.serve.write_text(json.dumps(config))
                self.assertIsNone(self.preview('share')['tailnet_url'])
                self.preview('unshare')
                self.assertEqual(json.loads(self.serve.read_text()), config)
        self.assertEqual(self.mutations(), [])

    def test_rejects_low_port_and_live_helper(self):
        self.assertIn('8400', self.cli('preview', 'share', '--port', 8080, success=False))
        class Helper(Page):
            helper = True
        self.port = self.listen(Helper).server_port
        self.assertIn('helper', self.preview('share')['reason'])
        self.assertEqual(self.mutations(), [])

    def test_head_failure_rolls_back(self):
        self.env['PREVIEW_HEAD_EXIT'] = '22'
        result = self.preview('share')
        self.assertIsNone(result['tailnet_url'])
        self.assertIn('HEAD', result['reason'])
        self.assertEqual(self.cli('preview', 'list')['shares'], [])
        self.assertEqual(self.mutations()[-1][-1], 'off')

    def test_sweep_expires_and_cleans_closed_ports(self):
        (self.config / 'machine.toml').write_text('[preview]\nmax_lifetime_hours = 1\n')
        result = self.preview('share')
        lifetime = datetime.fromisoformat(result['expires_at']) - datetime.fromisoformat(result['created_at'])
        self.assertEqual(lifetime, timedelta(hours=1))
        ledger = self.base / 'state' / 'agent-kit' / 'preview' / 'shares.json'
        entries = json.loads(ledger.read_text())
        entries[str(self.port)]['expires_at'] = datetime.now(timezone.utc).isoformat()
        ledger.write_text(json.dumps(entries))
        self.cli('board', 'check', 'stale')
        self.assertEqual(self.cli('preview', 'list')['shares'], [])
        self.preview('share')
        self.server.shutdown()
        self.server.server_close()
        self.assertEqual(self.cli('preview', 'list')['shares'], [])
        self.assertEqual([args[-1] for args in self.mutations()].count('off'), 2)

    def test_board_question_contains_links_and_answer_cleans_owned_share(self):
        self.cli('board', 'add', 'Preview work', '--deliverable', 'work')
        asked = self.cli('board', 'ask', 'work', 'Approve?', '--by', 'lead', '--preview-port', self.port)
        question = asked['question']
        self.assertIn(self.url, question['text'])
        self.assertIn(f'http://127.0.0.1:{self.port}', question['text'])
        identifier = question['id']
        self.cli('board', 'with-owner', 'work', identifier)
        self.assertIn('unsafe design URL', self.cli('board', 'waiting', 'work', '--reason', 'Review',
                      '--question', identifier, '--design-url', f'https://other.example.ts.net:{self.port}',
                      '--design-workspace', 'workspace-local', success=False))
        wait = self.cli('board', 'waiting', 'work', '--reason', 'Review', '--question', identifier,
                        '--design-url', self.url + '/mockup', '--design-workspace', 'workspace-local')
        self.assertEqual(wait['item']['owner_wait']['design_url'], self.url + '/mockup')
        self.preview('unshare')
        fallback = self.cli('board', 'show', 'work')['item']['owner_wait']['design_url']
        self.assertEqual(fallback, f'http://127.0.0.1:{self.port}/mockup')
        self.preview('share', '--deliverable', 'work', '--question', identifier)
        self.cli('board', 'answer', 'work', identifier, '--text', 'Approved', '--by', 'Owner')
        deadline = time.monotonic() + 8
        while [args[-1] for args in self.mutations()].count('off') < 2 and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(self.mutations()[-1][-1], 'off')
        self.cli('board', 'resolve', 'work', identifier, '--note', 'Applied')
        self.assertEqual(self.cli('preview', 'list')['shares'], [])
        self.assertEqual([args[-1] for args in self.mutations()].count('off'), 2)

    def test_board_question_explains_fallback(self):
        self.status_file.write_text(json.dumps(self.status | {'BackendState': 'Stopped'}))
        self.cli('board', 'add', 'Preview work', '--deliverable', 'work')
        asked = self.cli('board', 'ask', 'work', 'Approve?', '--by', 'lead', '--preview-port', self.port)
        self.assertIn('not running', asked['question']['text'])
        self.assertIn(f'http://127.0.0.1:{self.port}', asked['question']['text'])
        self.assertEqual(self.mutations(), [])

    def test_live_preview_is_view_only_when_remote_login_is_unavailable(self):
        helper = self.listen(type('Helper', (Page,), {'helper': True})).server_port
        self.server.RequestHandlerClass = type('LivePage', (Page,), {
            'script': f'<script src="http://localhost:{helper}/live.js?token=fixture"></script>',
        })
        result = self.preview('share')
        self.assertEqual(result['tailnet_url'], self.url)
        self.assertTrue(result['view_only'])
        self.assertIn('host-only', result['live_editing'])
        self.assertNotIn('fixture', json.dumps(result))

    def test_explicit_scope_and_deliverable_cleanup(self):
        self.cli('board', 'add', 'Preview work', '--deliverable', 'work')
        self.preview('share', '--deliverable', 'work')
        self.cli('board', 'done', 'work')
        self.assertEqual(self.cli('preview', 'list')['shares'], [])
        self.assertEqual(self.mutations()[-1][-1], 'off')

    def test_changed_serve_handler_and_funnel_are_preserved_on_unshare(self):
        for changed in ({'Handlers': {'/': {'Proxy': 'http://127.0.0.1:9999'}}}, None):
            with self.subTest(changed=changed):
                self.preview('share')
                data = json.loads(self.serve.read_text())
                authority = f'{HOST}:{self.port}'
                if changed:
                    data['Web'][authority] = changed
                else:
                    data['AllowFunnel'] = {authority: True}
                self.serve.write_text(json.dumps(data))
                self.preview('unshare')
                self.assertEqual(json.loads(self.serve.read_text()), data)
                self.assertEqual(self.cli('preview', 'list')['shares'], [])
                self.serve.write_text('{}')
        self.assertNotIn('off', [args[-1] for args in self.mutations()])

    def test_share_recovers_when_serve_commits_before_cli_failure(self):
        self.env['PREVIEW_FAIL_AFTER_SERVE'] = '1'
        result = self.preview('share')
        self.assertIsNone(result['tailnet_url'])
        self.assertIn('Serve change failed', result['reason'])
        self.assertEqual(self.cli('preview', 'list')['shares'], [])
        self.assertEqual(self.mutations()[-1][-1], 'off')

    def test_explicit_live_helper_port_is_listed_for_a_subpage(self):
        helper = self.listen(type('Helper', (Page,), {'helper': True})).server_port
        result = self.preview('share', '--helper-port', helper)
        self.assertTrue(result['view_only'])
        self.assertEqual(self.cli('preview', 'list')['shares'][0]['helper_port'], helper)

    def test_preview_state_rejects_an_existing_directory_in_git(self):
        self.env['XDG_STATE_HOME'] = str(self.repo / 'state')
        (self.repo / 'state' / 'agent-kit' / 'preview').mkdir(mode=0o700, parents=True)
        self.assertIn('outside Git', self.preview('share', success=False))
        self.assertEqual(self.mutations(), [])


class PreviewProbeTest(unittest.TestCase):
    def test_missing_tailscale(self):
        with patch.object(preview.shutil, 'which', return_value=None):
            self.assertIn('not installed', preview.detect().reason)

    def test_remote_login_prints_connect_and_standalone_commands(self):
        with patch.object(preview_live, 'remote_login', return_value=True), patch.object(
                preview_live.pwd, 'getpwuid', return_value=type('Account', (), {'pw_name': 'owner'})()):
            notes = preview_live.editing_notes(8401, 8400, HOST, ('100.64.0.1',), shared=True)
            manual = preview_live.editing_notes(8401, 8400, HOST, ('100.64.0.1',), shared=False)
        self.assertIn(f'agent-kit preview connect --host owner@{HOST} --port 8401', notes)
        self.assertIn('preview connect --script', notes)
        self.assertIn('localhost:8400:127.0.0.1:8400', manual)
        self.assertIn('localhost:8401:127.0.0.1:8401', manual)
        self.assertNotIn('preview connect', manual)
