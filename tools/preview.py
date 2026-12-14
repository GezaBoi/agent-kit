"""Manage private, machine-local Tailscale Serve shares for loopback previews."""
import argparse
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timedelta
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit

from . import board_store as store, machine, preview_connect, preview_live
from .cli import ArgumentParser

MIN_PORT = 8400
DNS_NAME = re.compile(r'(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+ts\.net')


def port_number(value):
    number = int(value)
    if not 1 <= number <= 65535:
        raise argparse.ArgumentTypeError('expected a port between 1 and 65535')
    return number


def local_url(port):
    return f'http://127.0.0.1:{port}'


def https_url(host, port):
    return f'https://{host}' + (f':{port}' if port != 443 else '')


def tailscale(*args):
    executable = shutil.which('tailscale')
    if not executable:
        raise ValueError('Tailscale is not installed or is missing from PATH')
    try:
        return subprocess.run([executable, *args], stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=8, check=True).stdout
    except (OSError, subprocess.SubprocessError, UnicodeError):
        action = ' '.join(args[:2]) if args[0] == 'status' or args[1] == 'status' else 'Serve change'
        raise ValueError(f'Tailscale {action} failed; check the daemon and Serve permissions') from None


def tailscale_json(*args):
    raw = tailscale(*args)
    try:
        return json.loads(raw)
    except ValueError:
        raise ValueError('Tailscale returned invalid JSON') from None


@dataclass(frozen=True)
class Tailnet:
    host: str = ''
    reason: str = ''
    addresses: tuple = ()


def detect():
    try:
        status = tailscale_json('status', '--json')
    except ValueError as exc:
        return Tailnet(reason=str(exc))
    if not isinstance(status, dict):
        return Tailnet(reason='Tailscale returned invalid status')
    node = status.get('Self')
    dns = node.get('DNSName') if isinstance(node, dict) else None
    host = dns.removesuffix('.') if isinstance(dns, str) else ''
    if len(host) > 253 or not DNS_NAME.fullmatch(host):
        host = ''
    if status.get('BackendState') != 'Running':
        return Tailnet(host, 'Tailscale is not running')
    if not host:
        return Tailnet(reason='Tailscale has no valid HTTPS DNS name')
    peers = status.get('Peer')
    if 'Peer' not in status or (peers is not None and not isinstance(peers, dict)):
        return Tailnet(host, 'Tailscale peer visibility could not be verified')
    suffix = host.partition('.')[2]
    peers = list((peers or {}).values())
    for peer in [node, *peers]:
        if not isinstance(peer, dict):
            return Tailnet(host, 'Tailscale peer visibility could not be verified')
        dns = peer.get('DNSName')
        if (peer.get('ShareeNode') or peer.get('AltSharerUserID') or peer.get('SharedIn')
                or (isinstance(dns, str) and dns
                    and dns.removesuffix('.').partition('.')[2] != suffix)):
            return Tailnet(host, 'Tailscale status contains shared devices')
    users = status.get('User')
    owner = node.get('UserID')
    if (not isinstance(users, dict) or len(users) != 1 or type(owner) is not int or owner <= 0
            or str(owner) not in users or any(peer.get('UserID') != owner for peer in peers)):
        return Tailnet(host, 'Tailscale status must show a single user who owns the visible devices')
    addresses = node.get('TailscaleIPs') or status.get('TailscaleIPs')
    return Tailnet(host, addresses=tuple(addresses) if isinstance(addresses, list) else ())


def serve_config():
    data = tailscale_json('serve', 'status', '--json')
    if data is None:  # Tailscale prints JSON null when it has no Serve config.
        return {}
    if not isinstance(data, dict):
        raise ValueError('Tailscale returned invalid Serve status')
    return data


def config_map(config, key):
    value = config.get(key, {})
    if not isinstance(value, dict):
        raise ValueError('Tailscale returned invalid Serve status')
    return value


def port_entries(config, port):
    """Include every host on the port since Serve's HTTPS listener is per port."""
    suffix = f':{port}'
    tcp = config_map(config, 'TCP')
    return (
        {str(port): tcp[str(port)]} if str(port) in tcp else {},
        {key: value for key, value in config_map(config, 'Web').items() if key.endswith(suffix)},
        {key: value for key, value in config_map(config, 'AllowFunnel').items() if key.endswith(suffix)},
    )


