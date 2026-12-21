"""Plan, publish and roll out an explicitly approved agent-kit release."""
import argparse
import contextlib
import fcntl
import json
import os
from pathlib import Path
import re
import shlex
import signal
import stat
import subprocess
import sys
import tempfile
import time
import tomllib

from sync import ROOT, atomic, digest, existing_worktrees, identity, load_registry, locations
from tools.evidence import private_dirs
from tools.machine import evidence_directory, heavy_mode, private_overlay_path, project_context
from tools.registry_paths import checkout_identity, registered_root
from tools.release_gate import (CANCELLATION_SIGNALS, CANDIDATE_CHECKS, GATE, GATE_TIMEOUT_SETTING_ERROR,
                                close_admission, gate_state_path)

TAG = re.compile(r'v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\Z', re.ASCII)
SMOKE_PATHS = {
    'client/goals-sidebar.tsx': (0, 3, 4),
    'client/goal-screen.tsx': (0, 1, 3, 5),
    'client/pills.tsx': (2,),
    'client/commands.ts': (1, 2),
    'client/open-agent-board.ts': (2,),
    'client/use-agent-board-scope.ts': (2,),
    'client/board.tsx': (2, 3, 4, 5),
    'client/views.tsx': (2, 4, 5),
    'client/actions.tsx': (5,),
}
MAIN = 'refs/heads/main'
FILES = ('VERSION', 'CHANGELOG.md')
GATE_COMMAND = 'agent-kit heavy unit-test -- python3 ' + ' '.join(GATE)
GATE_CANCELLED = 'full unittest gate cancelled; no test result'
UNRELEASED = re.compile(rb'\A(?:\xef\xbb\xbf)?(?:[ \t]*\r?\n)*(# Unreleased)(?=\r?\n|\Z)')
SMOKE = (
    'Sidebar Work board → global goals, including the Waiting on you queue.',
    'Project Command Center → goals for the selected project workspace.',
    'Board pill and /board → role-scoped work board beside agent chat (tab fallback); '
    'orchestrator goals, lead/worker deliverable, /board project goals fallback.',
    'Goals screen → goal detail and All deliverables, including navigation back to Project goals.',
    'Sidebar goals view → selected goal detail; All deliverables → selected project board.',
    'Goal detail → deliverable drill-in and Lead chat; deliverable Open chat → owner chat; '
    'Mockups → Designer chat when a design is attached.',
)


class ReleaseError(ValueError):
    pass


def capture(repo, args, label, allowed=(0,), timeout=90, *, output=True, env=None, pass_fds=()):
    try:
        result = subprocess.run(args, cwd=repo, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE if output else subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, timeout=timeout, env=env, pass_fds=pass_fds)
    except (OSError, subprocess.TimeoutExpired):
        raise ReleaseError(f'{label} could not complete') from None
    if result.returncode not in allowed:
        raise ReleaseError(f'{label} failed (exit {result.returncode})')
    return result


def git(repo, *args, allowed=(0,), env=None, pass_fds=()):
    return capture(repo, ('git', '--no-optional-locks', '-c', 'core.fsmonitor=false',
                          '--no-replace-objects', *args), f'git {args[0]}', allowed, env=env, pass_fds=pass_fds)


def ref(repo, name):
    return git(repo, 'rev-parse', '--verify', '--quiet', name, allowed=(0, 1)).stdout.decode().strip()


def ancestor(repo, base, tip):
    return git(repo, 'merge-base', '--is-ancestor', base, tip, allowed=(0, 1)).returncode == 0


def live_origin(repo):
    fetch = git(repo, 'remote', 'get-url', '--all', 'origin').stdout.splitlines()
    push = git(repo, 'remote', 'get-url', '--push', '--all', 'origin').stdout.splitlines()
    if len(fetch) != 1 or fetch != push:
        raise ReleaseError('origin must have one matching fetch and push URL')
    if git(repo, 'config', '--get', 'remote.origin.receivepack', allowed=(0, 1)).returncode == 0:
        raise ReleaseError('origin has a custom receive-pack command')
    refs = dict(line.decode().strip().split('\t')[::-1] for line in
                git(repo, 'ls-remote', '--exit-code', 'origin', MAIN, 'refs/tags/v*').stdout.splitlines())
    if MAIN not in refs:
        raise ReleaseError('live origin/main is missing')
    return digest(fetch[0]), refs


def acquire_live_main(repo, commit):
    if not ref(repo, commit + '^{commit}'):
        git(repo, 'fetch', '--no-tags', '--no-write-fetch-head', '--refmap=', 'origin', MAIN)
    if ref(repo, commit + '^{commit}') != commit:
        raise ReleaseError('live origin/main changed during fetch; try again')


def prior_tag(repo, tag, candidate, refs):
    versions = sorted((name[10:] for name in refs if name.startswith('refs/tags/')
                       and TAG.fullmatch(name[10:]) and name[10:] != tag),
                      key=version_tuple, reverse=True)
    for version in versions:
        name = f'refs/tags/{version}'
        commit = refs.get(name + '^{}', refs[name])
        if not ref(repo, commit + '^{commit}'):
            raise ReleaseError(f'published tag {version} is unavailable locally; fetch origin tags')
        if ancestor(repo, commit, candidate):
            return version, commit
    return None, None


def version_tuple(tag):
    return tuple(map(int, tag[1:].split('.')))


def release_prior(repo, tag, candidate, refs):
    prior = list(prior_tag(repo, tag, candidate, refs))
    if prior[0] and version_tuple(tag) <= version_tuple(prior[0]):
        raise ReleaseError('release version must be greater than the prior published tag')
    return prior


