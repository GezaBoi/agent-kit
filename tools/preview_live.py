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


def helper_status(port):
    """Return True for Impeccable, False for a known HTTP response, or None."""
    connection = http.client.HTTPConnection('127.0.0.1', port, timeout=0.6)
    with closing(connection):
        try:
            connection.request('GET', '/health')
            response = connection.getresponse()
            if response.status >= 500 or response.status < 200:
                return None
            if response.status != 200:
                return False
            body = response.read(4097)
        except (OSError, http.client.HTTPException):
            return None
    try:
        info = json.loads(body)
    except ValueError:
        return None if 'json' in response.getheader('Content-Type', '').lower() else False
    return isinstance(info, dict) and info.get('mode') == 'variant'


def live_script_port(tag, attrs):
    if tag == 'script':
        try:
            url = urlsplit(dict(attrs).get('src') or '')
            if (url.scheme in ('http', 'https', '') and url.hostname in ('localhost', '127.0.0.1', '::1')
                    and url.path == '/live.js'):
                return url.port or (443 if url.scheme == 'https' else 80)
        except ValueError:
            pass
    return None


class LiveScripts(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ports = set()

    def handle_starttag(self, tag, attrs):
        if port := live_script_port(tag, attrs):
            self.ports.add(port)


def live_helper(port, hint=None):
    if hint is not None and hint != port and helper_status(hint) is True:
        return hint
    # The injected script associates this preview with its helper even when
    # the caller's repository differs from the scratch project's live root.
    parser = LiveScripts()
    try:
        parser.feed(local_body(port, '/', 512 * 1024).decode('utf-8', errors='replace'))
    except (AssertionError, ValueError):
        return None
    return next((candidate for candidate in sorted(parser.ports) if helper_status(candidate) is True), None)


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
