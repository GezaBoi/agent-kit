"""Manage the repository-local instruction layout."""
import json
from pathlib import Path
import sys

from tools.cli import ArgumentParser
from tools import instructions_migration, instructions_proposals
from tools.instructions_layout import scaffold, worktree_root


def init_command(options):
    try:
        created = scaffold(worktree_root(options.root), rules_path=options.rules_path)
    except (OSError, ValueError) as error:
        print(f'instructions init: {error}', file=sys.stderr)
        return 1
    print('Created ' + ', '.join(created) if created else 'Instruction layout is already configured.')
    return 0


def check_command(options):
    from tools.instructions_check import check, error_report

    try:
        root = worktree_root(options.root)
    except (OSError, ValueError) as error:
        report = error_report('invalid_worktree', '.', str(error))
    else:
        report = check(root)
    if options.json:
        print(json.dumps(report, ensure_ascii=True, sort_keys=True))
    else:
        for issue in report['diagnostics']:
            location = issue['path']
            if 'line' in issue:
                location += f":{issue['line']}"
            print(f"{location}: {issue['severity']}: {issue['message']}")
        if report['ok']:
            print('Instruction layout checks passed.')
    return 0 if report['ok'] else 1


def main(args=None):
    parser = ArgumentParser(prog='agent-kit instructions', description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    init = commands.add_parser('init', help='scaffold instructions in a new project')
    init.add_argument('--root', type=Path, default=Path.cwd(), help='directory in the target Git worktree')
    init.add_argument('--rules-path', help='worktree-relative directory for rule sheets')
    init.set_defaults(func=init_command)
    check = commands.add_parser('check', help='check instruction routing and byte budgets')
    check.add_argument('--root', type=Path, default=Path.cwd(), help='directory in the target Git worktree')
    check.add_argument('--json', action='store_true', help='print a structured report')
    check.set_defaults(func=check_command)
    instructions_proposals.register(commands)
    instructions_migration.register(commands)
    options = parser.parse_args(args)
    return options.func(options)
