"""Private per-repository state and read-time projections for the work board."""
from contextlib import contextmanager, suppress
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import fcntl
from functools import cache
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
from time import monotonic
import tomllib
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .agent_liveness import LIVE_STATUSES
from . import board_identity, board_outside, board_waits, board_workers
from .board_types import EXTENSION_FORBIDDEN_PATTERN, EXTENSION_NAMESPACE_PATTERN
from .machine import config_dir, project_overlay

SLUG = re.compile(r'[a-z0-9][a-z0-9_-]{0,99}\Z')
AGENT_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,127}\Z')
REPO_KEY = re.compile(r'[a-f0-9]{64}\Z')
OPTIONAL_FILE_LIMIT = 256 * 1024
DAY = timedelta(days=1)
INSTRUCTION_PROPOSALS = 'instruction_proposals'
RUNNING = ('in_progress', 'in_review')
DEFAULT_NEXT = 'Start work'
DEFAULT_OWNER = 'Owner'
OPEN_QUESTIONS = ('open', 'seen', 'with_owner')
LOCAL_DATE = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}(?:T[0-9]{2}:[0-9]{2})?\Z')
OWNER_REFRESH_SECONDS = 2
OWNER_PROBE_SECONDS = 0.5
EXTENSION_NAMESPACE = re.compile(EXTENSION_NAMESPACE_PATTERN)
EXTENSION_FORBIDDEN = re.compile(EXTENSION_FORBIDDEN_PATTERN)


def text(value):
    return value.strip() if isinstance(value, str) else ''


def lifecycle_stage(note):
    if note == 'Started work' or re.match(r'^Changes requested\b', note, re.I):
        return 'building'
    if re.match(r'^Release integration started\b', note, re.I):
        return 'in_release'
    if re.match(r'^Approved(?: after review\b| by\b|[.!]?$)', note, re.I):
        return 'approved'
    return None


def lifecycle_evidence(item):
    if milestone := item.get('_lifecycle'):
        return milestone
    activity = item['activity']
    for index, event in enumerate(activity):
        # A legacy PR snapshot has no review timestamp. A recorded restart can
        # displace it when the activity shows completion before that start.
        if item['pr'] and event['text'] == 'Started work':
            restart = any(previous['text'] == 'Marked done' for previous in activity[index+1:])
            newer_link = any(newer['text'] == 'Updated links' for newer in activity[:index])
            if restart and newer_link:
                # The PR was linked in the new cycle. Older notes describe the completed work.
                return None
            if not restart:
                continue
        if stage := lifecycle_stage(event['text']):
            return {**event, 'stage': stage}
    return None


def pr_milestone(pr, event):
    review = text(pr['review']).casefold()
    stage = {'approved': 'approved', 'changes_requested': 'building'}.get(review, 'in_review')
    summary = f"PR #{pr['number']} · Review {pr['review']}" if review else f"PR #{pr['number']} linked"
    return {**event, 'stage': stage, 'text': summary}


def pr_review_key(pr):
    return (pr['number'], pr['url'], text(pr['review']).casefold()) if pr else None


def record_activity(item, note, stamp, by, actor, *, pr_updated=False, review_started=False):
    event = {'at': stamp, 'agent': by, 'text': note, 'actor_identity': actor}
    if pr_updated:
        item['_lifecycle'] = pr_milestone(item['pr'], event)
    elif review_started:
        item['_lifecycle'] = {**event, 'stage': 'in_review'}
    elif stage := lifecycle_stage(note):
        item['_lifecycle'] = {**event, 'stage': stage}
    elif milestone := lifecycle_evidence(item):
        item['_lifecycle'] = milestone
    item['activity'] = [event, *item['activity'][:9]]


def now():
    return datetime.now(timezone.utc)


def iso(value):
    return value.isoformat(timespec='microseconds').replace('+00:00', 'Z')


def git(cwd, *args, timeout=3):
    env = {key: value for key, value in os.environ.items()
           if key not in ('GIT_DIR', 'GIT_COMMON_DIR', 'GIT_WORK_TREE', 'GIT_CEILING_DIRECTORIES')}
    result = subprocess.run(['git', '-C', str(cwd), *args], env=env, text=True,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout)
    return result.stdout.rstrip('\n') if result.returncode == 0 else None


def state_home():
    return Path(os.environ.get('XDG_STATE_HOME') or Path.home()/'.local/state').expanduser()


def identity(cwd, *, deadline=None):
    # Use separate invocations so a newline in a path doesn't split the fields.
    root = git(cwd, 'rev-parse', '--show-toplevel', timeout=git_probe_timeout(deadline))
    common = git(cwd, 'rev-parse', '--path-format=absolute', '--git-common-dir', timeout=git_probe_timeout(deadline))
    if not root or not common:
        raise ValueError('run board from a Git worktree or use board list --all')
    return Path(root).resolve(), Path(common).resolve()


def git_probe_timeout(deadline):
    if deadline is None:
        return 3
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise ValueError('repository lookup deadline exceeded')
    return min(3, remaining)


def repository_key(common):
    return hashlib.sha256(os.fsencode(common)).hexdigest()


def work_board_settings():
    path = config_dir()/'machine.toml'
    try:
        with path.open('rb') as stream:
            data = stream.read(262145)
    except FileNotFoundError:
        data = b''
    if len(data) > 262144:
        raise ValueError('machine.toml exceeds the work board configuration limit')
    settings = tomllib.loads(data.decode('utf-8')).get('work_board', {})
    if not isinstance(settings, dict):
        raise ValueError('machine.toml work_board must be a table')
    return settings


def configured_owner_name():
    owner = work_board_settings().get('owner_name', '')
    if not isinstance(owner, str):
        raise ValueError('machine.toml work_board.owner_name must be a string')
    return checked_owner_name(owner)


def checked_owner_name(value):
    owner = text(value)
    if len(owner) > 256 or '\0' in owner:
        raise ValueError('owner display name must be at most 256 characters and contain no NUL')
    return owner


