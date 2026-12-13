"""Poll trusted merge-train failure markers and queue project-scoped Paseo notices."""
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
from urllib.parse import quote

from . import board_store, notifications
from .orchestrator import PROJECT_LABEL, PaseoStartError, bounded_paseo, local_paseo_home

REPO_NAME = r'[A-Za-z0-9-]+/[A-Za-z0-9_.-]+'
ORIGIN = re.compile(r'(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)'
                    rf'({REPO_NAME}?)(?:\.git)?', re.IGNORECASE | re.ASCII)
SHA = re.compile(r'[0-9a-f]{40}')
MARKER = re.compile(r'<!-- agent-kit-merge-train:v1 '
                    r'\{"head":"([0-9a-f]{40})","reason":"(test-failure|merge-conflict)",'
                    r'"run_id":([1-9][0-9]{0,18}),"run_attempt":([1-9][0-9]{0,18})\} -->')
REASONS = {'test-failure': 'Tests failed', 'merge-conflict': 'Merge conflict'}
PAGE_SIZE = 30
MAX_PAGES = 5
ORCHESTRATOR_ROLES = ('Orchestrator', 'orchestrator')


class PollError(ValueError):
    """An error safe to report without exposing child-process output."""


def object_value(value):
    return value if isinstance(value, dict) else {}


def positive_integer(value):
    return type(value) is int and value > 0


def read_json(command, label, *, cwd, env=None, limit=4 * 1024 * 1024):
    try:
        output = bounded_paseo(command, label, cwd=cwd, env=env, timeout=8, limit=limit)
        return json.loads(output)
    except (OSError, ValueError, RecursionError):
        raise PollError(f'{label} failed or returned invalid data') from None


@dataclass(frozen=True)
class Repository:
    root: Path
    name: str
    id: int
    default_branch: str

    def get(self, suffix=''):
        return github_get(self.root, f'repos/{self.name}{suffix}')

    def page(self, endpoint, page, query=''):
        rows = self.get(f'{endpoint}?per_page={PAGE_SIZE}&page={page}{query}')
        if (not isinstance(rows, list) or len(rows) > PAGE_SIZE
                or any(not isinstance(row, dict) for row in rows)):
            raise PollError('GitHub returned an invalid results page')
        return rows

    def pages(self, endpoint, *, cursor, scope, results, deferred, query=''):
        start = cursor_page_start(cursor, scope)
        for page in range(start, start + MAX_PAGES):
            try:
                rows = self.page(endpoint, page, query)
            except PollError:
                save_cursor_page(cursor, scope, page)
                raise
            yield from rows
            if len(rows) < PAGE_SIZE:
                # Cycle back to pick up changes and retry earlier work.
                save_cursor_page(cursor, scope, 1)
                return
        save_cursor_page(cursor, scope, start + MAX_PAGES)
        results[deferred] += 1

    def pull_url(self, number):
        return f'https://github.com/{self.name}/pull/{number}'

    def current_head(self, row, number):
        base = object_value(row.get('base'))
        repository = object_value(base.get('repo'))
        head = object_value(row.get('head')).get('sha')
        if (type(row.get('number')) is int and row['number'] == number
                and row.get('state') == 'open' and row.get('html_url') == self.pull_url(number)
                and base.get('ref') == self.default_branch and type(repository.get('id')) is int
                and repository['id'] == self.id and repository.get('full_name') == self.name
                and isinstance(head, str) and SHA.fullmatch(head)):
            return head
        return None


def github_command(path):
    return ['gh', 'api', '--hostname', 'github.com', '--method', 'GET', path]


def github_get(root, path):
    return read_json(github_command(path), 'GitHub read', cwd=root)


def github_bytes(root, path):
    try:
        return bytes(bounded_paseo(github_command(path), 'GitHub artifact read', cwd=root,
                                   timeout=8, limit=1024 * 1024))
    except (OSError, ValueError):
        raise PollError('GitHub artifact read failed') from None


def origin_name(root):
    # Choose the literal repository config without inherited values or URL rewrites.
    origin = board_store.git(root, 'config', '--local', '--no-includes', '--null', '--get-all', 'remote.origin.url')
    remote = ORIGIN.fullmatch((origin or '').removesuffix('\0'))
    return remote[1] if remote and remote[1].split('/')[1] not in ('.', '..') else ''


