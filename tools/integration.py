"""Gate and publish an ordered, reviewed GitHub PR batch."""

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile

from . import board_store, gate, notifications, reserved_actions
from .machine import integration_config, project_context
from .merge_train_approval import LOGIN, SHA, pinned_approvers
from .merge_train_engine import GitBackend, InfrastructureError, MergeConflict, leased_push_args
from .merge_train_routing import ORIGIN, checked_repository, read_json
from .release import git, ref


RUN_ID = re.compile(r'integration-[a-z0-9_]+')
MAX_PRS = reserved_actions.MAX_INTEGRATION_PRS
REVIEW_STATES = {'APPROVED', 'CHANGES_REQUESTED', 'DISMISSED', 'COMMENTED', 'PENDING'}


def canonical_remote(root, *, push=False):
    literal = git(root, 'config', '--local', '--no-includes', '--get-all', 'remote.origin.url',
                  allowed=(0, 1)).stdout.decode().splitlines()
    effective = git(root, 'remote', 'get-url', '--all', 'origin', allowed=(0, 2)).stdout.decode().splitlines()
    if len(literal) != 1 or literal != effective or not ORIGIN.fullmatch(literal[0]):
        raise ValueError('only one canonical github.com origin with no URL rewrite is supported')
    if push and (git(root, 'remote', 'get-url', '--push', '--all', 'origin').stdout.decode().splitlines() != literal
                 or git(root, 'config', '--get', 'remote.origin.receivepack',
                        allowed=(0, 1)).returncode == 0):
        raise ValueError('publication requires origin to push to the exact GitHub fetch URL')
    return literal[0]


def live_refs(root, *names):
    result = git(root, 'ls-remote', '--exit-code', 'origin', *names, allowed=(0, 2))
    refs = {}
    for line in result.stdout.decode().splitlines():
        sha, _, name = line.partition('\t')
        if not SHA.fullmatch(sha) or name not in names or name in refs:
            raise ValueError('origin returned ambiguous ref information')
        refs[name] = sha
    return refs


def repository_context(cwd):
    git_vars = git(cwd, 'rev-parse', '--local-env-vars').stdout.decode().splitlines()
    if any(name in os.environ for name in git_vars):
        raise ValueError('unset repository-local Git environment overrides before running this action')
    return board_store.identity(cwd)


def review_login(row):
    if not isinstance(row, dict):
        return None
    login = row.get('login')
    return login if isinstance(login, str) and LOGIN.fullmatch(login.removesuffix('[bot]')) else None


def reviewed_head(repository, number, settings):
    fields = 'author,baseRefName,headRefOid,isDraft,number,reviewDecision,state,url'
    pr = read_json(
        ['gh', 'pr', 'view', str(number), '--repo', f'github.com/{repository.name}', '--json', fields],
        f'GitHub PR #{number}', cwd=repository.root,
    )
    if not isinstance(pr, dict):
        raise ValueError(f'GitHub returned invalid metadata for PR #{number}')
    author, head = review_login(pr.get('author')), pr.get('headRefOid')
    if (type(pr.get('number')) is not int or pr['number'] != number
            or pr.get('url') != repository.pull_url(number)
            or pr.get('baseRefName') != settings['base'] or pr.get('state') != 'OPEN'
            or pr.get('isDraft') is not False or not author
            or not isinstance(head, str) or not SHA.fullmatch(head)
            or pr.get('reviewDecision') not in ('APPROVED', '')):
        raise ValueError(f'PR #{number} must be open, ready, and free of blocking reviews on the integration base')
    endpoint = f'repos/{repository.name}/pulls/{number}/reviews?per_page=100'
    pages = read_json(
        ['gh', 'api', '--hostname', 'github.com', '--paginate', '--slurp', endpoint],
        f'GitHub reviews for PR #{number}', cwd=repository.root,
    )
    if not isinstance(pages, list) or not pages or any(not isinstance(page, list) for page in pages):
        raise ValueError(f'GitHub returned invalid review pages for PR #{number}')
    reviews = [row for page in pages for row in page]
    decisions, logins, ids = [], set(), set()
    for row in reviews:
        if (not isinstance(row, dict) or not isinstance(row.get('state'), str)
                or row['state'] not in REVIEW_STATES):
            raise ValueError(f'PR #{number} has ambiguous review evidence')
        if row['state'] in ('COMMENTED', 'PENDING'):
            continue
        login = review_login(row.get('user'))
        identifier, commit = row.get('id'), row.get('commit_id')
        if (not login or type(identifier) is not int or identifier <= 0 or identifier in ids
                or not isinstance(commit, str) or not SHA.fullmatch(commit)):
            raise ValueError(f'PR #{number} has ambiguous review evidence')
        logins.add(login)
        ids.add(identifier)
        decisions.append(row)
    verified = pinned_approvers(decisions, head=head, author=author, allowed=logins)
    if not verified.intersection(login.lower() for login in settings['approvers']):
        raise ValueError(f'PR #{number} lacks a current exact-head approval from an allowed non-author reviewer')
    return {'number': number, 'head': head}


