"""Manage private, machine-local Tailscale Serve shares for loopback previews."""
import argparse
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timedelta
import fcntl
import hashlib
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
import time
from urllib.parse import urlsplit

from . import board_store as store, machine, preview_connect, preview_lease, preview_live, preview_verify
from .cli import ArgumentParser

MIN_PORT = 8400
DNS_NAME = re.compile(r'(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+ts\.net')
VERIFICATION = 'page-and-asset-types-v2'


def port_number(value):
    number = int(value)
    if not 1 <= number <= 65535:
        raise argparse.ArgumentTypeError('expected a port between 1 and 65535')
    return number


def local_url(port):
    return f'http://127.0.0.1:{port}'


def https_url(host, port):
    return f'https://{host}' + (f':{port}' if port != 443 else '')


def tailscale(*args, timeout=8):
    executable = shutil.which('tailscale')
    if not executable:
        raise ValueError('Tailscale is not installed or is missing from PATH')
    try:
        return subprocess.run([executable, *args], stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=timeout, check=True).stdout
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        if isinstance(exc, subprocess.CalledProcessError) and args[0] == 'serve':
            diagnostic = (exc.stderr or '').lower()
            if 'changing the serve config' in diagnostic or 'revision conflict' in diagnostic:
                raise ValueError('Tailscale Serve revision conflict; retry after checking the route') from None
        action = ' '.join(args[:2]) if args[0] == 'status' or args[1] == 'status' else 'Serve change'
        raise ValueError(f'Tailscale {action} failed; check the daemon and Serve permissions') from None


def tailscale_json(*args, timeout=8):
    raw = tailscale(*args, timeout=timeout)
    try:
        return json.loads(raw)
    except ValueError:
        raise ValueError('Tailscale returned invalid JSON') from None


@dataclass(frozen=True)
class Tailnet:
    host: str = ''
    reason: str = ''
    addresses: tuple = ()


def detect(timeout=8):
    try:
        status = tailscale_json('status', '--json', timeout=timeout)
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


def serve_config(timeout=8):
    data = tailscale_json('serve', 'status', '--json', timeout=timeout)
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


def targets_port(target, port):
    if target.startswith('unix:'):
        return False
    if target.isascii() and target.isdecimal():
        return int(target) == port
    url = urlsplit(target if '://' in target else '//' + target)
    return url.port == port


def route_reference_count(config, port):
    """Count every Serve handler that could reach the loopback proxy port."""
    count = 0
    for key in ('Foreground', 'Services'):
        for nested in config_map(config, key).values():
            if not isinstance(nested, dict):
                raise ValueError('Tailscale returned invalid nested Serve status')
            count += route_reference_count(nested, port)
    targets = []
    for server in config_map(config, 'Web').values():
        if not isinstance(server, dict):
            raise ValueError('Tailscale returned invalid Web status')
        for handler in config_map(server, 'Handlers').values():
            if not isinstance(handler, dict):
                raise ValueError('Tailscale returned invalid handler status')
            if isinstance(handler.get('Proxy'), str):
                targets.append(handler['Proxy'])
    for tcp in config_map(config, 'TCP').values():
        if not isinstance(tcp, dict):
            raise ValueError('Tailscale returned invalid TCP status')
        if isinstance(tcp.get('TCPForward'), str):
            targets.append(tcp['TCPForward'])
    # A hostname in another handler can resolve to loopback. Treat the port as
    # reserved across all destinations instead of trusting a DNS lookup.
    return count + sum(targets_port(target, port) for target in targets)


def serve_entry(config, port, host, proxy_port=None):
    """Identify a complete owned handler, a vacant port, or a conflict."""
    tcp, web, funnel = port_entries(config, port)
    if any(funnel.values()):
        return 'funnel'
    for nested in ('Foreground', 'Services'):
        for entry in config_map(config, nested).values():
            if not isinstance(entry, dict):
                raise ValueError('Tailscale returned invalid Serve status')
            if any(port_entries(entry, port)):
                return 'foreign'
    if not tcp and not web and not funnel:
        return 'vacant'
    if proxy_port is not None:
        expected = {f'{host}:{port}': {'Handlers': {'/': {'Proxy': local_url(proxy_port)}}}}
        if tcp == {str(port): {'HTTPS': True}} and web == expected and not funnel:
            return 'matching'
    return 'foreign'


def exclusive_serve(config, port, host, proxy_port):
    return (serve_entry(config, port, host, proxy_port) == 'matching'
            and route_reference_count(config, proxy_port) == 1)


def start_serve(port, proxy_port):
    tailscale('serve', '--bg', f'--https={port}', local_url(proxy_port))