def checked_repository(root):
    expected = origin_name(root)
    if not expected:
        raise PollError('poll requires one unambiguous github.com origin')
    row = object_value(github_get(root, f'repos/{expected}'))
    name, identifier, default = row.get('full_name'), row.get('id'), row.get('default_branch')
    if (not isinstance(name, str) or not re.fullmatch(REPO_NAME, name) or name.lower() != expected.lower()
            or row.get('html_url') != f'https://github.com/{name}'
            or not positive_integer(identifier) or not isinstance(default, str) or not default):
        raise PollError('GitHub repository identity did not match the checkout origin')
    return Repository(root, name, identifier, default)


@dataclass(frozen=True)
class Marker:
    reason: str
    run_id: int
    run_attempt: int


def trusted_marker(comment, issue_url, head):
    author = object_value(comment.get('user'))
    body = comment.get('body')
    if (author.get('login') != 'github-actions[bot]' or author.get('type') != 'Bot'
            or comment.get('issue_url') != issue_url or not isinstance(body, str)):
        return None
    markers = [match for line in body.split('\n') if (match := MARKER.fullmatch(line))]
    if len(markers) == 1 and markers[0][1] == head:
        _, reason, run_id, run_attempt = markers[0].groups()
        return Marker(reason, int(run_id), int(run_attempt))
    return None


def board_owners(key, url, number):
    board = board_store.read_board(board_store.board_directory(), key)
    owners = set()
    for item in (board or {}).get('items', {}).values():
        if not isinstance(item, dict):
            raise PollError('Work Board returned invalid PR ownership data')
        pr = object_value(item.get('pr'))
        link = pr.get('url')
        if (type(pr.get('number')) is int and pr['number'] == number
                and isinstance(link, str) and link.lower() == url.lower()):
            owner = item.get('owner')
            if owner is None:
                continue
            if not isinstance(owner, str) or not board_store.AGENT_ID.fullmatch(owner):
                raise PollError('Work Board returned an invalid PR owner')
            owners.add(owner)
    return owners


class Recipients:
    def __init__(self, repository, common):
        self.repository = repository
        self.common = common
        self.key = board_store.repository_key(common)
        self.home = str(local_paseo_home())
        self.env = {key: value for key, value in os.environ.items() if key != 'PASEO_HOST'}

    def command(self, *args):
        return ['paseo', *args, '--home', self.home]

    def read(self, *args):
        return read_json(self.command(*args, '--json'), 'Paseo recipient lookup',
                         cwd=self.repository.root, env=self.env)

    def in_project(self, row):
        cwd = row.get('cwd')
        if not isinstance(cwd, str) or not Path(cwd).is_absolute():
            return False
        common = board_store.git(cwd, 'rev-parse', '--path-format=absolute', '--git-common-dir')
        return (bool(common) and Path(common).resolve() == self.common
                and origin_name(cwd).lower() == self.repository.name.lower())

    def candidates(self, label):
        rows = self.read('ls', '--global', '--all', '--label', label)
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise PollError('Paseo returned an invalid recipient list')
        return [{key.lower(): value for key, value in row.items()} for row in rows]

    def choose(self, number):
        owners = board_owners(self.key, self.repository.pull_url(number), number)
        if owners:
            return (next(iter(owners)), False) if len(owners) == 1 else None

        label = str(number)
        for row in self.candidates(f'pr={label}'):
            labels = object_value(row.get('labels'))
            if (labels.get('pr') == label and labels.get(PROJECT_LABEL, self.key) == self.key
                    and self.in_project(row)):
                identifier = row.get('id')
                if not isinstance(identifier, str) or not board_store.AGENT_ID.fullmatch(identifier):
                    raise PollError('Paseo returned an invalid PR owner')
                owners.add(identifier)

        if owners:
            if len(owners) == 1:
                return next(iter(owners)), False
            return None

        # Use the established project label and Git identity to scope legacy role labels too.
        orchestrators = []
        for role in ORCHESTRATOR_ROLES:
            for row in self.candidates(f'role={role}'):
                labels = object_value(row.get('labels'))
                if (labels.get('role') == role and labels.get(PROJECT_LABEL, self.key) == self.key
                        and not notifications.archived(row) and self.in_project(row)):
                    orchestrators.append(row.get('id'))
            if len(orchestrators) > 1:
                return None
        if len(orchestrators) == 1:
            identifier = orchestrators[0]
            if isinstance(identifier, str) and board_store.AGENT_ID.fullmatch(identifier):
                return identifier, True
        return None

    def confirm(self, recipient, number):
        # Refresh both ownership and the exact agent so stale list rows or ID prefixes cannot route.
        if self.choose(number) != recipient:
            return False
        identifier, fallback = recipient
        row = object_value(self.read('inspect', identifier))
        row = {key.lower(): value for key, value in row.items()}
        labels = object_value(row.get('labels'))
        if (row.get('id') != identifier or row.get('internal') or not self.in_project(row)
                or notifications.archived(row) or labels.get(PROJECT_LABEL, self.key) != self.key):
            return False
        owners = board_owners(self.key, self.repository.pull_url(number), number)
        if fallback:
            if owners or labels.get('role') not in ORCHESTRATOR_ROLES:
                return False
        elif owners:
            if owners != {identifier}:
                return False
        elif labels.get('pr') != str(number):
            return False
        available = str(row.get('status', '')).lower()
        caps = object_value(row.get('capabilities'))
        persistent = caps.get('persistence') is True or caps.get('Persistence') is True
        return (available in ('idle', 'running', 'waiting', 'waiting_for_input', 'initializing', 'starting')
                or (available == 'closed' and persistent))

    def queue(self, identifier, message):
        try:
            bounded_paseo(
                self.command('send', identifier, message, '--behavior', 'queue', '--no-wait'),
                'Paseo queue', cwd=self.repository.root, env=self.env, limit=4096,
            )
        except PaseoStartError:
            return 'unsent'
        except ValueError:
            return 'uncertain'
        # Exit zero acknowledges the CLI request. Queue admission does not confirm delivery.
        return 'queued'