def run_root(kind='integration'):
    root = Path(os.environ.get('XDG_STATE_HOME') or Path.home()/'.local/state')
    return root/'agent-kit'/kind


def state_directory(root, common, *, kind='integration'):
    directory = run_root(kind)
    if not directory.is_absolute() or directory.is_symlink() or directory.parent.is_symlink():
        raise ValueError(f'{kind} requires an absolute, private state directory')
    resolved = directory.resolve()
    worktrees = git(root, 'worktree', 'list', '--porcelain', '-z').stdout.split(b'\0')
    if (resolved.is_relative_to(common)
            or any(resolved.is_relative_to(Path(os.fsdecode(field[9:])).resolve())
                   for field in worktrees if field.startswith(b'worktree '))):
        raise ValueError(f'{kind} state must be outside project worktrees')
    return resolved


def merge_chain(objects, base, pulls):
    tip, merges = base, []
    for pull in pulls:
        number, head = pull['number'], pull['head']
        if objects.is_ancestor(head, tip):
            raise ValueError(f'PR #{number} is already contained by the preceding integration tip')
        try:
            tip = objects.merge(tip, head, message=f'Merge PR #{number}\n\nPR-Head: {head}')
        except MergeConflict:
            raise ValueError(f'PR #{number} conflicts with the preceding integration tip') from None
        merges.append({**pull, 'merge': tip})
    return merges


def build_candidate(directory, remote, base_ref, pulls):
    bare = directory/'candidate.git'
    git(directory, 'init', '--bare', '--template=', str(bare))
    git(bare, 'remote', 'add', 'origin', remote)
    if git(bare, 'remote', 'get-url', '--all', 'origin').stdout.decode().splitlines() != [remote]:
        raise ValueError('integration candidate origin was rewritten')
    refspecs = [f'{base_ref}:refs/agent-kit/base',
                *(f'refs/pull/{row["number"]}/head:refs/agent-kit/pull/{row["number"]}' for row in pulls)]
    git(bare, 'fetch', '--atomic', '--quiet', '--no-tags', '--no-write-fetch-head',
        '--no-recurse-submodules', '--refmap=', 'origin', *refspecs)
    objects = GitBackend(bare)
    base = ref(bare, 'refs/agent-kit/base')
    objects.require_commit(base)
    for pull in pulls:
        if ref(bare, f'refs/agent-kit/pull/{pull["number"]}') != pull['head']:
            raise ValueError(f'PR #{pull["number"]} head changed while fetching')
    merges = merge_chain(objects, base, pulls)
    candidate = merges[-1]['merge']
    git(bare, 'update-ref', 'refs/agent-kit/candidate', candidate)
    checkout = directory/'checkout'
    git(bare, '-c', f'core.hooksPath={os.devnull}', 'worktree', 'add', '--detach', str(checkout), candidate)
    gate.verify_checkout(checkout, candidate)
    return checkout, base, merges


def submit(args, root, common):
    if (not 1 <= len(args.prs) <= MAX_PRS or len(set(args.prs)) != len(args.prs)
            or any(not 1 <= number <= 2**31 - 1 for number in args.prs)):
        raise ValueError(f'integration requires one to {MAX_PRS} distinct positive GitHub PR numbers')
    project = project_context(root)
    settings = integration_config(project['overlay'])
    if settings is None:
        raise ValueError('declare [integration] in the project overlay first')
    digest = gate.plan_digest(gate.execution_plan(project, share_results=False))
    remote = canonical_remote(root)
    repository = checked_repository(root)
    pulls = [reviewed_head(repository, number, settings) for number in args.prs]
    storage = state_directory(root, common)
    storage.mkdir(mode=0o700, parents=True, exist_ok=True)
    board_store.ensure_private(storage.lstat(), 0o700, stat.S_ISDIR)
    directory = Path(tempfile.mkdtemp(prefix='integration-', dir=storage))
    base_ref = f'refs/heads/{settings["base"]}'
    try:
        checkout, base, merges = build_candidate(directory, remote, base_ref, pulls)
        binding = {'run_id': directory.name, 'candidate': merges[-1]['merge'], 'gate_plan_digest': digest}
        gate_id = 'gate-'+directory.name.removeprefix('integration-')
        record = {**binding, 'repository': repository.name, 'repository_id': repository.id,
                  'repository_key': board_store.repository_key(common), 'base_ref': base_ref,
                  'base_sha': base, 'merges': merges, 'gate_id': gate_id}
        notifications.save(directory/'run.json', record)
        receipt = gate.launch(checkout, project, args.notify, args.notify_fallback, binding=binding, run_id=gate_id)
    except (OSError, ValueError, InfrastructureError):
        shutil.rmtree(directory)
        raise
    print(json.dumps({**record, 'gate': receipt}))
    return 0