def serve_entry(port, host):
    """Identify a complete kit entry, a vacant port, or a foreign configuration."""
    config = serve_config()
    for nested in ('Foreground', 'Services'):
        for entry in config_map(config, nested).values():
            if not isinstance(entry, dict):
                raise ValueError('Tailscale returned invalid Serve status')
            if any(port_entries(entry, port)):
                return 'foreign'
    tcp, web, funnel = port_entries(config, port)
    if any(funnel.values()):
        return 'funnel'
    if tcp == {} and not web and not funnel:
        return 'vacant'
    expected = {f'{host}:{port}': {'Handlers': {'/': {'Proxy': local_url(port)}}}}
    if tcp == {str(port): {'HTTPS': True}} and web == expected and not funnel:
        return 'matching'
    return 'foreign'


def start_serve(port):
    tailscale('serve', '--bg', f'--https={port}', local_url(port))


def stop_serve(port):
    tailscale('serve', '--bg', f'--https={port}', '--set-path=/', 'off')


def listening(port):
    try:
        with socket.create_connection(('127.0.0.1', port), timeout=0.3):
            return True
    except OSError:
        return False


def verify(url):
    try:
        subprocess.run(['curl', '--disable', '--noproxy', '*', '--head', '--fail', '--silent',
                        '--max-time', '8', '--output', os.devnull, url],
                       stdin=subprocess.DEVNULL, capture_output=True, timeout=9, check=True)
    except (OSError, subprocess.SubprocessError):
        raise ValueError('Tailnet HTTPS HEAD verification failed') from None


def directory():
    root = store.state_home() / 'agent-kit'
    path = root / 'preview'
    if not path.is_absolute() or path.is_symlink() or root.is_symlink():
        raise ValueError('preview requires an absolute, private state directory')
    return path.resolve()


def read_ledger(path):
    if path.exists():
        store.ensure_private(path.lstat(), 0o700, stat.S_ISDIR)
    try:
        fd = os.open(path / 'shares.json', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return {}
    with os.fdopen(fd, encoding='utf-8') as stream:
        store.ensure_private(os.fstat(stream.fileno()), 0o600, stat.S_ISREG)
        entries = json.load(stream)
    if not isinstance(entries, dict):
        raise ValueError('invalid preview state')
    for key, share in entries.items():
        valid = (re.fullmatch(r'[1-9][0-9]{0,4}', key) and int(key) <= 65535
                 and isinstance(share, dict) and isinstance(share.get('host'), str)
                 and DNS_NAME.fullmatch(share['host']) and type(share.get('verified')) is bool)
        if not valid:
            raise ValueError('invalid preview share')
        for field in ('created_at', 'expires_at'):
            value = share.get(field)
            if not isinstance(value, str) or datetime.fromisoformat(value).utcoffset() is None:
                raise ValueError('invalid preview timestamp')
        if 'repository' in share and not store.REPO_KEY.fullmatch(str(share['repository'])):
            raise ValueError('invalid preview repository key')
        if 'helper_port' in share and not preview_connect.valid_port(share['helper_port']):
            raise ValueError('invalid preview helper port')
    return entries


def write_ledger(path, entries):
    fd, tmp = tempfile.mkstemp(prefix='.preview-', dir=path)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(entries, stream)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path / 'shares.json')
    finally:
        with suppress(FileNotFoundError):
            os.unlink(tmp)


@contextmanager
def ledger(path):
    ancestor = next(parent for parent in (path, *path.parents) if parent.is_dir())
    if store.git(ancestor, 'rev-parse', '--absolute-git-dir') is not None:
        raise ValueError('preview state must be outside Git repositories')
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    store.ensure_private(path.lstat(), 0o700, stat.S_ISDIR)
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(path / 'shares.lock', flags, 0o600)
    with os.fdopen(fd, 'r+') as guard:
        store.ensure_private(os.fstat(guard.fileno()), 0o600, stat.S_ISREG)
        fcntl.flock(guard, fcntl.LOCK_EX)
        yield read_ledger(path)


