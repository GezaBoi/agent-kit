"""Link a repository's local Work Board to a read-only server mirror."""
import argparse
from contextlib import contextmanager
import fcntl
import getpass
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
from urllib.parse import urlsplit
from uuid import uuid4
import warnings

from . import board_export, board_outside, board_server_mockup, board_server_secret
from .board_store import ensure_private, git, identity, repository_key

_LIMIT = 2 * 1024 * 1024
_SLUG = re.compile(r'[a-z0-9][a-z0-9_-]{0,99}\Z')
_TOKEN = re.compile(rb'akm_[A-Za-z0-9_-]{43}\Z')
_ACCOUNT = re.compile(r'[a-f0-9]{64}\Z')
_SOURCE = re.compile(r'[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}\Z')
_PERSON_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,127}\Z')



class MirrorRequestError(ValueError):
    def __init__(self, message, reason):
        super().__init__(message)
        self.reason = reason


def _fingerprint(value):
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)
    return hashlib.sha256(encoded.encode('utf-8')).hexdigest()

def add_parser(verbs):
    server = verbs.add_parser('server', help='manage this repository’s Work Board mirror', allow_abbrev=False)
    actions = server.add_subparsers(dest='server_action', required=True)
    link = actions.add_parser('link', help='opt in to a server mirror', allow_abbrev=False)
    link.add_argument('url')
    link.add_argument('--org', required=True)
    link.add_argument('--project', required=True)
    link.add_argument('--machine', required=True, help='label displayed on the mirror')
    link.add_argument('--credential-file', action='store_true', help='store the token in a private state file')
    link.add_argument('--server-person', help='verified server person ID for the holder of this source')
    link.add_argument('--mockups', choices=('auto', 'static', 'interactive', 'off'), default='auto',
                      help='include declared design files after confirmation (auto uses a dedicated viewer when available)')
    link.add_argument('--test-loopback', action='store_true', help=argparse.SUPPRESS)
    status = actions.add_parser('status', help='show the local binding', allow_abbrev=False)
    status.add_argument('--json', action='store_true')
    mockups = actions.add_parser('mockups', help='change the linked project’s mock-up policy', allow_abbrev=False)
    mockups.add_argument('mode', choices=('auto', 'static', 'interactive', 'off'))
    internal = actions.add_parser('internal', allow_abbrev=False, help=argparse.SUPPRESS)
    internal.add_argument('operation', choices=('scan', 'push', 'approve', 'events', 'ack', 'stream',
                                                'authorize', 'reserve', 'receipt', 'resend'))
    internal.add_argument('--disclosure')
    internal.add_argument('--source')
    internal.add_argument('--sequence', type=int)
    internal.add_argument('--event')
    internal.add_argument('--previous')
    internal.add_argument('--question')
    internal.add_argument('--binding-stdin', action='store_true')
    internal.add_argument('--durable', action='store_true')
    internal.add_argument('--deliverable')
    internal.add_argument('--outcome')
    internal.add_argument('--origin')
    internal.add_argument('--repository', action='append')
    internal.add_argument('--json', action='store_true')
    actions.add_parser('push', help='publish the local board', allow_abbrev=False)
    unlink = actions.add_parser('unlink', help='remove the local binding', allow_abbrev=False)
    unlink.add_argument('--keep-remote', action='store_true', help='keep the published mirror on the server')


def _origin(value, loopback=False):
    if any(ord(char) < 33 or ord(char) > 126 or char in '\\?#' for char in value):
        raise ValueError('expected an HTTPS server origin')
    try:
        parsed = urlsplit(value)
        hostname, port = parsed.hostname, parsed.port
    except ValueError:
        raise ValueError('expected an HTTPS server origin') from None
    local = loopback and parsed.scheme == 'http' and hostname == '127.0.0.1' and port
    if ((parsed.scheme != 'https' and not local) or not hostname or parsed.username is not None
            or parsed.path not in ('', '/') or not re.fullmatch(r'[a-z0-9.-]+|[a-f0-9:]+', hostname)):
        raise ValueError('expected an HTTPS server origin')
    if port == 0:
        raise ValueError('expected an HTTPS server origin')
    host = '[' + hostname + ']' if ':' in hostname else hostname
    suffix = f':{port}' if port is not None and (local or port != 443) else ''
    return f'{parsed.scheme}://{host}{suffix}'


def _check_destination(org, project, machine):
    if not _SLUG.fullmatch(org) or not _SLUG.fullmatch(project):
        raise ValueError('invalid organization or project slug')
    if not machine.strip() or len(machine.strip()) > 100 or any(ord(char) < 32 or ord(char) == 127 for char in machine):
        raise ValueError('invalid machine label')


@contextmanager
def _lock(directory, key):
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(directory / (key + '.lock'), flags, 0o600), 'r+') as guard:
        ensure_private(os.fstat(guard.fileno()), 0o600, stat.S_ISREG)
        fcntl.flock(guard, fcntl.LOCK_EX)
        yield