def load_run(identifier, root, common):
    if not RUN_ID.fullmatch(identifier):
        raise ValueError('invalid integration run ID')
    directory = state_directory(root, common)/identifier
    record = json.loads((directory/'run.json').read_text())
    if (not isinstance(record, dict) or record.get('run_id') != identifier
            or record.get('repository_key') != board_store.repository_key(common)):
        raise ValueError('integration run does not belong to this repository')
    if not record.get('gate_id'):
        raise ValueError('integration run has no attached gate receipt')
    status = gate.read_status(record['gate_id'])
    expected = {key: record[key] for key in ('run_id', 'candidate', 'gate_plan_digest')}
    if status.get('binding') != expected or status.get('checkout') != str(directory/'checkout'):
        raise ValueError('gate receipt does not match the integration candidate and plan')
    return directory, record, status


def show(identifier, root, common):
    _, record, status = load_run(identifier, root, common)
    print(json.dumps({**record, 'gate': status}, indent=2))
    return 0


def publication(root, common, run_id):
    directory, record, status = load_run(run_id, root, common)
    project = project_context(root)
    settings = integration_config(project['overlay'])
    if settings is None or record['base_ref'] != f'refs/heads/{settings["base"]}':
        raise ValueError('the configured integration base changed since the gate')
    plan = gate.execution_plan(project, share_results=False)
    if (status.get('state') != 'passed' or status.get('exit_code') != 0
            or len(status['steps']) != len(plan)
            or any(step.get('state') != 'passed' or step.get('exit_code') != 0
                   or (step.get('name'), step.get('class')) != (expected['name'], expected['class'])
                   for step, expected in zip(status['steps'], plan, strict=True))):
        raise ValueError('publication requires a completed green integration gate')
    if gate.plan_digest(plan) != record['gate_plan_digest']:
        raise ValueError('the effective gate plan changed; gate a fresh candidate')
    remote = canonical_remote(root, push=True)
    bare = directory/'candidate.git'
    if canonical_remote(bare, push=True) != remote:
        raise ValueError('the candidate origin no longer matches the project origin')
    repository = checked_repository(root)
    if (record['repository'], record['repository_id']) != (repository.name, repository.id):
        raise ValueError('the candidate repository identity changed')
    pulls = [{key: row[key] for key in ('number', 'head')} for row in record['merges']]
    subject = {'kind': 'integrate-publish', 'repository_key': record['repository_key'],
               'repository': repository.name, 'repository_id': repository.id, 'ref': record['base_ref'],
               'run_id': run_id, 'base_sha': record['base_sha'], 'pulls': pulls, 'candidate': record['candidate'],
               'gate_plan_digest': record['gate_plan_digest'],
               'plan_digest': reserved_actions.digest([remote, sorted(login.lower() for login in settings['approvers']),
                                                       record['gate_plan_digest']])}
    reserved_actions.validate_subject(subject, record['repository_key'])
    return subject, settings, repository, bare, record['merges'], remote


def check_chain(bare, subject, merges, *, rebuild=False):
    base, tip = subject['base_sha'], subject['candidate']
    if ref(bare, 'refs/agent-kit/candidate') != tip or ref(bare, 'refs/agent-kit/base') != base or base == tip:
        raise ValueError('the pinned candidate or base no longer matches the integration run')
    objects = GitBackend(bare)
    if not objects.is_ancestor(base, tip):
        raise ValueError('publication requires a verified descendant of the base')
    if rebuild and merge_chain(objects, base, subject['pulls']) != merges:
        raise ValueError('the rebuilt merge chain does not match the tested candidate')
    preceding = base
    for row in merges:
        number, head, commit = row['number'], row['head'], row['merge']
        if (not reserved_actions.matches(SHA, commit) or ref(bare, f'refs/agent-kit/pull/{number}') != head
                or git(bare, 'show', '-s', '--format=%P%n%B', commit).stdout.decode().strip()
                != f'{preceding} {head}\nMerge PR #{number}\n\nPR-Head: {head}'):
            raise ValueError(f'PR #{number} does not match its attributable merge in the candidate')
        preceding = commit
    if preceding != tip:
        raise ValueError('the ordered merge chain does not end at the tested candidate')


