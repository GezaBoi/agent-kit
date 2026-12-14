#!/usr/bin/env python3
"""Open agent-kit previews on this device using SSH local forwarding.

Run directly with Python 3 or use agent-kit preview connect.
"""
import argparse
from contextlib import closing
import errno
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import time
import webbrowser

HOST = re.compile(r'[A-Za-z0-9_][A-Za-z0-9_.-]*@(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+ts\.net')
SSH = ['ssh', '-F', os.devnull, '-T', '-o', 'ForwardAgent=no', '-o', 'ForwardX11=no']
REMOTE_KIT = 'if command -v agent-kit >/dev/null 2>&1; then exec agent-kit {args}; fi; exec "$HOME/.local/bin/agent-kit" {args}'


def valid_port(value):
    return type(value) is int and 1 <= value <= 65535


def shared_ports(host):
    result = subprocess.run([*SSH, '--', host, REMOTE_KIT.format(args='preview list --json')],
                            stdout=subprocess.PIPE, text=True, timeout=30, check=True)
    data = json.loads(result.stdout)
    if not isinstance(data, dict) or not isinstance(data.get('shares'), list):
        raise ValueError('host did not return a preview list')
    shares = {}
    for entry in data['shares']:
        if not isinstance(entry, dict):
            raise ValueError('host returned an invalid preview')
        if not entry.get('tailnet_url'):
            continue
        port, helper = entry.get('port'), entry.get('helper_port')
        if not valid_port(port) or (helper is not None and not valid_port(helper)):
            raise ValueError('host returned an invalid preview port')
        suffix = '' if port == 443 else f':{port}'
        if entry['tailnet_url'] != f"https://{host.rsplit('@', 1)[1]}{suffix}":
            raise ValueError('host returned a preview for a different tailnet endpoint')
        shares[port] = helper
    if not shares:
        raise ValueError('host has no active preview shares')
    return shares


def choose(shares, requested):
    if requested is None and len(shares) == 1:
        return next(iter(shares))
    if requested is None:
        choices = ', '.join(map(str, sorted(shares)))
        if not sys.stdin.isatty():
            raise ValueError(f'choose a preview with --port ({choices})')
        requested = int(input(f'Preview port ({choices}): '))
    if requested not in shares:
        raise ValueError('the chosen port is not an active preview on that host')
    return requested


def check_ports(ports):
    for port in ports:
        for family, address in ((socket.AF_INET, '127.0.0.1'), (socket.AF_INET6, '::1')):
            try:
                with closing(socket.socket(family)) as sock:
                    sock.bind((address, port))
            except OSError as exc:
                if family == socket.AF_INET6 and exc.errno in (
                        errno.EAFNOSUPPORT, errno.EADDRNOTAVAIL, errno.EPROTONOSUPPORT):
                    continue
                if exc.errno == errno.EADDRINUSE:
                    raise ValueError(f'Local port {port} is already in use') from None
                raise ValueError(f'Cannot bind local port {port}: {exc.strerror}') from None


def wait_for_tunnel(session, ports):
    deadline = time.monotonic() + 30
    pending = set(ports)
    while pending and time.monotonic() < deadline:
        if session.poll() is not None:
            raise ValueError('SSH exited before creating the preview forwards')
        for port in list(pending):
            try:
                with socket.create_connection(('127.0.0.1', port), timeout=0.1):
                    pending.remove(port)
            except OSError:
                continue
        if pending:
            time.sleep(0.1)
    if pending:
        raise ValueError('SSH did not open the preview forwards in time')


def connect(host, port, ports):
    check_ports(ports)
    command = [*SSH, '-N', '-o', 'ExitOnForwardFailure=yes']
    for number in ports:
        command.extend(['-L', f'localhost:{number}:127.0.0.1:{number}'])
    with subprocess.Popen([*command, '--', host]) as session:
        try:
            wait_for_tunnel(session, ports)
            url = f'http://localhost:{port}/'
            print(f'{url} · Press Ctrl-C to close the SSH tunnel.', flush=True)
            webbrowser.open(url)
            if session.wait() != 0:
                raise ValueError('SSH preview tunnel closed unexpectedly')
        finally:
            if session.poll() is None:
                session.terminate()
                try:
                    session.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    session.kill()
                    session.wait()


def main(argv=None):
    parser = argparse.ArgumentParser(prog='agent-kit preview connect', description=__doc__)
    parser.add_argument('--host', default=os.environ.get('AGENT_KIT_PREVIEW_HOST'), metavar='USER@HOST')
    parser.add_argument('--port', type=int, help='preview port to open')
    parser.add_argument('--all', action='store_true', help='forward every shared preview and its helper')
    parser.add_argument('--script', action='store_true', help='print the standalone Python client')
    args = parser.parse_args(argv)
    if args.script:
        print(Path(__file__).read_text(), end='')
        return 0
    try:
        host = args.host
        if not host and sys.stdin.isatty():
            host = input('Remote Login account (user@host.example.ts.net): ').strip()
        if not host or not HOST.fullmatch(host):
            raise ValueError('provide --host as user@host.example.ts.net')
        shares = shared_ports(host)
        port = choose(shares, args.port)
        selected = shares if args.all else {port: shares[port]}
        ports = sorted(set(selected) | {helper for helper in selected.values() if helper is not None})
        connect(host, port, ports)
    except KeyboardInterrupt:
        return 0
    except (OSError, ValueError, EOFError, subprocess.SubprocessError) as exc:
        print(f'agent-kit preview connect: {exc}', file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    sys.exit(main())
