"""Classify linked worktrees and archive eligible or explicitly abandoned work."""
import argparse
import datetime as dt
import fnmatch
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile

from generate import BEGIN, END, GUIDE, is_generated_guide, section
from . import board_store
from .machine import disposable, janitor_paths, project_context, worktree_cleanup_mode
from .worktree_merge import OBJECT_ID, archive_blocker, origin_snapshot

REGENERABLE = {'.venv', 'venv', 'node_modules', '__pycache__', '.pytest_cache', '.ruff_cache',
               '.mypy_cache', '.next', '.turbo', 'dist', 'build', 'coverage', '.DS_Store',
               '.build', 'DerivedData', '.cache', '.nuxt', '.svelte-kit', '.vite',
               '.parcel-cache', '.gradle', '.swiftpm', 'htmlcov', '.coverage', 'target', 'uv-cache', '.uv-cache', 'site-packages', '__pypackages__',
               '.tox', '.nox', '.sass-cache', '.dart_tool', '.zig-cache'}
REGENERABLE_TOOL_PATHS = ('.husky/_',)
RECENT_HOURS = 24
PR_LIMIT = 1000
PR_TARGET_LIMIT = 50
TIMEOUT = 30
ARCHIVE_IDENTITY = ('path', 'head', 'branch', 'workspace')
PARENT_AGENT_ID = 'paseo.parent-agent-id'
KEEP_UNTIL = 'agent-kit-keep-until.json'
ROLES = '(?:orchestrator|lead|implementer|reviewer|risk-reviewer|watcher)'
KIT_ADAPTER = re.compile(r'\.(?:claude|codex|agents)/skills/agent-kit-'+ROLES+r'/SKILL\.md|'
                         r'\.claude/commands/agent-kit-'+ROLES+r'\.md')
PRIVATE_OUTPUTS = {'AGENTS.override.md', 'CLAUDE.local.md', GUIDE}
SHARED_OUTPUTS = {'AGENTS.md', 'CLAUDE.md', GUIDE}


class PullRequests(list):
    """Bounded forge results carry whether absence is reliable evidence."""
    def __init__(self, rows, complete=True):
        super().__init__(rows)
        self.complete = complete


def run(command, *, env=None, input=None, check=True, timeout=TIMEOUT, cwd=None, text=True):
    result = subprocess.run(command, capture_output=True, text=text, env=env, input=input, timeout=timeout, cwd=cwd)
    if check and result.returncode:
        # Diagnostics can contain private paths or file contents; keep errors bounded.
        raise ValueError(f'{command[0]} {command[1] if len(command) > 1 else ""} failed (exit {result.returncode})')
    return result


def git_environment(env=None):
    return {**(os.environ if env is None else env), 'GIT_OPTIONAL_LOCKS': '0',
            'GIT_NO_REPLACE_OBJECTS': '1', 'GIT_NO_LAZY_FETCH': '1'}


def git(path, *args, check=True, env=None, input=None, timeout=TIMEOUT, text=True):
    return run(['git', '-C', str(path), *args], check=check, env=git_environment(env), input=input,
               timeout=timeout, text=text)


def worktrees(repo, *, include_main=False):
    rows, row = [], {}
    for field in git(repo, 'worktree', 'list', '--porcelain', '-z').stdout.split('\0'):
        if not field:
            if row:
                rows.append(row)
                row = {}
            continue
        key, _, value = field.partition(' ')
        row[key] = value or True
    if row:
        rows.append(row)
    return rows if include_main else rows[1:]  # The first entry is the main checkout or bare repo.


def repository_overlay(repo):
    if not repo.is_dir():
        raise ValueError(f'checkout is missing or is not a directory: {repo}')
    # A branch-local shared configuration cannot opt the repository back in.
    common = Path(git(repo, 'rev-parse', '--path-format=absolute', '--git-common-dir').stdout.strip()).resolve()
    if git(common, 'rev-parse', '--is-bare-repository').stdout.strip() == 'true':
        root = common
    elif common.name == '.git' and (common.parent/'.git').is_dir():
        root = common.parent
    else:
        root = Path(worktrees(repo, include_main=True)[0]['worktree']).resolve()
    context = project_context(root, check_evidence=False, primary_only=True)
    if context['id'] != str(common):
        raise ValueError('cannot verify the primary repository cleanup policy')
    return root, common, context['overlay']


def kit_paths(common):
    exclude = Path(common)/'info/exclude'
    lines = exclude.read_text().splitlines() if exclude.exists() else []
    marker = '# agent-kit local instruction files'
    if marker not in lines:
        return set()
    return {line.lstrip('/') for line in lines[lines.index(marker)+1:]
            if line.lstrip('/') in PRIVATE_OUTPUTS or KIT_ADAPTER.fullmatch(line.lstrip('/'))}


def regular_bytes(path, limit=1024*1024):
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise ValueError('expected a small regular file')
        data = stream.read(limit+1)
        if len(data) > limit:
            raise ValueError('file exceeds size limit')
        return data


def keep_marker(path):
    git_dir = git(path, 'rev-parse', '--absolute-git-dir').stdout.removesuffix('\n')
    return Path(git_dir)/KEEP_UNTIL


def keep_active(path, marker, *, common=None):
    if not isinstance(marker, dict) or len(marker) != 1:
        raise ValueError('invalid hold')
    if 'date' in marker:
        date = marker['date']
        if not isinstance(date, str) or not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', date):
            raise ValueError('expected a keep-until date in YYYY-MM-DD format')
        return dt.datetime.now(dt.timezone.utc).date() < dt.date.fromisoformat(date)
    reference = marker.get('question')
    identifiers = reference.split('/') if isinstance(reference, str) else []
    if len(identifiers) != 2 or not all(board_store.SLUG.fullmatch(part) for part in identifiers):
        raise ValueError('expected a Board reference in DELIVERABLE/QUESTION format')
    deliverable, question_id = identifiers
    if common is None:
        _, common = board_store.identity(path)
    board = board_store.read_board(board_store.board_directory(), board_store.repository_key(common))
    item = board['items'].get(deliverable) if board else None
    if not isinstance(item, dict):
        raise ValueError('Board deliverable not found in this repository')
    questions = item.get('questions')
    if not isinstance(questions, list) or not all(isinstance(q, dict) for q in questions):
        raise ValueError('invalid Board questions')
    matches = [q for q in questions if q.get('id') == question_id]
    if len(matches) != 1 or 'answer' not in matches[0]:
        raise ValueError('Board question not found or invalid')
    question = matches[0]
    answer, resolution = question['answer'], question.get('resolution')
    for event in (answer, resolution):
        if event is not None:
            if not isinstance(event, dict):
                raise ValueError('invalid Board question state')
            timestamp(event.get('at'))
    return answer is None and resolution is None


def held(path, *, marker=None, common=None):
    try:
        try:
            data = regular_bytes(marker if marker is not None else keep_marker(path), 4096)
        except FileNotFoundError:
            return False
        return keep_active(path, json.loads(data), common=common)
    except (OSError, ValueError, RecursionError, subprocess.TimeoutExpired) as exc:
        raise ValueError('cannot evaluate worktree keep-until marker') from exc


def keep_until(argv):
    p = argparse.ArgumentParser(prog='agent-kit worktrees keep-until', allow_abbrev=False)
    p.add_argument('path', type=Path, help='linked worktree root')
    p.add_argument('until', nargs='?', metavar='DATE|DELIVERABLE/QUESTION',
                   help='UTC date (YYYY-MM-DD) or an open question on this repository’s Board')
    p.add_argument('--clear', action='store_true', help='remove the hold')
    args = p.parse_args(argv)
    if args.clear == (args.until is not None):
        p.error('supply a date or Board question, or use --clear')
    path = args.path.resolve()
    try:
        linked_row(path, path)
        target = keep_marker(path)
        if args.clear:
            target.unlink(missing_ok=True)
        else:
            marker = {'question' if '/' in args.until else 'date': args.until}
            if not keep_active(path, marker):
                raise ValueError('keep-until date has passed or Board question is closed')
            with tempfile.NamedTemporaryFile(mode='w', dir=target.parent, delete=False) as stream:
                temporary = Path(stream.name)
                try:
                    stream.write(json.dumps(marker)+'\n')
                    stream.close()
                    temporary.replace(target)
                finally:
                    temporary.unlink(missing_ok=True)
    except (OSError, ValueError, RecursionError, subprocess.TimeoutExpired) as exc:
        p.error(str(exc))
    return 0


def sync_state(path, common=None):
    from sync import state_path
    if common is None:
        common = Path(git(path, 'rev-parse', '--path-format=absolute', '--git-common-dir').stdout.removesuffix('\n')).resolve()
    try:
        state = json.loads(regular_bytes(state_path(common, path)))
        if isinstance(state, dict) and isinstance(state.get('outputs'), dict):
            return state
    except (OSError, ValueError, RecursionError):
        pass
    return {}


def instruction_outside(data):
    if data.count(BEGIN.encode()) != 1 or data.count(END.encode()) != 1:
        raise ValueError('expected one managed instruction section')
    start, _, managed = data.partition(BEGIN.encode())
    _, end, tail = managed.partition(END.encode())
    if not end:
        raise ValueError('misordered managed instruction section')
    return start, tail