def check_live_publication(repository, settings, subject):
    for pull in subject['pulls']:
        if reviewed_head(repository, pull['number'], settings) != pull:
            raise ValueError(f'PR #{pull["number"]} head changed; gate a fresh candidate')
    expected = {subject['ref']: subject['base_sha'],
                **{f'refs/pull/{row["number"]}/head': row['head'] for row in subject['pulls']}}
    if live_refs(repository.root, *expected) != expected:
        raise ValueError('the live base or PR refs changed; gate a fresh candidate')


def publish(args, root, common):
    subject, settings, repository, bare, merges, _ = publication(root, common, args.run_id)
    board = reserved_actions.ApprovalBoard(root, subject)
    if not args.apply:
        check_chain(bare, subject, merges)
        check_live_publication(repository, settings, subject)
        result = {'plan': subject}
        if args.dry_run:
            result['approval_status'] = board.status(args.approval)
        else:
            pull_list = ', '.join(f'#{row["number"]} at {row["head"]}' for row in subject['pulls'])
            text = (f'Publish {subject["repository"]} {subject["ref"]} from {subject["base_sha"]} to '
                    f'{subject["candidate"]} using integration run {subject["run_id"]}?\n'
                    f'PRs in order: {pull_list}\nGate plan: {subject["gate_plan_digest"]}')
            result['approval'] = board.request(args.request, text)
        print(json.dumps(result, indent=2))
        return 0

    board.require(args.approval)
    with board.lock() as lock:
        check_chain(bare, subject, merges, rebuild=True)
        refreshed, settings, repository, _, _, remote = publication(root, common, args.run_id)
        if refreshed != subject:
            raise ValueError('the publication plan changed; request fresh approval')
        check_live_publication(repository, settings, subject)
        attempt = board.start(args.approval)
        try:
            result = git(bare, '-c', f'core.hooksPath={os.devnull}',
                         *leased_push_args(remote, subject['ref'], subject['base_sha'], subject['candidate']),
                         allowed=range(256), pass_fds=(lock,))
        except (OSError, ValueError):
            board.finish(args.approval, attempt, 'uncertain')
            raise ValueError('publication outcome is uncertain; inspect the live ref and reconcile on Work Board') from None
        state = push_state(result, subject['ref'])
        receipt = board.finish(args.approval, attempt, state, result.returncode)
    if state == 'rejected':
        raise ValueError('origin rejected the leased update; check the live ref and branch rules '
                         'or use the merge train')
    if state != 'succeeded':
        raise ValueError('publication outcome is uncertain; inspect the live ref and reconcile on Work Board')
    print(json.dumps({'plan': subject, 'approval': args.approval, 'attempt': receipt}, indent=2))
    return 0


def push_state(result, destination):
    lines = [line.split(b'\t', 2) for line in result.stdout.splitlines()]
    statuses = [parts for parts in lines if len(parts) == 3]
    if len(statuses) == 1 and statuses[0][1].rpartition(b':')[2] == destination.encode():
        flag, _, summary = statuses[0]
        if result.returncode == 0 and flag == b' ':
            return 'succeeded'
        if result.returncode != 0 and flag == b'!' and summary.startswith((b'[rejected]', b'[remote rejected]')):
            return 'rejected'
    return 'uncertain'


def main(argv):
    parser = argparse.ArgumentParser(prog='agent-kit integrate', description=__doc__)
    actions = parser.add_subparsers(dest='action', required=True)
    submit_parser = actions.add_parser('gate', help='gate one combined candidate in the supplied PR order')
    submit_parser.add_argument('prs', type=int, nargs='+')
    submit_parser.add_argument('--notify', default=os.environ.get('PASEO_AGENT_ID'), help='Paseo recipient')
    submit_parser.add_argument('--notify-fallback', help='alternate Paseo recipient')
    actions.add_parser('status', help='inspect the candidate and gate receipt').add_argument('run_id')
    publish_parser = actions.add_parser('publish', help='plan, request or apply one reserved publication')
    publish_parser.add_argument('run_id')
    reserved_actions.action_options(publish_parser)
    args = parser.parse_args(argv)
    if args.action == 'publish':
        reserved_actions.validate_options(args, publish_parser)
    try:
        root, common = repository_context(Path.cwd())
        if args.action == 'gate':
            return submit(args, root, common)
        if args.action == 'status':
            return show(args.run_id, root, common)
        return publish(args, root, common)
    except (OSError, ValueError, InfrastructureError, KeyError, TypeError) as exc:
        parser.exit(2, f'agent-kit integrate: {exc}\n')