def overlay_owner_name(overlay):
    orchestrator = overlay.get('orchestrator')
    return checked_owner_name(orchestrator.get('owner')) if isinstance(orchestrator, dict) else ''


def overlay_owner_aliases(overlay):
    settings = overlay.get('work_board', {})
    if not isinstance(settings, dict):
        raise ValueError('work_board must be a table')
    aliases = settings.get('owner_aliases', [])
    if not isinstance(aliases, list) or any(
            not isinstance(name, str) or not name.strip() or len(name) > 256
            or any(c in name for c in '\0\n\r') for name in aliases):
        raise ValueError('work_board.owner_aliases must be a list of nonempty names')
    return list(dict.fromkeys(name.strip() for name in aliases))


def owner_recipient(name, repository):
    return name.casefold() in {value.casefold() for value in
                              (repository['project_owner'], *repository.get('owner_aliases', []))}


def owner_wait_matches(wait, repository, viewer):
    if (wait.get('for_identity') or {}).get('kind') == 'person':
        return not owner_recipient(viewer, repository) and wait['for'].casefold() == viewer.casefold()
    if owner_recipient(wait['for'], repository):
        return owner_recipient(viewer, repository)
    return wait['for'].casefold() == viewer.casefold()


def outside_recipients(items, people=()):
    names = {row['name'].casefold(): row['name'] for row in people}
    for item in items:
        for row in (item, *item['questions']):
            for entry in ((row.get('outside_wait') or {}), *row.get('outside_answers', [])):
                if (entry.get('person_id') or entry.get('recorded_by')) and not entry.get('legacy_person'):
                    continue
                if name := text(entry.get('person')):
                    if board_outside.valid_person_name(name):
                        names.setdefault(name.casefold(), name)
    return names


def wait_recipient_identity(name, repository, outside):
    if owner_recipient(name, repository):
        return repository.get('project_owner_identity') or {'kind': 'owner', 'name': repository['project_owner']}
    if known := outside.get(name.casefold()):
        return {'kind': 'person', 'name': known, 'id': outside_person_id(known, repository['repository_key'])}
    return None


def outside_person_id(name, key):
    return str(uuid5(NAMESPACE_URL, f'agent-kit:outside:{key}:{name.casefold()}'))


def not_before_fields(value, root, common):
    if not LOCAL_DATE.fullmatch(value):
        raise ValueError('--not-before requires YYYY-MM-DD or YYYY-MM-DDTHH:MM')
    local = datetime.fromisoformat(value)
    settings = project_overlay(identity=(root, common)).get('work_board', {})
    if not isinstance(settings, dict):
        raise ValueError('agent-kit.toml work_board must be a table')
    zone_name = settings.get('owner_timezone')
    if zone_name is None:
        zone_name = work_board_settings().get('owner_timezone', 'Europe/Berlin')
    try:
        zone = ZoneInfo(text(zone_name))
    except (ValueError, ZoneInfoNotFoundError) as exc:
        raise ValueError('work_board.owner_timezone must be an IANA time zone') from exc
    # In a repeated hour, use the first occurrence. Reject a nonexistent local time.
    try:
        instant = local.replace(tzinfo=zone).astimezone(timezone.utc)
        roundtrip = instant.astimezone(zone).replace(tzinfo=None)
    except OverflowError as exc:
        raise ValueError('--not-before is outside the supported date range') from exc
    if roundtrip != local:
        raise ValueError('--not-before local time does not exist in '+zone.key)
    return {'not_before': iso(instant), 'not_before_input': value}


def context(cwd, *, configured_owner=configured_owner_name):
    root, common = identity(cwd)
    overlay = project_overlay(identity=(root, common))
    canonical = common.parent if common.name == '.git' else root
    owner = overlay_owner_name(overlay) or configured_owner() or DEFAULT_OWNER
    aliases = overlay_owner_aliases(overlay)
    return root, common, {
        'repository_key': repository_key(common),
        'project': text(overlay.get('project')) or canonical.name,
        'cwd': str(canonical),
        'project_owner': owner,
        'project_owner_identity': {'kind': 'owner', 'name': owner},
        **({'owner_aliases': aliases} if aliases else {}),
    }


def board_directory():
    directory = state_home()/'agent-kit'/'board'
    if not directory.is_absolute() or directory.is_symlink() or directory.parent.is_symlink():
        raise ValueError('board requires an absolute state directory with no redirected agent-kit or board directory')
    return directory.resolve()


def ensure_private(info, mode, kind):
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != mode or not kind(info.st_mode):
        raise ValueError('board directory and files must be owned by the current user with modes 0700 and 0600')


def origin_host(directory, *, create=True):
    """Keep one opaque origin for local Board state across repositories and providers."""
    path = directory / 'origin-host'
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        if not create:
            return None
        temp, name = tempfile.mkstemp(prefix='.origin-host-', dir=directory)
        try:
            with os.fdopen(temp, 'w', encoding='ascii') as stream:
                stream.write(str(uuid4()) + '\n')
                stream.flush()
                os.fsync(stream.fileno())
            with suppress(FileExistsError):
                os.link(name, path)
        finally:
            os.unlink(name)
        fd = os.open(path, flags)
    with os.fdopen(fd, 'r', encoding='ascii') as stream:
        ensure_private(os.fstat(stream.fileno()), 0o600, stat.S_ISREG)
        try:
            return str(UUID(stream.read(38).strip()))
        except ValueError as exc:
            raise ValueError('invalid Board origin host identity') from exc


def question_identity(question, owner, global_id, host):
    if not question.get('global_id'):
        question['global_id'] = global_id
    question.setdefault('asker_identity', {'kind': 'agent', 'id': question.get('asked_by')})
    question.setdefault('recipient_identity', {'kind': 'owner', 'name': owner})
    question.setdefault('origin_host', host)


def local_origin(directory, repository_key):
    return {'host': origin_host(directory), 'repository': repository_key}


def local_agent(identifier, host):
    return {'kind': 'agent', 'id': identifier, 'host': host}


