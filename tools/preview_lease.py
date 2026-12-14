"""Loopback HTTP worker for one preview lease."""
from contextlib import closing, suppress
from datetime import datetime
from html.parser import HTMLParser
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
from urllib.parse import unquote, urlsplit
from uuid import uuid4

from . import board_store as store, machine, preview_live

MAX_RESPONSE = 32 * 1024 * 1024
RESPONSE_HEADERS = {'content-type', 'content-language', 'content-disposition', 'location'}
PROBE_PREFIX = '/_agent-kit-preview/'
VERIFY_HEADER = 'X-Agent-Kit-Preview-Verify'
ORIGIN_HEADERS = ('Origin', 'Referer', 'Sec-Fetch-Site', 'Sec-Fetch-Mode', 'Sec-Fetch-Dest')


def listener(port):
    """Require one accountable server process for the listening port."""
    try:
        pids = subprocess.run(
            ['lsof', '-nP', '-a', '-t', f'-iTCP:{port}', '-sTCP:LISTEN'],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=1, check=True,
        ).stdout.split()
        if len(set(pids)) != 1 or not pids[0].isdigit():
            return None
        started = subprocess.run(['ps', '-p', pids[0], '-o', 'lstart='], env={**os.environ, 'LC_ALL': 'C'},
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                                 timeout=1, check=True).stdout.strip()
        return [int(pids[0]), started] if started else None
    except (OSError, subprocess.SubprocessError):
        return None


def reserve(share):
    """Reserve the port and publish ownership before any Serve mutation."""
    reservation = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    with closing(reservation):
        reservation.bind(('127.0.0.1', 0))
        proxy_port = reservation.getsockname()[1]
        share.update(lease_id=uuid4().hex, proxy_port=proxy_port)
        return reservation.detach()