@contextmanager
def locked_state(repository):
    base = board_store.state_home()/'agent-kit'
    directory = base/'merge-train'/f'github-{repository.id}'
    if not directory.is_absolute() or any(
            path.is_symlink() for path in (base, directory.parent, directory)):
        raise PollError('merge-train requires a private and absolute state directory')
    ancestor = next(path for path in directory.parents if path.is_dir())
    if board_store.git(ancestor, 'rev-parse', '--absolute-git-dir') is not None:
        raise PollError('merge-train state must be outside Git worktrees')
    path = ancestor
    for component in directory.relative_to(ancestor).parts:
        path /= component
        path.mkdir(mode=0o700, exist_ok=True)
        sync_directory(path.parent)
    board_store.ensure_private(directory.lstat(), 0o700, stat.S_ISDIR)
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(directory/'poll.lock', flags, 0o600)
    with os.fdopen(fd, 'r+') as lock:
        board_store.ensure_private(os.fstat(lock.fileno()), 0o600, stat.S_ISREG)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield None
        else:
            yield directory


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def verify_provenance(repository, number, head, marker, verifier):
    if verifier is None:
        try:
            from .merge_train_reports import attest_report as verifier
        except ImportError:
            raise PollError('merge-train report verifier is unavailable') from None
    try:
        attest = verifier(repository=repository.name, default_branch=repository.default_branch,
                          number=number, head=head, reason=marker.reason, run_id=marker.run_id,
                          run_attempt=marker.run_attempt,
                          read_json=lambda path: github_get(repository.root, path),
                          read_bytes=lambda path: github_bytes(repository.root, path))
    except PollError:
        raise
    except Exception:
        raise PollError('merge-train report verification failed') from None
    return attest is True