def stop_serve(port):
    tailscale('serve', '--bg', f'--https={port}', '--set-path=/', 'off')


def listening(port):
    try:
        with socket.create_connection(('127.0.0.1', port), timeout=0.3):
            return True
    except OSError:
        return False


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
        if 'lease_id' in share and (
                not isinstance(share['lease_id'], str) or not re.fullmatch(r'[0-9a-f]{32}', share['lease_id'])
                or not preview_connect.valid_port(share.get('proxy_port'))):
            raise ValueError('invalid preview lease')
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


def verified(share):
    return share['verified'] and share.get('verification') == VERIFICATION


def cleanup_reason(port, share, now, tailnet, enabled):
    if share.get('revoked'):
        return 'lease revoked'
    if datetime.fromisoformat(share['expires_at']) <= now:
        return 'expired'
    if not verified(share):
        return 'HTTPS verification incomplete'
    if reason := board_reason(share):
        return reason
    if not enabled:
        return 'preview.tailnet is off'
    if tailnet.host == share['host'] and tailnet.reason:
        return tailnet.reason
    if not listening(port):
        return 'loopback port closed'
    if not preview_lease.ready(share):
        return 'preview lease is no longer forwarding'
    return None


def update_ledger(path, entries, key, share):
    updated = entries.copy()
    if share is None:
        del updated[key]
    else:
        updated[key] = share
    write_ledger(path, updated)
    entries.clear()
    entries.update(updated)


def remove(path, entries, port, tailnet):
    key = str(port)
    share = entries.get(key)
    if not share:
        return 'No kit share on this port'
    if not share.get('revoked'):
        share = {**share, 'revoked': True}
        update_ledger(path, entries, key, share)
    if not tailnet.host or tailnet.host != share['host']:
        raise ValueError('cannot confirm the original Tailscale host; retry with that profile active')
    config = serve_config()
    proxy_port = share.get('proxy_port')
    state = serve_entry(config, port, tailnet.host, proxy_port)
    # Legacy records cannot authorize changing the former direct backend route.
    references = route_reference_count(config, proxy_port or port)
    if state == 'matching':
        stop_serve(port)
        references = route_reference_count(serve_config(), proxy_port)
    if references:
        reason = ('Tailscale Serve conflict: route to the kit proxy remains; lease revoked' if proxy_port
                  else 'Tailscale Serve conflict: legacy direct route requires manual removal')
        if share.get('conflict') != reason:
            update_ledger(path, entries, key, {**share, 'conflict': reason})
        return reason
    update_ledger(path, entries, key, None)
    if state in ('foreign', 'funnel'):
        return 'Foreign Serve or Funnel entry left untouched'
    return 'Share removed' if state == 'matching' else 'Serve entry already absent'


def sweep_locked(path, entries, tailnet, enabled):
    now = store.now()
    retained = {}
    warnings = []
    for key, share in list(entries.items()):
        port = int(key)
        reachable = False
        try:
            reason = cleanup_reason(port, share, now, tailnet, enabled)
            if not reason and tailnet.host == share['host']:
                config = serve_config()
                if not exclusive_serve(config, port, share['host'], share.get('proxy_port')):
                    reason = 'Tailscale Serve changed'
            if reason:
                outcome = remove(path, entries, port, tailnet)
                if outcome.startswith('Tailscale Serve conflict') or outcome.endswith('left untouched'):
                    warnings.append(f'port {port}: {outcome}')
                if key in entries:
                    retained[key] = outcome, False
                continue
            if tailnet.host == share['host']:
                reachable = not tailnet.reason
                reason = ('linked question is open' if share.get('question') else
                          'linked deliverable is open' if share.get('deliverable') else
                          'preview lease is active')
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
        enabled, _, _ = machine.preview_policy()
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
            'tailnet_url': https_url(share['host'], port) if reachable and verified(share) else None}