@contextmanager
def _binding_state(board_directory, root, common, key, *, create):
    parent = board_directory.parent
    directory = parent / 'board-server'
    if directory.is_symlink() or parent.is_symlink():
        raise ValueError('server link state requires a private state directory')
    worktrees = git(root, 'worktree', 'list', '--porcelain', '-z')
    ancestor = directory
    while not ancestor.is_dir() and ancestor != ancestor.parent:
        ancestor = ancestor.parent
    if (worktrees is None or directory.is_relative_to(common) or
            any(directory.is_relative_to(Path(line[9:]).resolve())
                for line in worktrees.split('\0') if line.startswith('worktree ')) or
            git(ancestor, 'rev-parse', '--absolute-git-dir') is not None):
        raise ValueError('server link state must be outside Git repositories')
    if not create and not directory.exists():
        yield None
        return
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    ensure_private(directory.lstat(), 0o700, stat.S_ISDIR)
    with _lock(directory, key):
        yield directory


def _load(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, 'r', encoding='utf-8') as stream:
        ensure_private(os.fstat(stream.fileno()), 0o600, stat.S_ISREG)
        binding = json.load(stream)
    try:
        _check_destination(binding['org'], binding['project'], binding['machine'])
        if (_origin(binding['origin'], binding.get('test_loopback') is True) != binding['origin']
                or not _SOURCE.fullmatch(binding['source']) or not _ACCOUNT.fullmatch(binding['account'])
                or binding['storage'] not in ('keychain', 'file') or type(binding['revision']) is not int
                or binding['revision'] < 0):
            raise ValueError('invalid server binding')
    except (AttributeError, KeyError, TypeError):
        raise ValueError('invalid server binding') from None
    return binding


