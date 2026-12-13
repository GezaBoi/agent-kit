"""Metadata eligibility and hold rules for the hosted merge train."""
from dataclasses import dataclass
from datetime import datetime
from fnmatch import fnmatchcase
import re

from .merge_train_approval import LOGIN, SHA, hook_verdict, parse_utc


REASONS = ('test-failure', 'merge-conflict')
MARKER = re.compile(
    r'<!-- agent-kit-merge-train:v1 \{"head":"([0-9a-f]{40})",'
    r'"reason":"(test-failure|merge-conflict)","run_id":([1-9][0-9]{0,18}),'
    r'"run_attempt":([1-9][0-9]{0,8})\} -->'
)


@dataclass(frozen=True)
class CandidateMetadata:
    number: int
    head_sha: str
    waiting_since: datetime
    author: str
    head_ref: str
    labels: tuple[str, ...]
    urgent: bool
    single_lane: bool


def describe_candidate(pr, *, base_branch, branch_prefixes, authors, urgent_label, single_lane_label):
    if (pr.get('state') != 'open' or pr.get('draft') is not False
            or (pr.get('base') or {}).get('ref') != base_branch):
        return None
    number = pr.get('number')
    head = pr.get('head') or {}
    sha, ref = head.get('sha'), head.get('ref')
    login = (pr.get('user') or {}).get('login')
    if (type(number) is not int or not 1 <= number <= 2**31 - 1
            or not isinstance(sha, str) or not SHA.fullmatch(sha)
            or not isinstance(ref, str) or not ref
            or not isinstance(login, str) or not LOGIN.fullmatch(login.removesuffix('[bot]'))):
        return None
    if not ref.startswith(tuple(branch_prefixes)) and login.casefold() not in {a.casefold() for a in authors}:
        return None
    try:
        # Age measures the time the PR has been open, once it is eligible.
        waiting_since = parse_utc(pr.get('created_at'))
    except (ValueError, OverflowError):
        return None
    labels = tuple(sorted(label['name'] for label in pr.get('labels', [])
                          if isinstance(label.get('name'), str)))
    return CandidateMetadata(number, sha, waiting_since, login, ref, labels,
                             urgent_label in labels, single_lane_label in labels)


def required_checks_pass(checks, required, head, *, trusted=None):
    seen = {}
    latest = {}
    for check in checks:
        name, run_id = check.get('name'), check.get('id')
        app = check.get('app') or {}
        suite = check.get('check_suite') or {}
        has_id = type(run_id) is int and run_id >= 1
        if has_id:
            identity = (name, check.get('head_sha'), app.get('id'), app.get('slug'),
                        suite.get('id'), check.get('status'), check.get('conclusion'))
            if run_id in seen:
                if identity != seen[run_id]:
                    return False
                continue
            seen[run_id] = identity
        if name not in required or app.get('id') != required[name] or check.get('head_sha') != head:
            continue
        if not has_id:
            return False
        if name not in latest or run_id > latest[name]['id']:
            latest[name] = check
    for name in required:
        check = latest.get(name)
        if not check or check.get('status') != 'completed' or check.get('conclusion') != 'success':
            return False
        if trusted is None:
            if (check.get('app') or {}).get('slug') == 'github-actions':
                return False
        elif not trusted(name, check):
            return False
    return True


def is_single_lane(paths, patterns):
    return any(fnmatchcase(path, pattern) for path in paths for pattern in patterns)


def failure_marker(head, reason, run_id, run_attempt):
    if (not SHA.fullmatch(head) or reason not in REASONS or type(run_id) is not int
            or not 1 <= run_id < 10**19 or type(run_attempt) is not int or not 1 <= run_attempt < 10**9):
        raise ValueError('invalid failure marker')
    return (f'<!-- agent-kit-merge-train:v1 {{"head":"{head}","reason":"{reason}",'
            f'"run_id":{run_id},"run_attempt":{run_attempt}}} -->')


def reported_failure(comments, head, *, attest):
    for comment in comments:
        user = comment.get('user') or {}
        body = comment.get('body')
        if user.get('login') != 'github-actions[bot]' or user.get('type') != 'Bot' or not isinstance(body, str):
            continue
        for line in body.split('\n'):
            marker = MARKER.fullmatch(line)
            if marker and marker[1] == head and attest(marker[2], int(marker[3]), int(marker[4])):
                return True
    return False


def held(argv, metadata, tree, approvers):
    if not argv:
        return False
    result = hook_verdict(argv, metadata, tree)
    if not isinstance(result, dict) or set(result) != {'approver'}:
        return True
    login = result['approver']
    return login is not None and (not isinstance(login, str) or login.casefold() not in approvers)
