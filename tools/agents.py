"""Guard Paseo parent archiving using persisted records, without daemon queries."""
import argparse
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys

from . import board_stale

PARENT = 'paseo.parent-agent-id'


def agent_id(value):
    if not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]*', value):
        raise argparse.ArgumentTypeError('invalid agent id')
    return value


def records():
    directory = Path(os.environ.get('PASEO_HOME') or Path.home()/'.paseo')/'agents'
    if not directory.is_dir():
        raise ValueError('Paseo agents directory is missing; cannot check descendants')
    result = {}
    for path in sorted(directory.rglob('*.json')):
        try:
            row = json.loads(path.read_text())
            if not isinstance(row, dict):
                raise ValueError()
            identifier = agent_id(row.get('id', path.stem))
            if identifier != path.stem or identifier in result:
                raise ValueError()
            labels = row.get('labels') or {}
            if not isinstance(labels, dict):
                raise ValueError()
            parent = labels.get(PARENT)
            if parent is not None:
                agent_id(parent)
            archived = any(row.get(key) for key in ('archived', 'archivedAt', 'archived_at'))
            status, last_status = row.get('status'), row.get('lastStatus')
            if any(value is not None and not isinstance(value, str) for value in (status, last_status)):
                raise ValueError()
            status = next((value for value in (status, last_status) if value in ('running', 'initializing')),
                          status or last_status)
            result[identifier] = {
                'id': identifier, 'title': row.get('title'),
                'status': status, 'parent': parent, 'archived': bool(archived),
            }
        except (OSError, ValueError, TypeError, argparse.ArgumentTypeError):
            # Never include record contents: they may contain private data.
            raise ValueError('Unreadable or ambiguous agent record: '+str(path)) from None
    return result


def descendants(rows, identifier, recursive=False):
    found = []
    seen = {identifier}
    pending = [identifier]
    while pending:
        parent = pending.pop(0)
        for child in sorted(rows.values(), key=lambda row: row['id']):
            if child['parent'] != parent or child['archived'] or child['id'] in seen:
                continue
            seen.add(child['id'])
            found.append(child)
            if recursive:
                pending.append(child['id'])
    return found


def display(rows):
    for row in rows:
        print(f"{row['id']}\t{row['title'] or ''}\t{row['status'] or 'unknown'}\tparent={row['parent']}")


def paseo(*args):
    # Capture output to avoid leaking unrelated CLI diagnostics/record contents.
    result = subprocess.run(['paseo', 'agent', *args], capture_output=True, text=True)
    if result.returncode:
        raise ValueError(f'Paseo command failed (exit {result.returncode})')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    sub = parser.add_subparsers(dest='action', required=True)
    children = sub.add_parser('children', allow_abbrev=False)
    children.add_argument('agent_id', type=agent_id)
    children.add_argument('--recursive', action='store_true')
    children.add_argument('--json', action='store_true')
    reparent = sub.add_parser('reparent', allow_abbrev=False)
    reparent.add_argument('--from', dest='old', type=agent_id, required=True)
    reparent.add_argument('--to', dest='new', type=agent_id, required=True)
    reparent.add_argument('--dry-run', action='store_true')
    archive = sub.add_parser('archive', allow_abbrev=False)
    archive.add_argument('agent_id', type=agent_id)
    archive.add_argument('--force-cascade', action='store_true')
    args = parser.parse_args(argv)
    rows = records()
    if args.action == 'children':
        found = descendants(rows, args.agent_id, args.recursive)
        if args.json:
            print(json.dumps([{k: v for k, v in row.items() if k != 'archived'} for row in found], indent=2))
        else:
            display(found)
        return 0
    if args.action == 'reparent':
        if args.old == args.new or any(row['id'] == args.new for row in descendants(rows, args.old, True)):
            raise ValueError('successor must not be the old parent or its descendant; reparent the successor first')
        failed = False
        for child in descendants(rows, args.old):
            command = ['update', child['id'], '--label', PARENT+'='+args.new]
            if args.dry_run:
                print('dry-run: '+shlex.join(['paseo', 'agent', *command]))
                continue
            try:
                paseo(*command)
                observed = records().get(child['id'])
                if not observed or observed['archived'] or observed['parent'] != args.new:
                    raise ValueError('record verification failed')
                print(child['id']+': reparented to '+args.new+' (verified)')
            except (OSError, ValueError) as exc:
                failed = True
                print(child['id']+': FAILED: '+str(exc), file=sys.stderr)
        return int(failed)
    found = descendants(rows, args.agent_id, True)
    if found:
        all_closed = all(row['status'] == 'closed' for row in found)
        if not all_closed and not args.force_cascade:
            print('Refusing archive: unarchived descendants would be closed:')
            display(found)
            print('Reparent before archiving:')
            print(shlex.join(['agent-kit', 'agents', 'reparent', '--from', args.agent_id])+' --to <successor>')
            return 1
        if all_closed:
            print('Closed descendants included in archive:')
        else:
            print('Force cascade: these unarchived descendants may be closed or detached by Paseo:')
        display(found)
    board_stale.warn_open_items({args.agent_id, *(row['id'] for row in found)})
    sys.stdout.flush()
    paseo('archive', args.agent_id)
    print(args.agent_id+': archived')
    return 0