def local_person(name, repository):
    if name.casefold() == 'owner' or owner_recipient(name, repository):
        name = repository['project_owner']
        identifier = str(uuid5(NAMESPACE_URL, f"agent-kit:owner:{repository['repository_key']}:{name.casefold()}"))
    else:
        identifier = outside_person_id(name, repository['repository_key'])
    return {'kind': 'person', 'id': identifier, 'name': name}


def owner_identity(value):
    if value in ('main-orchestrator', 'project-orchestrator'):
        return {'kind': 'role', 'role': value}
    try:
        canonical = str(UUID(value))
    except ValueError:
        canonical = None
    if canonical == value.lower():
        return {'kind': 'agent', 'id': value}
    return {'kind': 'legacy', 'raw': value}


def read_board(directory, key):
    if directory.exists():
        ensure_private(directory.lstat(), 0o700, stat.S_ISDIR)
    path = directory/(key+'.json')
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, 'r', encoding='utf-8') as stream:
        ensure_private(os.fstat(stream.fileno()), 0o600, stat.S_ISREG)
        data = json.load(stream)
    if (not isinstance(data, dict) or data.get('version') not in (1, 2)
            or not isinstance(data.get('repository'), dict)
            or data['repository'].get('repository_key') != key
            or not isinstance(data.get('items'), dict)
            or (data['version'] == 2 and not isinstance(data.get('goals'), dict))):
        raise ValueError('invalid board state')
    return data


def validate_extension(value, *, root=False):
    if root and not isinstance(value, dict):
        raise ValueError('Board ext must be an object')
    if isinstance(value, dict):
        for key, child in value.items():
            if EXTENSION_FORBIDDEN.search(key):
                raise ValueError('Board ext contains a forbidden credential-like key')
            if root and not EXTENSION_NAMESPACE.fullmatch(key):
                raise ValueError('Board ext keys must use the v2.* or x-* namespace')
            validate_extension(child)
    elif isinstance(value, list):
        for child in value:
            validate_extension(child)


def validate_extensions(data):
    records = [data, *data['items'].values(), *data['goals'].values()]
    for item in data['items'].values():
        records.extend(item.get('questions', ()))
    for row in records:
        if 'ext' in row:
            validate_extension(row['ext'], root=True)


def update_repository(repository, current):
    identity = repository.get('project_owner_identity')
    same_owner = repository.get('project_owner') == current['project_owner']
    repository.update(current)
    if not current.get('owner_aliases'):
        repository.pop('owner_aliases', None)
    if identity is not None and same_owner:
        repository['project_owner_identity'] = identity


def new_goal(identifier, title, created_at, updated_at, *, implicit=False):
    return {'id': identifier, 'title': title, 'implicit': implicit, 'created_at': created_at,
            'updated_at': updated_at, 'steps': [], 'closure': None, 'prior_closures': [], 'parked': None}


def implicit_goal(goals, item):
    # Hash the deliverable slug so even the longest legacy slugs fit, and global
    # projections use the same ID as the eventual on-disk migration.
    digest = hashlib.sha256(item['deliverable'].encode('utf-8')).hexdigest()
    identifier = 'implicit-'+digest
    if identifier not in goals:
        goals[identifier] = new_goal(identifier, item['goal'] or item['title'],
                                     item['created_at'], item['updated_at'], implicit=True)
    item['_goal_id'] = identifier


def migrate(data):
    if data['version'] == 1:
        data['goals'] = {}
        for item in data['items'].values():
            implicit_goal(data['goals'], item)
        data['version'] = 2
    from .preview import migrate_question_preview
    for item in data['items'].values():
        for question in item.get('questions', ()):
            migrate_question_preview(question)
    return data


@contextmanager
def transaction(directory, repository, root, common, *, preserve_repository=False):
    if directory.is_relative_to(common):
        raise ValueError('board state must be outside Git repositories')
    worktrees = git(root, 'worktree', 'list', '--porcelain', '-z')
    if worktrees is None:
        raise ValueError('cannot verify board state is outside the repository worktrees')
    if any(directory.is_relative_to(Path(field[9:]).resolve())
           for field in worktrees.split('\0') if field.startswith('worktree ')):
        raise ValueError('board state must be outside Git worktrees')
    ancestor = directory
    while not ancestor.is_dir() and ancestor != ancestor.parent:
        ancestor = ancestor.parent
    if git(ancestor, 'rev-parse', '--absolute-git-dir') is not None:
        raise ValueError('board state must be outside Git repositories')
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    ensure_private(directory.lstat(), 0o700, stat.S_ISDIR)
    key = repository['repository_key']
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(directory/(key+'.lock'), flags, 0o600)
    with os.fdopen(fd, 'r+') as guard:
        ensure_private(os.fstat(guard.fileno()), 0o600, stat.S_ISREG)
        fcntl.flock(guard, fcntl.LOCK_EX)
        before = read_board(directory, key)
        data = migrate(deepcopy(before)) if before is not None else {
            'version': 2, 'items': {}, 'goals': {}, 'repository': deepcopy(repository)}
        baseline = deepcopy(data) if before is not None else None
        if not preserve_repository:
            update_repository(data['repository'], repository)
        validate_extensions(data)
        yield data
        if before == data:
            return
        validate_extensions(data)
        board_identity.validate_write(data, baseline)
        fd, tmp = tempfile.mkstemp(prefix='.board-', dir=directory)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                json.dump(data, stream, ensure_ascii=False)
                stream.write('\n')
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, directory/(key+'.json'))
            fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(tmp)


def local_goals(directory, repository, root, common):
    data = read_board(directory, repository['repository_key'])
    if data is not None and data['version'] == 1:
        with transaction(directory, repository, root, common, preserve_repository=True) as data:
            pass
    return data or {'items': {}, 'goals': {}}