def verified_kit_paths(path, kit, state=None, *, status=None):
    state = sync_state(path) if state is None else state
    shared = state.get('mode') == 'shared'
    if shared and status is None:
        return set()
    recorded = state.get('outputs', {})
    if shared:
        candidates = {name for name in recorded if name in SHARED_OUTPUTS or KIT_ADAPTER.fullmatch(name)}
    elif state.get('mode') == 'private':
        candidates = {name for name in recorded if name in PRIVATE_OUTPUTS or KIT_ADAPTER.fullmatch(name)}
    elif 'mode' not in state:
        # Older private receipts may lack a mode. Require the Git exclude evidence too.
        candidates = kit & recorded.keys()
    else:
        return set()
    verified = set()
    for name in candidates:
        try:
            target = safe_ignored_target(path, name)
            data = regular_bytes(target)
            if hashlib.sha256(data).hexdigest() != recorded[name]:
                continue
            if name == GUIDE and not is_generated_guide(target):
                continue
            if name in ('CLAUDE.local.md', 'AGENTS.override.md'):
                start, tail = instruction_outside(data)
                if tail.strip():
                    continue
                if name == 'CLAUDE.local.md' and start.strip() not in (b'', b'@AGENTS.md'):
                    continue
                if name == 'AGENTS.override.md':
                    source = path/'AGENTS.md'
                    if source.is_symlink() or (source.exists() and not source.is_file()):
                        continue
                    original = regular_bytes(source).rstrip() if source.exists() else b''
                    if start.rstrip() != original:
                        continue
            if name in ('AGENTS.md', 'CLAUDE.md'):
                start, tail = instruction_outside(data)
                if status.get(name) == ' M':
                    old = git(path, 'show', ':'+name, text=False).stdout.decode()
                    if (start, tail) != instruction_outside(section(old, '').encode()):
                        continue
                elif start.strip() or tail.strip():
                    continue
            verified.add(name)
        except (OSError, ValueError):
            continue
    return verified


def release_files(manifest):
    files = manifest['files']
    version = manifest['version']
    if (not isinstance(files, dict) or not isinstance(version, str)
            or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]*', version)
            or hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest() != manifest['hash']):
        raise ValueError('invalid release manifest')
    return files


def installed_receipt_matches(manifest, raw):
    from sync import locations
    installed = locations()[1]/f"{manifest['version']}-{manifest['hash'][:16]}"/'MANIFEST.json'
    try:
        return regular_bytes(installed) == raw
    except (OSError, ValueError):
        return False


def indexed_digest_matches(path, name, digest):
    blob = git(path, 'show', ':'+name, check=False, text=False)
    return not blob.returncode and hashlib.sha256(blob.stdout).hexdigest() == digest


def verified_vendor_deletions(path, candidates, receipt, current_files):
    if not candidates:
        return set()
    previous_raw = git(path, 'show', ':'+receipt, check=False, text=False)
    if previous_raw.returncode:
        return set()
    try:
        previous = json.loads(previous_raw.stdout)
        previous_files = release_files(previous)
        if not installed_receipt_matches(previous, previous_raw.stdout):
            return set()
    except (ValueError, TypeError, KeyError, RecursionError):
        return set()
    verified = set()
    for name in candidates:
        relative = name.removeprefix('.agent-kit/')
        if relative in current_files or relative not in previous_files:
            continue
        if indexed_digest_matches(path, name, previous_files[relative]):
            verified.add(name)
    return verified


def verified_vendor_paths(path, state, changed, ignored):
    prefix = '.agent-kit/'
    touched = {name for name in changed if name.startswith(prefix)}
    hidden = [name for name in ignored if name.startswith(prefix)]
    if not touched and not hidden:
        return set()
    receipt = prefix+'MANIFEST.json'
    try:
        raw = regular_bytes(safe_ignored_target(path, receipt))
        manifest = json.loads(raw)
        files = release_files(manifest)
        if manifest['version'] != state.get('version') or manifest['hash'] != state.get('hash'):
            return set()
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        return set()
    verified = set()
    for name, digest in files.items():
        target = prefix+name
        if not (target in touched or any(target == entry or
                                        entry.endswith('/') and target.startswith(entry) for entry in hidden)):
            continue
        if not name or Path(name).is_absolute() or Path(name).as_posix() != name or '..' in Path(name).parts:
            continue
        try:
            file = safe_ignored_target(path, target)
            if hashlib.sha256(regular_bytes(file, limit=16*1024*1024)).hexdigest() == digest:
                verified.add(target)
        except (OSError, ValueError):
            continue
    # The release hash binds the file map, but the manifest itself includes
    # additional metadata. Verify that file against the installed receipt.
    if installed_receipt_matches(manifest, raw):
        verified.add(receipt)
        removed = {name for name in touched if changed[name] == ' D'}
        verified.update(verified_vendor_deletions(path, removed, receipt, files))
    return verified


def report_changes(path, changed, synced):
    # Only untracked and unstaged changes may be hidden. A hash
    # match does not attest staged data, file type changes, or mode changes.
    unstaged = {name: code for code, name in changed if code in (' M', ' D') and name in synced}
    verified = set()
    if unstaged:
        entries = git(path, '--literal-pathspecs', 'ls-files', '--stage', '-z', '--', *unstaged).stdout
        for entry in entries.split('\0'):
            if not entry:
                continue
            metadata, name = entry.split('\t', 1)
            mode = metadata.split()[0]
            if unstaged[name] == ' D':
                if mode in ('100644', '100755'):
                    verified.add(name)
                continue
            try:
                current = (path/name).lstat().st_mode
            except FileNotFoundError:
                continue
            if stat.S_ISREG(current) and mode == ('100755' if current & stat.S_IXUSR else '100644'):
                verified.add(name)
    return [(code, name) for code, name in changed
            if not (code == '??' and name in synced or code in (' M', ' D') and name in verified)]


def timestamp(value):
    if not isinstance(value, str):
        raise ValueError('invalid agent activity timestamp')
    parsed = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
    if parsed.tzinfo is None:
        raise ValueError('agent activity timestamp has no timezone')
    return parsed.timestamp()


def agents_by_path(now=None, workspaces=None, auto_hours=RECENT_HOURS, live=None):
    """Include archived agents' activity, but only active records can block removal."""
    directory = Path(os.environ.get('PASEO_HOME') or Path.home()/'.paseo')/'agents'
    if not directory.is_dir():
        raise ValueError('Paseo agents directory missing; cannot verify blockers')
    rows = []
    for path in sorted(directory.rglob('*.json')):
        try:
            row = json.loads(path.read_text())
            if not isinstance(row, dict) or not isinstance(row.get('labels') or {}, dict):
                raise ValueError()
            archived = any(row.get(k) for k in ('archived', 'archivedAt', 'archived_at'))
            if not row.get('cwd'):
                if live is not None and not archived:
                    raise ValueError()
                continue
            if not isinstance(row['cwd'], str) or any(row.get(key) is not None and not isinstance(row[key], str)
                    for key in ('id', 'status', 'lastStatus')):
                raise ValueError()
            row = dict(row)
            row['_archived'] = archived
            row['_seen'] = max((timestamp(row[k]) for k in
                                ('lastActivityAt', 'updatedAt', 'createdAt') if row.get(k)), default=None)
            rows.append(row)
        except (OSError, ValueError, TypeError):
            raise ValueError('unreadable agent record: '+str(path)) from None
    if live is not None:
        active = [row for row in rows if not row['_archived']]
        if any(not valid_paseo_id(row.get('id')) for row in active):
            raise ValueError('persisted active agent ID is missing or invalid')
        persisted = {row['id']: row for row in active}
        if len(persisted) != len(active):
            raise ValueError('duplicate persisted active agent IDs')
        for row in persisted.values():
            row['_unknown'] = True
        for item in live:
            row = persisted.get(item['id'])
            same_cwd = row and Path(row['cwd']).resolve() == Path(item['cwd']).resolve()
            saved_workspace = row and (row.get('workspaceId') or row.get('workspace_id'))
            if same_cwd and (not saved_workspace or saved_workspace == item.get('workspaceId')):
                row.update(status=item.get('status'), workspaceId=item.get('workspaceId'),
                           _live_labels=item.get('labels'), _live_title=item.get('title'),
                           _live_name=item.get('name'), _unknown=False)
            else:
                rows.append(dict(item, _archived=False, _unknown=bool(row), _seen=None))
    workspaces = workspaces or {}
    now_seconds = (now or dt.datetime.now(dt.timezone.utc)).timestamp()
    identity_cache = {}
    root_cache = {}

    def worktree_root(row):
        cwd = str(Path(row['cwd']).resolve())
        if cwd not in root_cache:
            root = git(cwd, 'rev-parse', '--show-toplevel', check=False)
            root_cache[cwd] = str(Path(root.stdout.strip()).resolve()) if root.returncode == 0 else cwd
        return root_cache[cwd]

    def workspace_identity(row):
        explicit = row.get('workspaceId') or row.get('workspace_id')
        if explicit:
            return str(explicit)
        if live is not None:
            return None
        cwd = Path(row['cwd']).resolve()
        if cwd not in identity_cache:
            containing = [(Path(directory), identifiers) for directory, identifiers in workspaces.items()
                          if Path(directory) == cwd or Path(directory) in cwd.parents]
            identifier = None
            if containing:
                _, identifiers = max(containing, key=lambda item: len(item[0].parts))
                if isinstance(identifiers, str):
                    identifiers = [identifiers]
                if len(identifiers) == 1:
                    identifier = identifiers[0]
            identity_cache[cwd] = identifier
        return identity_cache[cwd]

    def identity(row):
        if identifier := workspace_identity(row):
            return ('workspace', identifier)
        return ('path', worktree_root(row))

    def orchestrator(row):
        names = [row.get(key) for key in ('title', 'name', '_live_title', '_live_name')]
        roles = [(row.get(key) or {}).get('role') for key in ('labels', '_live_labels')]
        return any(isinstance(value, str) and 'orchestrat' in value.lower() for value in names+roles)

    children = {}
    for child in rows:
        if child['_archived']:
            continue
        labels = (child.get('labels') or {}, child.get('_live_labels') or {})
        parents = [entry[PARENT_AGENT_ID] for entry in labels if entry.get(PARENT_AGENT_ID)]
        if live is not None and not all(valid_paseo_id(parent) for parent in parents):
            raise ValueError('invalid Paseo parent agent ID')
        for parent in {str(parent) for parent in parents}:
            children.setdefault(parent, []).append(child)

    def live_elsewhere(parent, child):
        parent_identity, child_identity = identity(parent), identity(child)
        if (parent_identity == child_identity or
                ('path' in (parent_identity[0], child_identity[0]) and worktree_root(parent) == worktree_root(child))):
            return False
        return (orchestrator(child) or child.get('_unknown') or
                bool({'running', 'initializing'} & {child.get('status'), child.get('lastStatus')})
                or child['_seen'] is None or now_seconds-child['_seen'] < auto_hours*3600)

    found = {}
    for row in rows:
        blockers = []
        if not row['_archived']:
            statuses = {row.get('status'), row.get('lastStatus')}
            if live is not None and (row.get('_unknown') or row.get('status') not in ('idle', 'closed', 'running', 'initializing')):
                blockers.append('agent status cannot be verified')
            for state in ('running', 'initializing'):
                if state in statuses:
                    blockers.append('agent '+state)
            if orchestrator(row):
                blockers.append('orchestrator')
            dependents = children.get(row.get('id'), [])
            if live is not None and dependents:
                owner = workspace_identity(row)
                if not owner or any(workspace_identity(child) != owner for child in dependents):
                    blockers.append('agent has children outside the archive workspace')
            elif any(live_elsewhere(row, child) for child in dependents):
                blockers.append('agent with live children')
            if row['_seen'] is None:
                blockers.append('agent activity time unknown')
        title = row.get('_live_title') or row.get('_live_name') or row.get('title') or row.get('name')
        found.setdefault(str(Path(row['cwd']).resolve()), []).append({
            'seen': row['_seen'], 'blockers': blockers, 'active': not row['_archived'],
            'workspace': workspace_identity(row) if not row['_archived'] else None,
            'id': row.get('id'), 'title': title if isinstance(title, str) else None,
        })
    return found


