"""Public preview and board commands with isolated state and a fake Tailscale CLI."""
from contextlib import chdir, closing, redirect_stdout
from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection, IncompleteRead
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
from threading import Thread
import time
import unittest
from unittest.mock import patch

from tools import board, preview, preview_live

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
        if os.environ.get('PREVIEW_FOREIGN_ON_MUTATE'):
            data.setdefault('TCP', {})[port] = {'HTTPS': True}
            data.setdefault('Web', {})[authority] = {
                'Handlers': {'/': {'Proxy': 'http://127.0.0.1:9999'}}}
            config.write_text(json.dumps(data))
            sys.exit('Serve revision conflict')
        data.setdefault('TCP', {})[port] = {'HTTPS': True}
        data.setdefault('Web', {})[authority] = {'Handlers': {'/': {'Proxy': args[-1]}}}
    config.write_text(json.dumps(data))
    if args[-1] != 'off' and os.environ.get('PREVIEW_FAIL_AFTER_SERVE'):
        sys.exit(1)
else:
    sys.exit('unexpected tailscale arguments')
"""

FAKE_CURL = """
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import sys
from urllib.parse import urljoin, urlsplit

args = sys.argv[1:]
url = urlsplit(args[-1])
assert url.scheme == 'https' and url.hostname == 'host.example.ts.net' and '--location' not in args
method = 'HEAD' if '--head' in args else 'GET'
home = Path(os.environ['PREVIEW_TEST_HOME'])
with (home / 'curl-calls').open('a') as log:
    print(json.dumps([method, args[-1]]), file=log)
if method == 'HEAD' and os.environ.get('PREVIEW_HEAD_EXIT'):
    sys.exit(int(os.environ['PREVIEW_HEAD_EXIT']))
data = json.loads((home / 'serve.json').read_text())
proxy = urlsplit(data['Web'][url.netloc]['Handlers']['/']['Proxy'])
headers = {'Host': url.netloc}
for index, arg in enumerate(args):
    if arg == '--header':
        name, _, value = args[index + 1].partition(':')
        headers[name] = value.strip()
connection = HTTPConnection(proxy.hostname, proxy.port, timeout=4)
connection.request(method, (url.path or '/') + ('?' + url.query if url.query else ''), headers=headers)
response = connection.getresponse()
Path(args[args.index('--output') + 1]).write_bytes(response.read())
location = response.getheader('Location')
print(response.status, urljoin(args[-1], location) if location else '',
      response.getheader('Content-Type', ''), sep='\\n', end='')