def tested_commit(repo, plan, commit):
    candidate = plan['candidate']
    parents = git(repo, 'rev-list', '--parents', '-n', '1', commit).stdout.decode().split()
    changes = git(repo, 'diff-tree', '--no-commit-id', '--name-only', '-r', '-z',
                  candidate, commit).stdout.rstrip(b'\0').split(b'\0')
    expected = release_files(repo, plan['tag'], candidate)
    if (parents != [commit, candidate] or set(changes) != {name.encode() for name in FILES}
            or any(regular_blob(repo, commit, name) != data for name, data in expected.items())):
        raise ReleaseError('recovery commit does not match the approved release tree')


def tag_state(repo, tag, refs):
    name = f'refs/tags/{tag}'
    return ref(repo, name), refs.get(name, '')


def regular_blob(repo, commit, name):
    entry = git(repo, 'ls-tree', commit, '--', name).stdout.split()
    if len(entry) != 4 or entry[0] != b'100644' or entry[1] != b'blob':
        raise ReleaseError(f'{name} must be a regular, non-executable tracked file')
    return git(repo, 'cat-file', 'blob', entry[2].decode()).stdout


def release_files(repo, tag, candidate):
    old_version = regular_blob(repo, candidate, 'VERSION').strip().decode('ascii')
    if not TAG.fullmatch('v' + old_version) or version_tuple(tag) <= version_tuple('v' + old_version):
        raise ReleaseError('release version must be greater than candidate VERSION')
    changelog = regular_blob(repo, candidate, 'CHANGELOG.md')
    # The first heading must be the release entry. Keep every other byte as-is.
    first = UNRELEASED.match(changelog)
    if not first:
        raise ReleaseError('CHANGELOG.md must start with # Unreleased')
    start, end = first.span(1)
    return {'VERSION': (tag[1:] + '\n').encode(),
            'CHANGELOG.md': changelog[:start] + b'# ' + tag[1:].encode() + changelog[end:]}


def local_branch_tip(repo, name):
    if (name == 'main' or name.startswith('-') or name.startswith('refs/')
            or git(repo, 'check-ref-format', f'refs/heads/{name}', allowed=(0, 1)).returncode):
        raise ReleaseError('each --branch must name a local branch other than main')
    return git(repo, 'show-ref', '--hash', '--verify', f'refs/heads/{name}',
               allowed=(0, 1, 128)).stdout.decode().strip()


def branch_tips(repo, names, base):
    steps = []
    for name in names:
        tip = local_branch_tip(repo, name)
        if not tip or not ancestor(repo, base, tip):
            raise ReleaseError(f'branch {name!r} is missing or cannot fast-forward in the given order')
        steps.append([name, tip])
        base = tip
    return steps, base


def rollout_targets():
    targets = []
    for key, entry in sorted(load_registry().items()):
        common = Path(key).resolve()
        # Older hooks could replace repo with a transient linked-worktree path.
        # Git's first -z porcelain worktree record identifies the primary root.
        root = registered_root(common, entry['repo'])
        targets.append([key, str(root), entry['mode'], entry['version']])
    return targets


def validate_rollout_targets(targets):
    for key, path, mode, _ in targets:
        if mode != 'private':
            continue
        target = Path(path).resolve()
        common = Path(key).resolve()
        if checkout_identity(target) != (target, common):
            raise ReleaseError('private rollout target cannot be resolved; re-register it with explicit agent-kit sync before release')


def build_plan(repo, tag, names, resume=None, evidence=False):
    origin, refs = live_origin(repo)
    local = ref(repo, MAIN)
    local_tag, remote_tag = tag_state(repo, tag, refs)
    if resume:
        # A legacy journal may name a linked checkout. Compare its resolved
        # write target with the current canonical target while retaining exact
        # approval checks for private destinations and pins.
        plan = dict(resume['plan'])
        commit = resume.get('commit')
        if tag != plan['tag'] or origin != plan['origin']:
            raise ReleaseError('release tag or origin changed since approval')
        if remote_tag:
            if not commit or local_tag != commit or remote_tag != commit:
                raise ReleaseError('target tag conflicts with the approved release')
            live_main = refs[MAIN]
            if not ref(repo, live_main + '^{commit}'):
                raise ReleaseError('live origin/main is unavailable locally; run git fetch origin main, then retry')
            if not local or not ancestor(repo, commit, local) or not ancestor(repo, local, live_main):
                raise ReleaseError('local or live origin/main diverged from the published release')
        else:
            if resume.get('published'):
                raise ReleaseError('published target tag disappeared from origin')
            allowed = {plan['base'], *(tip for _, tip in plan['branches'])}
            if (local not in allowed | {commit} or refs[MAIN] != plan['base']
                    or (local_tag and (local != commit or local_tag != commit))):
                raise ReleaseError('main or the target tag conflicts with the approved release')
        if commit:
            tested_commit(repo, plan, commit)
        if names and list(names) != [name for name, _ in plan['branches']]:
            raise ReleaseError('branch arguments differ from the approved release')
        targets = rollout_targets()
        current_private = [row for row in targets if row[2] == 'private']
        approved_private = []
        for row in plan['targets']:
            if row[2] == 'private':
                approved_private.append([row[0], str(registered_root(row[0], row[1])), row[2], row[3]])
        if ([(row[0], row[1], row[2]) for row in current_private]
                != [(row[0], row[1], row[2]) for row in approved_private]
                or any(current[3] not in (approved[3], tag)
                       for current, approved in zip(current_private, approved_private))):
            raise ReleaseError('registered private rollout destinations or pins changed since approval')
        plan['targets'] = targets
    else:
        if not local or local != refs[MAIN]:
            raise ReleaseError('local main must match live origin/main')
        if local_tag or remote_tag:
            raise ReleaseError('target tag already exists; an approved recovery record is required')
        steps, candidate = branch_tips(repo, names, local)
        if evidence and not names:
            candidate = ref(repo, 'HEAD')
            if not ancestor(repo, local, candidate):
                raise ReleaseError('preview HEAD is not descended from live origin/main')
        plan = {'tag': tag, 'origin': origin, 'base': local, 'candidate': candidate,
                'branches': steps, 'targets': rollout_targets()}
    validate_rollout_targets(plan['targets'])
    source_common = identity(repo)[1]
    source_root = Path(repo).resolve()
    if any(mode == 'shared'
           and (Path(key).resolve() == source_common or Path(path).resolve() == source_root)
           for key, path, mode, _ in plan['targets']):
        raise ReleaseError('release checkout is registered in shared mode; publish from a separate repository')
    if resume and remote_tag:
        return plan, True
    prior = release_prior(repo, tag, plan['candidate'], refs)
    if prior[1]:
        changed = git(repo, 'diff', '--name-only', '--no-renames', '-z', prior[1],
                      plan['candidate'], '--', 'plugins/').stdout
    else:
        changed = git(repo, 'ls-tree', '-r', '--name-only', '-z', plan['candidate'],
                      '--', 'plugins/').stdout
    plugin = [os.fsdecode(name) for name in changed.split(b'\0') if name]
    if resume:
        if plan['prior'] != prior or plan['plugin'] != plugin:
            raise ReleaseError('prior published tag or plugin scope changed since approval')
    else:
        plan.update(prior=prior, plugin=plugin)
    release_files(repo, tag, plan['candidate'])
    return plan, bool(remote_tag)