def discovery(directory, *, configured_owner=None, on_error=None):
    if not directory.exists():
        return
    ensure_private(directory.lstat(), 0o700, stat.S_ISDIR)
    deadline = monotonic() + OWNER_REFRESH_SECONDS if configured_owner is not None else None
    for path in sorted(directory.glob('*.json')):
        if REPO_KEY.fullmatch(path.stem):
            try:
                data = read_board(directory, path.stem)
                if data is not None and deadline is not None:
                    repository = data['repository']
                    overlay = current_owner_overlay(repository, deadline)
                    if overlay is not None:
                        owner, aliases = overlay
                        owner = owner or configured_owner() or DEFAULT_OWNER
                        update_repository(repository, {
                            'project_owner': owner,
                            'project_owner_identity': {'kind': 'owner', 'name': owner},
                            **({'owner_aliases': aliases} if aliases else {}),
                        })
            except (OSError, ValueError, TypeError, KeyError, RecursionError):
                if on_error is None:
                    raise
                on_error(path.stem)
                continue
            if data is not None:
                yield data


def current_owner_overlay(repository, deadline):
    """Read the owner and aliases, or return None for an unverified checkout."""
    remaining = deadline - monotonic()
    if remaining <= 0:
        return None
    try:
        root = Path(repository['cwd']).resolve()
        # The saved path must still be a checkout root, rather than a directory
        # that now inherits the identity of an enclosing checkout.
        result = git(root, 'rev-parse', '--show-cdup', '--path-format=absolute', '--git-common-dir',
                     timeout=min(remaining, OWNER_PROBE_SECONDS))
        if result is not None:
            parent, _, common_path = result.partition('\n')
            if not parent and common_path:
                common = Path(common_path).resolve()
                if repository_key(common) == repository['repository_key']:
                    overlay = project_overlay(identity=(root, common))
                    return overlay_owner_name(overlay), overlay_owner_aliases(overlay)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    return None


def optional_json(path):
    try:
        # Optional inputs can disappear during worktree cleanup or be updated
        # atomically. Stat the same inode from which we read.
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > OPTIONAL_FILE_LIMIT:
                return {}, None
            raw = stream.read(OPTIONAL_FILE_LIMIT + 1)
        if len(raw) <= OPTIONAL_FILE_LIMIT:
            data = json.loads(raw)
            if isinstance(data, dict):
                return data, iso(datetime.fromtimestamp(info.st_mtime, timezone.utc))
    except (OSError, ValueError, RecursionError):
        pass
    return {}, None


def same_repository(path, key, *, deadline=None):
    try:
        _, common = identity(path, deadline=deadline)
        return repository_key(common) == key
    except (ValueError, OSError, subprocess.TimeoutExpired):
        return False


def design_at(worktree, deliverable, key, slug=None):
    if slug and SLUG.fullmatch(slug):
        candidates = [worktree/'design'/slug/'design.json', worktree/'design'/'canvas.json']
    else:
        candidates = [worktree/'design'/'canvas.json']
    if not any(path.is_file() for path in candidates) or not same_repository(worktree, key):
        return None
    for path in candidates:
        data, _ = optional_json(path)
        artboards = data.get('artboards')
        if not isinstance(artboards, list):
            continue
        detected = text(data.get('slug') or data.get('id')) or (
            path.parent.name if path.name == 'design.json' else deliverable)
        if not SLUG.fullmatch(detected) or (slug and detected != slug):
            continue
        titles = [text(board.get('title') or board.get('name') or board.get('id'))
                  if isinstance(board, dict) else text(board) for board in artboards]
        return {'slug': detected, 'artboards': [title for title in titles if title],
                'source': 'linked' if slug else 'detected'}
    return None


def refresh_design(item, repository):
    existing = item['design']
    slug = existing['slug'] if existing and existing['source'] == 'linked' else None
    found = design_at(Path(item['worktree']), item['deliverable'], repository['repository_key'], slug)
    if found:
        item['design'] = {**existing, **found} if existing and existing['slug'] == found['slug'] else found


def refresh_local_designs(directory, repository, root, common, items, matches):
    candidates = []
    for key, item in items.items():
        if matches(key):
            probe = item.copy()
            refresh_design(probe, repository)
            if probe['design'] != item['design']:
                candidates.append(key)
    if not candidates:
        return items
    with transaction(directory, repository, root, common, preserve_repository=True) as data:
        current = data['items']
        for key in candidates:
            if key in current:
                refresh_design(current[key], repository)
    return current


def checkpoint(item, repository, repository_matches=same_repository):
    owner = item.get('owner')
    if not owner or not AGENT_ID.fullmatch(owner) or (item.get('role') or '').casefold() not in ('lead', ''):
        return {}, None
    data, stamp = optional_json(state_home()/'agent-kit'/'checkpoints'/(owner+'.json'))
    repo_path = Path(text(data.get('repository')))
    if data.get('branch') != item['branch'] or not repo_path.is_absolute():
        return {}, None
    repo_path = repo_path.resolve()
    if repo_path.exists():
        if not repository_matches(repo_path, repository['repository_key']):
            return {}, None
    elif str(repo_path) not in (item['worktree'], repository['cwd']):
        return {}, None
    return data, stamp


def entries(value):
    if not isinstance(value, list):
        return []
    return [entry for entry in value if isinstance(entry, (str, dict))]


def entry_text(entry):
    return text(entry.get('text')) if isinstance(entry, dict) else text(entry)


def checkpoint_pending(data):
    action = None
    blockers = []
    for entry in entries(data.get('remaining')):
        description = entry_text(entry)
        if not description:
            continue
        blocked = re.match(r'^block(?:ed|er)\s*:\s*(.+)', description, flags=re.IGNORECASE)
        if blocked or (isinstance(entry, dict) and entry.get('blocked') is True):
            severity = text(entry.get('severity')) if isinstance(entry, dict) else ''
            blockers.append((blocked[1] if blocked else description, severity or 'normal'))
        elif action is None:
            action = description
    return action, blockers


def checkpoint_next(item, action, stamp):
    if action and action != item['next'] and stamp >= (item.get('_next_at') or ''):
        return {**item, 'next': action, '_next_at': stamp, 'next_ref': None}
    return item


def effective_next(item, repository, repository_matches=same_repository):
    if item['status'] != 'done':
        data, stamp = checkpoint(item, repository, repository_matches)
        if stamp:
            action, _ = checkpoint_pending(data)
            return checkpoint_next(item, action, stamp)
    return item