def workspaces_by_path():
    result = run(['paseo', 'workspace', 'ls', '--json', '--background'])
    try:
        rows = json.loads(result.stdout)
        if isinstance(rows, dict):
            rows = rows['workspaces']
        if not isinstance(rows, list):
            raise ValueError()
        found, seen = {}, set()
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get('cwd'), str) or not Path(row['cwd']).is_absolute():
                raise ValueError()
            identifier = row.get('workspaceId')
            if not valid_paseo_id(identifier) or identifier in seen:
                raise ValueError()
            seen.add(identifier)
            found.setdefault(str(Path(row['cwd']).resolve()), []).append(identifier)
        return found
    except (KeyError, TypeError, ValueError):
        raise ValueError('invalid Paseo workspace ownership response') from None


def discover(auto_hours=RECENT_HOURS):
    errors = []
    try:
        owners = workspaces_by_path()
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        owners = {}
        errors.append('ownership discovery failed: '+str(exc))
    try:
        agents = agents_by_path(workspaces=owners, auto_hours=auto_hours)
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        agents = {}
        errors.append('agent discovery failed: '+str(exc))
    return agents, owners, errors


def paseo_rows(command):
    rows = json.loads(run(['paseo', *command], timeout=10).stdout)
    if not isinstance(rows, list) or len(rows) > 20_000:
        raise ValueError('invalid Paseo list response')
    seen = set()
    for row in rows:
        if not isinstance(row, dict) or not valid_paseo_id(row.get('id')) or row['id'] in seen:
            raise ValueError('invalid or ambiguous Paseo record')
        cwd = row.get('cwd')
        if not isinstance(cwd, str):
            raise ValueError('missing Paseo working directory')
        # The installed agent list abbreviates paths under the local home.
        path = Path(cwd).expanduser() if cwd == '~' or cwd.startswith('~/') else Path(cwd)
        if not path.is_absolute():
            raise ValueError('Paseo working directory is not absolute')
        row['cwd'] = str(path)
        workspace = row.get('workspaceId')
        if workspace is not None and not valid_paseo_id(workspace):
            raise ValueError('invalid Paseo workspace ID')
        seen.add(row['id'])
    return rows


def valid_paseo_id(value):
    return isinstance(value, str) and bool(re.fullmatch(r'[A-Za-z0-9_.-]+', value))


def automatic_runtime(auto_hours):
    errors = []
    if os.environ.get('PASEO_HOST'):
        return {}, {}, [], ['automatic cleanup requires the local Paseo daemon']
    try:
        owners = workspaces_by_path()
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        owners = {}
        errors.append('ownership discovery failed: '+str(exc))
    try:
        live = paseo_rows(['ls', '--global', '--background', '--json'])
        if any(not isinstance(row.get('labels') or {}, dict)
               or not isinstance(row.get('status'), str) for row in live):
            raise ValueError('invalid live agent state')
        agents = agents_by_path(workspaces=owners, auto_hours=auto_hours, live=live)
    except (OSError, TypeError, ValueError, subprocess.TimeoutExpired) as exc:
        agents = {}
        errors.append('agent discovery failed: '+str(exc))
    try:
        terminals = paseo_rows(['terminal', 'ls', '--all', '--json'])
        if any(row.get('workspaceId') is None for row in terminals):
            raise ValueError('terminal workspace is missing')
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        terminals = []
        errors.append('terminal discovery failed: '+str(exc))
    return agents, owners, terminals, errors


def pull_requests(repo, warnings, branches=()):
    """One bounded request per repository per invocation, reused for every worktree."""
    try:
        result = run(['gh', 'pr', 'list', '--state', 'all', '--limit', str(PR_LIMIT),
                      '--json', 'headRefName,headRefOid,state'], env={**os.environ, 'GH_PROMPT_DISABLED': '1',
                                                                 'GH_PAGER': 'cat'}, timeout=20, cwd=repo)
        rows = json.loads(result.stdout)
        if not isinstance(rows, list):
            raise ValueError('invalid PR response')
        for row in rows:
            if (not isinstance(row, dict) or not isinstance(row.get('headRefName'), str)
                    or not re.fullmatch(r'[0-9a-fA-F]{40,64}', str(row.get('headRefOid', '')))
                    or row.get('state') not in ('OPEN', 'MERGED', 'CLOSED')):
                raise ValueError('invalid PR metadata')
        complete = len(rows) < PR_LIMIT
        resolved = 0
        if not complete:
            matched = {row['headRefName'] for row in rows}
            unmatched = list(dict.fromkeys(branch for branch in branches
                                           if branch and branch != 'detached' and branch not in matched))
            for branch in unmatched[:PR_TARGET_LIMIT]:
                try:
                    targeted = run(['gh', 'pr', 'list', '--state', 'all', '--head', branch,
                                    '--limit', '5', '--json', 'headRefName,headRefOid,state'],
                                   env={**os.environ, 'GH_PROMPT_DISABLED': '1', 'GH_PAGER': 'cat'},
                                   timeout=20, cwd=repo)
                    found = json.loads(targeted.stdout)
                    if not isinstance(found, list):
                        raise ValueError('invalid PR response')
                    for row in found:
                        if (not isinstance(row, dict) or not isinstance(row.get('headRefName'), str)
                                or not re.fullmatch(r'[0-9a-fA-F]{40,64}', str(row.get('headRefOid', '')))
                                or row.get('state') not in ('OPEN', 'MERGED', 'CLOSED')):
                            raise ValueError('invalid PR metadata')
                    rows.extend(found)
                    resolved += 1
                except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
                    warnings.append(f'GitHub targeted PR lookup failed for {branch}; using Git-only merge checks: {exc}')
            if len(unmatched) > PR_TARGET_LIMIT:
                warnings.append(f'GitHub targeted PR lookup cap reached at {PR_TARGET_LIMIT}; '
                                f'{len(unmatched) - PR_TARGET_LIMIT} branches use Git-only merge checks')
            warnings.append(f'GitHub PR results truncated at {PR_LIMIT}; resolved {resolved} unmatched branches '
                            'with targeted lookups; remaining branches use Git-only merge checks')
        return PullRequests(rows, complete=complete)
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        warnings.append('GitHub PR lookup unavailable; using Git-only merge checks: '+str(exc))
        return None


def ancestor(path, head, other):
    result = git(path, 'merge-base', '--is-ancestor', head, other, check=False)
    if result.returncode not in (0, 1):
        raise ValueError('cannot verify commit ancestry')
    return result.returncode == 0


def integrated(path, head, base, *, require_base=False):
    resolved = git(path, 'rev-parse', '--verify', '--quiet', '--end-of-options', base+'^{commit}', check=False)
    if resolved.returncode not in (0, 1) or resolved.returncode and require_base:
        raise ValueError('cannot verify base commit')
    if resolved.returncode:
        return False
    base_commit = resolved.stdout.strip()
    if ancestor(path, head, base_commit):
        return True
    # Exploratory inventory retains the traditional Git-only fallback.
    if git(path, 'rev-list', '--merges', '-1', base_commit+'..'+head).stdout:
        return False
    return not any(line.startswith('+') for line in git(path, 'cherry', base_commit, head).stdout.splitlines())


def pr_state(path, branch, head, prs):
    if prs is None:
        return 'unavailable'
    matched = []
    for row in prs:
        if row['headRefName'] == branch and (head == row['headRefOid'] or ancestor(path, head, row['headRefOid'])):
            matched.append(row['state'])
    return next((state for state in ('OPEN', 'MERGED', 'CLOSED') if state in matched),
                None if getattr(prs, 'complete', True) else 'unavailable')


def matches(name, patterns):
    """Globs match a relative path or one of its containing directories."""
    parts = Path(name.rstrip('/')).parts
    prefixes = ['/'.join(parts[:i]) for i in range(1, len(parts)+1)]
    return any(fnmatch.fnmatchcase(prefix, pattern.rstrip('/')) for prefix in prefixes for pattern in patterns)


def is_disposable(name, extra, default_discard=True):
    parts = Path(name.rstrip('/')).parts
    return (matches(name, extra) or default_discard and
            (bool(set(parts) & REGENERABLE) or matches(name, REGENERABLE_TOOL_PATHS)
             or any(fnmatch.fnmatchcase(part, '*.tsbuildinfo') for part in parts)))


def checkout_git(path, metadata, *args):
    options = (f'--git-dir={metadata}', f'--work-tree={path}') if metadata is not None else ()
    return git(path, *options, *args)


def status_paths(path, *, metadata=None):
    entries = checkout_git(path, metadata, 'status', '--porcelain=v1', '-z', '--ignored=matching', '--untracked-files=all',
                  '--ignore-submodules=none').stdout.split('\0')
    changed, ignored = [], []
    i = 0
    while i < len(entries):
        entry = entries[i]
        i += 1
        if not entry:
            continue
        if len(entry) < 4:
            raise ValueError('invalid Git status')
        code, name = entry[:2], entry[3:]
        if code == '!!':
            ignored.append(name)
        else:
            changed.append((code, name))
            if 'R' in code or 'C' in code:
                if i >= len(entries) or not entries[i]:
                    raise ValueError('invalid Git rename status')
                i += 1
    return changed, ignored