def deliver(repository, recipients, directory, number, head, marker, verifier):
    reason = marker.reason
    path = directory/f'{number}-{head}.json'
    legacy_paths = (directory/f'{number}-{head}-{previous}.json' for previous in REASONS)
    if any(record.is_file() or record.is_symlink() for record in (path, *legacy_paths)):
        # Preserve reservations made before the receipt key stopped including the reason.
        return 'recorded'
    if not verify_provenance(repository, number, head, marker, verifier):
        return 'unverified'
    recipient = recipients.choose(number)
    if recipient is None:
        return 'unrouted'

    fresh = checked_repository(repository.root)
    if (fresh != repository
            or fresh.current_head(object_value(fresh.get(f'/pulls/{number}')), number) != head):
        return 'stale'
    if not recipients.confirm(recipient, number):
        return 'unrouted'

    identifier, _ = recipient
    record = {'recipient': identifier, 'state': 'reserved', 'reason': reason,
              'run_id': marker.run_id, 'run_attempt': marker.run_attempt}
    notifications.save(path, record)
    sync_directory(directory)
    message = f'Merge train for PR #{number} at {head}. {REASONS[reason]}. {repository.pull_url(number)}'
    status = recipients.queue(identifier, message)
    if status == 'unsent':
        path.unlink()
    else:
        notifications.save(path, {**record, 'state': status})
    sync_directory(directory)
    return status


def cursor_page_start(path, scope):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return 1
    with os.fdopen(fd, 'rb') as cursor:
        board_store.ensure_private(os.fstat(cursor.fileno()), 0o600, stat.S_ISREG)
        payload = cursor.read(1025)
    if len(payload) > 1024:
        raise PollError('invalid merge-train pagination cursor')
    saved = object_value(json.loads(payload))
    page = saved.get('page')
    if not positive_integer(page):
        raise PollError('invalid merge-train pagination cursor')
    return page if all(saved.get(key) == value for key, value in scope.items()) else 1


def save_cursor_page(path, scope, page):
    if page == 1:
        if not path.exists():
            return
        path.unlink()
    else:
        notifications.save(path, {**scope, 'page': page})
    sync_directory(path.parent)


def scan_comments(repository, recipients, directory, number, head, verifier, results):
    cursor = directory/f'comments-{number}.cursor'
    seen = set()
    issue_url = f'https://api.github.com/repos/{repository.name}/issues/{number}'
    for comment in repository.pages(f'/issues/{number}/comments', cursor=cursor, scope={'head': head},
                                    results=results, deferred='comment_deferred'):
        marker = trusted_marker(comment, issue_url, head)
        if marker is None or marker in seen:
            continue
        seen.add(marker)
        try:
            status = deliver(repository, recipients, directory, number, head, marker, verifier)
        except (OSError, ValueError, RecursionError, subprocess.TimeoutExpired):
            results['marker_errors'] += 1
        else:
            results[status] += 1


def poll(cwd=None, *, attest_report=None):
    """Run one opt-in pass from a Git worktree and return a CLI exit code."""
    try:
        root, common = board_store.identity(cwd if cwd is not None else Path.cwd())
        repository = checked_repository(root)
        recipients = Recipients(repository, common)
        results = Counter()
        seen_pulls = set()
        with locked_state(repository) as directory:
            if directory is None:
                print('Merge-train poll already in progress.')
                return 0
            query = '&state=open&base=' + quote(repository.default_branch, safe='')
            for pull in repository.pages('/pulls', cursor=directory/'pulls.cursor',
                                         scope={'default_branch': repository.default_branch},
                                         results=results, deferred='pulls_deferred', query=query):
                number = pull.get('number')
                head = repository.current_head(pull, number) if positive_integer(number) else None
                if head is None or number in seen_pulls:
                    continue
                seen_pulls.add(number)
                try:
                    scan_comments(repository, recipients, directory, number, head, attest_report, results)
                except (OSError, ValueError, RecursionError, subprocess.TimeoutExpired):
                    results['comment_errors'] += 1
        if results:
            details = ', '.join(f'{key}={value}' for key, value in sorted(results.items()))
            print(f'Merge-train poll results ({details}).')
        else:
            print('Merge-train poll found no applicable markers.')
        incomplete = ('unsent', 'uncertain', 'comment_errors', 'marker_errors',
                      'comment_deferred', 'pulls_deferred')
        return int(any(results[key] for key in incomplete))
    except PollError as error:
        print(f'Merge-train poll failed. {error}.', file=sys.stderr)
    except (OSError, ValueError, RecursionError, subprocess.TimeoutExpired):
        print('Merge-train poll could not verify the checkout or local state.', file=sys.stderr)
    return 1


if __name__ == '__main__':
    sys.exit(poll())