def share_locked(path, entries, port, scope, *, helper_hint=None, pending_question=False):
    key = str(port)
    enabled, lifetime, reserved_helper = machine.preview_policy()
    tailnet = detect() if enabled or entries else Tailnet()
    _, warnings = sweep_locked(path, entries, tailnet, enabled)
    previous = entries.get(key)
    if port in (8400, reserved_helper, helper_hint):
        raise ValueError('the Impeccable live helper port is reserved and cannot be shared')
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
        result.update(reason=reason, helper_port=helper, view_only=bool(result['tailnet_url']),
                      live_editing=preview_live.editing_notes(port, helper,
                                                            tailnet.host if not tailnet.reason else '',
                                                            tailnet.addresses, shared=bool(result['tailnet_url'])))
        return result

    if previous and previous.get('revoked'):
        return finish(previous.get('conflict') or 'previous lease cleanup is pending')
    if not enabled:
        return finish('preview.tailnet is off')
    if tailnet.reason:
        return finish(tailnet.reason)
    if not listening(port):
        return finish('the loopback port is not listening')
    health = preview_live.helper_status(port)
    if health is not False:
        return finish('the Impeccable live helper must remain on loopback' if health
                      else 'could not rule out an Impeccable live helper on this port')
    if previous and previous['host'] != tailnet.host:
        return finish('the port belongs to a share on a different Tailscale profile')
    identity = preview_lease.listener(port)
    if not identity:
        return finish('could not verify the preview listener with lsof and ps')

    try:
        config = serve_config()
        proxy_port = previous.get('proxy_port') if previous else None
        state = serve_entry(config, port, tailnet.host, proxy_port)
        if state not in ('vacant', 'matching') or (previous and not exclusive_serve(
                config, port, tailnet.host, proxy_port)):
            return finish('port occupied by a foreign Tailscale ' + ('Funnel entry' if state == 'funnel' else 'Serve entry'))
        if previous and previous['backend_listener'] != identity:
            return finish('the backend listener changed; unshare before creating a new lease')
        timestamp = store.now()
        share = {**(previous or {}), **scope, 'host': tailnet.host, 'backend_listener': identity,
                 'created_at': previous['created_at'] if previous else store.iso(timestamp),
                 'expires_at': store.iso(timestamp + timedelta(hours=lifetime)), 'verified': False}
        if pending_question:
            share['pending_board_until'] = store.iso(timestamp + timedelta(seconds=30))
        if helper:
            share['helper_port'] = helper
            share['helper_listener'] = preview_lease.listener(helper)
        else:
            share.pop('helper_port', None)
            share.pop('helper_listener', None)
        if not previous:
            fd = preview_lease.reserve(share)
            try:
                # The worker reads the published lease and inherits the reserved port.
                update_ledger(path, entries, key, share)
                preview_lease.launch(fd, path, port, share)
            finally:
                os.close(fd)
            deadline = time.monotonic() + 4
            while not preview_lease.ready(share) and time.monotonic() < deadline:
                time.sleep(0.05)
            if not preview_lease.ready(share):
                raise ValueError('the preview lease proxy did not start')
            if serve_entry(serve_config(), port, tailnet.host) != 'vacant':
                raise ValueError('Tailscale Serve changed before the lease could be installed')
            start_serve(port, share['proxy_port'])
        preview_verify.verify(https_url(tailnet.host, port), share['lease_id'])
        if (not exclusive_serve(serve_config(), port, tailnet.host, share['proxy_port'])
                or not preview_lease.ready(share)):
            raise ValueError('Tailscale did not install the expected private Serve entry')
        share = {**share, 'verified': True, 'verification': VERIFICATION}
        update_ledger(path, entries, key, share)
    except (OSError, ValueError) as exc:
        if key in entries:
            try:
                outcome = remove(path, entries, port, tailnet)
                if outcome.startswith('Tailscale Serve conflict') or outcome.endswith('left untouched'):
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


def migrate_question_preview(question):
    """Recover the old kit-generated appendix without retaining its links."""
    if 'preview' in question or '\nLocal preview: http://127.0.0.1:' not in question['text']:
        return
    body, separator, appendix = question['text'].rpartition('\n\n')
    if not separator:
        return
    lines = appendix.splitlines()
    labels = ('Tailnet preview (view only): https://', 'Tailnet preview: https://')
    tailnet = lines.pop(0) if lines and lines[0].startswith(labels) else None
    local = re.fullmatch(r'Local preview: http://127\.0\.0\.1:([1-9][0-9]{0,4})', lines.pop(0)) if lines else None
    unavailable = 'Tailnet preview unavailable: '
    reason = lines.pop(0).removeprefix(unavailable) if lines and lines[0].startswith(unavailable) else None
    if (not local or not (tailnet or reason) or not preview_connect.valid_port(port := int(local[1]))
            or any(not line.startswith(('Live editing is host-only.', 'For live editing on your device,',
                                        'Without agent-kit,', 'Manual SSH tunnel: ')) for line in lines)):
        return
    question['text'] = body
    question['preview'] = {'port': port, 'reason': reason}