def _save(path, binding):
    fd, temporary = tempfile.mkstemp(prefix='.binding-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(binding, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _outside_entries(value):
    disclosures = {}
    entry_fields = {'outside_wait': 'outside wait', 'outside_answers': 'outside answer',
                    'waiting_on_others': 'outside wait'}

    def add(identity, label, field):
        display = label if isinstance(label, str) else ''
        if re.search(r'akm_[A-Za-z0-9_-]{43}', display):
            display = ''
        disclosures.setdefault(_fingerprint([identity, display]), set()).add((display, field))

    repository = value.get('repository')
    if isinstance(repository, dict) and isinstance(repository.get('outside_people'), list):
        for person in repository['outside_people']:
            if isinstance(person, dict) and isinstance(name := person.get('name'), str):
                add(['registry', person.get('id') or name], name, 'outside person registry')

    stack = [(value, 'outside-person identity')]
    while stack:
        child, field = stack.pop()
        if isinstance(child, list):
            stack.extend((entry, field) for entry in child)
        elif isinstance(child, dict):
            if child.get('kind') == 'outside':
                add(child.get('id') or child.get('name'), child.get('name'), field)
            if isinstance(name := child.get('outside_person_request'), str):
                add(['request', name], name, 'outside person request')
            records = [('outside wait', child.get('outside_wait'))]
            records.extend(('outside answer', record) for record in (child.get('outside_answers') or []))
            for record_field, record in records:
                if isinstance(record, dict):
                    reference = record.get('for_identity') or record.get('recipient_identity') or {}
                    name = record.get('person') or reference.get('name')
                    add(reference.get('id') or name, name, record_field)
            for key, entry in child.items():
                occurrence = entry_fields.get(key, field)
                if occurrence == 'outside-person identity' and key.endswith('_identity'):
                    occurrence = key.removesuffix('_identity').replace('_', ' ') + ' identity'
                stack.append((entry, occurrence))
    return {key: sorted(labels) for key, labels in sorted(disclosures.items())}


def _disclosure(entries, binding):
    known = binding.get('outside_confirmed')
    if not isinstance(known, list):
        known = []
    return [(key, labels) for key, labels in entries.items() if key not in known]


def _disclosure_labels(entries):
    return [
        ', '.join(dict.fromkeys(f'{name} ({field})' if name else field.capitalize() for name, field in labels))
        for _, labels in entries
    ]


def _disclosure_fingerprint(entries, binding):
    destination = [binding[key] for key in ('origin', 'org', 'project', 'source')]
    return _fingerprint([destination, entries]) if entries else None


def _confirm(prompt):
    if not sys.stdin.isatty():
        raise ValueError('this confirmation requires an interactive terminal')
    return input(prompt + ' [y/N] ').strip().lower() in ('y', 'yes')


def _token(directory, binding):
    token = board_server_secret.read(directory, binding['storage'], binding['account'])
    if not _TOKEN.fullmatch(token) or _account(binding, token) != binding['account']:
        raise ValueError('stored server credential does not match this destination')
    return token.decode('ascii')


def _account(binding, token):
    context = json.dumps([binding['origin'], binding['org']], separators=(',', ':')).encode('ascii')
    return hashlib.sha256(context + b'\0' + token).hexdigest()


def _connection(binding):
    origin = urlsplit(binding['origin'])
    connection_class = http.client.HTTPSConnection if origin.scheme == 'https' else http.client.HTTPConnection
    return connection_class(origin.hostname, origin.port, timeout=8)


def _mirror_path(binding):
    return '/orgs/{org}/projects/{project}/mirrors/{source}'.format(**binding)


def _response(directory, binding, method, target, body=None, *, content_type=None):
    connection = _connection(binding)
    headers = {'Authorization': 'Bearer ' + _token(directory, binding)}
    payload = None
    if content_type:
        headers['Content-Type'] = content_type
        payload = body
    elif body is not None:
        headers['Content-Type'] = 'application/json'
        payload = json.dumps(body, ensure_ascii=False, allow_nan=False).encode('utf-8')
        if len(payload) > _LIMIT:
            raise ValueError('board exceeds the server mirror body limit')
    try:
        connection.request(method, target, payload, headers)
        with connection.getresponse() as response:
            return response.status, response.read(_LIMIT + 1)
    except (OSError, http.client.HTTPException):
        raise MirrorRequestError('server request failed. Check the bound server and retry.', 'offline') from None
    finally:
        connection.close()


def routing_person_id(value):
    if not isinstance(value, str) or not _PERSON_ID.fullmatch(value):
        raise argparse.ArgumentTypeError('expected a server person ID of 1–128 ASCII letters, digits, underscores or hyphens')
    return value


def decision_route(board_directory, repository_key, recipient=None):
    directory = board_directory.parent / 'board-server'
    binding = _load(directory / (repository_key + '.json'))
    if binding is None or not binding.get('server_person'):
        raise ValueError('link this board to a verified server person before routing Decisions')
    if recipient is not None:
        return recipient, 'source_holder' if recipient == binding['server_person'] else 'project_owner'
    status, content = _response(directory, binding, 'GET', _mirror_path(binding) + '/decision-authority')
    if status != 200 or len(content) > _LIMIT:
        raise ValueError('could not verify the project owner. Use --to with the verified person ID.')
    try:
        route = json.loads(content)
    except (ValueError, RecursionError):
        raise ValueError('the linked server returned an invalid Decision route') from None
    if not isinstance(route, dict) or route.get('sourceHolder') != binding['server_person']:
        raise ValueError('the linked server does not recognize this source holder')
    owner = route.get('projectOwner')
    if not isinstance(owner, str) or not _PERSON_ID.fullmatch(owner):
        raise ValueError('the linked project has no verified owner')
    return owner, 'project_owner'


def _request(directory, binding, method, body):
    status, data = _response(directory, binding, method, _mirror_path(binding), body)
    if status == 204:
        return {}
    if status == 401:
        raise MirrorRequestError('the server rejected the credential or project scope', 'credential')
    if status == 403:
        raise MirrorRequestError('this credential does not own the mirror source', 'credential')
    if status == 409:
        raise MirrorRequestError('mirror revision conflict. The remote source changed since the last successful push.', 'conflict')
    if status == 410:
        raise ValueError('the server retired this mirror source')
    if status == 413:
        raise ValueError('board exceeds the server mirror body or record limit')
    if status == 404 and method == 'DELETE':
        return {}
    if status != 200 or len(data) > _LIMIT:
        raise MirrorRequestError(f'server refused the mirror request (HTTP {status})', 'offline' if status >= 500 or status == 429 else 'refused')
    try:
        result = json.loads(data)
        if (type(result['revision']) is not int or result['revision'] < 1
                or not isinstance(result['lastPushed'], str)
                or not re.fullmatch(r'[0-9T:.Z+-]{20,30}', result['lastPushed'])):
            raise ValueError
        return result
    except (ValueError, KeyError, TypeError):
        raise ValueError('server returned an invalid mirror receipt') from None


def _link(args, directory, path, root, board):
    board_outside.reject_contact_details(board, args.machine)
    origin = _origin(args.url, args.test_loopback)
    _check_destination(args.org, args.project, args.machine)
    if args.server_person and not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,127}', args.server_person):
        raise ValueError('invalid server person ID')
    entries = _outside_entries(board)
    questions = sum(len(item.get('questions', ())) for item in board['items'].values())
    print(f'{origin} / {args.org} / {args.project}')
    print(f"{len(board['items'])} deliverables, {len(board.get('goals', {}))} goals, {questions} questions.")
    if entries:
        print('Outside-person entries: ' + '; '.join(_disclosure_labels(entries.items())))
    else:
        print('No structured outside-person entries detected.')
    print('Future pushes send the complete board, including names in free text or extensions and local paths.')
    if args.mockups != 'off':
        print('The first upload of linked mock-ups asks separately because files can contain private information.')
    if args.mockups in ('auto', 'interactive'):
        print('Interactive mock-ups can navigate their own frame and expose mock-up data, viewer IP and timing.')
    if not _confirm('Link this Work Board?'):
        return
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('error', getpass.GetPassWarning)
            token = getpass.getpass('Server token: ').strip().encode('ascii')
    except (UnicodeError, getpass.GetPassWarning):
        raise ValueError('expected a server token entered in a secure terminal') from None
    if not _TOKEN.fullmatch(token):
        raise ValueError('invalid server token')
    storage = 'keychain' if sys.platform == 'darwin' and not args.credential_file else 'file'
    binding = {'origin': origin, 'org': args.org, 'project': args.project, 'source': str(uuid4()),
               'machine': args.machine.strip(), 'revision': 0, 'outside_confirmed': list(entries), 'storage': storage,
               'mockups': args.mockups,
               'checkout': str(root), 'server_person': args.server_person,
               'test_loopback': args.test_loopback}
    binding['account'] = _account(binding, token)
    with _lock(directory, 'credentials'):
        for candidate in directory.glob('*.json'):
            other = _load(candidate)
            if other and other['origin'] != origin and _account(other, token) == other['account']:
                raise ValueError('this credential is already bound to another server origin')
        board_server_secret.store(directory, storage, binding['account'], token)
        _save(path, binding)
    print('Linked. Run agent-kit board server push to publish.')


