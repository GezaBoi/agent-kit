"""Read-only proof for automatic worktree archive."""
from collections import Counter
import os
import re
import selectors
import subprocess
from time import monotonic

GIT_PROOF_TIMEOUT = 12
PATCH_COMMIT_LIMIT = 200
PATCH_BYTE_LIMIT = 8 * 1024 * 1024
OBJECT_ID = re.compile(r'(?:[0-9a-f]{40}|[0-9a-f]{64})')
HEADS = 'refs/heads/'


def origin_snapshot(repo, branches):
    """Query the live origin default and exact published branch/upstream refs."""
    from .worktrees import git
    branches = {branch for branch in branches if branch.startswith(HEADS)}
    upstreams = {}
    if branches:
        fields = '%(refname)%00%(upstream:remotename)%00%(upstream:remoteref)'
        rows = git(repo, 'for-each-ref', '--format='+fields, *sorted(branches)).stdout
        for line in rows.splitlines():
            name, remote, remote_ref = line.split('\0')
            if name in branches and remote == 'origin' and remote_ref.startswith(HEADS):
                upstreams[name] = remote_ref
    requested = branches | set(upstreams.values())
    if len(requested) > 256 or sum(map(len, requested)) > 60_000:
        raise ValueError('too many origin refs to verify safely')
    result = git(repo, 'ls-remote', '--symref', '--', 'origin', 'HEAD', *sorted(requested),
                 timeout=GIT_PROOF_TIMEOUT,
                 env={**os.environ, 'GIT_TERMINAL_PROMPT': '0', 'GIT_OPTIONAL_LOCKS': '0'})
    base = None
    refs = {}
    for line in result.stdout.splitlines():
        value, sep, name = line.partition('\t')
        if not sep or name not in (requested | {'HEAD'}):
            raise ValueError('invalid origin ref advertisement')
        if name == 'HEAD' and value.startswith('ref: ') and base is None:
            base = value.removeprefix('ref: ')
        elif OBJECT_ID.fullmatch(value) and name not in refs:
            refs[name] = value
        else:
            raise ValueError('invalid origin ref advertisement')
    if not base or not base.startswith(HEADS) or 'HEAD' not in refs:
        raise ValueError('origin default branch is unavailable')
    if base in refs and refs[base] != refs['HEAD']:
        raise ValueError('origin default branch advertisement is inconsistent')
    return base, refs, upstreams


def available_commit(path, oid):
    from .worktrees import git
    if not oid:
        return False
    result = git(path, 'cat-file', '-t', oid, check=False)
    return result.returncode == 0 and result.stdout.strip() == 'commit'


def bounded_patch(path, commits):
    from .worktrees import git_environment
    command = ['git', '-C', str(path), 'show', '-p', '--format=commit %H', '--no-ext-diff',
               '--no-textconv', '--no-renames', '--no-color', '--no-notes', '--no-show-signature',
               '--full-index', '--binary', *commits, '--']
    deadline = monotonic() + GIT_PROOF_TIMEOUT
    output = bytearray()
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          env=git_environment()) as process:
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ)
                while len(output) <= PATCH_BYTE_LIMIT:
                    if not selector.select(max(0, deadline - monotonic())):
                        return None
                    chunk = os.read(process.stdout.fileno(), min(64 * 1024, PATCH_BYTE_LIMIT + 1 - len(output)))
                    if not chunk:
                        break
                    output.extend(chunk)
                if len(output) > PATCH_BYTE_LIMIT or process.wait(timeout=max(0, deadline - monotonic())) != 0:
                    return None
        finally:
            if process.poll() is None:
                process.kill()
    return bytes(output)


def patch_ids(path, commits):
    from .worktrees import git
    if not commits or (diff := bounded_patch(path, commits)) is None:
        return []
    # Keep raw bytes: text-mode pipes would normalize carriage returns that
    # are part of the patch, weakening the verbatim comparison.
    hashed = git(path, 'patch-id', '--verbatim', input=diff, text=False,
                 timeout=GIT_PROOF_TIMEOUT).stdout.decode('ascii')
    pairs = [line.split() for line in hashed.splitlines()]
    if any(len(pair) != 2 or not all(OBJECT_ID.fullmatch(value) for value in pair) for pair in pairs):
        raise ValueError('invalid verbatim patch evidence')
    return [patch for patch, commit in pairs if commit in commits]


def equivalent_commits(path, base, head):
    from .worktrees import git
    topic = git(path, 'rev-list', f'--max-count={PATCH_COMMIT_LIMIT+1}', base+'..'+head).stdout.splitlines()
    default = git(path, 'rev-list', f'--max-count={PATCH_COMMIT_LIMIT+1}', head+'..'+base).stdout.splitlines()
    if not topic or max(len(topic), len(default)) > PATCH_COMMIT_LIMIT:
        return False
    # Git cherry omits merge commits. A topic merge can contain unique edits.
    if git(path, 'rev-list', '--merges', '-1', base+'..'+head).stdout:
        return False
    cherry = git(path, 'cherry', base, head, timeout=GIT_PROOF_TIMEOUT).stdout.splitlines()
    if len(cherry) != len(topic) or any(not line.startswith('- ') for line in cherry):
        return False
    topic_ids = patch_ids(path, topic)
    default_ids = patch_ids(path, default)
    return len(topic_ids) == len(topic) and not (Counter(topic_ids) - Counter(default_ids))


def archive_blocker(path, head, branch, remote):
    from .worktrees import ancestor
    if not branch or not branch.startswith(HEADS):
        return 'detached HEAD needs explicit review'
    if remote is None:
        return 'cannot verify origin default branch and published HEAD'
    base, refs, upstreams = remote
    if branch == base:
        return 'origin default branch checkout is protected'
    base_head = refs['HEAD']
    if not available_commit(path, base_head):
        return 'origin default tip is unavailable locally'
    if ancestor(path, head, base_head):
        return None
    published = {refs.get(branch), refs.get(upstreams.get(branch))}
    if not any(available_commit(path, oid) and ancestor(path, head, oid) for oid in published):
        return 'HEAD is not verified on a published origin branch'
    if not equivalent_commits(path, base_head, head):
        return 'commits not verified in the origin default branch'
    return None