def evidence_path(repo, plan):
    config = project_context(repo)['overlay']
    if 'evidence_dir' not in config:
        config = {'evidence_dir': str((locations()[1]/'evidence').absolute())}
    root = evidence_directory(config, repo)
    key = digest(json.dumps([plan['origin'], plan['tag'], plan['prior'], plan['candidate']]).encode())
    return root, root/'release-command'/plan['tag']/key


def read_evidence(repo, plan):
    root, path = evidence_path(repo, plan)
    for directory in (path, *path.parents):
        if not directory.is_relative_to(root):
            break
        if directory.is_symlink() or not directory.is_dir() or directory.stat().st_mode & 0o077:
            return False
    receipt, screenshot = path/'smoke.json', path/'screenshot'
    for file in (receipt, screenshot):
        if file.is_symlink() or not file.is_file() or file.stat().st_mode & 0o077:
            return False
    try:
        data = json.loads(receipt.read_text())
        image = screenshot.read_bytes()
        return (bool(image) and data['image_sha256'] == digest(image)
                and bool(data['note'].strip()) and data['candidate'] == plan['candidate']
                and data['prior'] == plan['prior'] and data['tag'] == plan['tag'])
    except (ValueError, KeyError, TypeError, AttributeError):
        return False


def write_bytes(path, value, mode=0o600):
    fd, filename = tempfile.mkstemp(prefix='.agent-kit-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as file:
            file.write(value)
        os.chmod(filename, mode)
        os.replace(filename, path)
    finally:
        Path(filename).unlink(missing_ok=True)


def record_smoke(repo, plan, args):
    if not plan['plugin']:
        raise ReleaseError('the candidate has no plugin changes')
    if not args.screenshot or not args.note or not args.note.strip():
        raise ReleaseError('--record-smoke requires --screenshot and a nonempty --note')
    if ref(repo, 'HEAD') != plan['candidate']:
        raise ReleaseError('check out the exact candidate before recording smoke evidence')
    flags = git(repo, 'ls-files', '-v', '-z', '--', 'plugins/').stdout.split(b'\0')
    if (any(entry and entry[:1] != b'H' for entry in flags)
            or git(repo, 'status', '--porcelain=v1', '-z', '--untracked-files=all',
                   '--ignore-submodules=none', '--', 'plugins/').stdout):
        raise ReleaseError('commit plugin changes and use a fully visible index before recording smoke evidence')
    if args.screenshot.is_symlink() or not args.screenshot.is_file():
        raise ReleaseError('smoke screenshot must be a regular file')
    image = args.screenshot.read_bytes()
    if not image:
        raise ReleaseError('smoke screenshot is empty')
    root, path = evidence_path(repo, plan)
    private_dirs(path, root)
    write_bytes(path/'screenshot', image)
    atomic(path/'smoke.json', json.dumps({'tag': plan['tag'], 'candidate': plan['candidate'],
           'prior': plan['prior'], 'image_sha256': digest(image), 'note': args.note}) + '\n')
    print(f'Smoke evidence saved for {plan["candidate"]} at {path}')


def git_context(repo, *, index_locked=False):
    branch = git(repo, 'symbolic-ref', '-q', 'HEAD', allowed=(0, 1)).stdout.strip()
    if branch != MAIN.encode():
        raise ReleaseError('release requires a checkout of local main')
    shallow, git_dir = git(repo, 'rev-parse', '--is-shallow-repository',
                           '--absolute-git-dir').stdout.split(b'\n', 1)
    if shallow != b'false':
        raise ReleaseError('release requires a complete Git history')
    directory = Path(os.fsdecode(git_dir.rstrip(b'\n')))
    for operation in ('MERGE_HEAD', 'CHERRY_PICK_HEAD', 'REVERT_HEAD', 'rebase-merge',
                      'rebase-apply', 'sequencer', 'BISECT_START', 'index.lock'):
        if operation == 'index.lock' and index_locked:
            continue
        if (directory/operation).exists():
            raise ReleaseError('finish the in-progress Git operation before releasing')


def check_pinned_checkout(repo, expected_head):
    index = Path(os.fsdecode(git(repo, 'rev-parse', '--path-format=absolute', '--git-path', 'index').stdout.rstrip(b'\n')))
    original = index.read_bytes()
    # Git's worktree diff can rewrite the index while refreshing stat data.
    # Run both pinned comparisons on one private copy to preserve the live index.
    with tempfile.TemporaryDirectory(prefix='agent-kit-abort-index-') as directory:
        snapshot = Path(directory)/'index'
        write_bytes(snapshot, original)
        env = {**os.environ, 'GIT_INDEX_FILE': str(snapshot)}
        for args in (('--cached',), ()):
            if git(repo, '-c', 'core.splitIndex=false', '-c', 'diff.autoRefreshIndex=true', 'diff', '--quiet',
                   '--ignore-submodules=none', *args, expected_head, '--', allowed=(0, 1), env=env).returncode:
                raise ReleaseError(f'the checkout and index must match the abort target {expected_head}')
    if index.read_bytes() != original:
        raise ReleaseError(f'the index changed while checking the abort target {expected_head}')
    if ref(repo, 'HEAD') != expected_head:
        raise ReleaseError(f'local main moved away from the abort target {expected_head}')


def check_checkout(repo, plan, state, *, index_locked=False, expected_head=None):
    git_context(repo, index_locked=index_locked)
    head = ref(repo, 'HEAD')
    if expected_head is not None and head != expected_head:
        raise ReleaseError(f'local main moved away from the abort target {expected_head}')
    flags = git(repo, 'ls-files', '-v', '-z').stdout.split(b'\0')
    if any(entry and entry[:1] != b'H' for entry in flags):
        raise ReleaseError('release requires a fully visible, resolved Git index')
    entries = git(repo, 'status', '--porcelain=v1', '-z', '--untracked-files=all',
                  '--ignore-submodules=none', '--no-renames').stdout.split(b'\0')
    status = [entry for entry in entries if entry and entry != b'?? agent-kit.toml']
    candidate = plan['candidate']
    if state is None or head != candidate or not state.get('editing'):
        if status:
            raise ReleaseError('release requires a clean checkout and index')
        if expected_head is not None:
            check_pinned_checkout(repo, expected_head)
        return
    expected = release_files(repo, plan['tag'], candidate)
    for entry in status:
        if (entry[3:] not in (b'VERSION', b'CHANGELOG.md')
                or entry[:2] not in (b' M', b'M ', b'MM')):
            raise ReleaseError('checkout has changes outside the authorized release edits')
    for name, new in expected.items():
        path = repo/name
        if not stat.S_ISREG(path.lstat().st_mode) or path.stat().st_mode & 0o111:
            raise ReleaseError(f'{name} has unexpected file type or mode')
        entries = git(repo, 'ls-files', '--stage', '--', name).stdout.splitlines()
        if len(entries) != 1 or not re.fullmatch(rb'100644 [0-9a-f]+ 0\t' + name.encode(), entries[0]):
            raise ReleaseError(f'{name} has an unexpected staged mode')
        old = regular_blob(repo, candidate, name)
        index = git(repo, 'cat-file', 'blob', ':' + name).stdout
        if path.read_bytes() not in (old, new) or index not in (old, new):
            raise ReleaseError(f'{name} does not match the candidate or approved release bytes')


def note_untracked_overlay(repo):
    if os.path.lexists(repo/'agent-kit.toml') and not git(repo, 'ls-files', '--', 'agent-kit.toml').stdout:
        print('Preflight found an untracked agent-kit.toml. The gate uses the committed candidate tree.')


def show_smoke(plan):
    for i, line in enumerate(SMOKE, 1):
        print(f'    {i}. {line}')
    for path in plan['plugin']:
        checks = SMOKE_PATHS.get(path.removeprefix('plugins/work-board/'))
        scope = ', '.join(str(i + 1) for i in checks) if checks else 'full routing sweep'
        print(f'    {path!r} → {scope}')


def show_plan(plan, published, skip, evidence_ok):
    print(f'Release {plan["tag"]} | live main base {plan["base"]}')
    for name, tip in plan['branches']:
        print(f'  Fast-forward {name} → {tip}')
    print(f'  Candidate {plan["candidate"]} | prior tag {plan["prior"][0] or "(none)"}')
    if plan['plugin']:
        print('  Work-board visual smoke checklist (use the Paseo browser on the candidate)')
        show_smoke(plan)
    if plan['plugin'] or skip:
        smoke = 'override: ' + skip if skip else ('evidence verified' if evidence_ok else 'evidence required')
        print(f'  Smoke: {smoke}')
    print('  Replace VERSION and the top changelog heading')
    print(f'  Run {GATE_COMMAND}, then commit and tag')
    print('  Atomically push main and the tag to origin' + (' (published)' if published else ''))
    if plan['plugin']:
        print('  Run paseo plugin reload work-board after publication')
    for _, repo, mode, pin in plan['targets']:
        if mode == 'shared':
            print(f'  {repo!r}: shared mode — adopt via your own flow (no release sync or writes)')
        else:
            print(f'  {repo!r}: check managed files ({mode}, {pin}), sync to {plan["tag"]}, then doctor in every worktree')


def summarize(rows, resume=None):
    if rows:
        print('\n| Action | Result |\n| --- | --- |')
        for action, result in rows:
            print(f'| {action.replace("|", "/")} | {result.replace("|", "/")} |')
    if resume:
        print(f'Resume after resolving the reported issue: {resume}')


@contextlib.contextmanager
def release_lock(path):
    with os.fdopen(os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), 'r+') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ReleaseError('another release is running in this repository') from None
        yield