def checkpoint_projection(item, saved, repository, repository_matches=same_repository):
    data, stamp = checkpoint(saved, repository, repository_matches)
    if not stamp:
        return
    if not saved.get('_explicit_goal'):
        item['goal'] = text(data.get('objective')) or item['goal']
    if item['status'] == 'done':
        return
    action, blockers = checkpoint_pending(data)
    if stamp >= (saved.get('_status_at') or ''):
        item['blockers'].extend({'text': description, 'severity': severity, 'since': stamp}
                                for description, severity in blockers)
    effective = checkpoint_next(saved, action, stamp)
    if effective is not saved:
        item['next'] = effective['next']
        item.pop('next_ref', None)
        if at := next_updated_at(effective):
            item['next_updated_at'] = iso(at)
        else:
            item.pop('next_updated_at', None)
    outside = board_outside.pending(item)
    outside_questions = {question['text'] for question in item['questions'] if board_outside.active(question)}
    questions = [question for entry in entries(data.get('questions'))
                 if (question := entry_text(entry)) and question not in outside_questions]
    standalone = next((wait for identifier, wait in outside if identifier is None), None)
    if (not item['owner_wait'] and (not standalone or stamp > standalone['since'])
            and stamp >= (saved.get('_status_at') or '') and questions):
        item['status'] = 'waiting_on_owner'
        item['owner_wait'] = {'for': repository['project_owner'],
                              'reason': questions[0], 'since': stamp}


def question_state(question):
    if question.get('resolution') is not None:
        return 'resolved'
    if question['answer'] is not None:
        return 'answered'
    if question.get('with_owner_at') and not board_outside.active(question):
        return 'with_owner'
    return 'seen' if question.get('seen_at') else 'open'


def scheduled_projection(timestamp, *rows):
    latest = max((row for row in rows if row and row.get('not_before')),
                 key=lambda row: datetime.fromisoformat(row['not_before']), default=None)
    if latest is None:
        return {'scheduled': False}
    activation = latest['not_before']
    return {'scheduled': timestamp < datetime.fromisoformat(activation),
            'activation_at': activation, 'activation_input': latest['not_before_input']}


def is_scheduled(row):
    return bool(row.get('derived', {}).get('scheduled'))


def active_since(row, field):
    since = row[field]
    activation = row.get('derived', {}).get('activation_at')
    return max(since, activation, key=datetime.fromisoformat) if activation else since


def active_owner_questions(item):
    return (question for question in item['questions']
            if question['state'] == 'with_owner' and not is_scheduled(question)
            and (question.get('agent_check') or {}).get('state') != 'checking')


def unanswered_question_workflow(data, deliverable, question):
    from . import design_enrollment

    if question['answer'] is not None:
        return None
    identifier = question['id']
    if (deliverable, identifier) == (design_enrollment.ITEM_ID, design_enrollment.QUESTION_ID):
        return 'design enrollment'
    proposal = data.get(INSTRUCTION_PROPOSALS, {}).get(identifier) or {}
    if proposal.get('status') == 'asked' and proposal['payload']['deliverable'] == deliverable:
        return 'instruction proposal'
    return None


def project_schedule(item, timestamp, synthesized):
    wait = item['owner_wait']
    reference = (wait or {}).get('question_id')
    linked = None
    if wait and item['status'] != 'done':
        linked = next((question for question in item['questions'] if question['state'] in OPEN_QUESTIONS
                       and (question['id'] == reference
                            or (synthesized and question['text'] == wait['reason']))), None)
    for question in item['questions']:
        if question['state'] in OPEN_QUESTIONS:
            schedule = scheduled_projection(timestamp, question, wait if question is linked else None)
            if schedule.get('activation_at'):
                question['derived'] = schedule
    questions = sum(is_scheduled(question) for question in item['questions'])
    if reference and linked is None:
        return questions
    wait_schedule = scheduled_projection(timestamp, wait, linked)
    if wait_schedule.get('activation_at'):
        if linked is not None:
            wait_schedule['linked_question_id'] = linked['id']
        wait['derived'] = wait_schedule

    return questions + bool(wait_schedule['scheduled'] and linked is None)


def visible_owner_wait(item, repository, viewer, *, synthesized):
    wait = item['owner_wait']
    if not wait or is_scheduled(wait):
        return None
    owner = repository['project_owner']
    if reference := wait.get('question_id'):
        question = next((row for row in item['questions'] if row['id'] == reference), None)
        if (question is None or question['state'] not in OPEN_QUESTIONS or is_scheduled(question)
                or board_outside.active(question) or (question.get('agent_check') or {}).get('state') == 'checking'):
            return None
        if (owner_wait_matches(wait, repository, owner) or owner_wait_matches(wait, repository, viewer)) and any(
                question['id'] == reference for question in active_owner_questions(item)):
            return None
    if not synthesized or not owner_wait_matches(wait, repository, owner):
        return wait
    # An unanswered match takes precedence over older answers. A checkpoint
    # renewed after all matching answers may be asking again.
    since = datetime.fromisoformat(wait['since'])
    for question in item['questions']:
        answer = question['answer']
        if question['text'] == wait['reason'] and (answer is None or since <= datetime.fromisoformat(answer['at'])):
            return None
    return wait