def board_scope(deliverable, question):
    if question and not deliverable:
        raise ValueError('--question requires --deliverable')
    if not deliverable:
        return {}
    _, common = store.identity(Path.cwd())
    key = store.repository_key(common)
    scope = {'repository': key, 'deliverable': deliverable}
    if question:
        scope['question'] = question
    return scope


def board_reason(scope):
    if not scope.get('repository'):
        return None
    data = store.read_board(store.board_directory(), scope['repository'])
    item = data['items'].get(scope['deliverable']) if data else None
    if not item:
        return 'linked deliverable is missing'
    if item['status'] == 'done':
        return 'linked deliverable is done'
    identifier = scope.get('question')
    if identifier:
        question = next((q for q in item['questions'] if q['id'] == identifier), None)
        if not question:
            return 'linked question is missing'
        if question.get('resolution') is not None or question['answer'] is not None:
            return 'linked question is answered or resolved'
    return None


def validate_link(scope):
    if reason := board_reason(scope):
        raise ValueError(reason)


def cleanup_reason(port, share, now, tailnet, enabled):
    if datetime.fromisoformat(share['expires_at']) <= now:
        return 'expired'
    if not share['verified']:
        return 'HTTPS verification incomplete'
    if reason := board_reason(share):
        return reason
    if not listening(port):
        return 'loopback port closed'
    if preview_live.is_helper(port):
        return 'loopback port now hosts the Impeccable live helper'
    if not enabled:
        return 'preview.tailnet is off'
    if tailnet.host == share['host'] and tailnet.reason:
        return tailnet.reason
    return None


def remove(path, entries, port, tailnet):
    key = str(port)
    share = entries.get(key)
    if not share:
        return 'No kit share on this port'
    if not tailnet.host or tailnet.host != share['host']:
        raise ValueError('cannot confirm the original Tailscale host; retry with that profile active')
    state = serve_entry(port, tailnet.host)
    notes = {'vacant': 'Serve entry already absent', 'matching': 'Share removed',
             'funnel': 'Funnel entry left untouched', 'foreign': 'Changed Serve entry left untouched'}
    if state == 'matching':
        stop_serve(port)
        if serve_entry(port, tailnet.host) == 'matching':
            raise ValueError('Tailscale still reports the share after removal')
    updated = entries.copy()
    del updated[key]
    write_ledger(path, updated)
    del entries[key]
    return notes[state]


def sweep_locked(path, entries, tailnet, enabled):
    now = store.now()
    retained = {}
    warnings = []
    for key, share in list(entries.items()):
        port = int(key)
        reachable = False
        try:
            reason = cleanup_reason(port, share, now, tailnet, enabled)
            if reason:
                outcome = remove(path, entries, port, tailnet)
                if outcome.endswith('left untouched'):
                    warnings.append(f'port {port}: {outcome}')
                continue
            if tailnet.host == share['host']:
                state = serve_entry(port, share['host'])
                if state != 'matching':
                    outcome = remove(path, entries, port, tailnet)
                    if outcome.endswith('left untouched'):
                        warnings.append(f'port {port}: {outcome}')
                    continue
                reachable = not tailnet.reason
                reason = ('linked question is open' if share.get('question') else
                          'linked deliverable is open' if share.get('deliverable') else
                          'loopback port is listening')
            else:
                reason = 'original Tailscale profile is unavailable'
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            reason = f'cleanup or verification pending: {exc}'
            warnings.append(f'port {port}: {reason}')
        retained[key] = reason, reachable
    return retained, warnings


def sweep():
    path = directory()
    if not (path / 'shares.json').exists():
        return []
    with ledger(path) as entries:
        if not entries:
            return []
        enabled, _ = machine.preview_policy()
        _, warnings = sweep_locked(path, entries, detect(), enabled)
        return warnings


def schedule_sweep():
    if (directory() / 'shares.json').exists():
        runner = Path(__file__).resolve().parents[1] / 'sync.py'
        subprocess.Popen([sys.executable, str(runner), 'preview', '_sweep'],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)