def launch(fd, path, port, share):
    runner = Path(__file__).resolve().parents[1] / 'sync.py'
    subprocess.Popen([sys.executable, str(runner), 'preview', '_lease', str(fd), str(path),
                      str(port), share['lease_id']], pass_fds=(fd,), start_new_session=True,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def ready(share, timeout=0.25):
    if not share.get('proxy_port') or not share.get('lease_id') or share.get('revoked'):
        return False
    connection = http.client.HTTPConnection('127.0.0.1', share['proxy_port'], timeout=timeout)
    with closing(connection):
        try:
            connection.request('HEAD', PROBE_PREFIX + share['lease_id'])
            response = connection.getresponse()
            return response.status == 204 and response.getheader('X-Agent-Kit-Lease') == share['lease_id']
        except (OSError, http.client.HTTPException):
            return False


class ViewHTML(HTMLParser):
    """Remove live script spans while keeping all remaining HTML bytes intact."""
    def __init__(self, text):
        super().__init__(convert_charrefs=False)
        self.offsets = [0, *(i + 1 for i, char in enumerate(text) if char == '\n')]
        self.text = text
        self.spans = []
        self.script = None

    def position(self):
        line, column = self.getpos()
        return self.offsets[line - 1] + column

    def handle_starttag(self, tag, attrs):
        if preview_live.live_script_port(tag, attrs):
            self.script = self.position()

    def handle_startendtag(self, tag, attrs):
        if preview_live.live_script_port(tag, attrs):
            start = self.position()
            self.spans.append((start, start + len(self.get_starttag_text())))

    def handle_endtag(self, tag):
        if tag == 'script' and self.script is not None:
            self.spans.append((self.script, self.text.index('>', self.position()) + 1))
            self.script = None


def view_html(body):
    if b'\x00' in body:
        raise ValueError('unsupported HTML encoding')
    text = body.decode('latin-1')
    parser = ViewHTML(text)
    parser.feed(text)
    parser.close()
    if parser.script is not None:
        text = text[:parser.script]
    for start, end in reversed(parser.spans):
        text = text[:start] + text[end:]
    return text.encode('latin-1')


def registration(path, port, identifier):
    from .preview import read_ledger
    entry = read_ledger(path).get(str(port))
    return entry if entry and entry.get('lease_id') == identifier else None


def current(path, port, identifier, *, pending=False):
    from .preview import board_reason
    try:
        if not machine.preview_policy()[0]:
            return None
        entry = registration(path, port, identifier)
        now = store.now()
        if not entry or entry.get('revoked') or datetime.fromisoformat(entry['expires_at']) <= now:
            return None
        if not board_reason(entry):
            return entry
        until = entry.get('pending_board_until')
        if pending and until and datetime.fromisoformat(until) > now:
            return entry
    except (OSError, ValueError):
        pass
    return None


def relative_location(value):
    if not value or value.startswith('//') or '\\' in value:
        return False
    if any(char.isspace() or ord(char) < 32 or 127 <= ord(char) <= 159 for char in value):
        return False
    url = urlsplit(value)
    return not (url.scheme or url.netloc)


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(3)
        super().setup()

    def log_message(self, *_):
        pass

    def __getattr__(self, name):
        if name.startswith('do_'):
            return self.method_not_allowed
        raise AttributeError(name)

    def method_not_allowed(self):
        self.send_response(405)
        self.send_header('Allow', 'GET, HEAD')
        self.end_headers()

    def do_HEAD(self):
        self.forward()

    def do_GET(self):
        self.forward()

    def forward(self):
        if self.headers.get('Upgrade') or any(
                value.strip().lower() == 'upgrade' for value in self.headers.get('Connection', '').split(',')):
            return self.method_not_allowed()
        path, port, identifier, identity = self.server.lease
        # A new board question is committed only after its HTTPS checks finish.
        pending = self.command == 'HEAD' or self.headers.get(VERIFY_HEADER) == identifier
        entry = current(path, port, identifier, pending=pending)
        if not entry:
            return self.send_error(410)
        if self.path == PROBE_PREFIX + identifier and self.command == 'HEAD':
            self.send_response(204)
            self.send_header('X-Agent-Kit-Lease', identifier)
            return self.end_headers()
        if not self.path.startswith('/') or self.path.startswith('//'):
            return self.send_error(400)
        decoded = unquote(urlsplit(self.path).path).lower().replace('\\', '/')
        if '.impeccable' in decoded.split('/') or decoded.endswith('/live.js'):
            return self.send_error(404)
        from .preview import exclusive_serve, https_url, serve_config
        try:
            if not exclusive_serve(serve_config(timeout=0.75), port, entry['host'], entry['proxy_port']):
                return self.send_error(503)
        except ValueError:
            return self.send_error(503)
        upstream = http.client.HTTPConnection('127.0.0.1', port, timeout=3)
        with closing(upstream):
            try:
                upstream.connect()
                # Check the listener after establishing the connection but before sending a request.
                if listener(port) != identity or not current(path, port, identifier, pending=pending):
                    return self.send_error(410)
                headers = {name: self.headers[name] for name in ORIGIN_HEADERS if name in self.headers}
                headers.update({'Host': https_url(entry['host'], port).removeprefix('https://'),
                                'Accept-Encoding': 'identity'})
                upstream.request(self.command, self.path, headers=headers)
                response = upstream.getresponse()
                if response.status < 200 or response.getheader('Content-Encoding', 'identity').lower() != 'identity':
                    return self.send_error(502)
                locations = response.headers.get_all('Location', [])
                if locations and (len(locations) != 1 or not relative_location(locations[0])):
                    return self.send_error(502)
                body = response.read(MAX_RESPONSE + 1) if self.command == 'GET' else b''
                if len(body) > MAX_RESPONSE:
                    return self.send_error(502)
                content_type = response.getheader('Content-Type', '').lower()
                if 'html' in content_type or not content_type or body.lstrip().startswith(b'<'):
                    body = view_html(body)
            except (OSError, http.client.HTTPException, AssertionError, ValueError):
                return self.send_error(502)
            if not current(path, port, identifier, pending=pending):
                return self.send_error(410)
            self.send_response(response.status)
            for name, value in response.getheaders():
                if name.lower() in RESPONSE_HEADERS:
                    self.send_header(name, value)
            self.send_header('Cache-Control', 'no-store')
            if self.command == 'GET':
                self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)


def serve(sock, path, port, identifier, identity):
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler, bind_and_activate=False)
    server.socket.close()
    server.socket = sock
    server.lease = path, port, identifier, identity
    server.timeout = 0.2
    server.server_activate()
    check_at = 0
    while current(path, port, identifier, pending=True):
        if time.monotonic() >= check_at:
            if listener(port) != identity:
                return
            check_at = time.monotonic() + 1
        server.handle_request()


def run(fd, path, port, identifier):
    with closing(socket.socket(fileno=fd)) as sock:
        entry = current(path, port, identifier, pending=True)
        if not entry:
            return 0
        worker = os.fork()
        if worker == 0:
            try:
                serve(sock, path, port, identifier, entry['backend_listener'])
            finally:
                os._exit(0)
        os.waitpid(worker, 0)
        # Keep the address reserved while a dormant Serve route may still exist.
        # The worker has exited, and the guard never handles HTTP requests.
        with suppress(OSError):
            sock.shutdown(socket.SHUT_RDWR)
        with suppress(OSError, ValueError):
            if not machine.preview_policy()[0]:
                from .preview import schedule_sweep
                schedule_sweep()
        while True:
            try:
                if not registration(path, port, identifier):
                    break
            except (OSError, ValueError):
                # An unreadable ledger cannot release a potentially routed port.
                pass
            time.sleep(0.5)
    return 0