def project_question_preview(reference, scope, timestamp, review):
    port = reference['port']
    local = local_url(port)
    url = None
    reason = reference.get('reason') or 'Tailnet preview unavailable'
    notes = None
    try:
        enabled, _, _ = machine.preview_policy()
        share = read_ledger(directory()).get(str(port)) if enabled else None
        if share and not all(share.get(key) == value for key, value in scope.items()):
            share = None
        if review and review.get('question_id') == scope['question'] and review.get('design_url'):
            parsed = urlsplit(review['design_url'])
            if parsed.scheme == 'https':
                url, reason = review['design_url'], None
                local = parsed._replace(scheme='http', netloc=f'127.0.0.1:{parsed.port or 443}').geturl()
            else:
                local = review['design_url']
                reason = review.get('design_preview_status') or reason
        elif not enabled:
            reason = 'preview.tailnet is off'
        elif share:
            reason = review_status(port, share, timestamp)
            if reason is None:
                url = https_url(share['host'], port)
        if url and share and (urlsplit(url).port or 443) == port:
            notes = question_editing_notes(port, share)
    except (OSError, ValueError):
        pass
    return {'port': port, 'local_url': local, 'tailnet_url': url, 'view_only': bool(url),
            'reason': reason, 'live_editing': notes,
            **({'origin': reference['origin']} if 'origin' in reference else {})}


def question_editing_notes(port, share):
    helper = share.get('helper_port')
    helper_listener = share.get('helper_listener')
    if not helper or not helper_listener or not preview_lease.ready(share):
        return None
    backend = share.get('backend_listener')
    if (not backend or preview_lease.listener(port) != backend or preview_live.helper_status(helper) is not True
            or preview_lease.listener(helper) != helper_listener):
        return None
    tailnet = detect(timeout=0.65)
    host = tailnet.host if not tailnet.reason and tailnet.host == share['host'] else ''
    return preview_live.editing_notes(port, helper, host, tailnet.addresses, shared=True)


def review_registration(parsed, scope):
    try:
        port = parsed.port or 443
    except ValueError:
        return None
    share = read_ledger(directory()).get(str(port))
    if (share and share['verified'] and all(share.get(key) == value for key, value in scope.items())
            and parsed.netloc == https_url(share['host'], port).removeprefix('https://')):
        return port, share
    return None


def review_status(port, share, timestamp):
    if share.get('revoked') or datetime.fromisoformat(share['expires_at']) <= timestamp:
        return share.get('conflict') or 'Preview lease ended'
    if not verified(share):
        return 'Preview page and assets need verification'
    config = serve_config(timeout=0.65)
    if not exclusive_serve(config, port, share['host'], share.get('proxy_port')):
        return 'Tailscale Serve conflict or route unavailable'
    if not preview_lease.ready(share):
        return 'Preview lease ended'
    return None


def require_review_url(url, scope):
    registration = review_registration(urlsplit(url), scope)
    if not registration:
        raise ValueError('unsafe design URL: HTTPS requires an active kit preview share for this question')
    port, share = registration
    enabled, _, _ = machine.preview_policy()
    tailnet = detect() if enabled else Tailnet()
    if tailnet.reason or tailnet.host != share['host'] or review_status(port, share, store.now()):
        raise ValueError('unsafe design URL: the registered kit preview is unavailable')
    try:
        preview_verify.verify(url, share['lease_id'])
    except ValueError as exc:
        raise ValueError(f'unsafe design URL: {exc}') from None
    current = review_registration(urlsplit(url), scope)
    if not current or current[1].get('lease_id') != share['lease_id'] or review_status(*current, store.now()):
        raise ValueError('unsafe design URL: the registered kit preview changed during verification')
    return review_proof(url, share)


def review_proof(url, share):
    checked = share['lease_id'] + '\0' + preview_verify.request_url(url)
    return hashlib.sha256(checked.encode()).hexdigest()


def project_review_url(url, scope, timestamp, proof):
    status = 'Tailnet preview unavailable'
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        return None, status
    try:
        enabled, _, _ = machine.preview_policy()
        if not enabled:
            status = 'preview.tailnet is off'
        registration = review_registration(parsed, scope) if enabled else None
        if registration:
            status = review_status(*registration, timestamp)
            if status is None:
                if proof == review_proof(url, registration[1]):
                    return url, None
                status = 'Preview page and assets need verification for this URL'
    except (OSError, ValueError):
        pass
    if port and port >= MIN_PORT:
        return parsed._replace(scheme='http', netloc=f'127.0.0.1:{port}').geturl(), status
    return None, status


def slug(value):
    if not store.SLUG.fullmatch(value):
        raise argparse.ArgumentTypeError('expected a lowercase board slug')
    return value


def main(argv):
    if len(argv) == 5 and argv[0] == '_lease':
        return preview_lease.run(int(argv[1]), Path(argv[2]), int(argv[3]), argv[4])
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
                    enabled, _, _ = machine.preview_policy()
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
