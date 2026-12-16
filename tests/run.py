#!/usr/bin/env python3
"""Run agent-kit's fast, full, or affected Python test suite."""
import argparse
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

TESTS = Path(__file__).resolve().parent
ROOT = TESTS.parent
sys.path.insert(0, str(ROOT))

from tools.machine import config_dir

# Keep the default focused on local logic. Full discovery also exercises the
# clone/sync/release matrices, provider processes and timeout/recovery paths.
FAST = (
    'test_claude_reconciliation.py',
    'test_suite_selection.py',
    'test_codex_cache.py',
    'test_design_check.py',
    'test_gate.py',
    'test_merge_train_engine.py',
    'test_pr_watch_ci.py',
    'test_pr_watch_review.py',
    'test_reporting_pricing.py',
    'test_usage_pricing.py',
)

# Subprocesses and fixtures make import inference unreliable in this repository.
# Limit targeted selection to paths with explicit coverage. Other paths,
# including shared entrypoints and unmapped dependencies, use full discovery.
PR_WATCH = ('test_pr_watch.py', 'test_pr_watch_ci.py', 'test_pr_watch_events.py', 'test_pr_watch_review.py')
PREVIEW = ('test_preview.py', 'test_preview_connect.py', 'test_board.py', 'test_design_project.py')
AFFECTED = {
    'tests/run.py': ('test_suite_selection.py',),
    'tools/board_lint.py': ('test_board.py',),
    'tools/design_check.py': ('test_design_check.py', 'test_design_project.py'),
    'tools/evidence.py': ('test_evidence.py', 'test_release.py'),
    'tools/gate.py': ('test_gate.py',),
    'tools/heavy': ('test_gate.py', 'test_kit.py', 'test_machine_setup.py', 'test_notifications.py',
                    'test_python_guard.py', 'test_stable_command.py'),
    'tools/pr_size.py': ('test_design_check.py', 'test_design_project.py', 'test_pr_size.py'),
    'tools/pr_watch_events.py': PR_WATCH,
    'tools/pr_watch_policy.py': PR_WATCH,
    'tools/preview_lease.py': PREVIEW,
    'tools/preview_verify.py': PREVIEW,
    'tools/run-quiet': ('test_kit.py', 'test_python_guard.py', 'test_run_quiet.py', 'test_stable_command.py'),
}


def git(root, *args):
    return subprocess.check_output(['git', '-C', str(root), *args], stderr=subprocess.PIPE)


def changed_paths(base, root=ROOT):
    commit = git(root, 'rev-parse', '--verify', '--end-of-options', base+'^{commit}').decode().strip()
    diff = git(root, 'diff', '--name-only', '--no-renames', '-z', commit, '--')
    untracked = git(root, 'ls-files', '--others', '--exclude-standard', '-z')
    return {path.decode(errors='surrogateescape') for path in (diff+untracked).split(b'\0') if path}


def affected(paths, available):
    selected = set()
    for path in paths:
        name = path.removeprefix('tests/')
        if name != path and name in available:
            selected.add(name)
        elif path in AFFECTED and set(AFFECTED[path]) <= available:
            selected.update(AFFECTED[path])
        else:
            return set(available)
    return selected


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--full', action='store_true', help='discover every Python test module')
    mode.add_argument('--affected', metavar='BASE', help='select tests for changes since a Git base')
    parser.add_argument('--list', action='store_true', help='list selected modules without running them')
    parser.add_argument('-v', '--verbose', action='store_true')
    parser.add_argument('-q', '--quiet', action='store_true')
    args = parser.parse_args()
    available = {path.name for path in TESTS.glob('test_*.py')}
    if args.full:
        selected = available
    elif args.affected:
        try:
            selected = affected(changed_paths(args.affected), available)
        except subprocess.CalledProcessError:
            parser.error('could not resolve or diff the requested Git base')
    else:
        selected = set(FAST)
    if missing := selected - available:
        parser.error('missing suite modules: '+', '.join(sorted(missing)))
    if args.list:
        for name in sorted(selected):
            print(name)
        return 0
    home_config = Path.home()/'.config/agent-kit'
    xdg_config = Path(os.environ.get('XDG_CONFIG_HOME') or home_config.parent)/'agent-kit'
    protected = {str((directory/'repos.toml').resolve()) for directory in (home_config, xdg_config, config_dir())}
    with tempfile.TemporaryDirectory(prefix='agent-kit-test-config-') as scratch:
        isolated = Path(scratch)
        guard = isolated/'registry-guard'
        guard.write_text('\n'.join(sorted(protected)))
        with patch.dict(os.environ, {'AGENT_KIT_CONFIG_HOME': str(isolated/'config'),
                                     'AGENT_KIT_TEST_REGISTRY_GUARD': str(guard)}):
            loader = unittest.TestLoader()
            if selected == available:
                suite = loader.discover(str(TESTS))
            else:
                suite = unittest.TestSuite(loader.discover(str(TESTS), pattern=name) for name in sorted(selected))
            verbosity = 0 if args.quiet else 2 if args.verbose else 1
            result = unittest.TextTestRunner(verbosity=verbosity).run(suite)
        if guard.with_suffix('.violation').exists():
            print('Tests attempted to access the machine registry', file=sys.stderr)
            return 1
    return 0 if result.wasSuccessful() else 1


if __name__ == '__main__':
    sys.exit(main())