def _unlink(args, directory, path, binding):
    if not args.keep_remote:
        if not _confirm('Remove the remote mirror and unlink locally?'):
            print('Still linked. Use --keep-remote to unlink locally.')
            return
        _request(directory, binding, 'DELETE', {'revision': binding['revision']})
    with _lock(directory, 'credentials'):
        references = (_load(candidate) for candidate in directory.glob('*.json') if candidate != path)
        if not any(other and other['account'] == binding['account'] and other['storage'] == binding['storage']
                   for other in references):
            board_server_secret.remove(directory, binding['storage'], binding['account'])
        path.unlink()
    print('Unlinked.')



def _mockups(binding, board):
    mode = board_server_mockup.mode_for(binding)
    return board_server_mockup.collect(board, mode) if mode in ('static', 'interactive') else ({}, [])


def _mockup_request_error(status, operation):
    if status == 401:
        return MirrorRequestError('the server rejected the credential or project scope', 'credential')
    if status == 403:
        return MirrorRequestError('this credential does not own the mirror source', 'credential')
    return MirrorRequestError(f'server refused the mock-up {operation} (HTTP {status})',
                              'offline' if status >= 500 or status == 429 else 'refused')


def _mockup_mode(directory, binding, objects):
    if binding.get('mockups', 'auto') != 'auto' or binding.get('mockup_mode'):
        return False
    if not any(mime == 'application/vnd.agent-kit.mockup+json' for mime, _ in objects.values()):
        return False
    status, payload = _response(directory, binding, 'GET', _mirror_path(binding) + '/mockup-mode')
    if status != 200:
        raise _mockup_request_error(status, 'mode request')
    try:
        mode = json.loads(payload)['mode']
        if mode not in ('static', 'interactive'):
            raise ValueError
    except (ValueError, KeyError, TypeError):
        raise ValueError('server returned an invalid mock-up mode') from None
    binding['mockup_mode'] = mode
    if mode == 'interactive':
        binding.pop('mockups_confirmed', None)
    return mode == 'interactive'


def _review(binding, entries, references):
    outside = _disclosure(entries, binding)
    pending_assets = references if not binding.get('mockups_confirmed') else []
    labels = _disclosure_labels(outside)
    labels.extend(f"Mock-up for {ref['deliverable']} / {ref['question']}" for ref in pending_assets)
    fingerprint = _disclosure_fingerprint([outside, pending_assets], binding) if labels else None
    return outside, pending_assets, labels, fingerprint


def _upload_mockups(directory, binding, assets, refs):
    if not assets:
        return []
    target = _mirror_path(binding) + '/assets/'
    status, data = _response(directory, binding, 'POST', target + 'lookup', {'hashes': list(assets)})
    if status != 200:
        raise _mockup_request_error(status, 'lookup')
    found = json.loads(data)
    if not isinstance(found, dict):
        raise ValueError('server returned an invalid mock-up receipt')
    for digest, (mime, contents) in assets.items():
        if digest not in found:
            path = (_mirror_path(binding) + '/bundles/' + board_server_mockup.mode_for(binding) + '/' + digest
                    if mime == 'application/vnd.agent-kit.mockup+json' else target + digest)
            status, data = _response(directory, binding, 'PUT', path, contents, content_type=mime)
            if status != 201:
                raise _mockup_request_error(status, 'upload')
            receipt = json.loads(data)
            found[digest] = receipt.get('hash') if isinstance(receipt, dict) else None
        if not isinstance(found[digest], str) or not _ACCOUNT.fullmatch(found[digest]):
            raise ValueError('server returned an invalid mock-up receipt')
    return [
        {'deliverable': ref['deliverable'], 'question': ref['question'], 'hash': found[ref['input_hash']]}
        for ref in refs
    ]