def project_item(saved, repository, timestamp, viewer, *, discover_design=False,
                 repository_matches=same_repository, merged_wait=None, agent_activity=None):
    from . import board_question_context
    from .board_question_check import project as project_question_check
    from .preview import link_lines, migrate_question_preview, project_question_preview, project_review_url
    item = deepcopy({key: value for key, value in saved.items() if not key.startswith('_')})
    item['blockers'] = [row for row in item['blockers'] if not row.get('resolved_at')]
    item.setdefault('delivery_receipts', [])
    if isinstance(item.get('owner'), str) and 'owner_identity' not in item:
        item['owner_identity'] = owner_identity(item['owner'])
    for question in item['questions']:
        if 'context' in question and not board_question_context.current(question):
            question.pop('context')
        global_id = question.get('global_id')
        if global_id is None:
            key = [repository['repository_key'], item['deliverable'], question['id'],
                   question.get('asked_by'), question.get('asked_at')]
            global_id = str(uuid5(NAMESPACE_URL, 'agent-kit:work-board:' + json.dumps(key)))
        question_identity(question, repository['project_owner'], global_id, None)
        if (answer := question.get('answer')) and isinstance(answer.get('by'), str):
            answer.setdefault('by_identity', {'kind': 'legacy', 'raw': answer['by']})
        migrate_question_preview(question)
        question.pop('_digest_for', None)
        question['state'] = question_state(question)
        check = project_question_check(item, question, timestamp)
        question.pop('agent_check', None)
        if check:
            question['agent_check'] = check
    item['repository_key'] = repository['repository_key']
    item['project'] = repository['project']
    if next_at := next_updated_at(saved):
        item['next_updated_at'] = iso(next_at)
    if discover_design:
        refresh_design(item, repository)
    checkpoint_projection(item, saved, repository, repository_matches)
    if (review := item['owner_wait']) and text(review.get('design_url')).startswith('https://'):
        scope = {'repository': item['repository_key'], 'deliverable': item['deliverable'],
                 'question': review.get('question_id')}
        url, preview_status = project_review_url(review['design_url'], scope, timestamp,
                                                 review.pop('design_preview_check', None))
        if preview_status:
            review['design_preview_status'] = preview_status
        if url:
            review['design_url'] = url
        else:
            review.pop('design_url')
            review.pop('design_workspace', None)
    for check in item['checklist']:
        if check['status'] == 'flagged' and item['status'] != 'done':
            item['blockers'].append({'text': check['note'], 'severity': 'normal', 'since': check['since']})

    age = timestamp - datetime.fromisoformat(item['updated_at'])
    status = item['status']
    answered_wait = None
    if status == 'waiting_on_owner' and (owner_wait := item['owner_wait']):
        reference = owner_wait.get('question_id')
        linked = next((row for row in item['questions'] if row['id'] == reference), None)
        if linked is not None and linked['answer'] is not None:
            status = item['status'] = 'blocked' if item['blockers'] else 'planned'
            if linked.get('resolution') is not None or (merged_wait and merged_wait(owner_wait)):
                item['owner_wait'] = None
            else:
                answered_wait = reference
    synthesized = saved['owner_wait'] is None
    scheduled_count = project_schedule(item, timestamp, synthesized)
    wait = visible_owner_wait(item, repository, viewer, synthesized=synthesized)
    open_count = sum(question['state'] in OPEN_QUESTIONS and not is_scheduled(question)
                     for question in item['questions'])
    explicit_next = item['next'] and (saved.get('_next_at') or item['next'] != DEFAULT_NEXT)
    outside_only = not (wait or item['blockers']) and board_outside.only_waiting(saved, board_outside.pending(saved))
    scheduled_only = bool(scheduled_count) and not (
        wait or explicit_next or item['blockers'] or status in (*RUNNING, 'blocked', 'done')
        or open_count or any(question['state'] == 'answered' for question in item['questions']))
    done_at = item.get('done_at')
    done_age = timestamp - datetime.fromisoformat(done_at) if done_at else None
    item['derived'] = {
        'stale': not outside_only and ((status == 'planned' and age >= 7*DAY)
                 or (status in ('in_progress', 'in_review', 'blocked') and age >= DAY)),
        'overdue': bool(wait and timestamp - datetime.fromisoformat(active_since(wait, 'since')) >= DAY),
        'waiting_on_you': bool(wait and owner_wait_matches(wait, repository, viewer)),
        'owner_wait_suppressed': item['owner_wait'] is not None and wait is None,
        'scheduled': bool(scheduled_count),
        'scheduled_count': scheduled_count,
        'scheduled_only': scheduled_only,
        'outside_only': outside_only,
        'open_question_count': open_count,
        'attention_suppressed': item['claim'] is not None,
        'active': done_age is None or done_age < DAY,
        'recently_done': done_age is not None and done_age < 7*DAY,
    }
    if answered_wait:
        item['derived']['answered_wait'] = answered_wait
    if worker := board_workers.project(item, agent_activity or {}, repository['repository_key'], repository_matches):
        item['derived']['worker'] = worker
    if issue := board_waits.ownership_issue(item, agent_activity or {}):
        item['derived']['needs_owner'] = issue
    if milestone := lifecycle_evidence(saved):
        item['derived']['lifecycle'] = milestone
    owner_name = repository['project_owner']
    if (owner_wait := item['owner_wait']) and (owner_wait.get('for_identity') or {}).get('kind') != 'person':
        if owner_recipient(owner_wait['for'], repository):
            owner_wait['for'] = owner_name
    for event in item['activity']:
        for alias in sorted(repository.get('owner_aliases', ()), key=len, reverse=True):
            prefix = f'Waiting on {alias}: '
            if event['text'][:len(prefix)].casefold() == prefix.casefold():
                event['text'] = f'Waiting on {owner_name}: ' + event['text'][len(prefix):]
                break
    for question in item['questions']:
        if reference := question.get('preview'):
            scope = {'repository': item['repository_key'], 'deliverable': item['deliverable'],
                     'question': question['id']}
            display = project_question_preview(reference, scope, timestamp, item['owner_wait'])
            question['text'] += '\n\n' + '\n'.join(link_lines(display))
            question['preview'] = display
    item['owner_waits'] = goal_waits(item, repository['project_owner'])
    item['waiting_on_others'] = board_outside.projection(item)
    if item['status'] != 'done':
        reasons = board_waits.block_reasons(item['blockers'])
        for owner_wait in item['owner_waits']:
            since = owner_wait['since']
            owner = repository['project_owner']
            kind = 'owner' if owner_wait_matches(owner_wait, repository, owner) else 'outside'
            check_in = board_waits.check_in_at(owner_wait, item)
            reasons.append({'kind': kind, 'subject': owner if kind == 'owner' else owner_wait['for'], 'since': since,
                            'next_check_in_at': iso(check_in)})
        for outside_wait in item['waiting_on_others']:
            reasons.append({'kind': 'outside', 'subject': outside_wait['person'], 'since': outside_wait['since'],
                            'next_check_in_at': outside_wait['next_check_in_at']})
        if reasons:
            item['derived']['wait_reasons'] = reasons
    for row in [item, *item['questions']]:
        if item['status'] != 'done' and (outside := board_outside.active(row)):
            outside.pop('_attempt', None)
            outside['person'] = board_outside.person_label(outside)
        else:
            row.pop('outside_wait', None)
        if (identity := row.get('recipient_identity')) and identity.get('kind') == 'outside':
            identity['name'] = board_outside.person_label({'person': identity.get('name')})
        for answer in row.get('outside_answers', []):
            answer['person'] = board_outside.person_label(answer)
    return item