def release_context():
    for name in ('GIT_DIR', 'GIT_COMMON_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE',
                 'GIT_OBJECT_DIRECTORY', 'GIT_ALTERNATE_OBJECT_DIRECTORIES', 'GIT_NAMESPACE'):
        if name in os.environ:
            raise ReleaseError('unset Git repository overrides before running release')
    repo, common = identity(Path.cwd())
    try:
        _, executable_common = identity(ROOT)
    except subprocess.CalledProcessError:
        raise ReleaseError('run release using the executable from an agent-kit Git checkout') from None
    if common != executable_common:
        raise ReleaseError('release requires the executable and working directory to share the agent-kit Git repository')
    return repo, common


def recovery_bytes(path):
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ReleaseError('release recovery record is not a regular file')
    return path.read_bytes() if path.exists() else None


def prepare_receipt(common, tag):
    return common/f'agent-kit-prepared-{tag}.json'


def require_prepare_receipt(common, plan):
    tag = plan['tag']
    for name, tip in plan['branches']:
        if not name.startswith('integrate-') or not TAG.fullmatch('v' + name.removeprefix('integrate-')):
            continue
        if name != f'integrate-{tag[1:]}' or tip != plan['candidate']:
            raise ReleaseError('the prepared integration branch must match the target tag and final candidate')
        path = prepare_receipt(common, tag)
        raw = recovery_bytes(path)
        try:
            receipt = json.loads(raw) if raw is not None else {}
        except ValueError:
            receipt = {}
        if (not isinstance(receipt, dict) or
                any(receipt.get(key) != plan[key] for key in ('tag', 'base', 'candidate'))):
            raise ReleaseError(f'{name} needs a passing prepare receipt for {tag} at {tip}; '
                               'run agent-kit release prepare with the approved branches')