def _status(binding, board=None):
    if not binding:
        return {'linked': False}
    pending = binding.get('pending_disclosure')
    if pending and board is not None and not board_outside.has_contact_details(board):
        _, refs = _mockups(binding, board)
        outside, assets, entries, fingerprint = _review(binding, _outside_entries(board), refs)
        reviewed = bool(entries and fingerprint == pending)
    else:
        assets, outside, entries, reviewed = [], [], [], False
    return {'linked': True, 'origin': binding['origin'], 'org': binding['org'], 'project': binding['project'],
            'last_pushed': binding.get('last_pushed'), 'pending_since': binding.get('pending_since'),
            'reason': binding.get('pending_reason'), 'disclosure': pending if reviewed else None,
            'disclosure_entries': entries if reviewed else [],
            'disclosure_includes_mockups': reviewed and bool(assets),
            'disclosure_includes_people': reviewed and bool(outside),
            'disclosure_interactive': reviewed and bool(assets) and board_server_mockup.mode_for(binding) == 'interactive'}


def _push(directory, path, binding, board, *, automatic=False, approved=None):
    if board_outside.has_contact_details((board, binding['machine'])):
        from .board_store import iso, now
        binding.setdefault('pending_since', iso(now()))
        binding['pending_reason'] = 'contact-details'
        binding.pop('pending_disclosure', None)
        _save(path, binding)
        if not automatic:
            raise ValueError('remove contact details before publishing Work Board content')
        return
    objects, references = _mockups(binding, board)
    try:
        if _mockup_mode(directory, binding, objects):
            objects, references = _mockups(binding, board)
    except ValueError as exc:
        from .board_store import iso, now
        if 'pending_since' not in binding:
            binding['pending_since'] = iso(now())
        binding['pending_reason'] = getattr(exc, 'reason', 'refused')
        _save(path, binding)
        if not automatic:
            raise
        return
    snapshot = _fingerprint([board, references]) if references else _fingerprint(board)
    entries = _outside_entries(board)
    _, pending_assets, disclosure_labels, disclosure = _review(binding, entries, references)
    if approved and approved != disclosure:
        raise ValueError('server disclosure changed. Review the current board before approving.')
    if (automatic and not approved and snapshot == binding.get('last_snapshot')
            and 'routing_version' in binding):
        if binding.get('pending_since'):
            for field in ('pending_since', 'pending_reason', 'pending_disclosure'):
                binding.pop(field, None)
            _save(path, binding)
        return
    if 'pending_since' not in binding:
        from .board_store import iso, now
        binding['pending_since'] = iso(now())
    if disclosure and not approved:
        binding.update(pending_reason='disclosure', pending_disclosure=disclosure)
        if automatic:
            _save(path, binding)
            return
        print('New entries to disclose: ' + '; '.join(disclosure_labels))
        if pending_assets:
            print('Mock-up files can contain private information.')
            if board_server_mockup.mode_for(binding) == 'interactive':
                print('Interactive mock-ups can navigate their own frame and expose mock-up data, viewer IP and timing.')
        if not _confirm(f"Send the complete board to {urlsplit(binding['origin']).netloc}?"):
            _save(path, binding)
            return
    binding.pop('pending_disclosure', None)
    if disclosure:
        binding['outside_confirmed'] = list(entries)
    if pending_assets:
        binding['mockups_confirmed'] = True
    try:
        attachments = _upload_mockups(directory, binding, objects, references)
        result = _request(directory, binding, 'PUT', {
            'board': board, 'machine': binding['machine'], 'revision': binding['revision'],
            'attachments': attachments, 'routingVersion': 2, 'sourcePerson': binding.get('server_person'),
        })
    except ValueError as exc:
        binding['pending_reason'] = getattr(exc, 'reason', 'refused')
        _save(path, binding)
        if not automatic:
            raise
        return
    binding.update(revision=result['revision'], last_pushed=result['lastPushed'], last_snapshot=snapshot,
                   outside_confirmed=list(entries), routing_version=2 if result.get('routingVersion') == 2 else 1,
                   mockup_refs=[{**ref, 'hash': asset['hash']} for ref, asset in zip(references, attachments)])
    for field in ('pending_since', 'pending_reason', 'pending_disclosure'):
        binding.pop(field, None)
    _save(path, binding)
    if not automatic:
        print(f"Mirror pushed at {result['lastPushed']} (revision {result['revision']}).")