def identical_file(target, main, name):
    if main is None:
        return False
    reference = main/name
    try:
        # Do not follow symlinked reference directories outside the main checkout.
        if not reference.resolve().is_relative_to(main):
            return False
        if not all(stat.S_ISREG(file.lstat().st_mode) for file in (target, reference)):
            return False
        with target.open('rb') as candidate, reference.open('rb') as original:
            return hashlib.file_digest(candidate, 'sha256').digest() == hashlib.file_digest(original, 'sha256').digest()
    except (OSError, RuntimeError):
        return False


def ignored_paths(path, entries, kit, extra, *, preserve=(), identical=(), main=None, default_discard=True):
    data, regenerated = [], []
    # A literal prefix rules out unrelated directories even with fnmatch's
    # slash-spanning wildcards. Ambiguous patterns require descent.
    prefixes = [re.split(r'[*?\[]', pattern, maxsplit=1)[0] for pattern in preserve]

    def visit(name, inherited=False):
        clean = name.rstrip('/')
        target = path/clean
        if matches(clean, preserve):
            data.append(name)
        elif clean in identical:
            (regenerated if identical_file(target, main, clean) else data).append(name)
        else:
            kit_output = clean in kit and (clean != GUIDE or is_generated_guide(target))
            disposable_path = inherited or kit_output or is_disposable(clean, extra, default_discard)
            directory = not target.is_symlink() and target.is_dir()
            prefix = clean+'/'
            inspect_children = any(prefix.startswith(part) or part.startswith(prefix) for part in prefixes)
            inspect_children |= any(item.startswith(prefix) for item in identical)
            if directory and (not disposable_path or inspect_children):
                for child in sorted(target.iterdir()):
                    visit(child.relative_to(path).as_posix()+('/' if child.is_dir() and not child.is_symlink() else ''),
                          disposable_path)
            else:
                (regenerated if disposable_path else data).append(name)

    for entry in entries:
        visit(entry)
    return sorted(data), sorted(regenerated)


def safe_ignored_target(path, name):
    target = path/name.rstrip('/')
    if any(parent.is_symlink() for parent in target.parents if parent.is_relative_to(path)):
        raise ValueError('symlink ancestor in ignored data: '+name)
    return target


def nested_ignored_repository(path, names):
    # A default disposable directory may contain a standalone repository,
    # submodule, or linked worktree. A workspace archive can force-delete it.
    def raise_error(error):
        raise error

    for name in names:
        target = safe_ignored_target(path, name)
        if target.name.casefold() == '.git':
            return name
        if target.is_symlink() or not target.is_dir():
            continue
        for directory, subdirs, files in os.walk(target, followlinks=False, onerror=raise_error):
            entries = {entry.casefold() for entry in (*subdirs, *files)}
            if '.git' in entries or {'head', 'objects', 'refs'} <= entries:
                return Path(directory).relative_to(path).as_posix()
    return None


REMOTE_FILESYSTEMS = {b'smbfs', b'afpfs', b'nfs', b'nfs4', b'webdav', b'davfs',
                      b'cifs', b'smb3', b'fuse.sshfs', b'fuse.davfs', b'autofs'}


def mounted_filesystems():
    result = subprocess.run(['mount'], cwd='/', capture_output=True, check=True, timeout=5)
    mounts = []
    if result.stderr or not result.stdout:
        raise ValueError('cannot read mount table')
    for line in result.stdout.splitlines():
        # BSD mount places the filesystem type first in the parenthesized options.
        pattern = (rb'(.+) on (/.*) \(([^,)]+)(?:,.*)?\)' if sys.platform == 'darwin'
                   else rb'(.+) on (/.*) type (\S+) \(.*\)')
        record = re.fullmatch(pattern, line)
        if record is None:
            raise ValueError('cannot read mount table')
        source, mountpoint, filesystem = record.groups()
        if sys.platform != 'darwin':
            mountpoint = re.sub(rb'\\([0-7]{3})', lambda m: bytes([int(m[1], 8)]), mountpoint)
        mounts.append((source, mountpoint, filesystem))
    return mounts


def expected_lsof_stderr(stderr, mounts, skip_stat):
    for source, mountpoint, filesystem in mounts:
        warning = b"lsof: WARNING: can't stat() "+filesystem+b' file system '+mountpoint
        detail = (rb'\n +Output information may be incomplete\.\n'
                  rb' +assuming "dev=[0-9a-fA-F]+" from mount table\n')
        if skip_stat:
            # Darwin's lsof reports deliberately skipped lookups, including
            # local mount metadata. Cwd names come from the process file records.
            notice = b'lsof: avoiding stat('+mountpoint+b'): -b was specified.\n'
            stderr = re.sub(rb'(?m)^'+re.escape(notice+warning)+detail, b'', stderr, count=1)
            for target in (source, mountpoint):
                for operation in (b'readlink', b'stat'):
                    notice = b'lsof: avoiding '+operation+b'('+target+b'): -b was specified.\n'
                    stderr = re.sub(rb'(?m)^'+re.escape(notice), b'', stderr, count=1)
        if filesystem in REMOTE_FILESYSTEMS:
            stderr = re.sub(rb'(?m)^'+re.escape(warning)+detail, b'', stderr, count=1)
    return not stderr


def process_cwds():
    """Read cwd paths and excluded mounts. None indicates verification failed."""
    try:
        mounts = mounted_filesystems()
        remote = [name for _, name, filesystem in mounts if filesystem in REMOTE_FILESYSTEMS]
        excluded = {Path(os.fsdecode(name)) for name in remote}
        command = ['lsof', '-d', 'cwd', '-F0pfn']
        # Apple's lsof lacks per-mount -e. Its -b skips blocking filesystem calls.
        skip_stat = bool(remote) and sys.platform == 'darwin'
        if skip_stat:
            command.append('-b')
        else:
            for name in remote:
                command.extend(('-e', os.fsdecode(name)))
        result = subprocess.run(command, cwd='/', capture_output=True, check=True, timeout=5)
        if not result.stdout or not expected_lsof_stderr(result.stderr, mounts, skip_stat):
            return None
        paths = set()
        end = 0
        for record in re.finditer(rb'p([0-9]+)\0\nfcwd\0n(/[^\0]*)\0\n', result.stdout):
            if record.start() != end:
                return None
            end = record.end()
            if int(record[1]) != os.getpid():
                name = record[2]
                # lsof can escape control characters with backslashes or caret
                # notation, making a literal path comparison unreliable.
                if b'\\' in name or b'^' in name:
                    return None
                cwd = Path(os.fsdecode(name))
                if not any(cwd.is_relative_to(mount) for mount in excluded):
                    paths.add(cwd.resolve())
        mountpoints = {Path(os.fsdecode(name)) for _, name, _ in mounts}
        return (paths, excluded, mountpoints) if end == len(result.stdout) else None
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError):
        return None


def process_blocker(path, cwds, *, mount_sensitive=False):
    if cwds is None:
        return 'cannot verify processes'
    paths, excluded, mountpoints = cwds
    if mount_sensitive and any(mount.is_relative_to(path) for mount in mountpoints):
        return 'mounted filesystem at or inside worktree'
    if any(path.is_relative_to(mount) or mount.is_relative_to(path) for mount in excluded):
        return 'cannot verify processes'
    if any(cwd.is_relative_to(path) for cwd in paths):
        return 'process cwd inside worktree'
    return None


def open_file_blocker(path):
    try:
        # Keep the recursive lookup away from remote mount points.
        mounts = mounted_filesystems()
        for _, name, kind in mounts:
            mount = Path(os.fsdecode(name))
            if mount.is_relative_to(path):
                return 'mounted filesystem at or inside worktree'
            if kind in REMOTE_FILESYSTEMS and path.is_relative_to(mount):
                return 'cannot verify open files'
        result = subprocess.run(['lsof', '-nP', '-F0pn', '+D', str(path)],
                                cwd='/', capture_output=True, timeout=5)
        if result.returncode == 1 and not result.stdout and not result.stderr:
            return None
        if result.stderr or result.returncode != 0:
            return 'cannot verify open files'
        identifiers = re.findall(rb'(?:^|\n)p([0-9]+)\0', result.stdout)
        if not identifiers:
            return 'cannot verify open files'
        if any(int(pid) != os.getpid() for pid in identifiers):
            return 'process has an open file inside worktree'
    except (OSError, ValueError, subprocess.SubprocessError):
        return 'cannot verify open files'
    return None


def workspace_activity(path, agents, workspaces, terminals=None):
    blockers = []
    owners = workspaces.get(str(path), [])
    if isinstance(owners, str):
        owners = [owners]
    if len(owners) > 1:
        blockers.append('multiple workspace references; ownership ambiguous')
    workspace = owners[0] if len(owners) == 1 else None
    related = [(Path(cwd), state) for cwd, rows in agents.items() for state in rows
               if Path(cwd).is_relative_to(path) or state['workspace'] in owners]
    states = [state for _, state in related]
    if terminals is not None:
        if any(other != path and (other.is_relative_to(path) or path.is_relative_to(other))
               for other in map(Path, workspaces)):
            blockers.append('overlapping Paseo workspace directory')
        if any(state['active'] and (not state['workspace'] or state['workspace'] not in owners
                                    or not cwd.is_relative_to(path)) for cwd, state in related):
            blockers.append('agent workspace and cwd do not agree')
        if any(row['workspaceId'] in owners or Path(row['cwd']).resolve().is_relative_to(path) for row in terminals):
            blockers.append('open Paseo terminal')
    blockers.extend(why for state in states for why in state['blockers'])
    return workspace, states, blockers


def empty_info(row):
    return {'path': str(Path(row['worktree']).resolve()),
            'branch': str(row.get('branch', 'detached')).removeprefix('refs/heads/'),
            'head': row.get('HEAD'), 'quiet_hours': None, 'pr_state': None,
            'ignored_data': [], 'disposable_ignored': [], 'disposable_ignored_count': 0,
            'blockers': [], 'reasons': [], 'workspace': None, 'agents': 0,
            'lock_reason': ('' if row['locked'] is True else row['locked']) if 'locked' in row else None}