def maintenance_main(action, argv):
    parser = argparse.ArgumentParser(prog=f'agent-kit release {action}')
    parser.add_argument('tag')
    if action == 'prepare':
        parser.add_argument('--branch', action='append', required=True, help='approved local branch to merge, in order')
        parser.add_argument('--entry', metavar='BRANCH=TEXT', action='append', default=[],
                            help='one-line changelog entry for an approved branch')
    args = parser.parse_args(argv)
    if not TAG.fullmatch(args.tag):
        parser.error('tag must be vX.Y.Z')
    try:
        repo, common = release_context()
        with release_lock(common/'agent-kit-release.lock'):
            if action == 'prepare':
                from tools.release_prepare import prepare_release
                prepare_release(repo, common, args.tag, args.branch, args.entry, ref(ROOT, 'HEAD'))
            else:
                from tools.release_abort import abort_release
                abort_release(repo, common, args.tag)
    except (ReleaseError, ValueError, OSError, subprocess.CalledProcessError, KeyError, TypeError,
            EOFError, KeyboardInterrupt) as error:
        print(f'agent-kit release {action}: '
              f'{error if isinstance(error, ReleaseError) else "operation could not complete"}', file=sys.stderr)
        return 2
    return 0


def run_gate(repo, args, outcome_file, state):
    interrupted = None

    def interrupt(signum, frame):
        nonlocal interrupted
        if interrupted is None:
            interrupted = signum

    previous = {sig: signal.signal(sig, interrupt) for sig in CANCELLATION_SIGNALS}
    try:
        # Own signal delivery so a foreground interrupt cannot kill a worker
        # that is still cleaning up its suite process group.
        try:
            runner = subprocess.Popen(args, cwd=repo, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                      stderr=subprocess.DEVNULL, start_new_session=True)
        except OSError:
            message = GATE_CANCELLED if interrupted is not None else 'full unittest gate heavy runner could not start'
            raise ReleaseError(message) from None
        forwarded = False
        while True:
            try:
                if interrupted is not None and not forwarded:
                    with contextlib.suppress(OSError):
                        close_admission(state)
                    runner.send_signal(interrupted)
                    forwarded = True
                code = runner.wait(timeout=0.1)
                # Wrappers can leave an admitted worker behind. Close admission
                # before waiting on its lock so a late worker cannot start.
                try:
                    close_admission(state)
                finally:
                    fcntl.flock(state, fcntl.LOCK_EX)
                break
            except subprocess.TimeoutExpired:
                continue
            except KeyboardInterrupt:
                interrupt(signal.SIGINT, None)
        if interrupted is not None:
            if outcome_file.exists() and outcome_file.read_bytes() == b'started':
                raise ReleaseError('full unittest gate worker exited without confirming cleanup')
            raise ReleaseError(GATE_CANCELLED)
        return code
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def gate_timeout_message(check, status, submitted):
    if status == b'timeout':
        # A journal can pin a published worker that predates timing reports.
        return f'{check} timed out after 30 min; no test result'
    if match := re.fullmatch(rb'timeout ([0-9]{1,9}) ([0-9]{1,12}\.[0-9]{6})', status):
        ran = int(match[1])
        waited = max(0, round(float(match[2]) - submitted))
        return (f'{check} timed out after running for {ran // 60} min {ran % 60:02d} sec '
                f'(waited {waited // 60} min {waited % 60:02d} sec for the gate worker to start); no test result')
    return None