def next_updated_at(item):
    action = text(item.get('next'))
    if not action or action == DEFAULT_NEXT:
        return None
    if at := board_outside.date(item.get('_next_at')):
        return at
    for row in item.get('activity', []):
        if row.get('text') in ('Updated next action', 'Started work') and (at := board_outside.date(row.get('at'))):
            return at
    return board_outside.date(item.get('updated_at'))


def goal_id(item):
    identifier = item.get('_goal_id')
    return identifier if isinstance(identifier, str) and identifier else None


def empty_implicit_goal(goal):
    return (goal['implicit'] and set(goal) <= {
        'id', 'title', 'implicit', 'created_at', 'updated_at', 'steps', 'closure', 'prior_closures', 'parked', 'about'
    } and not any(goal.get(field) for field in ('steps', 'closure', 'prior_closures', 'parked', 'about')))


def goal_groups(data, *, synthesize=True, include_empty=False):
    """Group implicit goals by exact title inside a single repository."""
    goals = data['goals'].copy()
    items = {}
    for item in data['items'].values():
        if goal_id(item) not in goals:
            if not synthesize:
                continue
            item = item.copy()
            implicit_goal(goals, item)
        items.setdefault(goal_id(item), []).append(item)

    groups = {}
    for goal in sorted(goals.values(), key=lambda row: (datetime.fromisoformat(row['created_at']), row['id'])):
        key = ('title', goal['title']) if goal['implicit'] else ('id', goal['id'])
        members, deliverables = groups.setdefault(key, ([], []))
        members.append(goal)
        deliverables.extend(items.get(goal['id'], []))
    return sorted((group for group in groups.values()
                   if include_empty or group[1] or not all(map(empty_implicit_goal, group[0]))),
                  key=lambda group: group[0][0]['id'])


def combined_goal(members, items=()):
    goal = members[0]
    if len(members) == 1:
        return goal
    closures = sorted((row['closure'] for row in members if row['closure']),
                      key=lambda row: datetime.fromisoformat(row['at']))
    occupied = {goal_id(item) for item in items}
    meaningful = [row for row in members if (row['id'] in occupied or row['closure']
                  or row['steps'] or row['parked'] or not row['implicit'])]
    closure = closures[-1] if meaningful and all(row['closure'] for row in meaningful) else None
    history = []
    for row in [*(entry for member in members for entry in member['prior_closures']), *closures]:
        if row != closure and row not in history:
            history.append(row)
    parked = max((row['parked'] for row in members if row['parked']),
                 key=lambda row: datetime.fromisoformat(row['at']), default=None)
    return {**goal, 'aliases': [row['id'] for row in members[1:]], 'parked': parked,
            'updated_at': max((row['updated_at'] for row in members), key=datetime.fromisoformat),
            'steps': [step for row in members for step in row['steps']],
            'closure': closure,
            'prior_closures': sorted(history, key=lambda row: datetime.fromisoformat(row['at']))}


def project_steps(steps, items):
    done_at = {item['deliverable']: item.get('done_at') or item['updated_at']
               for item in items if item['status'] == 'done'}
    projected = []
    for saved in steps:
        step = saved.copy()
        if 'deliverable' in step:
            step['completed_at'] = done_at.get(step['deliverable'])
        if 'blockers' in step:
            step['blockers'] = [row for row in step['blockers'] if not row.get('resolved_at')]
        if 'outside_wait' in step:
            wait = board_outside.active(step)
            if wait and not step['completed_at']:
                step['outside_wait'] = {key: value for key, value in wait.items() if not key.startswith('_')}
            else:
                step.pop('outside_wait')
        projected.append(step)
    return projected


def goal_done_at(goal, items, steps):
    if goal['closure']:
        return goal['closure']['at']
    if (items or steps) and all(step['completed_at'] for step in steps) and all(item['status'] == 'done' for item in items):
        return max([*(item['done_at'] or item['updated_at'] for item in items),
                    *(step['completed_at'] for step in steps)], key=datetime.fromisoformat)
    return None


def goal_waits(item, owner):
    if item['status'] == 'done':
        return []
    deliverable = item['deliverable']
    waits = [{'deliverable': deliverable, 'question_id': question['id'], 'for': owner,
              'reason': question['text'], 'since': active_since(question, 'with_owner_at')}
             for question in active_owner_questions(item)]
    wait = item['owner_wait']
    if wait and (reference := wait.get('question_id')):
        if deadline := board_waits.check_in_at(wait, item):
            wait = {**wait, 'next_check_in_at': deadline.isoformat()}
        fields = {key: wait[key] for key in ('interval_seconds', 'next_check_in_at', 'default_check_in') if key in wait}
        for entry in waits:
            if entry['question_id'] == reference:
                entry.update(fields)
    if (item['status'] == 'waiting_on_owner' and wait and not item['claim']
            and not item['derived']['owner_wait_suppressed']
            and not any(entry['question_id'] == wait.get('question_id') for entry in waits)):
        waits.append({'deliverable': deliverable, **{key: value for key, value in wait.items()
                                                     if key not in ('question_id', 'derived')},
                      'since': active_since(wait, 'since')})
    return waits