def index_blocker(path, *, automatic=False, metadata=None):
    index = checkout_git(path, metadata, 'ls-files', '-v', '--stage', '-z').stdout.split('\0')
    if any(entry and (entry[0] == 'S' or entry[0].islower()) for entry in index):
        return 'index has skip-worktree or assume-unchanged entries; hidden changes cannot be verified'
    if automatic and any(entry[2:9] == '160000 ' for entry in index):
        return 'tracked submodule needs explicit review for independent Git data'
    return None


def classify(row, base, kit, agents, workspaces, sizes=False, *, prs=None, extra=(), errors=(),
             auto_hours=24, no_pr_days=7, review_days=3,
             preserve=(), identical=(), main=None, cwds=None, abandoned=False,
             default_discard=True, auto_only=False, remote=None, terminals=(),
             metadata=None, discard_untracked_kit=False):
    info = empty_info(row)
    if 'prunable' in row and metadata is None:
        reason = row['prunable']
        message = 'prunable' if reason is True else f'prunable: {reason}'
        info.update(verdict='prunable', reasons=[message], blockers=[message])
        return info
    path = Path(info['path'])
    if not path.is_dir():
        raise ValueError('worktree directory missing; inspect git worktree prune manually')
    head = checkout_git(path, metadata, 'rev-parse', '--verify', 'HEAD^{commit}').stdout.strip()
    info['head'] = head
    if head != row.get('HEAD'):
        raise ValueError('worktree HEAD changed during discovery')
    common = metadata.parent.parent if metadata is not None else None
    hold = held(path, marker=metadata/KEEP_UNTIL, common=common) if metadata is not None else held(path)
    if hold:
        reason = 'worktree has an active keep-until hold'
        info.update(verdict='keep', blockers=[reason], reasons=[reason], _held=True)
        return info
    if auto_only:
        symbolic = git(path, 'symbolic-ref', '--quiet', 'HEAD', check=False)
        if symbolic.returncode not in (0, 1) or symbolic.stdout.strip() != row.get('branch', ''):
            raise ValueError('worktree branch changed during discovery')
    blockers = list(errors)
    if blocker := process_blocker(path, cwds, mount_sensitive=auto_only):
        blockers.append(blocker)
    if 'locked' in row:
        blockers.append('worktree locked')
    if blocker := index_blocker(path, automatic=auto_only, metadata=metadata):
        blockers.append(blocker)
    workspace, states, activity_blockers = workspace_activity(path, agents, workspaces,
                                                             terminals if auto_only else None)
    info['workspace'] = workspace
    info['agents'] = sum(state['active'] for state in states)
    blockers.extend(activity_blockers)
    seen = float(checkout_git(path, metadata, 'show', '-s', '--format=%ct', 'HEAD').stdout.strip())
    seen = max([seen]+[state['seen'] for state in states if state['seen'] is not None])
    info['quiet_hours'] = max(0, (dt.datetime.now(dt.timezone.utc).timestamp()-seen)/3600)
    changed, ignored = status_paths(path, metadata=metadata)
    state = sync_state(path, common) if changed or ignored else {}
    disposable_kit = verified_kit_paths(path, kit, state)
    if discard_untracked_kit:
        untracked = {name: code for code, name in changed if code == '??'}
        verified = verified_kit_paths(path, kit, state, status=untracked) if state.get('mode') == 'shared' else disposable_kit
        disposable = sorted(name for name in verified & untracked.keys() if not matches(name, preserve))
        info['_disposable_untracked'] = disposable
        changed = [(code, name) for code, name in changed if code != '??' or name not in disposable]
    synced = disposable_kit
    if not abandoned and state.get('mode') == 'shared':
        status = {name: code for code, name in changed}
        synced = verified_kit_paths(path, kit, state, status=status)
        synced |= verified_vendor_paths(path, state, status, ignored)
        removed_guide = state.get('removed_guide')
        if (status.get(GUIDE) == ' D' and isinstance(removed_guide, str)
                and indexed_digest_matches(path, GUIDE, removed_guide)):
            synced.add(GUIDE)
    # Reporting may hide shared output, but only private ignored output can
    # qualify as disposable for an archive.
    report_kit = disposable_kit if auto_only or abandoned else synced
    data, regenerated = ignored_paths(path, ignored, report_kit, () if auto_only else extra,
                                      preserve=preserve, identical=() if auto_only else identical,
                                      main=main, default_discard=default_discard)
    synced_ignored = (synced - {name for name in synced if matches(name, preserve)}
                      if auto_only else synced - set(data))
    reported_data = [name for name in data if name not in synced_ignored]
    info.update(ignored_data=data, disposable_ignored=regenerated,
                disposable_ignored_count=sum(name.rstrip('/') not in synced_ignored for name in regenerated),
                _synced_ignored=synced_ignored)
    reasons = []
    reported_changes = changed if abandoned else report_changes(path, changed, synced)
    sync_archive_blocker = auto_only and bool((changed and not reported_changes) or (data and not reported_data))
    if reported_changes:
        reasons.append(f'{len(reported_changes)} uncommitted or untracked files')
    if reported_data:
        reasons.append('ignored data: '+', '.join(reported_data[:5]))
    reachable = checkout_git(path, metadata, 'for-each-ref', '--contains', head, '--format=%(refname)').stdout.splitlines()
    if not reachable:
        reasons.append('HEAD not reachable from a branch or other ref')
    state = pr_state(path, info['branch'], head, prs)
    info['pr_state'] = state
    open_branch = any(pr['headRefName'] == info['branch'] and pr['state'] == 'OPEN' for pr in prs or [])
    if state == 'OPEN' or open_branch:
        reasons.append('open PR on branch')
    elif auto_only:
        if not reasons and not blockers and (proof_error := archive_blocker(path, head, row.get('branch'), remote)):
            reasons.append(proof_error)
    elif not abandoned and not auto_only and (state == 'unavailable' or
                            (state is None and not any(ref.startswith('refs/remotes/') for ref in reachable))):
        if not integrated(path, head, base, require_base=state == 'unavailable'):
            reasons.append('unpushed commits without PR' if state is None else f'commits not in {base}')
    required = no_pr_days*24 if state is None else auto_hours
    if info['quiet_hours'] < required:
        reasons.append(f'quiet < {required:g}h')
    if not blockers and (abandoned or not reasons):
        if nested := nested_ignored_repository(path, regenerated):
            blockers.append('nested Git repository in disposable ignored data: '+nested)
        elif auto_only and (blocker := open_file_blocker(path)):
            blockers.append(blocker)
    info['blockers'] = sorted(set(blockers))
    info['reasons'] = reasons+info['blockers']
    if info['reasons']:
        info['verdict'] = 'review' if info['quiet_hours'] >= review_days*24 else 'keep'
    else:
        info['verdict'] = 'keep' if sync_archive_blocker else 'auto'
    if sync_archive_blocker:
        info['reasons'].append('sync output changes block automatic archive')
    if sizes:
        result = run(['du', '-sk', str(path)], check=False)
        info['size_mb'] = int(result.stdout.split()[0])//1024 if result.returncode == 0 else None
    return info


def error_info(row, exc):
    info = empty_info(row)
    info.update(verdict='error', reasons=[str(exc)])
    return info


def linked_row(repo, path, *, missing_link=False):
    path = Path(path).resolve()
    for row in worktrees(repo):
        if Path(row['worktree']).resolve() == path:
            if missing_link and Path(row['worktree']) != path:
                raise ValueError('registered worktree path is redirected through a symlink')
            if missing_link and path.is_dir() and not os.path.lexists(path/'.git'):
                return row
            common = git(path, 'rev-parse', '--path-format=absolute', '--git-common-dir').stdout.strip()
            expected = git(repo, 'rev-parse', '--path-format=absolute', '--git-common-dir').stdout.strip()
            if Path(common).resolve() != Path(expected).resolve():
                break
            return row
    raise ValueError('path is not a registered linked worktree; main checkout is protected')


def missing_link_metadata(common, path):
    directory = common/'worktrees'
    if directory.is_symlink():
        raise ValueError('linked worktree metadata directory is a symlink')
    matches = []
    for metadata in directory.iterdir():
        if metadata.is_symlink() or not metadata.is_dir():
            continue
        try:
            link = Path(os.fsdecode(regular_bytes(metadata/'gitdir', 16384).removesuffix(b'\n')))
        except (OSError, ValueError):
            continue
        if not link.is_absolute():
            link = metadata/link
        if link.name == '.git' and Path(os.path.abspath(link.parent)) == path:
            matches.append(metadata)
    if len(matches) != 1:
        raise ValueError('missing .git link has no unique worktree metadata entry')
    metadata, = matches
    target = Path(os.fsdecode(regular_bytes(metadata/'commondir', 16384).removesuffix(b'\n')))
    if (metadata/target).resolve() != common:
        raise ValueError('worktree metadata points to another repository')
    return metadata


def archive_repository(path, explicit):
    if explicit is not None:
        return explicit.resolve()
    if os.path.lexists(path/'.git'):
        return path
    matches = {}
    here = Path.cwd()
    current = git(here, 'rev-parse', '--path-format=absolute', '--git-common-dir', check=False)
    if current.returncode == 0:
        if any(Path(row['worktree']).resolve() == path for row in worktrees(here)):
            matches[Path(current.stdout.strip()).resolve()] = here
    from sync import load_registry
    for common, entry in load_registry().items():
        common = Path(common).resolve()
        if common in matches:
            continue
        root = Path(entry['repo'])
        if not root.is_dir():
            continue
        actual = git(root, 'rev-parse', '--path-format=absolute', '--git-common-dir', check=False)
        if actual.returncode or Path(actual.stdout.strip()).resolve() != common:
            continue
        if any(Path(row['worktree']).resolve() == path for row in worktrees(root)):
            matches[common] = root
    if len(matches) > 1:
        raise ValueError('multiple repositories register this worktree path; pass --repo REPOSITORY')
    if not matches:
        raise ValueError('cannot identify the repository for the missing .git link; pass --repo REPOSITORY')
    return next(iter(matches.values()))


