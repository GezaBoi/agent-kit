"""Run a declared deployment from an exact, approved GitHub ref."""

import argparse
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import tomllib

from . import board_store, gate, reserved_actions
from .integration import canonical_remote, live_refs, repository_context, state_directory
from .machine import deploy_targets, project_overlay_path
from .merge_train_approval import SHA
from .merge_train_routing import checked_repository
from .release import git, ref


def plan(root, common, target, sha):
    # Read the canonical project overlay, never a copy in the candidate checkout.
    primary = common.parent if common.name == '.git' else root
    config = project_overlay_path(primary, common, primary_only=True)
    settings = deploy_targets(tomllib.loads(config.read_text()) if config.exists() else {})
    if target not in settings:
        raise ValueError(f'unknown deploy target: {target}')
    if not SHA.fullmatch(sha):
        raise ValueError('deploy requires a full lowercase commit SHA')
    declared = settings[target]
    remote = canonical_remote(root)
    repository = checked_repository(root)
    subject = {'kind': 'deploy', 'repository_key': board_store.repository_key(common),
               'repository': repository.name, 'repository_id': repository.id, 'target': target,
               'ref': declared['ref'], 'sha': sha,
               'plan_digest': reserved_actions.digest([remote, target, declared])}
    return subject, remote, declared['argv']


def verify_live(root, subject):
    name = subject['ref']
    peeled = f'{name}^{{}}'
    names = (name, peeled) if name.startswith('refs/tags/') else (name,)
    refs = live_refs(root, *names)
    if name not in refs or refs.get(peeled, refs[name]) != subject['sha']:
        raise ValueError('the configured live deploy ref does not resolve to the requested SHA')
    return refs[name]


def checkout_candidate(directory, remote, subject, expected):
    bare = directory/'deploy.git'
    git(directory, 'init', '--bare', '--template=', str(bare))
    git(bare, 'remote', 'add', 'origin', remote)
    if canonical_remote(bare) != remote:
        raise ValueError('the deployment checkout origin was rewritten')
    pin = 'refs/agent-kit/deploy'
    git(bare, 'fetch', '--atomic', '--quiet', '--no-tags', '--no-write-fetch-head',
        '--no-recurse-submodules', '--refmap=', 'origin', f'{subject["ref"]}:{pin}')
    commit = subject['sha']
    if ref(bare, pin) != expected or ref(bare, pin+'^{commit}') != commit:
        raise ValueError('the deploy ref changed while fetching, or does not resolve to a commit')
    checkout = directory/'checkout'
    git(bare, '-c', f'core.hooksPath={os.devnull}', 'worktree', 'add', '--detach', str(checkout), commit)
    gate.verify_checkout(checkout, commit)
    if git(checkout, 'status', '--porcelain=v1', '-uall', '--ignored').stdout:
        raise ValueError('deployment requires a checkout without untracked files')
    return checkout


def deploy(args, root, common):
    subject, remote, argv = plan(root, common, args.target, args.sha)
    board = reserved_actions.ApprovalBoard(root, subject)
    if not args.apply:
        verify_live(root, subject)
        result = {'plan': subject, 'argv': argv}
        if args.dry_run:
            result['approval_status'] = board.status(args.approval)
        else:
            text = (f'Deploy {subject["repository"]} {subject["ref"]} at {subject["sha"]} to {subject["target"]}?\n'
                    f'Command arguments: {json.dumps(argv)}\nPlan: {subject["plan_digest"]}')
            result['approval'] = board.request(args.request, text)
        print(json.dumps(result, indent=2))
        return 0

    board.require(args.approval)
    storage = state_directory(root, common, kind='deploy')
    with board.lock() as lock:
        expected = verify_live(root, subject)
        storage.mkdir(mode=0o700, parents=True, exist_ok=True)
        board_store.ensure_private(storage.lstat(), 0o700, stat.S_ISDIR)
        with tempfile.TemporaryDirectory(prefix='deploy-', dir=storage) as directory:
            checkout = checkout_candidate(Path(directory), remote, subject, expected)
            refreshed, _, _ = plan(root, common, args.target, args.sha)
            if refreshed != subject or verify_live(root, subject) != expected:
                raise ValueError('the deployment origin or live ref changed before execution')
            attempt = board.start(args.approval)
            try:
                code = subprocess.run(argv, cwd=checkout, stdin=subprocess.DEVNULL, pass_fds=(lock,)).returncode
            except OSError:
                code = 127
            state = 'uncertain' if code < 0 else ('succeeded' if code == 0 else 'failed')
            receipt = board.finish(args.approval, attempt, state, code)
    print(json.dumps({'plan': subject, 'approval': args.approval, 'attempt': receipt}, indent=2))
    if state == 'uncertain':
        raise ValueError('deployment was interrupted; reconcile the outcome on Work Board')
    return code


def main(argv):
    parser = argparse.ArgumentParser(prog='agent-kit deploy', description=__doc__)
    parser.add_argument('target')
    parser.add_argument('--sha', required=True)
    reserved_actions.action_options(parser)
    args = parser.parse_args(argv)
    reserved_actions.validate_options(args, parser)
    try:
        return deploy(args, *repository_context(Path.cwd()))
    except (OSError, ValueError) as exc:
        parser.exit(2, f'agent-kit deploy: {exc}\n')
