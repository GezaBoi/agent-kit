"""Opt-in PR review policy. No remote writes outside the locked request path."""
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import uuid

GH_TIMEOUT = 30
GIT_TIMEOUT = 30
FETCH_TIMEOUT = 120


def command(args, *, timeout=None, text=True, **kwargs):
    """Bound every policy command; callers report unknown rather than posting."""
    if timeout is None: timeout = GH_TIMEOUT
    try:
        return subprocess.run(args, timeout=timeout, check=True, capture_output=True,
                              text=text, **kwargs)
    except subprocess.TimeoutExpired as exc:
        operation = args[3] if args[0] == "git" and args[1] == "-C" else args[1]
        raise ValueError(f"{args[0]} {operation} timed out ({timeout} s)") from exc

SHA = re.compile(r'[0-9a-f]{40}')
MARKER = re.compile(r'<!--\s*pr-watch-codex-request:v1\s*(\{.*?\})\s*-->', re.S)
STATE = re.compile(r'<!--\s*codex-review-state:v1\s*(\{.*?\})\s*-->', re.S)


def api(repo, suffix):
    proc = command(['gh', 'api', f'repos/{repo}/{suffix}', '--paginate', '--slurp'])
    return [item for page in json.loads(proc.stdout) for item in page]


def history(repo, pr):
    reviews = api(repo, f'pulls/{pr}/reviews')
    comments = api(repo, f'issues/{pr}/comments')
    completed = []
    any_review = False
    for item in reviews:
        if 'codex' not in (item.get('user') or {}).get('login', '').lower():
            continue
        any_review = True
        sha = item.get('commit_id', '')
        if SHA.fullmatch(sha) and item.get('state') not in ('PENDING', 'DISMISSED'):
            completed.append((item.get('submitted_at') or '', sha))
    for item in comments:
        if 'codex' not in (item.get('user') or {}).get('login', '').lower():
            continue
        # Legacy clean summaries have no SHA. They prevent an initial request,
        # but cannot authorize carry-over from a guessed commit.
        if MARKER.search(item.get('body') or ''): continue
        any_review = True
        for match in STATE.finditer(item.get('body') or ''):
            try:
                state = json.loads(match[1]).get('code_review') or {}
                sha = state.get('commit_sha', '')
                if state.get('status') == 'completed' and SHA.fullmatch(sha):
                    completed.append((item.get('updated_at') or item.get('created_at') or '', sha))
            except (ValueError, TypeError, AttributeError):
                continue
    return sorted(completed, reverse=True), any_review, comments


def verify(prefix, root, repo, pr, head, original):
    try:
        proc = subprocess.run([*prefix, '--repository', repo, '--pr', str(pr), '--head', head,
                               '--reviewed-source', original], cwd=root, timeout=120,
                              capture_output=True, text=True)
        if proc.returncode != 0:
            reason = None
            try:
                reason = json.loads(proc.stdout).get('reason')
            except (ValueError, AttributeError):
                pass
            return None, f'verifier exit {proc.returncode}'+(': '+reason[:500] if isinstance(reason, str) else '')
        value = json.loads(proc.stdout)
        provenance = value.get('original_review_provenance')
        if (type(value.get('version')) is not int or value['version'] != 1
                or value.get('eligible') is not True or value.get('reason', 'missing') is not None
                or not SHA.fullmatch(original) or value.get('carried_from') != original
                or not isinstance(provenance, dict) or provenance.get('reviewedHeadSha') != original):
            return None, 'invalid verifier evidence'
        return value, None
    except subprocess.TimeoutExpired:
        return None, 'verifier timeout (120 s)'
    except (OSError, ValueError, AttributeError, TypeError) as exc:
        return None, f'verifier unavailable or malformed: {exc}'


def unresolved(repo, pr):
    owner, name = repo.split('/')
    query = '''query($owner:String!,$name:String!,$pr:Int!,$endCursor:String){
      repository(owner:$owner,name:$name){pullRequest(number:$pr){reviewThreads(first:100,after:$endCursor){
        nodes{isResolved} pageInfo{hasNextPage endCursor}}}}}'''
    proc = command(['gh', 'api', 'graphql', '--paginate', '--slurp', '-f', 'query='+query,
                           '-f', 'owner='+owner, '-f', 'name='+name, '-F', 'pr='+str(pr)])
    pages = json.loads(proc.stdout)
    return any(not node['isResolved'] for page in pages for node in
               page['data']['repository']['pullRequest']['reviewThreads']['nodes'])


def git(root, *args, raw=False):
    output = command(['git', '-C', str(root), *args], text=not raw,
                     timeout=FETCH_TIMEOUT if args[0] == 'fetch' else GIT_TIMEOUT).stdout
    return output if raw else output.rstrip('\n')


def patch_signature(patch):
    """Hash per-file diff bytes, preserving whitespace, CRs and missing newlines.

    Blob IDs change on unrelated base edits, so omit index metadata. Normalize
    hunk coordinates and section labels; -U0 provides actual +/- lines without
    surrounding base context. Retain paths, modes and binary patch payloads.
    """
    files = []; lines = []
    for line in patch.split(b'\n'):
        if line.startswith(b'diff --git '):
            if lines: files.append(hashlib.sha256(b'\n'.join(lines)).hexdigest())
            lines = []
        if line.startswith(b'index '): continue
        if line.startswith(b'@@ '): line = b'@@'
        lines.append(line)
    if lines and any(lines): files.append(hashlib.sha256(b'\n'.join(lines)).hexdigest())
    return sorted(files)


