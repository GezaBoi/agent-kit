"""Client-side preview forwarding with fake SSH and browser processes."""
from contextlib import closing
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import time
from test_isolation import IsolatedTestCase

CLI = Path(__file__).resolve().parents[1] / 'agent-kit'
HOST = 'owner@host.example.ts.net'
SSH = """
import json
import os
from pathlib import Path
import socket
import sys
import time

root = Path(os.environ['PREVIEW_TEST_HOME'])
args = sys.argv[1:]
with (root / 'calls').open('a') as log:
    print(json.dumps(args), file=log)
if '-N' not in args:
    print((root / 'shares').read_text())
    sys.exit(0)

sockets = []
for i, arg in enumerate(args):
    if arg == '-L':
        bind, port, target, dest = args[i + 1].split(':')
        assert (bind, target, port) == ('localhost', '127.0.0.1', dest)
        sock = socket.socket()
        sock.bind(('127.0.0.1', int(port)))
        sock.listen()
        sockets.append(sock)
while True:
    time.sleep(0.1)
"""


class ConnectTest(IsolatedTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.binary('ssh', SSH)
        self.binary('browser', """
import os
from pathlib import Path
import sys
(Path(os.environ['PREVIEW_TEST_HOME']) / 'browser-url').write_text(sys.argv[1])
""")
        self.env = {**os.environ, 'PATH': str(self.root) + os.pathsep + os.environ['PATH'],
                    'AGENT_KIT_PYTHON': sys.executable, 'XDG_STATE_HOME': str(self.root / 'state'),
                    'AGENT_KIT_CONFIG_HOME': str(self.root / 'config'), 'PREVIEW_TEST_HOME': str(self.root),
                    'BROWSER': str(self.root / 'browser') + ' %s'}

    def binary(self, name, script):
        path = self.root / name
        path.write_text(f'#!{sys.executable}\n' + script)
        path.chmod(0o700)

    def set_shares(self, *rows):
        shares = [{'port': port, 'helper_port': helper, 'tailnet_url': f'https://host.example.ts.net:{port}'}
                  for port, helper in rows]
        (self.root / 'shares').write_text(json.dumps({'shares': shares}))

    def test_standalone_forwards_every_port_and_stops_on_interrupt(self):
        source = subprocess.run([CLI, 'preview', 'connect', '--script'], env=self.env,
                                text=True, capture_output=True, check=True).stdout
        script = self.root / 'preview-connect.py'
        script.write_text(source)
        with closing(socket.socket()) as first, closing(socket.socket()) as second, closing(socket.socket()) as helper:
            for sock in first, second, helper:
                sock.bind(('127.0.0.1', 0))
            port, other, live = (sock.getsockname()[1] for sock in (first, second, helper))
        self.set_shares((port, live), (other, live))
        with subprocess.Popen([sys.executable, script, '--host', HOST, '--port', str(other), '--all'], env=self.env,
                              stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True) as process:
            try:
                browser = self.root / 'browser-url'
                deadline = time.monotonic() + 8
                while not browser.exists() and process.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue(browser.exists())
                self.assertEqual(browser.read_text(), f'http://localhost:{other}/')
                calls = [json.loads(line) for line in (self.root / 'calls').read_text().splitlines()]
                self.assertEqual(len(calls), 2)
                self.assertIn('preview list --json', calls[0][-1])
                self.assertEqual(calls[1].count('-L'), 3)
                for wanted in port, other, live:
                    self.assertIn(f'localhost:{wanted}:127.0.0.1:{wanted}', calls[1])
                self.assertNotIn('-R', calls[1])
                process.send_signal(signal.SIGINT)
                self.assertEqual(process.wait(timeout=5), 0)
                with closing(socket.socket()) as sock:
                    sock.bind(('127.0.0.1', other))
            finally:
                if process.poll() is None:
                    process.send_signal(signal.SIGINT)

    def test_in_use_port_is_reported_before_starting_tunnel(self):
        with closing(socket.socket()) as sock:
            sock.bind(('127.0.0.1', 0))
            sock.listen()
            port = sock.getsockname()[1]
            self.set_shares((port, None))
            result = subprocess.run([CLI, 'preview', 'connect', '--host', HOST], env=self.env,
                                    capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 2)
        self.assertIn(f'Local port {port} is already in use', result.stderr)
        self.assertEqual(len((self.root / 'calls').read_text().splitlines()), 1)

    def test_default_does_not_forward_or_check_unselected_ports(self):
        busy = socket.socket()
        self.addCleanup(busy.close)
        busy.bind(('127.0.0.1', 0))
        busy.listen()
        with closing(socket.socket()) as selected:
            selected.bind(('127.0.0.1', 0))
            port = selected.getsockname()[1]
        self.set_shares((busy.getsockname()[1], None), (port, None))
        with subprocess.Popen([CLI, 'preview', 'connect', '--host', HOST, '--port', str(port)],
                              env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                              text=True) as process:
            try:
                deadline = time.monotonic() + 8
                while not (self.root / 'browser-url').exists() and process.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue((self.root / 'browser-url').exists())
                calls = [json.loads(line) for line in (self.root / 'calls').read_text().splitlines()]
                self.assertEqual(calls[-1].count('-L'), 1)
                self.assertIn(f'localhost:{port}:127.0.0.1:{port}', calls[-1])
            finally:
                if process.poll() is None:
                    process.send_signal(signal.SIGINT)
