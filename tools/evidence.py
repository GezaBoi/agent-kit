"""Durable evidence outside disposable worktrees."""
import argparse
import datetime as dt
import re
from pathlib import Path
from .machine import project_context, evidence_directory


def stamp():
    return dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')


def private_dirs(path, root):
    """Create a private path, tightening only the evidence root and descendants."""
    if not path.is_relative_to(root):
        raise ValueError("evidence destination is outside evidence root")
    if any(component.is_symlink() for component in (path, *path.parents)):
        raise ValueError('evidence directory cannot be a symlink')
    if path == root:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    else:
        private_dirs(path.parent, root)
        path.mkdir(mode=0o700, exist_ok=True)
    if not path.is_dir():
        raise ValueError('evidence destination is not a directory')
    path.chmod(0o700)


def main(argv=None):
    p = argparse.ArgumentParser(prog='agent-kit evidence')
    sub = p.add_subparsers(dest='command', required=True)
    path = sub.add_parser('path')
    path.add_argument('deliverable')
    path.add_argument('--run', default=None)
    path.add_argument('--create', action='store_true')
    args = p.parse_args(argv)
    run = args.run or stamp()
    for component in (args.deliverable, run):
        if not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]*', component):
            raise ValueError('deliverable and run must be single safe path components')
    root = evidence_directory(project_context()['overlay'], Path.cwd())
    destination = root/args.deliverable/run
    if args.create:
        private_dirs(destination, root)
    print(str(destination)+'/')
    return 0