def record_view(port, share, *, reachable=True):
    return {**share, 'port': port, 'local_url': local_url(port),
            'tailnet_url': https_url(share['host'], port) if reachable and share['verified'] else None}


def share_locked(path, entries, port, scope, *, helper_hint=None, pending_question=False):
    key = str(port)
    enabled, lifetime = machine.preview_policy()
    tailnet = detect() if enabled or entries else Tailnet()
    _, warnings = sweep_locked(path, entries, tailnet, enabled)
    previous = entries.get(key)
    if port < MIN_PORT and not previous:
        raise ValueError(f'ports below {MIN_PORT} require an existing kit registration')
    if previous:
        prior_scope = {field: previous[field] for field in ('repository', 'deliverable', 'question')
                       if field in previous}
        if scope and any(scope.get(field) != prior_scope[field] for field in prior_scope):
            raise ValueError('port is linked to a different board item or question')
        scope = scope or prior_scope
    if not pending_question:
        validate_link(scope)

    result = {'local_url': local_url(port), 'tailnet_url': None, 'warnings': warnings}
    helper_hint = helper_hint or (previous or {}).get('helper_port')
    helper = preview_live.live_helper(port, helper_hint)

    def finish(reason=None):
        result.update(reason=reason, helper_port=helper, view_only=bool(helper and result['tailnet_url']),
                      live_editing=preview_live.editing_notes(port, helper,
                                                            tailnet.host if not tailnet.reason else '',
                                                            tailnet.addresses, shared=bool(result['tailnet_url'])))
        return result

    if not enabled:
        return finish('preview.tailnet is off')
    if tailnet.reason:
        return finish(tailnet.reason)
    if not listening(port):
        return finish('the loopback port is not listening')
    if preview_live.is_helper(port):
        return finish('the Impeccable live helper must remain on loopback')
    if previous and previous['host'] != tailnet.host:
        return finish('the port belongs to a share on a different Tailscale profile')

    try:
        state = serve_entry(port, tailnet.host)
        if state == 'funnel' or state == 'foreign' or (state == 'matching' and not previous):
            return finish('port occupied by a foreign Tailscale ' + ('Funnel entry' if state == 'funnel' else 'Serve entry'))
        timestamp = store.now()
        expires = store.iso(timestamp + timedelta(hours=lifetime))
        share = {**scope, 'host': tailnet.host, 'expires_at': expires,
                 'created_at': previous['created_at'] if previous else store.iso(timestamp),
                 'verified': False}
        if helper_hint:
            share['helper_port'] = helper_hint
        if state == 'vacant':
            # Persist the intent before Serve. A later sweep can recover a
            # committed CLI change even if this process stops before HEAD.
            write_ledger(path, {**entries, key: share})
            entries[key] = share
            start_serve(port)
        verify(https_url(tailnet.host, port))
        if serve_entry(port, tailnet.host) != 'matching':
            raise ValueError('Tailscale did not install the expected private Serve entry')
        share = {**share, 'verified': True}
        write_ledger(path, {**entries, key: share})
        entries[key] = share
    except (OSError, ValueError) as exc:
        if key in entries:
            try:
                outcome = remove(path, entries, port, tailnet)
                if outcome.endswith('left untouched'):
                    warnings.append(outcome)
            except (OSError, ValueError) as cleanup:
                warnings.append(f'cleanup pending: {cleanup}')
        return finish(str(exc))

    result.update(record_view(port, share))
    return finish()


def link_lines(result):
    lines = []
    if result['tailnet_url']:
        label = 'Tailnet preview (view only)' if result['view_only'] else 'Tailnet preview'
        lines.append(f'{label}: {result["tailnet_url"]}')
    lines.append(f'Local preview: {result["local_url"]}')
    if result['reason']:
        lines.append('Tailnet preview unavailable: ' + result['reason'])
    if result['live_editing']:
        lines.append(result['live_editing'])
    return lines


def review_registration(parsed, scope, timestamp):
    try:
        port = parsed.port or 443
    except ValueError:
        return None
    share = read_ledger(directory()).get(str(port))
    if (share and share['verified'] and all(share.get(key) == value for key, value in scope.items())
            and parsed.netloc == https_url(share['host'], port).removeprefix('https://')
            and datetime.fromisoformat(share['expires_at']) > timestamp):
        return port, share['host']
    return None