def _scan(board_directory):
    directory = board_directory.parent / 'board-server'
    links = []
    if directory.exists():
        ensure_private(directory.lstat(), 0o700, stat.S_ISDIR)
        for path in directory.glob('*.json'):
            try:
                binding = _load(path)
                if not binding or not binding.get('checkout'):
                    continue
                checkout = Path(binding['checkout'])
                if not checkout.is_absolute():
                    continue
                root, common = identity(checkout)
                key = repository_key(common)
                if path.stem == key:
                    links.append({'key': key, 'checkout': str(root), 'file': key + '.json',
                                  'origin': binding['origin'], 'source': binding['source'],
                                  'receives': bool(binding.get('server_person') and binding['revision']
                                                   and binding.get('routing_version') == 2)})
            except (OSError, ValueError):
                continue
    print(json.dumps({'boards': str(board_directory), 'bindings': str(directory), 'links': links}))



def _decision_binding(args, directory, path):
    from .board import read_payload
    from .board_server_answer import authorize, validate
    try:
        remote = validate(read_payload())
    except (OSError, ValueError, RecursionError):
        raise ValueError('invalid server Decision binding') from None
    if ('displayed_version' not in remote or remote['source'] != args.source or remote['event'] != args.event
            or not isinstance(args.question, str) or not _SLUG.fullmatch(args.question)
            or not isinstance(args.deliverable, str) or not _SLUG.fullmatch(args.deliverable)
            or (args.previous is not None and (not _ACCOUNT.fullmatch(args.previous) or args.previous == args.event))):
        raise ValueError('invalid server Decision binding')
    authorize(remote, directory.parent / 'board', path.stem)
    return remote


def _event_authorization(args, directory, path, binding, remote):
    target = _mirror_path(binding) + '/events'
    if type(args.sequence) is not int or args.sequence <= binding.get('answer_cursor', 0):
        raise ValueError('answer event cursor must advance')
    status, content = _response(directory, binding, 'POST', f'{target}/{args.sequence}/authorize',
                                {'binding': True} if remote else {})
    if status != 200 or len(content) > _LIMIT:
        raise ValueError('answer authorization could not be checked')
    verdict = json.loads(content)
    if not isinstance(verdict, dict) or type(verdict.get('authorized')) is not bool:
        raise ValueError('server returned an invalid answer authorization')
    if not verdict['authorized']:
        return {'authorized': False}
    revision = verdict.get('consentRevision')
    if type(revision) is not int or revision < 0:
        raise ValueError('server returned an invalid answer authorization')
    if not remote:
        return {'authorized': True, 'consentRevision': revision}
    coordinates = verdict.get('binding')
    if not isinstance(coordinates, dict):
        return {'authorized': False}

    def event_id(sequence):
        if type(sequence) is int and sequence > 0:
            return _fingerprint(['work-board-answer', binding['origin'], path.stem, args.source, sequence])
        return None

    expected = {'sequence': args.sequence, 'deliverable': args.deliverable, 'question': args.question,
                'questionVersion': remote['version'], 'displayedVersion': remote['displayed_version'],
                'actor': remote['actor'], 'authorityPerson': remote['actor'], 'authorityKind': remote['authority'],
                'sourcePerson': remote['source_person'], 'consentRevision': remote['consent_revision'],
                'intent': 'decision', 'routingVersion': 2}
    previous = coordinates.get('retryOf')
    if previous is not None and (type(previous) is not int or not 0 < previous < args.sequence):
        return {'authorized': False}
    if (revision != remote['consent_revision'] or event_id(args.sequence) != remote['event'] or event_id(previous) != args.previous
            or any(coordinates.get(key) != value for key, value in expected.items())):
        return {'authorized': False}
    return {'authorized': True, 'consentRevision': remote['consent_revision']}