def gate_result(outcome_file, runner_code, submitted, *, complete=False):
    try:
        outcome = outcome_file.read_bytes()
    except FileNotFoundError:
        raise ReleaseError('full unittest gate failed before worker startup '
                           f'(scheduler admission or worker launch, heavy runner exit {runner_code}). '
                           'Check agent-kit heavy status before retrying') from None
    outcome, _, diagnostics = outcome.partition(b'\n')
    if diagnostics:
        print('Release gate diagnostics could not be saved in full', file=sys.stderr)
    if outcome == b'interrupted':
        raise ReleaseError(GATE_CANCELLED)
    if outcome == b'invalid-timeout':
        raise ReleaseError(GATE_TIMEOUT_SETTING_ERROR)
    if b'=' in outcome:
        label, status = outcome.split(b'=', 1)
        check = next((name for name, _, _ in CANDIDATE_CHECKS if name.encode() == label), None)
        if check is not None:
            if message := gate_timeout_message(check, status, submitted):
                raise ReleaseError(message)
            if re.fullmatch(rb'-?[0-9]{1,3}', status):
                raise ReleaseError(f'{check} failed (exit {int(status)})')
    if message := gate_timeout_message('full unittest gate', outcome, submitted):
        return message
    try:
        code = int(outcome)
    except ValueError:
        raise ReleaseError('full unittest gate worker did not report a completed result '
                           f'(heavy runner exit {runner_code})') from None
    if code:
        if complete:
            raise ReleaseError(f'full unittest gate failed (exit {code}) for the combined candidate; '
                               'inspect the saved gate log and prepare again after fixing the approved branches')
        raise ReleaseError(f'full unittest gate failed (exit {code}). Run {GATE_COMMAND} in this checkout '
                           'to inspect the failure before retrying')
    if runner_code:
        raise ReleaseError(f'heavy runner failed (exit {runner_code}) after the full unittest gate passed')
    return None


def gate_invocation(repo, checkout, args):
    scheduler = heavy_mode()['path']
    if not scheduler:
        return args
    common = identity(repo)[1]
    entry = load_registry().get(str(common), {})
    overlay = tomllib.loads(private_overlay_path(common).read_text()) if entry.get('mode') == 'private' else None
    context = project_context(checkout, overlay=overlay)
    name = context['overlay'].get('project') or (common.parent.name if common.name == '.git' else common.name)
    return (scheduler, '--project', str(common), '--project-name', name,
            '--project-max', str(context['max']), 'unit-test', '--', *args)


def gate_timeout(repo, plan, *, complete=False, controller=None):
    root = (locations()[1]/'release-gates').absolute()
    private_dirs(root, root)
    with tempfile.NamedTemporaryFile(prefix=f'{plan["tag"]}-', suffix='.log', dir=root,
                                     delete=False) as file:
        log = Path(file.name)
    with tempfile.TemporaryDirectory(prefix='agent-kit-release-gate-') as directory:
        outcome = Path(directory)/'outcome'
        checkout = Path(directory)/'candidate'
        try:
            controller = controller or ref(ROOT, 'HEAD')
            worker = Path(directory)/'release_gate.py'
            write_bytes(worker, regular_blob(ROOT, controller, 'tools/release_gate.py'))
            print(f'Release gate controller {controller}', flush=True)
            git(repo, 'clone', '--shared', '--no-checkout', '--', str(repo), str(checkout))
            git(checkout, '-c', 'core.hooksPath=/dev/null', 'checkout', '--detach', plan['candidate'])
            git(checkout, 'remote', 'remove', 'origin')
            for name, value in release_files(repo, plan['tag'], plan['candidate']).items():
                write_bytes(checkout/name, value, mode=0o644)
            args = (sys.executable, '-I', str(worker), str(outcome),
                    '--checkout', str(checkout), '--log', str(log))
            if complete:
                args += ('--complete',)
            args = gate_invocation(repo, checkout, args)
            with gate_state_path(outcome).open('x+b') as state:
                submitted = time.monotonic()
                runner_code = run_gate(repo, args, outcome, state)
            message = gate_result(outcome, runner_code, submitted, complete=complete)
            if message is None:
                try:
                    log.unlink(missing_ok=True)
                except OSError:
                    print('Could not remove the completed release gate log', file=sys.stderr)
            return message
        except ReleaseError as error:
            with contextlib.suppress(OSError):
                if not log.stat().st_size:
                    log.write_text(f'{error}\n', encoding='utf-8')
            raise
        finally:
            if log.exists():
                print(f'Release gate log {log}', file=sys.stderr)
                summary = outcome.with_suffix('.failures')
                with contextlib.suppress(OSError):
                    if summary.exists() and (failed := summary.read_text().splitlines()):
                        print('Failing tests', file=sys.stderr)
                        for test in failed:
                            print(f'  {test}', file=sys.stderr)