def audit_path(value=None):
    return Path(value).expanduser() if value else Path(os.environ.get('XDG_STATE_HOME') or Path.home()/'.local/state')/'agent-kit/janitor/archive.jsonl'


def public_info(info, details=False):
    synced = info.get('_synced_ignored', set())
    public = {key: value for key, value in info.items()
              if not key.startswith('_') and (details or key != 'disposable_ignored')}
    for key in ('ignored_data', 'disposable_ignored'):
        if key in public:
            public[key] = [name for name in public[key] if name.rstrip('/') not in synced]
    return public


def audit(path, info, outcome, reason=None, discard=()):
    path.parent.mkdir(parents=True, exist_ok=True)
    event = {'at': dt.datetime.now(dt.timezone.utc).isoformat(), 'actor': os.environ.get('PASEO_AGENT_ID'),
             'outcome': outcome, 'reason': reason, 'discard': list(discard),
             **{key: value for key, value in info.items() if not key.startswith('_')}}
    with path.open('a', encoding='utf-8') as stream:
        stream.write(json.dumps(event, ensure_ascii=True)+'\n')
        stream.flush()
        os.fsync(stream.fileno())


def capture_trees(path, head, identical=(), discard_untracked=()):
    """Read staged and worktree trees through a temporary index only."""
    env = {**os.environ, 'GIT_OPTIONAL_LOCKS': '0'}
    with tempfile.TemporaryDirectory(prefix='agent-kit-abandoned-') as directory:
        env['GIT_INDEX_FILE'] = str(Path(directory)/'index')
        real_index = git(path, 'rev-parse', '--path-format=absolute', '--git-path', 'index').stdout.strip()
        shutil.copyfile(real_index, env['GIT_INDEX_FILE'])
        staged = git(path, 'write-tree', env=env).stdout.strip()
        # Files staged with add -f remain tracked even when HEAD has never seen
        # them. HEAD also covers staged deletions that reappear as ignored files.
        tracked = set(git(path, 'ls-files', '--cached', '-z', env=env).stdout.split('\0'))
        tracked.update(git(path, 'ls-tree', '-r', '-z', '--name-only', head).stdout.split('\0'))
        if tracked.intersection(identical):
            _, ignored = status_paths(path)
            for name in sorted(tracked.intersection(identical)):
                if any(name == entry.rstrip('/') or name.startswith(entry.rstrip('/')+'/') for entry in ignored):
                    raise ValueError('cannot snapshot conditionally disposable ignored file: '+name)
        git(path, 'read-tree', head, env=env)
        git(path, 'add', '-A', '--', '.', *(f':(exclude,literal){name}' for name in discard_untracked), env=env)
        if discard_untracked:
            git(path, 'update-index', '--force-remove', '-z', '--stdin',
                input='\0'.join(discard_untracked)+'\0', env=env)
        existing = sorted(name for name in tracked.difference(discard_untracked)
                          if name and os.path.lexists(path/name))
        if existing:
            git(path, 'add', '-f', '-A', '--pathspec-from-file=-', '--pathspec-file-nul',
                env={**env, 'GIT_LITERAL_PATHSPECS': '1'}, input='\0'.join(existing)+'\0')
        working = git(path, 'write-tree', env=env).stdout.strip()
    return staged, working


def recovery_ref(branch, kind):
    stamp = dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    safe = re.sub(r'[^A-Za-z0-9_-]+', '-', branch).strip('-')[:100] or 'detached'
    return f'refs/agent-kit/{kind}/{safe}-{stamp}'


def snapshot(path, head, branch, reason, identical=(), discard_untracked=(), clean_ref=None):
    ref = recovery_ref(branch, 'abandoned')
    if not archive_changes(path, discard_untracked):
        if clean_ref is not None:
            return clean_ref
        git(path, 'update-ref', ref, head, '0'*len(head))
        return ref
    env = {**os.environ, 'GIT_AUTHOR_NAME': 'agent-kit janitor', 'GIT_AUTHOR_EMAIL': 'janitor@localhost',
           'GIT_COMMITTER_NAME': 'agent-kit janitor', 'GIT_COMMITTER_EMAIL': 'janitor@localhost'}
    index_tree, tree = capture_trees(path, head, identical, discard_untracked)
    staged = git(path, 'commit-tree', index_tree, '-p', head, env=env,
                 input='Abandoned worktree staged state: '+reason+'\n').stdout.strip()
    commit = git(path, 'commit-tree', tree, '-p', staged, env=env,
                 input='Abandoned worktree snapshot: '+reason+'\n').stdout.strip()
    git(path, 'update-ref', ref, commit, '0'*len(head))
    return ref


def archive_changes(path, discard_untracked):
    return [(code, name) for code, name in status_paths(path)[0]
            if code != '??' or name not in discard_untracked]


def recovery(info, dirty, common):
    return 'Recover files: '+shlex.join(['git', '--git-dir', str(common), 'worktree', 'add', '--detach', '<recovery-path>', info['recovery_ref']])+\
           ('; staged tree: '+info['recovery_ref']+'^' if dirty else '')


def discard_ignored(path, names):
    # Only called for explicitly approved ignored data; do not follow directory symlinks.
    for name in names:
        target = safe_ignored_target(path, name)
        if target.is_symlink() or not target.is_dir():
            target.unlink(missing_ok=True)
        else:
            shutil.rmtree(target)


def archive_agents(info, agents):
    if not info['workspace']:
        return []
    affected = [{'id': state['id'], 'title': state['title']} for rows in agents.values() for state in rows
                if state['active'] and state['workspace'] == info['workspace']]
    return sorted(affected, key=lambda agent: agent['id'] or '')


def matches_preview(info, approved, agents):
    if any(info[key] != approved[key] for key in ARCHIVE_IDENTITY):
        return False
    if 'agent_ids' not in approved:
        return True
    identifiers = [agent['id'] for agent in archive_agents(info, agents)]
    return all(valid_paseo_id(identifier) for identifier in identifiers) and identifiers == approved['agent_ids']


