"""Drive bound relay sessions through the public runner and a loopback server."""
from contextlib import contextmanager
import fcntl
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import select
import subprocess
import tempfile
from threading import Thread
import unittest

CLI = Path(__file__).resolve().parents[1] / 'agent-kit'
SOURCE = '11111111-1111-4111-8111-111111111111'
PERSON = 'fixture-owner'


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


class RelayTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='board-relay-')
        self.addCleanup(temp.cleanup)
        base = Path(temp.name).resolve()
        self.repo = base / 'repo'
        self.repo.mkdir()
        subprocess.run(['git', 'init', '-q'], cwd=self.repo, check=True)
        (self.repo / 'agent-kit.toml').write_text('[orchestrator]\nowner = "Fixture owner"\n')
        self.env = {**os.environ, 'XDG_STATE_HOME': str(base / 'state'), 'AGENT_KIT_CONFIG_HOME': str(base / 'config'),
                    'AGENT_KIT_BOARD_REMINDER_AUTOSTART': '0', 'PASEO_HOME': str(base / 'paseo'), 'PASEO_AGENT_ID': ''}
        self.board('add', 'Fixture', '--deliverable', 'work')
        self.key = self.board('list')['repository_key']
        self.state = base / 'state' / 'agent-kit' / 'board' / (self.key + '.json')
        self.links = self.state.parent.parent / 'board-server'
        self.links.mkdir(mode=0o700)
        self.binding_path = self.links / self.state.name
        self.offered = {}
        self.authorized = True
        self.after_authorization = lambda: None
        owner = self

        class Endpoint(BaseHTTPRequestHandler):
            def log_message(self, _format, *_args):
                pass

            def do_POST(self):
                assert self.path.endswith('/authorize')
                self.rfile.read(int(self.headers['content-length']))
                event = {key: value for key, value in owner.offered.items() if key not in ('status', 'binding')}
                permit = {'authorized': True, 'event': event, 'binding': owner.offered['binding']} \
                    if owner.authorized else {'authorized': False}
                owner.after_authorization()
                data = json.dumps(permit).encode()
                self.send_response(200)
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        mirror = ThreadingHTTPServer(('127.0.0.1', 0), Endpoint)
        worker = Thread(target=mirror.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(mirror.server_close)
        self.addCleanup(worker.join, 5)
        self.addCleanup(mirror.shutdown)
        origin = f'http://127.0.0.1:{mirror.server_port}'
        secret = 'akm_' + 'e' * 43
        account = hashlib.sha256(json.dumps([origin, 'fixture-org'], separators=(',', ':')).encode()
                                 + b'\0' + secret.encode()).hexdigest()
        self.binding = {
            'origin': origin, 'org': 'fixture-org', 'project': 'fixture-project', 'source': SOURCE,
            'machine': 'Fixture machine', 'account': account, 'storage': 'file', 'revision': 1,
            'test_loopback': True, 'routing_version': 2, 'receipt_version': 1,
            'generation': 'a' * 32, 'server_person': PERSON, 'mockups': 'off',
        }
        token = self.links / (account + '.secret')
        token.write_text(secret)
        token.chmod(0o600)
        self.save_link()

    def save_link(self):
        self.binding_path.write_text(json.dumps(self.binding))
        self.binding_path.chmod(0o600)

    def board(self, *args, data=None, actor=''):
        result = subprocess.run([CLI, 'board', *args, '--json'], cwd=self.repo,
                                env={**self.env, 'PASEO_AGENT_ID': actor}, input=json.dumps(data) if data else None,
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def offer(self, *, assets=()):
        question = self.board('ask', 'work', 'Proceed with the fixture?', '--by', 'fixture-asker', '--id', 'decision',
                              '--to', PERSON, '--requester', PERSON, '--choice', 'Proceed')['question']
        self.board('with-owner', 'work', 'decision')
        parts = [question.get(key) for key in ('id', 'global_id', 'asked_by', 'asked_at', 'text', 'choices', 'free_text_allowed')]
        parts.extend([[], 'decision', PERSON, PERSON, 'source_holder'])
        version = digest(parts)
        display = digest([version, None, None, None, sorted(assets), False, None])
        event = {
            'org': 'fixture-org', 'project': 'fixture-project', 'source': SOURCE, 'sequence': 1,
            'reference': '1' * 32, 'deliverable': 'work', 'question': 'decision', 'questionVersion': version,
            'displayVersion': display, 'actor': PERSON, 'text': 'Proceed', 'note': None, 'other': False,
            'routingVersion': 2, 'intent': 'decision', 'authorityPerson': PERSON, 'authorityKind': 'source_holder',
            'sourcePerson': PERSON, 'consentRevision': 0, 'retryOf': None,
        }
        self.offered = {**event, 'binding': digest(event), 'status': 'pending'}
        self.revision = self.board('show', 'work')['item']['updated_at']

    @contextmanager
    def session(self, durable, *, plan=True):
        generation = digest([self.binding['generation'], self.binding['account']])
        proc = subprocess.Popen([CLI, 'board', 'server', 'internal', 'delivery-session',
                                 '--source', SOURCE, '--generation', generation,
                                 '--reference', self.offered['reference'], '--sequence', str(self.offered['sequence'])],
                                cwd=self.repo, env=self.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True)
        try:
            self.frame(proc, {
                'event': self.offered, 'durable': durable, 'daemon': 'fixture-daemon', 'revision': self.revision,
                'plan': {'kind': 'primary', 'agentId': 'fixture-asker', 'workspaceId': 'fixture-workspace',
                         'title': 'Asker', 'message': 'Proceed with this Decision.'} if plan else None,
            })
            yield proc
            proc.stdin.close()
            code = proc.wait(timeout=15)
            self.assertEqual(code, 0, proc.stderr.read())
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                stream.close()

    def frame(self, proc, value=None):
        if value is not None:
            proc.stdin.write(json.dumps(value) + '\n')
            proc.stdin.flush()
            return None
        self.assertTrue(select.select([proc.stdout], [], [], 15)[0], 'relay did not reach its next checkpoint')
        frame = proc.stdout.readline()
        self.assertTrue(frame, proc.stderr.read() if not frame else '')
        return json.loads(frame)

    def saved(self):
        state = json.loads(self.state.read_text())
        return state['items']['work'], next(iter(state['_relay_receipts'].values()))

    def test_bound_sessions_serialize_and_persist_the_winning_attempt(self):
        self.offer()
        with self.session(True) as first:
            reservation = self.frame(first)
            self.assertTrue(reservation['reserved'])
            lease = digest([self.key, SOURCE, self.offered['reference']])
            with (self.links / (lease + '.sender.lock')).open() as check:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(check, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.session(True, plan=False) as second:
                self.frame(first, {'attempt': reservation['attempt'], 'outcome': 'accepted'})
                self.assertEqual(self.frame(first), {'terminal': True})
                self.assertEqual(first.wait(timeout=15), 0)
                self.assertEqual(self.frame(second), {'reserved': False})
        item, proof = self.saved()
        self.assertEqual(item['delivery_receipts'][0]['recipients'][0]['status'], 'accepted')
        self.assertEqual(proof['claim']['outcome'], 'accepted')
        self.assertEqual(item['questions'][0]['answer']['source']['message_ref'], reservation['messageId'])

    def test_durable_disconnect_replays_the_same_id_and_payload(self):
        self.offer()
        with self.session(True) as proc:
            first = self.frame(proc)
            self.assertTrue(first['reserved'])
        with self.session(True, plan=False) as proc:
            replay = self.frame(proc)
            self.assertEqual(replay, {**first, 'replay': True})
            self.frame(proc, {'attempt': replay['attempt'], 'outcome': 'unconfirmed'})
            self.assertEqual(self.frame(proc), {'terminal': False})
        with self.session(True, plan=False) as proc:
            self.assertEqual(self.frame(proc), replay)
            self.frame(proc, {'attempt': replay['attempt'], 'outcome': 'accepted'})
            self.assertEqual(self.frame(proc), {'terminal': True})
        self.assertEqual(self.saved()[1]['claim']['outcome'], 'accepted')

    def test_legacy_disconnect_and_daemon_downgrade_preserve_uncertainty(self):
        # Both sessions below lack a way to prove deduplication after disconnect.
        for mode in ('legacy', 'downgrade'):
            with self.subTest(mode=mode):
                previous = self.state.read_bytes()
                self.offer()
                with self.session(mode == 'downgrade') as proc:
                    self.assertTrue(self.frame(proc)['reserved'])
                with self.session(False, plan=False) as proc:
                    self.assertEqual(self.frame(proc), {'reserved': False})
                self.assertEqual(self.saved()[1]['claim']['outcome'], 'unconfirmed')
                self.state.write_bytes(previous)

    def test_withdrawal_after_reservation_still_records_acceptance(self):
        self.offer()
        with self.session(True) as proc:
            first = self.frame(proc)
            self.assertTrue(first['reserved'])
            self.authorized = False
            self.frame(proc, {'attempt': first['attempt'], 'outcome': 'accepted'})
            self.assertEqual(self.frame(proc), {'terminal': True})
        with self.session(True, plan=False) as proc:
            self.assertEqual(self.frame(proc), {'reserved': False})
        self.assertEqual(self.saved()[1]['claim']['outcome'], 'accepted')

    def test_replaced_attachment_denies_the_initial_reservation(self):
        self.board('link', 'work', '--design', 'fixture')
        design = self.repo / 'design' / 'fixture'
        design.mkdir(parents=True)
        manifest = b'{"mockups":{"decision":["image.png"]}}'
        (design / 'design.json').write_bytes(manifest)
        image = design / 'image.png'
        image.write_bytes(b'original image bytes')
        published = 'f' * 64
        original = hashlib.sha256(image.read_bytes()).hexdigest()
        manifest_hash = hashlib.sha256(manifest).hexdigest()
        self.binding.update(mockups='static', mockup_refs=[{
            'deliverable': 'work', 'question': 'decision', 'hash': published,
            'manifest_hash': manifest_hash, 'input_hash': original,
        }])
        self.save_link()
        self.offer(assets=[f'{published}:{original}:{manifest_hash}'])

        def replace():
            replacement = image.with_name('replacement.png')
            replacement.write_bytes(b'replacement bytes')
            replacement.replace(image)

        self.after_authorization = replace
        with self.session(True) as proc:
            self.assertEqual(self.frame(proc), {'reserved': False})
        item, proof = self.saved()
        self.assertIsNone(item['questions'][0]['answer'])
        self.assertEqual(proof['claim']['outcome'], 'not_sent')