def _event_action(args, directory, path, binding):
    from .board_server_answer import matching_receipt, verify_pending_receipt
    if (not binding or not binding.get('server_person') or not binding['revision']
            or binding['source'] != args.source):
        raise ValueError('answer link changed or is disabled')
    remote = _decision_binding(args, directory, path) if args.binding_stdin else None
    if args.operation == 'resend':
        from .board_store import context, transaction
        if not remote or not args.previous:
            raise ValueError('resend requires a bound server Decision')
        if not _event_authorization(args, directory, path, binding, remote).get('authorized'):
            print('{"recorded":false}')
            return
        root, common, repo = context(Path.cwd())
        with transaction(directory.parent / 'board', repo, root, common, preserve_repository=True) as board:
            item = board['items'].get(args.deliverable) or {}
            receipts = item.get('delivery_receipts', [])
            existing = next((row for row in receipts if row['id'] == args.event), None)
            if existing:
                recorded = matching_receipt(existing, remote, args.question, receipts, args.previous)
            else:
                original = next((row for row in receipts if row['id'] == args.previous), None)
                candidate = {**original, 'id': args.event, 'retry_of': args.previous} if original else None
                recorded = bool(candidate and matching_receipt(candidate, remote, args.question, receipts, args.previous))
                if recorded:
                    try:
                        verify_pending_receipt(remote, binding, board, item, candidate, receipts)
                    except ValueError:
                        recorded = False
                if recorded:
                    receipts.append({**candidate, 'recipients': [
                        {**recipient, 'status': 'pending'} for recipient in candidate['recipients']
                    ]})
        print(json.dumps({'recorded': recorded}))
        return
    if args.operation == 'receipt':
        if not isinstance(args.event, str) or not _ACCOUNT.fullmatch(args.event):
            raise ValueError('invalid delivery receipt ID')
        board = board_export.read(directory.parent / 'board', path.stem)
        item = board['items'].get(args.deliverable) or {}
        receipts = item.get('delivery_receipts', [])
        receipt = next((row for row in receipts if row['id'] == args.event), None)
        if remote and receipt and (not matching_receipt(receipt, remote, args.question, receipts, args.previous)
                                   or board_outside.has_contact_details(receipt)):
            print('{"receipt":null,"mismatch":true}')
            return
        board_outside.reject_contact_details(receipt)
        result = {'receipt': receipt}
        if remote and receipt:
            result['attempted'] = any((directory / (args.event + suffix)).exists()
                                      for suffix in ('.attempt', '.durable-attempt'))
        print(json.dumps(result))
        return
    if args.operation == 'reserve':
        if not isinstance(args.event, str) or not _ACCOUNT.fullmatch(args.event):
            raise ValueError('invalid delivery attempt ID')
        legacy = directory / (args.event + '.attempt')
        identified = directory / (args.event + '.durable-attempt')
        if legacy.exists():
            print('{"reserved":false}')
            return
        if identified.exists():
            print(json.dumps({'reserved': args.durable}))
            return
        path = identified if args.durable else legacy
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        except FileExistsError:
            print('{"reserved":false}')
        else:
            os.close(fd)
            fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
            print('{"reserved":true}')
        return
    if binding.get('routing_version') != 2:
        raise ValueError('answer link changed or is disabled')
    cursor = binding.get('answer_cursor', 0)
    target = _mirror_path(binding) + '/events'
    if args.operation == 'events':
        status, content = _response(directory, binding, 'GET', f'{target}?after={cursor}&routingVersion=2')
        if status != 200 or len(content) > _LIMIT:
            print(json.dumps({'events': [], 'disconnected': True}))
            return
        result = json.loads(content)
        events = result.get('events') if isinstance(result, dict) else None
        if not isinstance(events, list) or not all(isinstance(event, dict)
                and type(event.get('sequence')) is int for event in events):
            raise ValueError('server returned invalid Work Board answer events')
        for index, event in enumerate(events):
            if board_outside.has_contact_details(event):
                # Preserve the sequence so the dispatcher can acknowledge it without receiving the contact data.
                fields = ('sequence', 'deliverable', 'question', 'questionVersion', 'displayedVersion', 'actor',
                          'routingVersion', 'intent', 'authorityPerson', 'authorityKind', 'sourcePerson',
                          'consentRevision', 'retryOf')
                safe = {key: event[key] for key in fields if key in event
                        and not board_outside.has_contact_details(event[key])}
                safe.update(status='pending', reconcileOnly=True)
                events[index] = safe
        print(json.dumps({'events': events, 'server_person': binding['server_person'], 'cursor': cursor}))
        return
    if type(args.sequence) is not int or args.sequence <= cursor:
        raise ValueError('answer event cursor must advance')
    if args.operation == 'authorize':
        if args.event is not None and not remote:
            print('{"authorized":false}')
            return
        verdict = _event_authorization(args, directory, path, binding, remote)
        if remote and verdict.get('authorized'):
            board = board_export.read(directory.parent / 'board', path.stem)
            item = board['items'].get(args.deliverable) or {}
            receipts = item.get('delivery_receipts', ())
            receipt = next((row for row in receipts if row['id'] == args.event), None)
            try:
                if (not receipt or not matching_receipt(receipt, remote, args.question, receipts, args.previous)
                        or not any(recipient['status'] == 'pending' for recipient in receipt['recipients'])):
                    raise ValueError('no matching pending Decision receipt')
                verify_pending_receipt(remote, binding, board, item, receipt, receipts)
            except ValueError:
                verdict = {'authorized': False}
        print(json.dumps(verdict))
        return
    if args.outcome:
        status, _ = _response(directory, binding, 'PUT', f'{target}/{args.sequence}',
                              {'status': args.outcome, 'routingVersion': 2})
        if status != 204:
            raise ValueError('answer acknowledgement was refused')
    binding['answer_cursor'] = args.sequence
    _save(path, binding)
    print(json.dumps({'cursor': args.sequence}))