connection.close()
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

    def do_HEAD(self):
        self.send_response(200)
        self.send_header('Content-Type', 'text/html')
        self.end_headers()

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
        self.binary('curl', FAKE_CURL)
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

    def listen(self, handler, port=0):
        server = ThreadingHTTPServer(('127.0.0.1', port), handler)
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
        self.assertNotEqual(result['proxy_port'], self.port)
        self.assertEqual([args[-1] for args in self.mutations()],
                         [f"http://127.0.0.1:{result['proxy_port']}", 'off'])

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

    def test_invalid_board_extension_cannot_register_a_question_preview(self):
        created = self.cli('board', 'add', 'Preview work', '--deliverable', 'work')
        state = self.base / 'state' / 'agent-kit'
        board_path = state / 'board' / (created['item']['repository_key'] + '.json')
        saved = json.loads(board_path.read_text())
        saved['ext'] = {'x-alpha': [{'api_key': 'placeholder'}]}
        before = json.dumps(saved)
        board_path.write_text(before)

        rejected = self.cli('board', 'ask', 'work', 'Approve?', '--by', 'lead',
                            '--preview-port', self.port, success=False)

        self.assertIn('Board ext', rejected)
        self.assertEqual(self.mutations(), [])
        self.assertEqual(json.loads(self.serve.read_text()), {})
        ledger = state / 'preview' / 'shares.json'
        if ledger.exists():
            self.assertEqual(json.loads(ledger.read_text()), {})
        self.assertEqual(board_path.read_text(), before)

    def test_board_question_contains_links_and_answer_cleans_owned_share(self):
        class Mockup(Page):
            def do_GET(self):
                if self.path == '/mockup':
                    self.path = '/'
                super().do_GET()

        self.server.RequestHandlerClass = Mockup
        self.cli('board', 'add', 'Preview work', '--deliverable', 'work')
        asked = self.cli('board', 'ask', 'work', 'Approve?', '--by', 'lead', '--preview-port', self.port)
        question = asked['question']
        origin = {'host': question['origin_host'], 'repository': asked['item']['repository_key']}
        self.assertEqual(question['preview']['origin'], origin)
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
        self.assertEqual(wait['item']['questions'][0]['preview']['origin'], origin)
        config = json.loads(self.serve.read_text())
        self.serve.write_text(json.dumps({**config, 'AllowFunnel': {f'{HOST}:{self.port}': True}}))
        projected = self.cli('board', 'show', 'work')['item']['owner_wait']
        self.assertEqual(projected['design_url'], f'http://127.0.0.1:{self.port}/mockup')
        self.assertIn('conflict', projected['design_preview_status'])
        self.serve.write_text(json.dumps(config))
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

    def test_old_question_cannot_offer_a_tunnel_to_reused_ports(self):
        helper_server = self.listen(type('Helper', (Page,), {'helper': True}))
        helper = helper_server.server_port
        live_page = type('LivePage', (Page,), {
            'script': f'<script src="http://localhost:{helper}/live.js?token=fixture"></script>',
        })
        self.server.RequestHandlerClass = live_page

        def shown_question(deliverable):
            output = StringIO()
            with chdir(self.repo), patch.dict(os.environ, self.env), redirect_stdout(output), patch.object(
                    preview_live, 'remote_login', return_value=True), patch.object(
                    preview_live.pwd, 'getpwuid', return_value=type('Account', (), {'pw_name': 'owner'})()):
                self.assertEqual(board.main(['show', deliverable, '--json']), 0)
            return json.loads(output.getvalue())['item']['questions'][0]['text']

        self.cli('board', 'add', 'First preview', '--deliverable', 'first')
        self.cli('board', 'ask', 'first', 'Approve first?', '--by', 'lead', '--preview-port', self.port)
        self.assertIn('Manual SSH tunnel', shown_question('first'))
        saved = self.saved_board()
        data = json.loads(saved.read_text())
        data['items']['first']['questions'][0]['preview']['helper_port'] = helper
        saved.write_text(json.dumps(data))
        self.preview('unshare')
        self.server.shutdown()
        self.server.server_close()
        self.listen(live_page, self.port)
        self.cli('board', 'add', 'Second preview', '--deliverable', 'second')
        self.cli('board', 'ask', 'second', 'Approve second?', '--by', 'lead', '--preview-port', self.port)
        self.assertIn('Manual SSH tunnel', shown_question('second'))
        old_question = shown_question('first')
        self.assertIn(f'Local preview: http://127.0.0.1:{self.port}', old_question)
        self.assertNotIn('Manual SSH tunnel', old_question)
        self.assertNotIn('preview connect', old_question)
        helper_server.RequestHandlerClass = Page
        self.assertNotIn('Manual SSH tunnel', shown_question('second'))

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
                rows = self.cli('preview', 'list')['shares']
                if changed:
                    self.assertEqual(rows, [])
                else:
                    self.assertIn('conflict', rows[0]['reason'])
                    self.assertIsNone(rows[0]['tailnet_url'])
                self.serve.write_text('{}')
        self.assertEqual(self.cli('preview', 'list')['shares'], [])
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

    def test_proxy_is_read_only_and_removes_live_script(self):
        self.server.RequestHandlerClass = type('LivePage', (Page,), {
            'script': '<script async src="http://localhost:8400/live.js?token=fixture"></script><p>Preview</p>',
        })
        result = self.preview('share')
        proxy_port = result['proxy_port']
        self.assertNotEqual(proxy_port, self.port)
        connection = HTTPConnection('127.0.0.1', proxy_port, timeout=2)
        try:
            connection.request('GET', '/')
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            body = response.read()
            self.assertIn(b'<p>Preview</p>', body)
            self.assertNotIn(b'fixture', body)
            for verb, headers in (('POST', {}), ('GET', {'Upgrade': 'websocket', 'Connection': 'Upgrade'})):
                connection.request(verb, '/', headers=headers)
                response = connection.getresponse()
                self.assertEqual(response.status, 405)
                response.read()
        finally:
            connection.close()
        self.preview('unshare')

    def test_extra_ingress_blocks_forwarding_and_board_link(self):
        self.cli('board', 'add', 'Preview work', '--deliverable', 'work')
        question = self.cli('board', 'ask', 'work', 'Approve?', '--by', 'lead',
                            '--preview-port', self.port)['question']['id']
        saved = self.saved_board()
        self.assertEqual(json.loads(saved.read_text())['items']['work']['questions'][0]['text'], 'Approve?')
        config = json.loads(self.serve.read_text())
        proxy = config['Web'][f'{HOST}:{self.port}']['Handlers']['/']['Proxy']
        proxy_port = int(proxy.rsplit(':', 1)[1])
        other_port = str(self.port - 1)
        other_host = f'{HOST}:{other_port}'
        extra_web = {'TCP': {**config['TCP'], other_port: {'HTTPS': True}},
                     'Web': {**config['Web'], other_host: {'Handlers': {'/preview': {'Proxy': proxy}}}}}
        scenarios = {
            'second web route': extra_web,
            'Funnel on a different route to the proxy': {**extra_web, 'AllowFunnel': {other_host: True}},
            'Funnel on the kit route': {**config, 'AllowFunnel': {f'{HOST}:{self.port}': True}},
            'foreground TCP forwarding': {**config, 'Foreground': {'session': {
                'TCP': {other_port: {'TCPForward': f'localhost:{proxy_port}'}}}}},
            'service web forwarding': {**config, 'Services': {'svc:preview': {
                'TCP': {other_port: {'HTTPS': True}},
                'Web': {other_host: {'Handlers': {'/': {'Proxy': str(proxy_port)}}}}}}},
        }
        self.serve.write_text(json.dumps(extra_web))
        listed = self.cli('board', 'list')['items'][0]['questions'][0]['text']
        self.assertNotIn(self.url, listed)
        self.assertIn(f'Local preview: http://127.0.0.1:{self.port}', listed)
        self.serve.write_text(json.dumps(config))
        self.cli('board', 'with-owner', 'work', question)
        self.cli('board', 'waiting', 'work', '--reason', 'Review', '--question', question,
                 '--design-url', self.url, '--design-workspace', 'workspace-local')
        try:
            for name, changed in scenarios.items():
                with self.subTest(name=name):
                    self.serve.write_text(json.dumps(changed))
                    with closing(HTTPConnection('127.0.0.1', proxy_port, timeout=3)) as connection:
                        connection.request('GET', '/')
                        self.assertEqual(connection.getresponse().status, 503)
                    item = self.cli('board', 'show', 'work')['item']
                    self.assertNotIn(self.url, item['questions'][0]['text'])
                    self.assertIn('conflict', item['questions'][0]['text'])
                    wait = item['owner_wait']
                    self.assertEqual(wait['design_url'], f'http://127.0.0.1:{self.port}')
                    self.assertIn('conflict', wait['design_preview_status'])
        finally:
            self.serve.write_text(json.dumps(config))
        self.assertEqual(self.cli('board', 'show', 'work')['item']['owner_wait']['design_url'], self.url)
        (self.config / 'machine.toml').write_text('[preview]\ntailnet = "off"\n')
        item = self.cli('board', 'show', 'work')['item']
        self.assertNotIn(self.url, item['questions'][0]['text'])
        self.assertIn('preview.tailnet is off', item['questions'][0]['text'])

    def saved_board(self):
        return next((self.base / 'state' / 'agent-kit' / 'board').glob('*.json'))

    def test_existing_question_appendix_is_replaced_on_read_and_write(self):
        self.cli('board', 'add', 'Preview work', '--deliverable', 'work')
        self.cli('board', 'ask', 'work', 'Approve?', '--by', 'lead')
        saved = self.saved_board()
        data = json.loads(saved.read_text())
        data['items']['work']['questions'][0]['text'] += (
            f'\n\nTailnet preview (view only): {self.url}\nLocal preview: http://127.0.0.1:{self.port}')
        saved.write_text(json.dumps(data))
        displayed = self.cli('board', 'show', 'work')['item']['questions'][0]['text']
        self.assertNotIn(self.url, displayed)
        self.assertIn(f'Local preview: http://127.0.0.1:{self.port}', displayed)
        self.cli('board', 'with-owner', 'work', 'q-1')
        self.assertEqual(json.loads(saved.read_text())['items']['work']['questions'][0]['text'], 'Approve?')

    def test_board_verifies_attached_path_assets_and_query(self):
        class Mockup(Page):
            def do_GET(self):
                if self.path == '/mockup?variant=good':
                    self.send_response(200)
                    self.send_header('Content-Type', 'text/html')
                    self.end_headers()
                    self.wfile.write(b'<script src="/chunk.js"></script>')
                elif self.path == '/chunk.js':
                    self.send_response(200)
                    self.send_header('Content-Type', 'text/javascript; charset=utf-8')
                    self.end_headers()
                else:
                    super().do_GET()

        self.server.RequestHandlerClass = Mockup
        self.cli('board', 'add', 'Preview work', '--deliverable', 'work')
        self.cli('board', 'ask', 'work', 'Approve?', '--by', 'lead', '--preview-port', self.port)
        self.cli('board', 'with-owner', 'work', 'q-1')
        waiting = ('board', 'waiting', 'work', '--reason', 'Review', '--question', 'q-1',
                   '--design-workspace', 'workspace-local', '--design-url')
        broken = self.url + '/mockup?variant=invalid'
        self.assertIn('page returned HTTP 404', self.cli(*waiting, broken, success=False))
        attached = self.url + '/mockup?variant=good#section'
        result = self.cli(*waiting, attached)['item']
        self.assertEqual(result['owner_wait']['design_url'], attached)
        self.assertIn(attached, result['questions'][0]['text'])
        calls = [json.loads(line) for line in (self.base / 'curl-calls').read_text().splitlines()]
        self.assertEqual(calls[-3:], [['HEAD', attached.split('#')[0]], ['GET', attached.split('#')[0]],
                                      ['GET', self.url + '/chunk.js']])
        saved = self.saved_board()
        data = json.loads(saved.read_text())
        data['items']['work']['owner_wait']['design_url'] = broken
        saved.write_text(json.dumps(data))
        projected = self.cli('board', 'show', 'work')['item']
        self.assertEqual(projected['owner_wait']['design_url'], f'http://127.0.0.1:{self.port}/mockup?variant=invalid')
        self.assertNotIn(self.url, projected['questions'][0]['text'])

    def test_switching_policy_off_stops_existing_proxy_and_removes_route(self):
        result = self.preview('share')
        self.assertEqual(result['tailnet_url'], self.url)
        try:
            (self.config / 'machine.toml').write_text('[preview]\ntailnet = "off"\n')
            self.assert_proxy_dead(result['proxy_port'])
            deadline = time.monotonic() + 8
            while self.mutations()[-1][-1] != 'off' and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertEqual(self.mutations()[-1][-1], 'off')
            self.assertEqual(self.cli('preview', 'list')['shares'], [])
        finally:
            self.preview('unshare')

    def test_proxy_allows_only_same_origin_relative_locations(self):
        class Redirect(Page):
            locations = ()

            def do_GET(self):
                if self.path != '/redirect':
                    return super().do_GET()
                self.send_response(302)
                for location in self.locations:
                    self.send_header('Location', location)
                self.end_headers()

            do_HEAD = do_GET

        self.server.RequestHandlerClass = Redirect
        result = self.preview('share')
        try:
            for location in ('/preview?mode=light#section', '../preview', '?mode=light', '#section'):
                with self.subTest(location=location):
                    Redirect.locations = (location,)
                    with closing(HTTPConnection('127.0.0.1', result['proxy_port'], timeout=3)) as connection:
                        connection.request('GET', '/redirect')
                        response = connection.getresponse()
                        self.assertEqual(response.status, 302)
                        self.assertEqual(response.getheader('Location'), location)
            for locations in ((self.url + '/preview',), ('//other.example.ts.net/preview',),
                              ('/\\other.example.ts.net/preview',), ('/\t/other.example.ts.net',),
                              ('http://localhost:8400/live.js?token=fixture',), ('/preview', '/another')):
                with self.subTest(locations=locations):
                    Redirect.locations = locations
                    with closing(HTTPConnection('127.0.0.1', result['proxy_port'], timeout=3)) as connection:
                        connection.request('HEAD', '/redirect')
                        response = connection.getresponse()
                        self.assertEqual(response.status, 502)
                        self.assertIsNone(response.getheader('Location'))
        finally:
            self.preview('unshare')

    def test_https_asset_failure_keeps_preview_off_the_board(self):
        class DevServer(Page):
            asset = ''
            reject_shared = True

            def do_GET(self):
                if self.path.split('?')[0] != self.asset:
                    return super().do_GET()
                if self.asset.startswith('/_next/'):
                    shared_origin = self.headers.get('Origin', '').startswith('https://' + HOST + ':')
                else:
                    shared_origin = self.headers.get('Host', '').startswith(HOST + ':')
                self.send_response(403 if self.reject_shared and shared_origin else 200)
                self.send_header('Content-Type', 'application/javascript')
                self.end_headers()

        self.server.RequestHandlerClass = DevServer
        self.cli('board', 'add', 'Preview work', '--deliverable', 'work')
        for asset, hint in (('/_next/static/chunk.js', 'allowedDevOrigins'), ('/@vite/client', 'server.allowedHosts')):
            with self.subTest(asset=asset):
                DevServer.asset = asset
                DevServer.script = f'<script type="module" src="{asset}?key=fixture-secret"></script>'
                with closing(HTTPConnection('127.0.0.1', self.port, timeout=3)) as connection:
                    connection.request('GET', asset)
                    self.assertEqual(connection.getresponse().status, 200)
                question = self.cli('board', 'ask', 'work', 'Approve?', '--by', 'lead',
                                    '--preview-port', self.port)['question']
                self.assertIn(f'{asset} returned HTTP 403', question['text'])
                self.assertIn(hint, question['text'])
                self.assertNotIn('fixture-secret', question['text'])
                self.assertNotIn(self.url, question['text'])
                self.assertEqual(self.cli('preview', 'list')['shares'], [])
                self.assertEqual(self.mutations()[-1][-1], 'off')
        DevServer.reject_shared = False
        self.assertEqual(self.preview('share')['tailnet_url'], self.url)

    def test_html_app_shell_cannot_pass_as_a_javascript_asset(self):
        class Shell(Page):
            script = '<script src="/_next/static/chunk.js"></script>'

            def do_GET(self):
                if self.path == '/_next/static/chunk.js':
                    self.send_response(200)
                    self.send_header('Content-Type', 'text/html; charset=utf-8')
                    self.end_headers()
                    self.wfile.write(b'<html>Application shell</html>')
                else:
                    super().do_GET()

        self.server.RequestHandlerClass = Shell
        result = self.preview('share')
        self.assertIsNone(result['tailnet_url'])
        self.assertIn('/_next/static/chunk.js', result['reason'])
        self.assertIn('text/html', result['reason'])
        self.assertIn('allowedDevOrigins', result['reason'])
        self.assertEqual(self.cli('preview', 'list')['shares'], [])

    def test_https_asset_sample_is_bounded_and_same_origin(self):
        assets = [f'/chunk-{index}.js' for index in range(6)]

        class AssetPage(Page):
            script = ('<script src="https://cdn.example.test/no.js"></script>'
                      '<link rel="stylesheet" href="/styles.css">'
                      + ''.join(f'<script src="{asset}"></script>' for asset in assets))

            def do_GET(self):
                if self.path in assets or self.path == '/styles.css':
                    self.send_response(200)
                    self.send_header('Content-Type', 'text/css' if self.path.endswith('.css') else 'text/javascript')
                    self.end_headers()
                    return
                super().do_GET()

        self.server.RequestHandlerClass = AssetPage
        self.assertEqual(self.preview('share')['tailnet_url'], self.url)
        calls = [json.loads(line) for line in (self.base / 'curl-calls').read_text().splitlines()]
        self.assertEqual(calls, [['HEAD', self.url + '/'], ['GET', self.url + '/'],
                                *[['GET', self.url + path] for path in ['/styles.css', *assets[:4]]]])

    def test_same_url_is_checked_as_both_script_and_stylesheet(self):
        class AssetPage(Page):
            script = ('<script src="/bundle"></script><script src="/bundle"></script>'
                      '<link rel="stylesheet" href="/bundle">')

            def do_GET(self):
                if self.path != '/bundle':
                    return super().do_GET()
                self.send_response(200)
                self.send_header('Content-Type', 'text/javascript')
                self.end_headers()

        self.server.RequestHandlerClass = AssetPage
        result = self.preview('share')
        self.assertIsNone(result['tailnet_url'])
        self.assertIn('instead of a style asset', result['reason'])
        calls = [json.loads(line) for line in (self.base / 'curl-calls').read_text().splitlines()]
        self.assertEqual(calls.count(['GET', self.url + '/bundle']), 2)

    def test_head_only_lease_cannot_be_handed_over_as_verified(self):
        self.cli('board', 'add', 'Preview work', '--deliverable', 'work')
        question = self.cli('board', 'ask', 'work', 'Approve?', '--by', 'lead',
                            '--preview-port', self.port)['question']['id']
        self.cli('board', 'with-owner', 'work', question)
        self.cli('board', 'waiting', 'work', '--reason', 'Review', '--question', question,
                 '--design-url', self.url, '--design-workspace', 'workspace-local')
        ledger = self.base / 'state' / 'agent-kit' / 'preview' / 'shares.json'
        entries = json.loads(ledger.read_text())
        entries[str(self.port)].pop('verification', None)
        ledger.write_text(json.dumps(entries))
        wait = self.cli('board', 'show', 'work')['item']['owner_wait']
        self.assertEqual(wait['design_url'], f'http://127.0.0.1:{self.port}')
        self.assertEqual(self.cli('preview', 'list')['shares'], [])
        self.assertEqual(self.mutations()[-1][-1], 'off')

    def test_reserved_and_unknown_helper_ports_are_refused(self):
        self.assertIn('helper', self.cli('preview', 'share', '--port', 8400, success=False))
        self.assertIn('helper', self.preview('share', '--helper-port', self.port, success=False))
        class Unknown(Page):
            def do_GET(self):
                self.close_connection = True
        self.server.RequestHandlerClass = Unknown
        result = self.preview('share')
        self.assertIsNone(result['tailnet_url'])
        self.assertIn('helper', result['reason'])
        self.assertEqual(self.mutations(), [])


    def test_external_revision_conflict_preserves_foreign_route(self):
        self.env['PREVIEW_FOREIGN_ON_MUTATE'] = '1'
        result = self.preview('share')
        self.assertIsNone(result['tailnet_url'])
        self.assertIn('revision conflict', result['reason'])
        self.assertEqual(json.loads(self.serve.read_text())['Web'][f'{HOST}:{self.port}']['Handlers']['/']['Proxy'],
                         'http://127.0.0.1:9999')
        self.assertNotIn('off', [args[-1] for args in self.mutations()])
        self.assertEqual(self.cli('preview', 'list')['shares'], [])

    def test_mixed_handlers_retain_lease_until_safe_cleanup(self):
        result = self.preview('share')
        self.assertIsNotNone(result['tailnet_url'])
        config = json.loads(self.serve.read_text())
        authority = f'{HOST}:{self.port}'
        handlers = config['Web'][authority]['Handlers']
        handlers['/foreign'] = {'Proxy': 'http://127.0.0.1:9999'}
        self.serve.write_text(json.dumps(config))
        result = self.preview('unshare')
        self.assertIn('conflict', result['reason'])
        self.assertEqual(json.loads(self.serve.read_text()), config)
        self.assertIn('conflict', self.cli('preview', 'list')['shares'][0]['reason'])
        del handlers['/foreign']
        self.serve.write_text(json.dumps(config))
        self.preview('unshare')
        self.assertEqual(self.cli('preview', 'list')['shares'], [])
        self.assertEqual([args[-1] for args in self.mutations()].count('off'), 1)

    def assert_proxy_dead(self, port):
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            conn = HTTPConnection('127.0.0.1', port, timeout=0.25)
            try:
                conn.request('GET', '/')
                response = conn.getresponse()
                self.assertNotIn(b'replacement', response.read())
                self.assertGreaterEqual(response.status, 400)
            except IncompleteRead as exc:
                self.assertNotIn(b'replacement', exc.partial)
            except OSError:
                return
            finally:
                conn.close()
            time.sleep(0.05)
        self.fail('expired lease worker is still serving requests')

    def test_expiry_stops_proxy_without_a_sweep_and_reserves_its_port(self):
        result = self.preview('share')
        ledger = self.base / 'state' / 'agent-kit' / 'preview' / 'shares.json'
        entries = json.loads(ledger.read_text())
        entries[str(self.port)]['expires_at'] = datetime.now(timezone.utc).isoformat()
        temp = ledger.with_suffix('.tmp')
        temp.write_text(json.dumps(entries))
        temp.chmod(0o600)
        temp.replace(ledger)
        self.assert_proxy_dead(result['proxy_port'])
        self.assertNotIn('off', [args[-1] for args in self.mutations()])
        with socket.socket() as sock, self.assertRaises(OSError):
            sock.bind(('127.0.0.1', result['proxy_port']))
        self.preview('unshare')

    def test_replacement_listener_is_never_forwarded(self):
        result = self.preview('share')
        self.server.shutdown()
        self.server.server_close()
        (self.repo / 'index.html').write_text('replacement')
        with subprocess.Popen([sys.executable, '-m', 'http.server', str(self.port),
                               '--bind', '127.0.0.1'], cwd=self.repo, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL) as replacement:
            try:
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    try:
                        with socket.create_connection(('127.0.0.1', self.port), timeout=0.1):
                            break
                    except OSError:
                        time.sleep(0.03)
                else:
                    self.fail('could not start replacement listener')
                self.assert_proxy_dead(result['proxy_port'])
            finally:
                replacement.terminate()
        self.preview('unshare')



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