def publish(repo, plan, state, save, rows):
    tag = plan['tag']
    tag_ref = f'refs/tags/{tag}'
    candidate = plan['candidate']
    commit = state.get('commit')
    head = ref(repo, 'HEAD')
    # The journal's immutable tips identify exactly which prefixes have landed.
    tips = [tip for _, tip in plan['branches']]
    next_step = max((i + 1 for i, tip in enumerate(tips) if tip == head), default=0)
    for i, (name, tip) in enumerate(plan['branches']):
        rows.append((f'Fast-forward {name}', 'verified' if head == commit or i < next_step else 'failed'))
        if rows[-1][1] == 'failed':
            check_checkout(repo, plan, state)
            git(repo, 'merge', '--ff-only', '--no-autostash', '--no-overwrite-ignore', tip)
            if ref(repo, 'HEAD') != tip:
                raise ReleaseError('main did not reach the approved branch tip')
            rows[-1] = (rows[-1][0], 'done')

    if ref(repo, 'HEAD') != commit:
        rows.append(('Release files and full unittest gate', 'failed'))
        check_checkout(repo, plan, state)
        state['editing'] = True
        save()
        expected = release_files(repo, tag, candidate)
        for name, value in expected.items():
            write_bytes(repo/name, value, mode=0o644)
        if not commit and (message := gate_timeout(repo, plan, controller=state['gate_controller'])):
            rows[-1] = (rows[-1][0], 'timed out')
            raise ReleaseError(message)
        check_checkout(repo, plan, state)
        for name, value in expected.items():
            if (repo/name).read_bytes() != value:
                raise ReleaseError(f'{name} changed during the gate')
        git(repo, 'add', '--', *FILES)
        for name, value in expected.items():
            if git(repo, 'cat-file', 'blob', ':' + name).stdout != value:
                raise ReleaseError(f'{name} was changed by Git staging filters')
        check_checkout(repo, plan, state)
        tree = git(repo, 'write-tree').stdout.decode().strip()
        rows[-1] = (rows[-1][0], 'verified' if commit else 'done')
        rows.append(('Release commit', 'failed'))
        if not commit:
            commit = git(repo, 'commit-tree', tree, '-p', candidate, '-m',
                         f'Release {tag}').stdout.decode().strip()
            tested_commit(repo, plan, commit)
            state['commit'] = commit
            save()
        elif ref(repo, commit + '^{tree}') != tree:
            raise ReleaseError('index differs from the tested release tree')
        check_checkout(repo, plan, state)
        git(repo, 'update-ref', '-m', f'Release {tag}', MAIN, commit, candidate)
        rows[-1] = ('Release commit', commit)
    else:
        rows.extend([('Release files and full unittest gate', 'verified'), ('Release commit', commit)])
    check_checkout(repo, plan, state)
    _, published = build_plan(repo, tag, [], state)
    rows.append(('Local tag', 'verified' if ref(repo, tag_ref) == commit else 'failed'))
    if rows[-1][1] == 'failed':
        git(repo, 'update-ref', tag_ref, commit, '0' * len(commit))
        rows[-1] = ('Local tag', 'done')
    rows.append(('Atomic publish', 'verified' if published else 'failed'))
    if not published:
        build_plan(repo, tag, [], state)
        git(repo, 'push', '--atomic', '--no-force', '--no-follow-tags', 'origin',
            f'{commit}:{MAIN}', f'{commit}:{tag_ref}')
        if not build_plan(repo, tag, [], state)[1]:
            raise ReleaseError('origin did not publish the approved main and tag')
        rows[-1] = ('Atomic publish', 'done')

    return commit