def _event_stream(args, board_directory):
    directory = board_directory.parent / 'board-server'
    ensure_private(directory.lstat(), 0o700, stat.S_ISDIR)
    if not args.repository or len(args.repository) > 50:
        raise ValueError('invalid mirror stream subscriptions')
    subscriptions = []
    keys = []
    binding = None
    for key in args.repository:
        if not _ACCOUNT.fullmatch(key):
            raise ValueError('invalid mirror repository key')
        binding = _load(directory / (key + '.json'))
        if (not binding or binding['origin'] != args.origin or not binding.get('server_person')
                or binding.get('routing_version') != 2
                or not binding['revision']):
            raise ValueError('mirror stream subscription changed')
        after = binding.get('answer_cursor', 0)
        status, _ = _response(directory, binding, 'GET', f'{_mirror_path(binding)}/events?after={after}&routingVersion=2')
        if status in (400, 401, 403, 404, 410):
            continue
        if status != 200:
            raise ValueError('server answer stream is unavailable')
        keys.append(key)
        subscriptions.append({**{field: binding[field] for field in ('org', 'project', 'source')},
                              'after': binding.get('answer_cursor', 0), 'token': _token(directory, binding),
                              'routingVersion': 2})
    if not subscriptions:
        raise ValueError('no authorized answer stream subscriptions')
    connection = _connection(binding)
    resume = ','.join(str(subscription['after']) for subscription in subscriptions)
    try:
        connection.request('POST', '/mirror-events/stream', json.dumps({'subscriptions': subscriptions}),
                           {'Content-Type': 'application/json', 'Last-Event-ID': resume})
        with connection.getresponse() as response:
            if response.status != 200 or not response.getheader('Content-Type', '').startswith('text/event-stream'):
                raise ValueError('server refused the answer stream')
            print('{"ready":true}', flush=True)
            while line := response.readline(4097):
                if len(line) > 4096:
                    raise ValueError('server answer stream exceeded its frame limit')
                if line.startswith(b'data: '):
                    indices = json.loads(line[6:])
                    if not isinstance(indices, list) or not all(type(index) is int and 0 <= index < len(subscriptions)
                                                               for index in indices):
                        raise ValueError('invalid server answer stream frame')
                    print(json.dumps({'wake': [keys[index] for index in indices]}), flush=True)
    except (OSError, http.client.HTTPException):
        raise ValueError('server answer stream disconnected') from None
    finally:
        connection.close()

def run(args, board_directory):
    action = args.server_action
    if action == 'internal' and args.operation in ('scan', 'stream'):
        if args.operation == 'scan':
            _scan(board_directory)
        else:
            _event_stream(args, board_directory)
        return
    root, common = identity(Path.cwd())
    key = repository_key(common)
    try:
        with _binding_state(board_directory, root, common, key, create=action == 'link') as directory:
            path = directory / (key + '.json') if directory else None
            binding = _load(path) if path else None
            if action == 'link':
                if binding:
                    raise ValueError('this Work Board is already linked')
                _link(args, directory, path, common.parent if common.name == '.git' else root, board_export.read(board_directory, key))
            elif action == 'status':
                if args.json:
                    board = board_export.read(board_directory, key) if binding and binding.get('pending_disclosure') else None
                    print(json.dumps(_status(binding, board)))
                elif not binding:
                    print('Work Board is not linked.')
                else:
                    print('{origin} / {org} / {project}'.format(**binding))
                    print('Last pushed ' + binding['last_pushed'] if 'last_pushed' in binding else 'No push recorded.')
                    if binding.get('pending_since'):
                        print(f"Copy out of date since {binding['pending_since']} ({binding['pending_reason']}).")
            elif action == 'internal':
                if args.operation in ('events', 'ack', 'authorize', 'reserve', 'receipt', 'resend'):
                    if not path:
                        raise ValueError('this Work Board is not linked')
                    _event_action(args, directory, path, binding)
                    return
                board = None
                if binding:
                    reason = binding.get('pending_reason')
                    if args.operation == 'approve' and not args.disclosure:
                        raise ValueError('approval requires the reviewed disclosure fingerprint')
                    if reason not in ('conflict', 'credential') or args.operation == 'approve':
                        board = board_export.read(board_directory, key)
                        _push(directory, path, binding, board, automatic=True,
                              approved=args.disclosure if args.operation == 'approve' else None)
                print(json.dumps(_status(binding, board)))
            elif not binding:
                raise ValueError('this Work Board is not linked')
            elif action == 'unlink':
                _unlink(args, directory, path, binding)
            elif action == 'mockups':
                previous = board_server_mockup.mode_for(binding)
                binding['mockups'] = args.mode
                binding.pop('mockup_mode', None)
                if previous == 'off' or (previous != 'interactive' and args.mode == 'interactive'):
                    binding.pop('mockups_confirmed', None)
                binding.pop('pending_disclosure', None)
                _save(path, binding)
                _push(directory, path, binding, board_export.read(board_directory, key))
            else:
                _push(directory, path, binding, board_export.read(board_directory, key))
    except (EOFError, KeyboardInterrupt):
        raise ValueError('server link action cancelled') from None