def require_review_url(url, scope):
    registration = review_registration(urlsplit(url), scope, store.now())
    if not registration:
        raise ValueError('unsafe design URL: HTTPS requires an active kit preview share for this question')
    port, host = registration
    enabled, _ = machine.preview_policy()
    tailnet = detect() if enabled else Tailnet()
    if (tailnet.reason or tailnet.host != host or not listening(port)
            or serve_entry(port, host) != 'matching'):
        raise ValueError('unsafe design URL: the registered kit preview is unavailable')


def project_review_url(url, scope, timestamp):
    """Project a saved review without Tailscale calls on the Board read path."""
    try:
        parsed = urlsplit(url)
        enabled, _ = machine.preview_policy()
        if enabled and review_registration(parsed, scope, timestamp):
            return url
        if parsed.port and parsed.port >= MIN_PORT:
            return parsed._replace(scheme='http', netloc=f'127.0.0.1:{parsed.port}').geturl()
    except (OSError, ValueError):
        pass
    return None


def slug(value):
    if not store.SLUG.fullmatch(value):
        raise argparse.ArgumentTypeError('expected a lowercase board slug')
    return value


def main(argv):
    if argv == ['_sweep']:
        try:
            return 2 if sweep() else 0
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return 2
    if argv[:1] == ['connect']:
        return preview_connect.main(argv[1:])
    parser = ArgumentParser(prog='agent-kit preview')
    commands = parser.add_subparsers(dest='verb', required=True)
    commands.add_parser('connect', help='open a host preview over SSH from this device')
    for verb in ('share', 'list', 'unshare'):
        command = commands.add_parser(verb)
        command.add_argument('--json', action='store_true')
        if verb != 'list':
            command.add_argument('--port', required=True, type=port_number)
        if verb == 'share':
            command.add_argument('--deliverable', type=slug)
            command.add_argument('--question', type=slug)
            command.add_argument('--helper-port', type=port_number,
                                 help='check an Impeccable live helper when it is used only on a subpage')
    args = parser.parse_args(argv)
    try:
        path = directory()
        if args.verb == 'list' and not (path / 'shares.json').exists():
            result = {'shares': [], 'warnings': []}
        elif args.verb == 'unshare' and not (path / 'shares.json').exists():
            result = {'reason': 'No kit share on this port'}
        else:
            with ledger(path) as entries:
                if args.verb == 'share':
                    scope = board_scope(args.deliverable, args.question)
                    result = share_locked(path, entries, args.port, scope, helper_hint=args.helper_port)
                elif args.verb == 'unshare':
                    tailnet = detect() if str(args.port) in entries else Tailnet()
                    result = {'reason': remove(path, entries, args.port, tailnet)}
                else:
                    enabled, _ = machine.preview_policy()
                    now = store.now()
                    retained, warnings = sweep_locked(path, entries, detect() if entries else Tailnet(), enabled)
                    result = {'shares': [
                        {**record_view(int(key), entries[key], reachable=reachable), 'reason': reason,
                         'helper_port': (preview_live.live_helper(int(key), entries[key].get('helper_port'))
                                         if reachable else None),
                         'age_seconds': max(0, int((now - datetime.fromisoformat(entries[key]['created_at'])).total_seconds()))}
                        for key, (reason, reachable) in retained.items()
                    ], 'warnings': warnings}
        if args.json:
            print(json.dumps(result))
        elif args.verb == 'share':
            print('\n'.join(link_lines(result)))
        elif args.verb == 'list':
            for share in result['shares']:
                link = share['tailnet_url'] or share['local_url']
                print(f"{link}\t{share['age_seconds']}s old\texpires {share['expires_at']}\t{share['reason']}")
        else:
            print(result['reason'])
        for warning in result.get('warnings', []):
            print(f'agent-kit preview: {warning}', file=sys.stderr)
        return 0
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        print(f'agent-kit preview: {exc}', file=sys.stderr)
        return 2
