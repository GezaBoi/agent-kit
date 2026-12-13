"""Evaluate pinned GitHub reviews and run trusted base-branch policy hooks."""
from datetime import datetime, timezone
import json
import re
import subprocess
import tempfile


LOGIN = re.compile(r'[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,37}[a-zA-Z0-9])?')
SHA = re.compile(r'[0-9a-f]{40}')
POLICY_ENV = {'PATH': '/usr/local/bin:/usr/bin:/bin', 'LANG': 'C.UTF-8'}
_NO_VERDICT = object()


def parse_utc(value):
    if not isinstance(value, str):
        raise ValueError('missing timestamp')
    parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if parsed.utcoffset() is None:
        raise ValueError('timestamp needs a timezone')
    return parsed.astimezone(timezone.utc)


def pinned_approvers(reviews, *, head, author, allowed):
    """Use each authorized reviewer's latest decision, ignoring comment-only activity."""
    allowed = {login.casefold() for login in allowed} - {author.casefold()}
    if not isinstance(head, str) or not SHA.fullmatch(head):
        return frozenset()
    effective = {}
    seen = {}
    for review in reviews:
        login = (review.get('user') or {}).get('login')
        login = login.casefold() if isinstance(login, str) else None
        state = review.get('state')
        number = review.get('id')
        has_id = type(number) is int and number >= 1
        if has_id:
            identity = (login, state, review.get('commit_id'), review.get('submitted_at'))
            if number in seen:
                if identity != seen[number]:
                    return frozenset()
                continue
            seen[number] = identity
        if login not in allowed or state in ('COMMENTED', 'PENDING'):
            continue
        if not has_id or state not in ('APPROVED', 'CHANGES_REQUESTED', 'DISMISSED'):
            return frozenset()
        try:
            submitted = parse_utc(review.get('submitted_at'))
        except (ValueError, OverflowError):
            return frozenset()
        key = (submitted, number)
        if login not in effective or key > effective[login][0]:
            effective[login] = (key, state, review.get('commit_id'))
    if any(state == 'CHANGES_REQUESTED' for _, state, _ in effective.values()):
        return frozenset()
    return frozenset(login for login, (_, state, commit) in effective.items()
                     if state == 'APPROVED' and commit == head)


def decode_json(value):
    """Reject duplicate keys and nonstandard JSON constants in policy output."""
    def object_pairs(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError('duplicate JSON key')
        return result

    def invalid_constant(_):
        raise ValueError('invalid JSON constant')

    return json.loads(value, object_pairs_hook=object_pairs, parse_constant=invalid_constant)


def hook_verdict(argv, metadata, tree):
    """Run argv from the pinned base tree with policy JSON and no runner credentials."""
    try:
        with tempfile.TemporaryFile() as output:
            result = subprocess.run(argv, cwd=tree, env=POLICY_ENV,
                                    input=json.dumps(metadata).encode(),
                                    stdout=output, stderr=subprocess.DEVNULL,
                                    timeout=30, check=False)
            output.seek(0)
            raw = output.read(4097)
        if result.returncode == 0 and len(raw) <= 4096:
            return decode_json(raw)
    except (OSError, ValueError, RecursionError, subprocess.TimeoutExpired):
        pass
    return _NO_VERDICT


def approval_allowed(argv, metadata, tree):
    return not argv or hook_verdict(argv, metadata, tree) is True