def project_goal(goal, items, repository, timestamp, viewer, agent_activity=None,
                 repository_matches=None, merged_wait=None, dependencies=None, review_interval=None):
    from . import board_goal_review
    items = sorted(items, key=lambda row: row['deliverable'])
    repository_matches = repository_matches or cache(same_repository)
    deliverables = [project_item(item, repository, timestamp, viewer, repository_matches=repository_matches,
                                 merged_wait=merged_wait, agent_activity=agent_activity)
                    for item in items]
    waits = [wait for item in deliverables for wait in item['owner_waits']]
    waits.sort(key=lambda row: (datetime.fromisoformat(row['since']), row['deliverable'], row.get('question_id', '')))
    open_items = [item for item in deliverables if item['status'] != 'done']
    steps = project_steps(goal['steps'], deliverables)
    remaining = [step for step in steps if step['completed_at'] is None]
    done_at = goal_done_at(goal, deliverables, steps)
    if review_interval is None:
        review_interval = timedelta(days=board_goal_review.DEFAULT_DAYS)
    ready_at = board_goal_review.ready_at(goal, deliverables, steps, timestamp, review_interval)
    activities = agent_activity or {}
    if dependencies is None:
        from .board_dependencies import Dependencies
        dependencies = Dependencies({'goals': {goal['id']: goal}, 'items': {row['deliverable']: row for row in items}})
    live = [item for item in open_items if
            (item['derived'].get('worker') or {}).get('status') in LIVE_STATUSES
            or any(job.get('status') in ('queued', 'in_progress') for job in item.get('jobs', []) if isinstance(job, dict))]
    running = next((status for status in RUNNING if any(item['status'] == status for item in items)), None)
    live_running = next((status for status in RUNNING
                         if any(item['status'] == status for item in live)), None)
    owner_waiting = any(owner_wait_matches(wait, repository, repository['project_owner']) for wait in waits)
    owner_waiting = owner_waiting or any(
        not item['derived']['owner_wait_suppressed'] and not wait.get('question_id')
        and owner_wait_matches(wait, repository, repository['project_owner'])
        for item in open_items if (wait := item['owner_wait']))
    scheduled_slugs = {item['deliverable'] for item in open_items if item['derived']['scheduled_only']}
    scheduled = (bool(open_items) and len(scheduled_slugs) == len(open_items)
                 and all(step.get('deliverable') in scheduled_slugs for step in remaining))
    outside_slugs = {item['deliverable'] for item in open_items if item['derived']['outside_only']}
    outside_only = (bool(open_items) and len(outside_slugs) == len(open_items)
                    and all(step.get('deliverable') in outside_slugs for step in remaining))
    blocked = (any(item['status'] == 'blocked' or item['blockers'] or item['waiting_on_others']
                   or any(reason['kind'] == 'outside' for reason in item['derived'].get('wait_reasons', []))
                   or next(dependencies.unmet(item, timestamp), None) for item in open_items)
               or any(not step.get('deliverable') and (
                   step.get('blockers') or step.get('outside_wait') or next(dependencies.unmet(step, timestamp), None))
                      for step in remaining))
    status = ('done' if done_at else 'idle' if goal['parked'] else 'active' if live else 'waiting_on_owner' if owner_waiting
              else 'scheduled' if scheduled else 'blocked' if blocked else 'idle')
    activation = None
    if status == 'scheduled':
        activation = min((row['derived']['activation_at'] for item in open_items
                          for row in [*item['questions'], item['owner_wait'] or {}] if is_scheduled(row)),
                         key=datetime.fromisoformat)
    idle_hours = None
    if status == 'idle':
        last_activity = max([datetime.fromisoformat(goal['updated_at']),
                            *(datetime.fromisoformat(item['updated_at']) for item in deliverables),
                            *(activity['last_activity_at'] for item in open_items
                              if (activity := activities.get(item.get('owner'))) and activity['last_activity_at'])])
        idle_hours = max(0, (timestamp - last_activity) // timedelta(hours=1))
    answered_count = sum(bool(item['derived'].get('answered_wait')) for item in open_items)
    needs_owner = sum(bool(item['derived'].get('needs_owner')) for item in open_items) if not goal['parked'] and not done_at else 0
    waiting = {}
    if not goal['parked'] and not done_at:
        for item in open_items:
            subjects = {(reason['kind'], reason['subject']) for reason in item['derived'].get('wait_reasons', [])}
            for kind, subject in sorted(subjects):
                waiting[kind, subject] = waiting.get((kind, subject), 0) + 1
    return {**{key: value for key, value in goal.items() if not key.startswith('_')},
            **({'ready_to_close_at': ready_at} if ready_at else {}),
            'status': status, 'done_at': done_at, 'steps': steps,
            'remaining_steps': remaining, 'scheduled_only': status == 'scheduled',
            'activation_at': activation, 'idle_hours': idle_hours,
            'deliverables': deliverables, 'owner_waits': waits, 'running_status': running,
            'outside_only': outside_only,
            **({'needs_owner_count': needs_owner} if needs_owner else {}),
            **({'waiting_reasons': [{'kind': kind, 'subject': subject, 'count': count}
                                    for (kind, subject), count in waiting.items()]} if waiting else {}),
            **({'answered_wait_count': answered_count} if answered_count and not goal['parked'] and not done_at else {}),
            'live_running_status': live_running,
            'wait_since': waits[0]['since'] if waits else None}


def stale_goal(goal, timestamp, threshold):
    if goal['status'] == 'done' or goal['parked'] or goal['scheduled_only'] or goal.get('outside_only'):
        return None
    days = (timestamp - datetime.fromisoformat(goal['updated_at'])).days
    reasons = []
    if days >= threshold:
        reasons.append('no_movement')
    # Keep the existing stale-check reasons while projected goal labels evolve.
    if (goal['status'] != 'active' and goal['remaining_steps'] and not goal['owner_waits']
            and not any(item['status'] in RUNNING for item in goal['deliverables'])):
        reasons.append('paused_with_steps')
    if not reasons:
        return None
    escalation = 'owner' if days >= 5 else 'orchestrator' if days >= 2 else None
    return {'days_without_movement': max(0, days), 'reasons': reasons,
            'escalation': escalation,
            'action': 'escalate_to_owner' if escalation == 'owner' else 'restart_or_park'}
