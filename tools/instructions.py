"""Manage the repository-local instruction layout."""
from pathlib import Path
import sys

from tools.cli import ArgumentParser
from tools.instructions_layout import scaffold, worktree_root


def init_command(options):
    try:
        created = scaffold(worktree_root(options.root), rules_path=options.rules_path)
    except (OSError, ValueError) as error:
        print(f'instructions init: {error}', file=sys.stderr)
        return 1
    print('Created ' + ', '.join(created) if created else 'Instruction layout is already configured.')
    return 0


def main(args=None):
    parser = ArgumentParser(prog='agent-kit instructions', description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    init = commands.add_parser('init', help='scaffold instructions in a new project')
    init.add_argument('--root', type=Path, default=Path.cwd(), help='directory in the target Git worktree')
    init.add_argument('--rules-path', help='worktree-relative directory for rule sheets')
    init.set_defaults(func=init_command)
    options = parser.parse_args(args)
    return options.func(options)