def execute(repo, plan, published, state, state_file, skip, rows, controller):
    def save():
        atomic(state_file, json.dumps(state, indent=2) + '\n')

    state['skip_smoke'] = skip
    state.setdefault('gate_controller', controller)
    state.setdefault('release_checkout', str(repo))
    rollout = state.setdefault('rollout', {'projects': {}})
    rollout['complete'] = False
    save()
    tag = plan['tag']
    if published:
        commit = state['commit']
        rows.extend((f'Fast-forward {name}', 'verified') for name, _ in plan['branches'])
        rows.extend([('Release files and full unittest gate', 'verified'), ('Release commit', commit),
                     ('Local tag', 'verified'), ('Atomic publish', 'verified')])
    else:
        commit = publish(repo, plan, state, save, rows)
    state['published'] = True
    save()

    if skip or plan['plugin']:
        result = f'override: {skip}' if skip else f'evidence verified at {str(evidence_path(repo, plan)[1])!r}'
        rows.append(('Paseo visual smoke', result))
    if plan['plugin']:
        rows.append(('Reload work-board', 'verified' if state.get('reloaded') else 'failed'))
        if not state.get('reloaded'):
            capture(repo, ('paseo', 'plugin', 'reload', 'work-board'), 'work-board reload', output=False)
            state['reloaded'] = True
            save()
            rows[-1] = ('Reload work-board', 'done')

    for key, path, mode, old_pin in plan['targets']:
        if mode == 'shared':
            rows.append((f'Adopt shared repository {path!r}', 'adopt via your own flow; release skipped'))
            continue
        project = {'status': 'checking', 'check': 'sync', 'worktree': path}
        rollout['projects'][key] = project
        save()
        try:
            action = f'Sync {path!r}'
            rows.append((action, 'failed'))
            result = capture(repo, (str(ROOT/'agent-kit'), 'sync', '--version', tag, path,
                                    '--source', str(repo), '--release-guard', key, mode, old_pin, commit),
                             action, allowed=(0, 3), timeout=600, output=False)
            if result.returncode == 3:
                project['status'] = 'repair'
                rows[-1] = (action, 'skipped: dirty managed files')
                return False
            rows[-1] = (action, 'done or already pinned')
            for worktree in list(existing_worktrees(Path(path))):
                project.update(check='doctor', worktree=str(worktree))
                action = f'Doctor {str(worktree)!r}'
                rows.append((action, 'failed'))
                if identity(worktree) != (worktree, Path(key)):
                    raise ReleaseError('rollout worktree identity changed')
                capture(repo, (str(ROOT/'agent-kit'), 'doctor', str(worktree)), action, output=False)
                rows[-1] = (action, 'passed')
            rollout['projects'][key] = {'status': 'verified'}
        except (ValueError, OSError, subprocess.CalledProcessError):
            project['status'] = 'repair'
            raise
        finally:
            save()
    if all(mode == 'shared' for _, _, mode, _ in plan['targets']):
        action = 'Refresh Board reminders'
        rows.append((action, 'failed'))
        capture(repo, (str(repo/'agent-kit'), '_refresh-published-board-reminders', tag, commit),
                action, output=False)
        rows[-1] = (action, 'done')
    rollout['complete'] = True
    save()
    return True


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] in ('prepare', 'abort'):
        return maintenance_main(argv[0], argv[1:])
    parser = argparse.ArgumentParser(prog='agent-kit release', description=__doc__,
                                     epilog='Use release prepare TAG --branch A to build a candidate, '
                                            'or release abort TAG to abandon an unpublished attempt.')
    parser.add_argument('tag')
    parser.add_argument('--branch', action='append', default=[], help='local branch to fast-forward, in order')
    execution = parser.add_mutually_exclusive_group()
    execution.add_argument('--dry-run', action='store_true', help='print the plan (default)')
    execution.add_argument('--apply', action='store_true')
    parser.add_argument('--yes', action='store_true', help='approve the printed plan without a prompt')
    parser.add_argument('--skip-smoke', metavar='REASON')
    parser.add_argument('--record-smoke', action='store_true', help='save evidence for the candidate without publishing')
    parser.add_argument('--screenshot', type=Path)
    parser.add_argument('--note')
    args = parser.parse_args(argv)
    if not TAG.fullmatch(args.tag):
        parser.error('tag must be vX.Y.Z')
    if (args.yes and not args.apply or args.record_smoke and (args.apply or args.dry_run or args.skip_smoke is not None)
            or not args.record_smoke and (args.screenshot is not None or args.note is not None)
            or args.skip_smoke is not None and not args.skip_smoke.strip()):
        parser.error('invalid approval or smoke options')
    skip = args.skip_smoke.strip() if args.skip_smoke else None
    if skip and (len(skip) > 400 or not skip.isprintable()):
        parser.error('--skip-smoke requires a reason on one line (at most 400 characters)')
    branch_args = [arg for name in args.branch for arg in ('--branch', name)]
    resume = None if args.record_smoke else shlex.join(
        ['agent-kit', 'release', args.tag, *branch_args, '--apply'])
    rows = []
    try:
        repo, common = release_context()
        controller = ref(ROOT, 'HEAD')
        pending = common/f'agent-kit-release-{args.tag}.json'

        def load():
            data = recovery_bytes(pending)
            return json.loads(data) if data is not None else None

        state = load()
        if state and state.get('abort'):
            raise ReleaseError(f'abort is in progress; run agent-kit release abort {args.tag}')
        skip = skip or (state or {}).get('skip_smoke')
        if not args.record_smoke:
            git_context(repo)
        plan, published = build_plan(repo, args.tag, args.branch, state, evidence=args.record_smoke)
        if args.record_smoke:
            show_smoke(plan)
            record_smoke(repo, plan, args)
            return 0
        if args.apply and not (state or {}).get('commit') and 'HEAVY_JOB_CLASS' in os.environ:
            raise ReleaseError(f'release needs its own scheduler admission. Run {resume} directly '
                               'from the main checkout outside the heavy job')
        require_receipt = not published and (state is None or state.get('prepare_receipt_version') == 1)
        if args.apply and require_receipt:
            require_prepare_receipt(common, plan)
        check_checkout(repo, plan, state)
        note_untracked_overlay(repo)
        evidence_ok = plan['plugin'] and not skip and read_evidence(repo, plan)
        show_plan(plan, published, skip, evidence_ok)
        if not args.apply:
            print('Dry run. Use --apply to approve this plan.')
            return 0
        if plan['plugin'] and not (evidence_ok or skip):
            raise ReleaseError('record candidate smoke evidence or supply --skip-smoke REASON')
        if not args.yes:
            if not sys.stdin.isatty():
                raise ReleaseError('interactive approval requires a terminal; use --apply --yes for explicit noninteractive approval')
            prompt = ('Resume this published release’s rollout?' if published else 'Apply this release plan?')
            if input(prompt + ' Type yes to continue: ').strip() != 'yes':
                print('Release declined.')
                return 1
        with release_lock(common/'agent-kit-release.lock'):
            if load() != state or build_plan(repo, args.tag, args.branch, state) != (plan, published):
                raise ReleaseError('release plan changed while awaiting approval; review a fresh plan')
            check_checkout(repo, plan, state)
            if require_receipt:
                require_prepare_receipt(common, plan)
            if evidence_ok and not read_evidence(repo, plan):
                raise ReleaseError('smoke evidence changed while awaiting approval')
            initial = {'plan': plan, 'prepare_receipt_version': 1}
            if not execute(repo, plan, published, state or initial, pending, skip, rows, controller):
                summarize(rows, resume)
                return 2
        summarize(rows)
        return 0
    except (ReleaseError, ValueError, OSError, subprocess.CalledProcessError, EOFError, KeyboardInterrupt) as error:
        print(f'agent-kit release: {error if isinstance(error, ReleaseError) else "operation could not complete"}',
              file=sys.stderr)
        if skip:
            rows.append(('Smoke override', skip))
        summarize(rows or [('Preflight', 'failed')], resume)
        return 2
