"""Scan and publish a merge train using separate GitHub-hosted jobs."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import tempfile
import tomllib
from urllib.parse import quote
from uuid import uuid4

from .merge_train_approval import (
    POLICY_ENV, SHA, approval_allowed, decode_json, pinned_approvers,
)
from .merge_train_candidates import (
    REASONS, describe_candidate, failure_marker, held, is_single_lane,
    reported_failure, required_checks_pass,
)
from .merge_train_config import validate_merge_train


EVENTS = {'schedule', 'pull_request_target', 'workflow_dispatch', 'workflow_run'}
REPOSITORY = re.compile(r'[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}')
RUN_LIMIT = 480
TEST_WRAPPER = """
mkdir /tmp/source && tar -xm -f - -C /tmp/source && cd /tmp/source || exit 125
command -v "$1" >/dev/null 2>&1 || exit 125
"$@"
case $? in
    0) exit 0 ;;
    125|126|127|137) exit 125 ;;
    *) exit 10 ;;
esac
"""


class TrainError(RuntimeError):
    """Operation failed without exposing a remote response or candidate output."""


def is_sha(value):
    return isinstance(value, str) and SHA.fullmatch(value) is not None


def positive(value, maximum=2**53 - 1):
    return type(value) is int and 1 <= value <= maximum


class GitHub:
    def __init__(self, repository):
        if not REPOSITORY.fullmatch(repository) or repository.split('/')[1] in ('.', '..'):
            raise TrainError('Invalid GitHub repository identity')
        self.repository = repository
        self.root = f'repos/{repository}'
        self.env = {**POLICY_ENV, 'GH_TOKEN': os.environ.get('GH_TOKEN', ''), 'GH_PROMPT_DISABLED': '1'}

    def _request(self, operation, path, *, paginate=False, payload=None, absent_ok=False):
        method = 'GET' if payload is None else 'POST'
        args = ['gh', 'api', '--hostname', 'github.com', '--method', method]
        stdin = None
        if absent_ok:
            args.append('--include')
        if paginate:
            args += ['--paginate', '--slurp']
        if payload is not None:
            args += ['--input', '-']
            stdin = json.dumps(payload).encode()
        try:
            result = subprocess.run([*args, path], env=self.env, input=stdin,
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                    timeout=60, check=False)
        except (OSError, subprocess.TimeoutExpired):
            raise TrainError(f'GitHub {operation} failed') from None
        if absent_ok:
            headers, divider, raw = result.stdout.partition(b'\r\n\r\n')
            if not divider:
                headers, divider, raw = result.stdout.partition(b'\n\n')
            status = headers.split(b'\n', 1)[0].split()
            if len(status) < 2 or not divider or not status[0].startswith(b'HTTP/'):
                raise TrainError(f'GitHub {operation} returned invalid HTTP data')
            if status[1] in (b'404', b'410'):
                return None
            if result.returncode or status[1] != b'200':
                raise TrainError(f'GitHub {operation} failed')
            return raw
        if result.returncode:
            raise TrainError(f'GitHub {operation} failed')
        return result.stdout

    def _json(self, operation, path, *, paginate=False, absent_ok=False):
        try:
            raw = self._request(operation, path, paginate=paginate, absent_ok=absent_ok)
            return decode_json(raw) if raw is not None else None
        except (ValueError, RecursionError):
            raise TrainError(f'GitHub {operation} returned invalid JSON') from None

    def read_json(self, path):
        return self._json('report attestation', path, absent_ok=True)

    def read_bytes(self, path):
        return self._request('report artifact', path, absent_ok=True) or b''

    def object(self, operation, suffix=''):
        value = self._json(operation, f'{self.root}/{suffix}' if suffix else self.root)
        if not isinstance(value, dict):
            raise TrainError(f'GitHub {operation} returned invalid data')
        return value

    def pages(self, operation, suffix, *, key=None):
        separator = '&' if '?' in suffix else '?'
        pages = self._json(operation, f'{self.root}/{suffix}{separator}per_page=100', paginate=True)
        if not isinstance(pages, list):
            raise TrainError(f'GitHub {operation} returned invalid pages')
        items = []
        for page in pages:
            if key and isinstance(page, dict):
                page = page.get(key)
            if not isinstance(page, list) or not all(isinstance(item, dict) for item in page):
                raise TrainError(f'GitHub {operation} returned invalid pages')
            items.extend(page)
        return items

    def comment(self, number, body):
        self._request('culprit comment', f'{self.root}/issues/{number}/comments', payload={'body': body})


class BareRepository:
    def __init__(self, path):
        self.path = path
        self.env = {**POLICY_ENV, 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': os.devnull,
                    'GIT_ATTR_NOSYSTEM': '1', 'GIT_TERMINAL_PROMPT': '0'}

    def git(self, *args, output=subprocess.PIPE):
        try:
            result = subprocess.run(
                ['git', '--no-replace-objects', f'--git-dir={self.path}', *args], env=self.env,
                stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.DEVNULL,
                timeout=120, check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            raise TrainError('Private Git operation failed') from None
        if result.returncode:
            raise TrainError('Private Git operation failed')
        return result.stdout

    @contextmanager
    def snapshot(self, sha):
        # The private info/attributes file takes precedence over tree attributes.
        # Gitlink contents are absent from this tree, so do not claim to test them.
        entries = self.git('ls-tree', '-r', '-z', sha).split(b'\0')
        if any(entry.startswith(b'160000 ') for entry in entries):
            raise TrainError('Test snapshots require a tree without Git submodules')
        with tempfile.TemporaryFile() as output:
            self.git('archive', '--format=tar', sha, output=output)
            output.seek(0)
            yield output

    def config(self, sha):
        entry = self.git('ls-tree', sha, '--', 'agent-kit.toml')
        if not entry:
            return validate_merge_train({})
        if not entry.startswith((b'100644 blob ', b'100755 blob ')):
            raise TrainError('Default branch overlay must be a regular file')
        data = tomllib.loads(self.git('show', f'{sha}:agent-kit.toml').decode('utf-8'))
        return validate_merge_train(data.get('merge_train', {}))

    def paths(self, base, head):
        paths = self.git('diff', '--name-only', '-z', '--no-ext-diff', '--no-renames',
                         f'{base}...{head}', '--')
        return [os.fsdecode(path) for path in paths.split(b'\0') if path]


@contextmanager
def repository(path):
    path = path.resolve()
    repo = BareRepository(path)
    repo.git('init', '--bare', '--template=', str(path))
    repo.git('config', 'core.hooksPath', os.devnull)
    repo.git('config', 'core.attributesFile', os.devnull)
    repo.git('config', 'http.followRedirects', 'false')
    repo.git('config', 'fetch.fsckObjects', 'true')
    (path / 'info').mkdir(exist_ok=True)
    (path / 'info' / 'attributes').write_text('* -export-ignore -export-subst\n')
    yield repo


@contextmanager
def git_auth(directory):
    # The askpass file contains only a reference to the job token in memory.
    script = directory / 'git-askpass'
    script.write_text(
        '#!/bin/sh\ncase "$1" in\n'
        '  Username*) printf "%s\\n" x-access-token ;;\n'
        '  Password*) printf "%s\\n" "$GH_TOKEN" ;;\n'
        '  *) exit 1 ;;\nesac\n'
    )
    script.chmod(0o700)
    previous = os.environ.get('GIT_ASKPASS')
    os.environ['GIT_ASKPASS'] = str(script)
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop('GIT_ASKPASS', None)
        else:
            os.environ['GIT_ASKPASS'] = previous


class CheckContainer:
    def __init__(self, repo, config, directory):
        self.repo, self.config = repo, config
        self.env = {**POLICY_ENV, 'DOCKER_CONFIG': str(directory / 'docker')}
        self._docker('pull', config.test_image, timeout=300)

    def _docker(self, *args, timeout, input_file=None, expected=(0,)):
        try:
            result = subprocess.run(['docker', *args], env=self.env,
                                    stdin=subprocess.DEVNULL if input_file is None else input_file,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    timeout=timeout, check=False)
        except (OSError, subprocess.TimeoutExpired):
            raise TrainError('Isolated test infrastructure failed') from None
        if result.returncode not in expected:
            raise TrainError('Isolated test infrastructure failed')
        return result.returncode

    def __call__(self, tip):
        name = f'merge-train-{uuid4().hex}'
        try:
            with self.repo.snapshot(tip) as source:
                status = self._docker(
                    'run', '--name', name, '--pull=never', '-i', '--network=none',
                    '--cap-drop=ALL', '--security-opt=no-new-privileges', '--pids-limit=256',
                    '--cpus=2', '--memory=4g', '--memory-swap=4g', '--read-only', '--log-driver=none',
                    '--tmpfs', '/tmp:rw,exec,nosuid,nodev,size=2g,mode=1777',
                    '--user', '65532:65532', '--env', 'HOME=/tmp',
                    '--entrypoint', '/bin/sh', self.config.test_image,
                    '-c', TEST_WRAPPER, 'merge-train', *self.config.test_command,
                    timeout=RUN_LIMIT, input_file=source, expected=(0, 10),
                )
        finally:
            self._docker('rm', '--force', '--volumes', name, timeout=30, expected=(0, 1))
        return status == 0


def gate_status(config, candidates, now, ready):
    oldest = min((item.waiting_since for item in candidates), default=None)
    age = round(max(0, (now - oldest).total_seconds()) / 3600, 2) if oldest is not None else None
    if not config.enabled:
        reason = 'disabled'
    elif ready:
        reason = 'ready'
    elif candidates:
        reason = 'waiting'
    else:
        reason = 'empty'
    return {'schema_version': 1, 'enabled': config.enabled, 'eligible_count': len(candidates),
            'min_batch': config.min_batch, 'max_wait_hours': config.max_wait_hours,
            'oldest_wait_hours': age, 'reason': reason,
            'observed_at': now.isoformat().replace('+00:00', 'Z')}


def run_identity():
    repository = os.environ.get('GITHUB_REPOSITORY', '')
    run_id = os.environ.get('GITHUB_RUN_ID', '')
    attempt = os.environ.get('GITHUB_RUN_ATTEMPT', '')
    if (not REPOSITORY.fullmatch(repository) or not re.fullmatch(r'[1-9][0-9]{0,15}', run_id)
            or not re.fullmatch(r'[1-9][0-9]{0,8}', attempt) or not positive(int(run_id))):
        raise TrainError('Invalid GitHub run identity')
    return {'repository': repository, 'run_id': int(run_id), 'run_attempt': int(attempt)}


def read_proposal(raw, identity):
    if not isinstance(raw, str) or not 1 <= len(raw) <= 8192:
        raise TrainError('Invalid scan output')
    try:
        value = decode_json(raw)
    except (ValueError, RecursionError):
        raise TrainError('Invalid scan output') from None
    keys = {'base_sha', 'selected', 'green_count', 'green_tip', 'culprit', 'culprit_reason', 'probes', *identity}
    if not isinstance(value, dict) or set(value) != keys or not is_sha(value['base_sha']):
        raise TrainError('Invalid scan output')
    if (not positive(value['run_id']) or not positive(value['run_attempt'], 999999999)
            or any(value[key] != expected for key, expected in identity.items())):
        raise TrainError('Scan output belongs to another run or attempt. Rerun all jobs.')
    selected = value['selected']
    if not isinstance(selected, list) or not 1 <= len(selected) <= 16:
        raise TrainError('Invalid scan output')
    numbers = []
    for pin in selected:
        if (not isinstance(pin, dict) or set(pin) != {'number', 'head_sha'}
                or not positive(pin['number'], 2**31 - 1) or not is_sha(pin['head_sha'])):
            raise TrainError('Invalid scan output')
        numbers.append(pin['number'])
    count, tip, culprit, reason = (value[key] for key in ('green_count', 'green_tip', 'culprit', 'culprit_reason'))
    if len(set(numbers)) != len(numbers) or type(count) is not int or not 0 <= count <= len(numbers):
        raise TrainError('Invalid scan output')
    if (count and (not is_sha(tip) or tip == value['base_sha'])) or (not count and tip is not None):
        raise TrainError('Invalid scan output')
    if culprit is None:
        if count == 0 or reason is not None:
            raise TrainError('Invalid scan output')
    elif (count == len(numbers) or not positive(culprit, 2**31 - 1)
          or culprit != numbers[count] or reason not in REASONS):
        raise TrainError('Invalid scan output')
    validate_probes(value)
    return value


def validate_probes(proposal):
    base = proposal['base_sha']
    probes = proposal['probes']
    if not isinstance(probes, list) or not 1 <= len(probes) <= 5:
        raise TrainError('Invalid scan evidence')
    by_length = {}
    for probe in probes:
        if not isinstance(probe, dict) or set(probe) != {'prefix_length', 'tip_sha', 'outcome'}:
            raise TrainError('Invalid scan evidence')
        length, tip, outcome = probe['prefix_length'], probe['tip_sha'], probe['outcome']
        if type(length) is not int or not 0 <= length <= len(proposal['selected']):
            raise TrainError('Invalid scan evidence')
        if outcome == 'merge-conflict':
            if not length or tip is not None:
                raise TrainError('Invalid scan evidence')
        elif outcome not in ('pass', 'fail') or not is_sha(tip) or (tip == base) != (length == 0):
            raise TrainError('Invalid scan evidence')
        previous = by_length.setdefault(length, [])
        if previous and previous[0][1] != tip:
            raise TrainError('Conflicting tip pins for the same scan prefix')
        previous.append((outcome, tip))
    count = proposal['green_count']
    green = by_length.get(count, [])
    if count and (not green or any(probe != ('pass', proposal['green_tip']) for probe in green)):
        raise TrainError('Missing passing probe for the proposed prefix')
    if proposal['culprit'] is not None:
        lower = green and all(outcome == 'pass' for outcome, _ in green)
        upper = [outcome for outcome, _ in by_length.get(count + 1, [])]
        expected = ['fail', 'fail'] if proposal['culprit_reason'] == 'test-failure' else ['merge-conflict']
        if not lower or upper != expected:
            raise TrainError('Missing adjacent passing and confirmed failing probes for the culprit')


def proposal_for(result, identity):
    if not result.green_count and result.culprit is None:
        return None
    reason = 'test-failure' if result.culprit_reason == 'check-failed' else result.culprit_reason
    value = {**identity, 'base_sha': result.base_sha,
             'selected': [{'number': item.number, 'head_sha': item.head_sha} for item in result.selected],
             'green_count': result.green_count, 'green_tip': result.green_tip,
             'culprit': result.culprit.number if result.culprit else None, 'culprit_reason': reason,
             'probes': [{'prefix_length': item.prefix_length, 'tip_sha': item.tip_sha, 'outcome': item.outcome}
                        for item in result.probes]}
    raw = json.dumps(value, separators=(',', ':'))
    read_proposal(raw, identity)
    return raw


class HostedTrain:
    def __init__(self, api, repo, git, directory):
        self.api, self.repo, self.git = api, repo, git
        self.directory = directory
        repository_info = api.object('repository')
        canonical = repository_info.get('full_name')
        if not isinstance(canonical, str) or canonical.casefold() != api.repository.casefold():
            raise TrainError('GitHub returned an unexpected repository identity')
        self.canonical = canonical
        self.repository_id = repository_info.get('id')
        self.remote = f'https://github.com/{canonical}.git'
        self.base_branch = None
        self.base_ref = None
        self.base_sha = None
        self.policy_sha = None
        self.config = None
        self.hook_tree = None
        self.workflows = {}
        self.evidence = {}

    def live_base(self):
        branch = self.api.object('repository').get('default_branch')
        if not isinstance(branch, str) or not branch:
            raise TrainError('GitHub returned an invalid default branch')
        ref = f'refs/heads/{branch}'
        if os.environ.get('GITHUB_REF') != ref:
            return None
        pin = self.api.object('default branch', f'git/ref/heads/{quote(branch)}')
        sha = (pin.get('object') or {}).get('sha')
        if pin.get('ref') != ref or not is_sha(sha):
            raise TrainError('GitHub returned an invalid default branch pin')
        return branch, ref, sha

    def load_base(self, expected=None, *, policy_sha=None):
        base = self.live_base()
        if base is None or (expected is not None and base[2] != expected):
            return False
        branch, ref, sha = base
        if not self.git.fetch_pin(self.remote, ref, sha):
            return False
        policy_sha = policy_sha or sha
        if policy_sha != sha and not self.git.is_ancestor(policy_sha, sha):
            return False
        if policy_sha != self.policy_sha:
            self.config = self.repo.config(policy_sha)
            self.hook_tree = None
        self.base_branch, self.base_ref, self.base_sha, self.policy_sha = branch, ref, sha, policy_sha
        return True

    def trusted_tree(self):
        if self.hook_tree is None:
            tree = Path(tempfile.mkdtemp(prefix='base-hooks-', dir=self.directory))
            with self.repo.snapshot(self.policy_sha) as raw, tarfile.open(fileobj=raw) as archive:
                archive.extractall(tree, filter='data')
            self.hook_tree = tree
        return self.hook_tree

    def workflow_check(self, spec, check, candidate):
        app = check.get('app') or {}
        if spec.workflow is None:
            # One GitHub App identity serves every Actions workflow.
            slug = app.get('slug')
            return isinstance(slug, str) and bool(slug) and slug != 'github-actions'
        if app.get('slug') != 'github-actions':
            return False
        path = f'.github/workflows/{spec.workflow}'
        if spec.workflow not in self.workflows:
            workflow = self.api.object('required workflow', f'actions/workflows/{quote(spec.workflow)}')
            identifier = workflow.get('id')
            if not positive(identifier) or workflow.get('path') != path:
                raise TrainError('GitHub returned an invalid required workflow identity')
            self.workflows[spec.workflow] = identifier
        suite, check_id = (check.get('check_suite') or {}).get('id'), check.get('id')
        if not positive(suite) or not positive(check_id) or not positive(self.repository_id):
            return False
        head = candidate.head_sha
        runs = self.api.pages('required workflow runs',
                              f'actions/runs?check_suite_id={suite}&head_sha={head}', key='workflow_runs')
        if len(runs) != 1:
            return False
        run = runs[0]
        run_id, attempt = run.get('id'), run.get('run_attempt')
        if (run.get('workflow_id') != self.workflows[spec.workflow] or run.get('event') != 'pull_request'
                or run.get('check_suite_id') != suite or run.get('head_sha') != head
                or not positive(run_id) or not positive(attempt)
                or not isinstance(run.get('path'), str) or run['path'].split('@', 1)[0] != path
                or (run.get('repository') or {}).get('id') != self.repository_id
                or not self.associated_pr(run.get('pull_requests'), candidate)):
            return False
        jobs = self.api.pages('required workflow jobs', f'actions/runs/{run_id}/attempts/{attempt}/jobs',
                              key='jobs')
        check_url = f'https://api.github.com/repos/{self.canonical}/check-runs/{check_id}'
        matching = [job for job in jobs if isinstance(job.get('check_run_url'), str)
                    and job['check_run_url'].casefold() == check_url.casefold()]
        if (len(matching) != 1 or matching[0].get('run_id') != run_id
                or matching[0].get('run_attempt', attempt) != attempt
                or matching[0].get('status') != 'completed' or matching[0].get('conclusion') != 'success'):
            return False
        # The candidate cannot substitute the workflow, reusable workflows,
        # or repository-local Actions implementations that back its evidence.
        workflow_file = self.repo.git('ls-tree', self.policy_sha, '--', path)
        if not workflow_file.startswith((b'100644 blob ', b'100755 blob ')):
            return False
        paths = ('--', '.github/workflows', '.github/actions')
        trusted = self.repo.git('ls-tree', self.policy_sha, *paths)
        return trusted == self.repo.git('ls-tree', head, *paths)

    def associated_pr(self, links, candidate):
        if not isinstance(links, list) or len(links) != 1 or not isinstance(links[0], dict):
            return False
        link = links[0]
        base = link.get('base') or {}
        return (link.get('number') == candidate.number
                and (link.get('head') or {}).get('sha') == candidate.head_sha
                and base.get('ref') == self.base_branch
                and (base.get('repo') or {}).get('id') == self.repository_id)

    def verify_report(self, number, head, reason, run_id, run_attempt):
        from .merge_train_reports import attest_report
        return attest_report(
            repository=self.canonical, default_branch=self.base_branch, number=number, head=head,
            reason=reason, run_id=run_id, run_attempt=run_attempt,
            read_json=self.api.read_json, read_bytes=self.api.read_bytes,
        )

    def authorization(self, pr, expected=None):
        config = self.config
        meta = describe_candidate(
            pr, base_branch=self.base_branch, branch_prefixes=config.branch_prefixes, authors=config.authors,
            urgent_label=config.urgent_label, single_lane_label=config.single_lane_label,
        )
        if meta is None or (expected is not None and meta.head_sha != expected):
            return None
        reviews = self.api.pages('pull request reviews', f'pulls/{meta.number}/reviews')
        approvers = pinned_approvers(reviews, head=meta.head_sha, author=meta.author, allowed=config.approvers)
        return (meta, approvers) if approvers else None

    def eligible(self, pr, expected=None):
        from .merge_train_engine import Candidate

        evidence = self.authorization(pr, expected)
        if evidence is None:
            return None
        meta, approvers = evidence
        number, head = meta.number, meta.head_sha
        config = self.config
        comments = self.api.pages('pull request comments', f'issues/{number}/comments')
        if reported_failure(comments, head, attest=lambda *args: self.verify_report(number, head, *args)):
            return None
        if not self.git.fetch_pin(self.remote, f'refs/pull/{number}/head', head):
            return None
        if self.git.is_ancestor(head, self.base_sha):
            return None
        if config.required_checks:
            checks = self.api.pages('required checks', f'commits/{head}/check-runs?filter=all', key='check_runs')
            required = {name: check.app_id for name, check in config.required_checks.items()}
            if not required_checks_pass(
                checks, required, head,
                trusted=lambda name, check: self.workflow_check(config.required_checks[name], check, meta),
            ):
                return None
        if config.approval_hook or config.pre_merge_hook:
            tree = self.trusted_tree()
            metadata = {'repository': self.canonical, 'number': number, 'head': head,
                        'author': meta.author, 'head_ref': meta.head_ref, 'base_sha': self.base_sha,
                        'base_branch': self.base_branch, 'policy_sha': self.policy_sha,
                        'labels': meta.labels, 'approvers': sorted(approvers)}
            if not approval_allowed(config.approval_hook, metadata, tree) or held(
                config.pre_merge_hook, metadata, tree, approvers,
            ):
                return None
        single_lane = meta.single_lane or (
            bool(config.single_lane_paths) and is_single_lane(self.repo.paths(self.base_sha, head), config.single_lane_paths)
        )
        self.evidence[number] = evidence
        return Candidate(number, head, meta.waiting_since, urgent=meta.urgent, single_lane=single_lane)

    def pull(self, number):
        pr = self.api.object('pull request', f'pulls/{number}')
        if pr.get('number') != number:
            raise TrainError('GitHub returned an unexpected pull request')
        return pr

    def fresh_candidate(self, number, head):
        return self.eligible(self.pull(number), expected=head)

    def same_authorization(self, candidate):
        observed = self.authorization(self.pull(candidate.number), expected=candidate.head_sha)
        return observed is not None and observed == self.evidence[candidate.number]

    def revalidate(self, base, selected, count):
        if not self.load_base(base) or not self.config.enabled:
            return False
        fresh = []
        for candidate in selected:
            current = self.fresh_candidate(candidate.number, candidate.head_sha)
            if current is None:
                return False
            fresh.append(current)
        if len(fresh) > 1 and any(item.single_lane for item in fresh):
            return False
        # Re-read mutable PR and review evidence after the expensive validation.
        # These workers only read GitHub API data; Git ref fetches stay serial.
        with ThreadPoolExecutor(max_workers=min(count, 4)) as readers:
            if not all(readers.map(self.same_authorization, fresh[:count])):
                return False
        return self.live_base() == (self.base_branch, self.base_ref, base)

    def limits(self):
        from .merge_train_engine import Limits

        config = self.config
        return Limits(min_batch=config.min_batch, max_wait_hours=config.max_wait_hours,
                      batch_cap=config.batch_cap, bisect_runs=config.bisect_runs)

    def scan(self, status_path, identity):
        from .merge_train_engine import scan_batch, select_batch

        if not self.load_base():
            return
        candidates = []
        if self.config.enabled:
            pull_requests = self.api.pages('open pull requests',
                                           f'pulls?state=open&base={quote(self.base_branch, safe="")}')
            seen = set()
            for item in pull_requests:
                candidate = self.eligible(item)
                if candidate is not None:
                    if candidate.number in seen:
                        raise TrainError('Pull request pagination changed during discovery')
                    candidates.append(candidate)
                    seen.add(candidate.number)
        now = datetime.now(timezone.utc)
        selected = select_batch(candidates, now=now, limits=self.limits())
        write_json(status_path, gate_status(self.config, candidates, now, bool(selected)))
        action_output('status', 'true')
        if not selected:
            return
        check = CheckContainer(self.repo, self.config, self.directory)
        result = scan_batch(self.base_sha, selected, git=self.git, check=check, limits=self.limits())
        proposal = proposal_for(result, identity)
        if proposal is not None:
            action_output('proposal', proposal)
        if result.culprit is None and (not result.green_count or result.green_count < len(selected)):
            print('The check budget did not establish a culprit. No failure report was prepared.')

    def publish(self, proposal):
        from .merge_train_engine import Candidate, Probe, ScanResult, publish_prefix

        base = proposal['base_sha']
        if not self.load_base(base) or not self.config.enabled:
            return False
        count, tip = proposal['green_count'], proposal['green_tip']
        if not count:
            return True
        selected = []
        for pin in proposal['selected']:
            if not self.git.fetch_pin(self.remote, f'refs/pull/{pin["number"]}/head', pin['head_sha']):
                return False
            # This reconstruction uses only the ordered commit pins. Fresh
            # candidate metadata is mandatory in the engine's revalidation.
            selected.append(Candidate(pin['number'], pin['head_sha'], datetime.fromtimestamp(0, timezone.utc)))
        probes = tuple(Probe(**probe) for probe in proposal['probes'])
        result = ScanResult(base, tuple(selected), tip, count, None, None, probes)
        return publish_prefix(result, git=self.git, remote=self.remote, base_ref=self.base_ref,
                              revalidate=lambda sha, pins: self.revalidate(sha, pins, count))

    def fresh_report(self, proposal):
        number = proposal['culprit']
        if number is None:
            return None
        base = proposal['green_tip'] or proposal['base_sha']
        head = proposal['selected'][proposal['green_count']]['head_sha']
        if not self.load_base(base, policy_sha=proposal['base_sha']) or not self.config.enabled:
            return None
        candidate = self.fresh_candidate(number, head)
        if (candidate is None or not self.same_authorization(candidate)
                or self.live_base() != (self.base_branch, self.base_ref, base)):
            return None
        return {'schema_version': 1, 'repository': self.canonical, 'number': number,
                'head': head, 'reason': proposal['culprit_reason'], 'run_id': proposal['run_id'],
                'run_attempt': proposal['run_attempt']}


def write_json(path, value):
    path.write_text(json.dumps(value, separators=(',', ':')) + '\n', encoding='utf-8')


def action_output(key, value):
    with open(os.environ['GITHUB_OUTPUT'], 'a', encoding='utf-8') as output:
        output.write(f'{key}={value}\n')


def run(phase):
    from .merge_train_engine import GitBackend, InfrastructureError

    if os.environ.get('GITHUB_EVENT_NAME') not in EVENTS:
        raise TrainError('Unsupported merge train event')
    if not os.environ.get('GH_TOKEN'):
        raise TrainError('GitHub job token is unavailable')
    identity = run_identity()
    proposal = None if phase == 'scan' else read_proposal(os.environ['MERGE_TRAIN_PROPOSAL'], identity)
    api = GitHub(identity['repository'])
    runner_temp = Path(os.environ['RUNNER_TEMP']).resolve()
    report_file = runner_temp / 'merge-train-culprit.json'
    with tempfile.TemporaryDirectory(prefix='merge-train-', dir=runner_temp) as temporary:
        directory = Path(temporary)
        with repository(directory / 'repo.git') as repo, git_auth(directory):
            train = HostedTrain(api, repo, GitBackend(repo.path), directory)
            try:
                if phase == 'scan':
                    train.scan(runner_temp / 'merge-train-status.json', identity)
                elif phase == 'publish':
                    if train.publish(proposal):
                        proof = train.fresh_report(proposal)
                        if proof is not None:
                            write_json(report_file, proof)
                            action_output('report', 'true')
                    else:
                        print('Merge train proposal is stale or no longer eligible.')
                else:
                    proof = train.fresh_report(proposal)
                    if proof is None:
                        return
                    if report_file.stat().st_size > 2048 or decode_json(report_file.read_bytes()) != proof:
                        raise TrainError('Local culprit attestation changed before posting')
                    marker = failure_marker(proof['head'], proof['reason'], proof['run_id'], proof['run_attempt'])
                    summary = ('This head conflicts with the tested merge train prefix.'
                               if proof['reason'] == 'merge-conflict'
                               else 'The combined merge train check failed with this head in the prefix.')
                    train.api.comment(proof['number'], f'{summary}\n\n{marker}')
            except InfrastructureError:
                raise TrainError('Merge train Git or test infrastructure failed') from None


def main():
    if len(sys.argv) != 2 or sys.argv[1] not in ('scan', 'publish', 'report'):
        print('usage: python3 -m tools.merge_train_actions {scan,publish,report}', file=sys.stderr)
        return 2
    try:
        run(sys.argv[1])
    except TrainError as exc:
        print(f'Merge train deferred. {exc}', file=sys.stderr)
        return 1
    except Exception:
        # Remote payloads, subprocess invocation details, and hook output can contain private text.
        print('Merge train deferred. Invalid configuration, runtime context, or infrastructure.', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