def archive_one(repo, original, args, *, base, kit, prs, extra, cwds, overlay,
                abandoned=False, approved=None, **ignored_policy):
    info = empty_info(original)
    log = audit_path(args.audit_log)
    auto_only = getattr(args, 'auto_only', False)
    discard = getattr(args, 'discard', ())
    reason = getattr(args, 'reason', None)
    try:
        common = Path(git(repo, 'rev-parse', '--path-format=absolute', '--git-common-dir').stdout.strip()).resolve()
        info['repo'] = str(common)
        path = Path(original['worktree']).resolve()
        if abandoned and Path(original['worktree']) != path:
            raise ValueError('registered worktree path is redirected through a symlink')
        missing = abandoned and path.is_dir() and not os.path.lexists(path/'.git')
        metadata = missing_link_metadata(common, path) if missing else None
        initial_metadata = metadata
        directory_identity = path.stat(follow_symlinks=False) if missing else None
        auto_hours = getattr(args, 'auto_hours', RECENT_HOURS)

        def check_directory_identity():
            if directory_identity is not None and (path.resolve() != path
                    or not os.path.samestat(path.stat(follow_symlinks=False), directory_identity)):
                raise ValueError('worktree directory changed before archive')

        def inspect():
            check_directory_identity()
            current = linked_row(common, path, missing_link=abandoned)
            if metadata is not None and (os.path.lexists(path/'.git')
                                         or missing_link_metadata(common, path) != metadata):
                raise ValueError('worktree .git link or metadata changed before archive')
            if initial_metadata is not None and metadata is None:
                actual = git(path, 'rev-parse', '--absolute-git-dir').stdout.removesuffix('\n')
                if Path(actual).resolve() != initial_metadata:
                    raise ValueError('repaired .git link changed before archive')
            remote, terminals = None, []
            if auto_only:
                if repository_overlay(repo)[2] != overlay:
                    raise ValueError('repository cleanup policy changed before archive')
                remote = origin_snapshot(repo, [current.get('branch', '')])
                agents, owners, terminals, errors = automatic_runtime(auto_hours)
            else:
                agents, owners, errors = discover(auto_hours=auto_hours)
            candidate = classify(current, base, kit, agents, owners, prs=prs, extra=extra, errors=errors,
                                 cwds=cwds, abandoned=abandoned, auto_only=auto_only, remote=remote,
                                 terminals=terminals, metadata=metadata, discard_untracked_kit=missing,
                                 **ignored_policy,
                                 auto_hours=auto_hours, no_pr_days=getattr(args, 'no_pr_days', 7),
                                 review_days=getattr(args, 'review_days', 3))
            if approved is not None and not matches_preview(candidate, approved, agents):
                raise ValueError('worktree differs from the approved preview identity')
            return candidate, agents

        def verify():
            candidate, _ = inspect()
            if any(candidate[key] != info[key] for key in ('head', 'branch', 'workspace')):
                raise ValueError('HEAD, branch or workspace ownership changed before archive')
            if candidate['blockers']:
                raise ValueError('archive blocked: '+'; '.join(candidate['blockers']))
            if not abandoned and candidate['verdict'] != 'auto':
                raise ValueError('worktree is no longer an auto candidate: '+'; '.join(candidate['reasons']))
            return candidate

        def check_automatic_runtime():
            if blocker := open_file_blocker(path):
                raise ValueError('archive blocked: '+blocker)
            agents, owners, terminals, errors = automatic_runtime(auto_hours)
            owner, states, blockers = workspace_activity(path, agents, owners, terminals)
            errors.extend(blockers)
            if errors:
                raise ValueError('archive blocked: '+'; '.join(dict.fromkeys(errors)))
            current = dict(info, workspace=owner)
            if approved is not None and not matches_preview(current, approved, agents):
                raise ValueError('worktree differs from the approved preview identity')
            quiet_since = max((state['seen'] for state in states if state['seen'] is not None), default=0)
            required = args.no_pr_days*24 if info['pr_state'] is None else auto_hours
            if dt.datetime.now(dt.timezone.utc).timestamp()-quiet_since < required*3600:
                raise ValueError('agent activity changed before archive')

        def check_automatic_checkout():
            if repository_overlay(repo)[2] != overlay:
                raise ValueError('repository cleanup policy changed before archive')
            current = linked_row(common, path)
            if 'locked' in current:
                raise ValueError('worktree became locked before archive')
            branch = 'refs/heads/'+info['branch']
            if (current.get('HEAD') != info['head'] or current.get('branch') != branch
                    or git(path, 'rev-parse', '--verify', 'HEAD').stdout.strip() != info['head']
                    or git(path, 'symbolic-ref', '--quiet', 'HEAD', check=False).stdout.strip() != branch):
                raise ValueError('HEAD or branch changed before archive')
            changed, ignored = status_paths(path)
            if changed:
                raise ValueError('worktree or index changed before archive')
            if blocker := index_blocker(path, automatic=True):
                raise ValueError('archive blocked: '+blocker)
            data, regenerated = ignored_paths(path, ignored, verified_kit_paths(path, kit), (),
                                              preserve=ignored_policy.get('preserve', ()))
            if data or set(regenerated) - set(verified['disposable_ignored']):
                raise ValueError('ignored data changed before archive')
            if nested := nested_ignored_repository(path, regenerated):
                raise ValueError('nested Git repository in disposable ignored data: '+nested)

        def check_hold():
            if held(path):
                raise ValueError('archive blocked: worktree has an active keep-until hold')

        def unmatched(candidate):
            return [name for name in candidate['ignored_data'] if not matches(name, discard)]

        def check_discard(candidate):
            names = [name for name in candidate['ignored_data'] if matches(name, discard)]
            if nested := nested_ignored_repository(path, names):
                raise ValueError('nested Git repository in ignored data: '+nested)

        def evacuate_for_archive():
            from .evacuate import evacuate
            planned = evacuate(repo, original, args, overlay, base=base, kit=kit, prs=prs,
                               extra=extra, cwds=cwds, discard=discard,
                               expected=(info['head'], info['branch'], info['workspace']),
                               metadata=metadata, **ignored_policy)
            if planned['blockers']:
                raise ValueError('evacuation blocked: '+'; '.join(planned['blockers']))
            info.update({key: planned[key] for key in ('evidence', 'evacuated_bytes', 'evacuated_files',
                                                      'discarded_bytes') if key in planned})

        info, agents = inspect()
        info['repo'] = str(Path(common).resolve())
        path = Path(info['path'])
        if abandoned:
            if info['blockers']:
                raise ValueError('archive blocked: '+'; '.join(info['blockers']))
            if not args.evacuate and (remaining := unmatched(info)):
                raise ValueError('ignored data requires --evacuate or matching --discard: '+', '.join(remaining[:5]))
            check_discard(info)
            # A dirty submodule cannot be captured by the superproject's index plumbing.
            changed, _ = status_paths(path, metadata=metadata)
            if any(code == '??' and (path/name).is_dir() for code, name in changed):
                raise ValueError('embedded untracked repository cannot be safely snapshotted')
            submodules = [entry.split('\t', 1)[1] for entry in checkout_git(path, metadata, 'ls-files', '--stage', '-z').stdout.split('\0')
                          if entry.startswith('160000 ')]
            if any(name == sub or name.startswith(sub+'/') for _, name in changed for sub in submodules):
                raise ValueError('dirty submodule cannot be safely snapshotted')
        elif info['verdict'] != 'auto':
            info['action'] = 'skipped'
            return info
        if args.dry_run or auto_only:
            info['archive_agents'] = archive_agents(info, agents)
        if args.dry_run:
            if abandoned and args.evacuate and unmatched(info):
                evacuate_for_archive()
            info['action'] = 'would-archive'
            return info
        audit(log, info, 'started', reason, discard)
        head_ref = None
        if initial_metadata is not None:
            verify()
            if blocker := process_blocker(path, process_cwds()):
                raise ValueError('archive blocked: '+blocker)
            head_ref = recovery_ref(info['branch'], 'abandoned')
            git(common, 'update-ref', head_ref, info['head'], '0'*len(info['head']))
            info['recorded_head_ref'] = head_ref
            audit(log, info, 'recorded-head', reason, discard)
            verify()
            # Reconnect only this checkout, using the verified back-pointer.
            directory = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                if not os.path.samestat(os.fstat(directory), directory_identity):
                    raise ValueError('worktree directory changed before link repair')
                fd = os.open('.git', os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644, dir_fd=directory)
                with os.fdopen(fd, 'wb') as link:
                    link.write(b'gitdir: '+os.fsencode(metadata)+b'\n')
            finally:
                os.close(directory)
            metadata = None
            info.update(verify())
            info['repo'] = str(common)
        if abandoned:
            discard_untracked = info.get('_disposable_untracked', ())
            before = archive_changes(path, discard_untracked)
            info['recovery_ref'] = snapshot(path, info['head'], info['branch'], reason,
                                            ignored_policy.get('identical', ()), discard_untracked, head_ref)
            info['recovery'] = recovery(info, bool(before), common)
        elif auto_only:
            ref = recovery_ref(info['branch'], 'auto')
            git(path, 'update-ref', ref, info['head'], '0'*len(info['head']))
            info.update(recovery_ref=ref)
            info['recovery'] = recovery(info, False, common)
        if 'recovery_ref' in info:
            audit(log, info, 'snapshotted', reason, discard)

        # Workspace archive can force-remove files. Reclassify after audit and
        # snapshot I/O, and again if an explicit evacuation moved ignored data.
        verified = verify()
        if abandoned:
            if args.evacuate and unmatched(verified):
                evacuate_for_archive()
                verified = verify()
            if unmatched(verified):
                raise ValueError('new ignored data requires evacuation or matching --discard')
            check_discard(verified)
            info['ignored_data'] = verified['ignored_data']
            if (verified.get('_disposable_untracked', ()) != discard_untracked
                    or git(path, 'rev-parse', 'HEAD').stdout.strip() != info['head']
                    or archive_changes(path, discard_untracked) != before):
                raise ValueError('worktree changed during snapshot; recovery ref retained')
            expected_working = git(path, 'rev-parse', info['recovery_ref']+'^{tree}').stdout.strip()
            expected_staged = git(path, 'rev-parse', info['recovery_ref']+('^' if before else '')+'^{tree}').stdout.strip()
            if capture_trees(path, info['head'], ignored_policy.get('identical', ()),
                             discard_untracked) != (expected_staged, expected_working):
                raise ValueError('worktree or index content changed during snapshot; recovery ref retained')
            if blocker := process_blocker(path, process_cwds()):
                raise ValueError('archive blocked: '+blocker)
            check_hold()
            check_directory_identity()
            # No branch/HEAD movement. Dirty content is durable before cleaning the checkout.
            git(path, 'restore', '--source=HEAD', '--staged', '--worktree', '--', '.')
            git(path, 'clean', '-fd', '--')
            discard_ignored(path, info['ignored_data'])
        if auto_only:
            check_automatic_runtime()
        if blocker := process_blocker(path, process_cwds(), mount_sensitive=auto_only):
            raise ValueError('archive blocked: '+blocker)
        if auto_only:
            check_automatic_checkout()
        check_hold()
        check_directory_identity()
        if info['workspace']:
            run(['paseo', 'workspace', 'archive', info['workspace']])
            if auto_only and os.path.lexists(path):
                raise ValueError('workspace archived by Paseo but worktree directory remains; recovery ref retained')
        else:
            if (abandoned or auto_only) and verified['disposable_ignored']:
                # Use literal paths and Git's nested-repository guard. The
                # following non-forced removal refuses any remaining changes.
                git(path, 'clean', '-fdX', '--',
                    *(name.rstrip('/') for name in verified['disposable_ignored']),
                    env={**os.environ, 'GIT_OPTIONAL_LOCKS': '0', 'GIT_LITERAL_PATHSPECS': '1'})
                if auto_only:
                    check_automatic_runtime()
                if blocker := process_blocker(path, process_cwds(), mount_sensitive=auto_only):
                    raise ValueError('archive blocked: '+blocker)
                if auto_only:
                    check_automatic_checkout()
                check_hold()
            git(common, 'worktree', 'remove', '--', str(path))
        info['action'] = 'archived'
        audit(log, info, 'archived', reason, discard)
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        info.update(verdict='error', action='error', reasons=info.get('reasons', [])+[str(exc)])
        if not args.dry_run:
            try:
                audit(log, info, 'error', reason, discard)
            except OSError:
                pass
    return info


def positive(value):
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise argparse.ArgumentTypeError('must be a finite nonnegative number')
    return number


def expected_worktree(value):
    try:
        row = json.loads(value)
        if not isinstance(row, dict) or set(row) - {'agent_ids'} != set(ARCHIVE_IDENTITY):
            raise ValueError()
        path = row['path']
        if (not isinstance(path, str) or not Path(path).is_absolute() or str(Path(path)) != path
                or '..' in Path(path).parts or '\0' in path):
            raise ValueError()
        if not isinstance(row['head'], str) or not OBJECT_ID.fullmatch(row['head']):
            raise ValueError()
        if not isinstance(row['branch'], str) or not row['branch'] or '\0' in row['branch']:
            raise ValueError()
        if row['workspace'] is not None and not valid_paseo_id(row['workspace']):
            raise ValueError()
        if 'agent_ids' in row:
            identifiers = row['agent_ids']
            if (not isinstance(identifiers, list) or not all(valid_paseo_id(item) for item in identifiers)
                    or len(set(identifiers)) != len(identifiers)):
                raise ValueError()
            row['agent_ids'] = sorted(identifiers)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError('expected JSON with absolute path, full head, branch and workspace') from None
    return row


class JsonArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def parser(abandoned=False, *, as_json=False):
    parser_type = JsonArgumentParser if as_json else argparse.ArgumentParser
    p = parser_type(prog='agent-kit worktrees'+(' archive' if abandoned else ''),
                    description=__doc__, allow_abbrev=False,
                    epilog=None if abandoned else 'Set or clear a hold with worktrees keep-until --help.')
    p.add_argument('repo', type=Path, metavar='PATH' if abandoned else 'REPO')
    p.add_argument('--json', action='store_true')
    p.add_argument('--disposable-details', action='store_true', help='include disposable ignored paths in JSON')
    p.add_argument('--dry-run', action='store_true')
    p.add_argument('--audit-log', type=Path)
    if abandoned:
        p.add_argument('--repo', dest='repo_override', type=Path,
                       help='repository containing the linked worktree, if its .git link is missing')
        p.add_argument('--abandoned', action='store_true', required=True)
        p.add_argument('--reason', required=True)
        p.add_argument('--discard', action='append', default=[], metavar='GLOB')
        p.add_argument('--no-default-discard', action='store_true', help='treat regenerable defaults as ignored data')
        p.add_argument('--evacuate', action='store_true', help='move ignored data to the configured evidence directory')
    else:
        p.add_argument('--base', help='fallback integration ref for exploratory inventory')
        p.add_argument('--sizes', action='store_true')
        p.add_argument('--max-evacuate-bytes', type=positive, help=argparse.SUPPRESS)
        p.add_argument('--archive', action='store_true', help='archive auto candidates after immediate reclassification')
        p.add_argument('--auto-only', action='store_true', help='classify using the automatic archive safety checks')
        p.add_argument('--only-worktree', action='append', type=Path, default=[], metavar='PATH',
                       help='limit archive attempts to the named linked worktrees (repeatable)')
        p.add_argument('--expect-worktree', action='append', type=expected_worktree, default=[], metavar='JSON',
                       help='limit archive attempts to an approved path, head, branch and workspace (repeatable)')
        p.add_argument('--limit', type=int, default=20, help='maximum archives (1–20, default 20)')
        p.add_argument('--auto-hours', type=positive, default=24)
        p.add_argument('--no-pr-days', type=positive, default=7)
        p.add_argument('--review-days', type=positive, default=3)
    return p


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ['keep-until']:
        return keep_until(argv[1:])
    options = argv[:argv.index('--')] if '--' in argv else argv
    as_json = '--json' in options and argv[:1] != ['evacuate']
    try:
        return run_cli(argv, as_json)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        if not as_json:
            raise
        print(json.dumps({'error': str(exc), 'worktrees': [], 'warnings': []}))
        print(f'agent-kit: {exc}', file=sys.stderr)
        return 2


def run_cli(argv, as_json):
    evacuation = bool(argv and argv[0] == 'evacuate')
    if evacuation:
        from .evacuate import evacuate
        p = argparse.ArgumentParser(prog='agent-kit worktrees evacuate')
        p.add_argument('repo', type=Path)
        p.add_argument('--reason', default=None)
        p.add_argument('--dry-run', action='store_true')
        p.add_argument('--no-default-discard', action='store_true', help='treat regenerable defaults as ignored data')
        p.add_argument('--audit-log', type=Path)
        args = p.parse_args(argv[1:])
        repo = args.repo.resolve()
        overlay = project_context(repo)['overlay']
        listed = worktrees(repo, include_main=True)
        common = git(repo, 'rev-parse', '--path-format=absolute', '--git-common-dir').stdout.strip()
        info = evacuate(repo, linked_row(repo, repo), args, overlay, base='origin/main',
                        kit=kit_paths(common), prs=[], extra=disposable(overlay), cwds=None,
                        preserve=janitor_paths(overlay, 'preserve'),
                        identical=set(janitor_paths(overlay, 'disposable_if_identical')),
                        main=None if 'bare' in listed[0] else Path(listed[0]['worktree']).resolve(),
                        default_discard=not args.no_default_discard)
        print(info.get('evidence', info['action']))
        return int(bool(info['blockers']))
    abandoned = bool(argv and argv[0] == 'archive')
    p = parser(abandoned, as_json=as_json)
    args = p.parse_args(argv[1:] if abandoned else argv)
    if abandoned:
        if not args.reason.strip():
            p.error('--reason must be nonempty text')
        disposable({'disposable': args.discard})
    else:
        if not 1 <= args.limit <= 20:
            p.error('--limit must be between 1 and 20')
        if (args.only_worktree or args.expect_worktree) and not args.archive:
            p.error('--only-worktree and --expect-worktree require --archive')
        if args.only_worktree and args.expect_worktree:
            p.error('choose --only-worktree or --expect-worktree')
        if len({row['path'] for row in args.expect_worktree}) != len(args.expect_worktree):
            p.error('--expect-worktree paths must be unique')
        args.auto_only = args.auto_only or args.archive
    repo = args.repo.resolve()
    if abandoned:
        archive_path = repo
        repo, common, overlay = repository_overlay(archive_repository(archive_path, args.repo_override))
    else:
        repo, common, overlay = repository_overlay(repo)
    mode = worktree_cleanup_mode(overlay)
    if mode == 'off' and not abandoned:
        if args.json:
            print(json.dumps({'base': None, 'cleanup_mode': mode, 'worktrees': [],
                              'warnings': [], 'evacuated_bytes': 0}))
        return 0
    kit = kit_paths(common)
    extra = disposable(overlay)
    listed = worktrees(repo, include_main=True)
    main_row = listed[0]
    ignored_policy = {
        'preserve': janitor_paths(overlay, 'preserve'),
        'identical': {Path(name).as_posix() for name in janitor_paths(overlay, 'disposable_if_identical')},
        'main': None if 'bare' in main_row else Path(main_row['worktree']).resolve(),
        'default_discard': not getattr(args, 'no_default_discard', False),
    }
    cwds = process_cwds()
    warnings = []
    strict = not abandoned and args.auto_only
    remote = None
    if strict:
        base = 'origin/HEAD'
        try:
            remote = origin_snapshot(repo, [row.get('branch', '') for row in listed[1:]])
            base = 'origin/'+remote[0].removeprefix('refs/heads/')
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            warnings.append('origin default lookup failed: '+str(exc))
    elif abandoned:
        base = 'origin/main'
    else:
        base = args.base or (git(repo, 'symbolic-ref', '--short', 'refs/remotes/origin/HEAD',
                                check=False).stdout.strip() or 'origin/main')
    if abandoned:
        # Explicit abandonment does not depend on GitHub or integration history.
        original = linked_row(repo, archive_path, missing_link=True)
        rows = [archive_one(repo, original, args, base=base, kit=kit, prs=[], extra=extra, cwds=cwds,
                            overlay=overlay, abandoned=True, **ignored_policy)]
    else:
        # gh operates in the repository cwd; the parent process cwd stays unchanged.
        prs = pull_requests_in(repo, warnings, [str(row.get('branch', '')).removeprefix('refs/heads/')
                                                for row in listed[1:]])
        if strict:
            agents, owners, terminals, errors = automatic_runtime(args.auto_hours)
        else:
            agents, owners, errors = discover(auto_hours=args.auto_hours)
            terminals = []
        warnings += errors
        rows = []
        attempted = 0
        expected = {item['path']: item for item in args.expect_worktree}
        selected = set(expected) or {str(path.resolve()) for path in args.only_worktree}
        args.reason = None
        for row in listed[1:]:
            try:
                info = classify(row, base, kit, agents, owners, args.sizes, prs=prs, extra=extra, errors=errors, cwds=cwds,
                                auto_only=strict, remote=remote, terminals=terminals, **ignored_policy,
                                auto_hours=args.auto_hours, no_pr_days=args.no_pr_days, review_days=args.review_days)
            except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
                info = error_info(row, exc)
            if info.get('_held'):
                if info['path'] in selected:
                    info['action'] = 'skipped'
                    rows.append(info)
                continue
            approved = expected.get(info['path'])
            if approved is not None and not matches_preview(info, approved, agents):
                info.update(verdict='error', action='error')
                info['reasons'].append('worktree differs from the approved preview identity')
            if (args.archive and mode == 'auto' and info['verdict'] == 'auto' and attempted < args.limit
                    and (not selected or info['path'] in selected)):
                attempted += 1
                if approved is None:
                    approved = {key: info[key] for key in ARCHIVE_IDENTITY}
                    approved['agent_ids'] = [agent['id'] for agent in archive_agents(info, agents)]
                info = archive_one(repo, row, args, base=base, kit=kit, prs=prs, extra=extra, cwds=cwds,
                                   overlay=overlay, approved=approved, **ignored_policy)
            rows.append(info)
        reported_paths = {info['path'] for info in rows}
        for path in sorted(expected.keys() - reported_paths):
            missing = dict(expected[path], verdict='error', action='error')
            missing['reasons'] = ['approved preview worktree is no longer registered']
            rows.append(missing)
    total_evacuated = sum(info.get('evacuated_bytes', 0) for info in rows)
    if args.json:
        print(json.dumps({'base': base, 'worktrees': [public_info(row, args.disposable_details) for row in rows],
                          'warnings': warnings, 'cleanup_mode': mode,
                          'evacuated_bytes': total_evacuated}, indent=2))
    else:
        for warning in warnings:
            print('warning: '+warning, file=sys.stderr)
        for info in rows:
            print(f"{info['verdict']}\t{info['path']}\t{info['branch']}\t{info.get('action', '')}\t"+
                  ('; '.join(info['reasons']) or 'clean, durable HEAD, quiet long enough'))
            if info.get('action') == 'would-archive' and info.get('archive_agents'):
                print('Would archive agents: '+', '.join(
                    f"{agent['title']} ({agent['id']})" if agent['title'] and agent['id'] else
                    agent['title'] or agent['id'] or '(unknown agent)' for agent in info['archive_agents']))
            if info.get('evacuated_files') is not None and abandoned:
                evidence = info.get('evidence')
                print(f"{info['evacuated_files']} ignored files / {info['evacuated_bytes']} bytes"
                      + (f' evacuated to {evidence}' if evidence else ' would be evacuated'))
            if info.get('recovery'):
                print(info['recovery'])
    return int((abandoned or args.archive) and any(info['verdict'] == 'error' for info in rows))


def pull_requests_in(repo, warnings, branches=()):
    # gh uses cwd to discover the forge. Passing cwd avoids a process-global chdir.
    # Keep the helper API easy to replace in temporary-repository tests.
    return pull_requests(repo, warnings, branches)
