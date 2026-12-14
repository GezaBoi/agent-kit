"""Recognize Impeccable's loopback live helper and describe SSH access."""
from contextlib import closing
from html.parser import HTMLParser
import http.client
from ipaddress import ip_address, ip_network
import json
import os
import pwd
import shlex
import socket
from urllib.parse import urlsplit

from .preview_connect import REMOTE_KIT, SSH

TAILSCALE_RANGES = (ip_network('100.64.0.0/10'), ip_network('fd7a:115c:a1e0::/48'))


def local_body(port, path, limit):
    connection = http.client.HTTPConnection('127.0.0.1', port, timeout=0.6)
    with closing(connection):
        try:
            connection.request('GET', path)
            response = connection.getresponse()
            return response.read(limit) if response.status == 200 else b''
        except (OSError, http.client.HTTPException):
            return b''


def is_helper(port):
    try:
        info = json.loads(local_body(port, '/health', 4096))
    except (ValueError, UnicodeError):
        return False
    return (isinstance(info, dict) and info.get('status') == 'ok'
            and info.get('mode') == 'variant' and info.get('port') == port)


class LiveScripts(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ports = set()

    def handle_starttag(self, tag, attrs):
        if tag != 'script':
            return
        try:
            url = urlsplit(dict(attrs).get('src') or '')
            if (url.scheme == 'http' and url.hostname in ('localhost', '127.0.0.1')
                    and url.path == '/live.js' and url.port):
                self.ports.add(url.port)
        except ValueError:
            pass


def live_helper(port, hint=None):
    if hint is not None and hint != port and is_helper(hint):
        return hint
    # The injected script associates this preview with its helper even when
    # the caller's repository differs from the scratch project's live root.
    parser = LiveScripts()
    try:
        parser.feed(local_body(port, '/', 512 * 1024).decode('utf-8', errors='replace'))
    except (AssertionError, ValueError):
        return None
    return next((candidate for candidate in sorted(parser.ports) if is_helper(candidate)), None)


def remote_login(addresses):
    for value in addresses:
        try:
            address = ip_address(value)
            if not any(address in network for network in TAILSCALE_RANGES):
                continue
            with socket.create_connection((str(address), 22), timeout=0.7) as connection:
                if connection.recv(255).startswith((b'SSH-2.0-', b'SSH-1.99-')):
                    return True
        except (ValueError, OSError):
            continue
    return False


def editing_notes(port, helper, host, addresses, *, shared):
    if not helper:
        return None
    if not host or not remote_login(addresses):
        return 'Live editing is host-only. Remote Login over the tailnet is unavailable.'
    user = pwd.getpwuid(os.getuid()).pw_name
    account = f'{user}@{host}'
    connect = shlex.join(['agent-kit', 'preview', 'connect', '--host', account, '--port', str(port)])
    source = shlex.join([*SSH, '--', account, REMOTE_KIT.format(args='preview connect --script')])
    tunnel = shlex.join(['ssh', '-N', '-o', 'ExitOnForwardFailure=yes',
                         '-L', f'localhost:{helper}:127.0.0.1:{helper}',
                         '-L', f'localhost:{port}:127.0.0.1:{port}', account])
    manual = f'Manual SSH tunnel: `{tunnel}`, then open http://localhost:{port}/.'
    if not shared:
        return manual
    return (f'For live editing on your device, run `{connect}`. It opens http://localhost:{port}/.\n'
            f'Without agent-kit, get the standalone Python script with `{source}`. Save it as '
            f'`preview-connect.py` and run `python3 preview-connect.py --host {shlex.quote(account)} --port {port}`.\n'
            + manual)