def own_diff_changed(root, repo, pr, original, head):
    """Complete local diffs, never GitHub's potentially truncated patch fields."""
    info = json.loads(command(['gh', 'pr', 'view', str(pr), '-R', repo, '--json',
                                      'baseRefName,headRefOid']).stdout)
    if info['headRefOid'] != head:
        raise ValueError('PR head moved')
    # Only use an existing remote belonging to the requested repository.
    remote = None
    for candidate in git(root, 'remote').splitlines():
        url = git(root, 'remote', 'get-url', candidate).removesuffix('.git').rstrip('/')
        if url.endswith('/'+repo) or url.endswith(':'+repo):
            remote = candidate
            break
    if remote is None:
        raise ValueError('no existing remote for '+repo)
    namespace = f'refs/agent-kit/pr-watch/{pr}/{uuid.uuid4().hex}'
    try:
        git(root, 'fetch', '--no-tags', '--refmap=', '--no-write-fetch-head', remote,
            f'+refs/pull/{pr}/head:{namespace}/head',
            f'+refs/heads/{info["baseRefName"]}:{namespace}/base')
        if git(root, 'rev-parse', namespace+'/head') != head:
            raise ValueError('fetched PR head moved')
        git(root, 'cat-file', '-e', original+'^{commit}')
        def signature(sha):
            base = git(root, 'merge-base', namespace+'/base', sha)
            diff = git(root, 'diff', '--binary', '--no-ext-diff', '--no-textconv',
                       '--no-color', '-U0', base, sha, raw=True)
            patches = patch_signature(diff)
            resolutions = []
            for merge in git(root, 'rev-list', '--merges', base+'..'+sha).splitlines():
                if len(git(root, 'rev-list', '--parents', '-n', '1', merge).split()) != 3:
                    raise ValueError('cannot compare octopus merge resolutions')
                patch = git(root, 'show', '--remerge-diff', '--format=', '--binary', '--no-ext-diff',
                            '--no-textconv', '--no-color', '-U0', merge, raw=True)
                resolutions.extend(patch_signature(patch))
            return patches, sorted(resolutions)
        return signature(original) != signature(head)
    finally:
        # Both deletes are safe even when a failed or timed-out fetch wrote only
        # one ref (or none). Never leave private refs after either outcome.
        try:
            git(root, 'update-ref', '-d', namespace+'/head')
        finally:
            git(root, 'update-ref', '-d', namespace+'/base')


@contextlib.contextmanager
def request_lock(repo, pr):
    directory = Path(os.environ.get('XDG_STATE_HOME', str(Path.home()/'.local/state')))/'pr-watch/locks'
    directory.mkdir(parents=True, exist_ok=True)
    path = directory/(hashlib.sha256(f'{repo}#{pr}'.encode()).hexdigest()+'.lock')
    with path.open('a') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def requests(comments):
    result = set()
    for item in comments:
        for match in MARKER.finditer(item.get('body') or ''):
            try:
                head = json.loads(match[1]).get('head', '')
                if SHA.fullmatch(head): result.add(head)
            except (ValueError, TypeError, AttributeError):
                continue
    return result


def request_review(root, repo, pr, head, no_post, carried=False):
    with request_lock(repo, pr):
        completed, any_review, comments = history(repo, pr)
        prior = requests(comments)
        if carried or head in prior or any(sha == head for _, sha in completed):
            return None
        info = json.loads(command(['gh', 'pr', 'view', str(pr), '-R', repo, '--json',
                                          'state,isDraft,headRefOid']).stdout)
        if info['state'] != 'OPEN' or info['isDraft'] or info['headRefOid'] != head:
            return None
        if not any_review:
            if prior: return None
            reason = 'first review'
        elif completed:
            if not own_diff_changed(root, repo, pr, completed[0][1], head): return None
            reason = 'PR own diff changed since '+completed[0][1]
        else:
            return 'codex request undetermined: no reviewed full SHA'
        log = f'codex request: {repo}#{pr} head {head}: {reason}'
        if no_post:
            return 'Would post '+log
        body = '@codex review\n\n<!-- pr-watch-codex-request:v1 '+json.dumps({'head':head}, separators=(',', ':'))+' -->'
        command(['gh', 'api', f'repos/{repo}/issues/{pr}/comments', '-X', 'POST', '-f', 'body='+body])
        import sys
        print(log, file=sys.stderr)
        return log


def negative_current_state(comments, head):
    """Edited summaries are ordered by update time, not their creation order."""
    states = []
    for item in sorted(comments, key=lambda x: x.get('updated_at') or x.get('created_at') or ''):
        if 'codex' not in (item.get('user') or {}).get('login', '').lower(): continue
        for match in STATE.finditer(item.get('body') or ''):
            try:
                state = json.loads(match[1]).get('code_review') or {}
                if state.get('commit_sha') == head: states.append(state)
            except (ValueError, AttributeError, TypeError):
                continue
    return (any(state.get('revoked') is True or state.get('status') == 'revoked' for state in states)
            or bool(states) and (states[-1].get('status') != 'completed'
                                or states[-1].get('has_unresolved_findings') is True
                                or states[-1].get('has_any_findings') is True))
