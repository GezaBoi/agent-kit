"""Read-only hygiene summary for opted-in specification change directories."""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tomllib

from .machine import spec as validate_spec

CLASSES = ('complete-unarchived', 'delivery-only', 'mostly-done',
           'partial', 'not-started', 'no-tasks')
DELIVERY = re.compile(r'\b(?:commit|push|deploy|deliver|publish|merge)\b|'
                      r'\bwait for ci\b|\bwait for required\b|'
                      r'\bopen a pr\b|\bopen the pr\b', re.I)
TASK = re.compile(r'^\s*-\s*\[([x ])\]', re.I)


def git(*args, cwd=None):
    result = subprocess.run(['git', *args], cwd=cwd, capture_output=True)
    if result.returncode:
        raise ValueError(result.stderr.decode(errors='replace').strip() or 'git command failed')
    return result.stdout


def delivery_step(text):
    return DELIVERY.search(text) is not None


def classify(ticked, unticked, delivery=0):
    total = ticked + unticked
    if total == 0:
        return 'no-tasks'
    if unticked == 0:
        return 'complete-unarchived'
    if delivery == unticked:
        return 'delivery-only'
    if ticked == 0:
        return 'not-started'
    if ticked / total >= .8:
        return 'mostly-done'
    return 'partial'


def _working_changes(root, changes_dir, archive_dir):
    parent = root / changes_dir
    if not parent.is_dir():
        return []
    archive = Path(archive_dir)
    try:
        archive_relative = archive.relative_to(changes_dir)
    except ValueError:
        archive_relative = None
    exclude_archive = archive_relative and len(archive_relative.parts) == 1
    return sorted(child.name for child in parent.iterdir() if child.is_dir()
                  and not (exclude_archive and Path(child.name) == archive_relative.parts[0]))


def _ref_changes(ref, changes_dir, cwd):
    raw = git('ls-tree', '-z', ref + ':' + changes_dir, cwd=cwd)
    names = []
    for entry in raw.split(b'\0'):
        if not entry:
            continue
        metadata, name = entry.split(b'\t', 1)
        if metadata.startswith(b'040000 tree '):
            names.append(name.decode(errors='surrogateescape'))
    return sorted(names)


def _read_tasks(name, config, cwd, ref):
    path = config['changes_dir'] + '/' + name + '/' + config['tasks_file']
    if ref is None:
        try:
            return (Path(cwd) / path).read_text().splitlines()
        except FileNotFoundError:
            return []
    result = subprocess.run(['git', 'show', ref + ':' + path], cwd=cwd,
                            capture_output=True)
    if result.returncode:
        # A missing task file is a no-tasks change; other git failures are surfaced.
        check = subprocess.run(['git', 'cat-file', '-e', ref + ':' + path], cwd=cwd,
                               capture_output=True)
        if check.returncode:
            return []
        raise ValueError(result.stderr.decode(errors='replace').strip() or 'git show failed')
    return result.stdout.decode(errors='replace').splitlines()


def _last_touched(ref, name, config, cwd):
    path = config['changes_dir'] + '/' + name
    result = subprocess.run(['git', 'log', '-1', '--format=%cs', ref, '--', path],
                            cwd=cwd, capture_output=True)
    if result.returncode:
        raise ValueError(result.stderr.decode(errors='replace').strip() or 'git log failed')
    return result.stdout.decode().strip() or None


def report(ref=None, cwd=None):
    cwd = Path(cwd or Path.cwd()).resolve()
    root = Path(git('rev-parse', '--show-toplevel', cwd=cwd).decode().strip())
    data = tomllib.loads((root/'agent-kit.toml').read_text()) if (root/'agent-kit.toml').exists() else {}
    config = validate_spec(data)
    resolved_ref = ref or 'HEAD'
    if ref:
        git('rev-parse', '--verify', ref + '^{commit}', cwd=root)
        names = _ref_changes(ref, config['changes_dir'], root)
        archive = Path(config['archive_dir'])
        try:
            excluded_name = archive.relative_to(config['changes_dir']).parts[0]
            if len(archive.relative_to(config['changes_dir']).parts) == 1:
                names = [name for name in names if name != excluded_name]
        except (ValueError, IndexError):
            pass
    else:
        names = _working_changes(root, config['changes_dir'], config['archive_dir'])
    changes = []
    for name in names:
        lines = _read_tasks(name, config, root, ref)
        tasks = [(match.group(1).lower() == 'x', line) for line in lines
                 if (match := TASK.match(line))]
        ticked = sum(done for done, _ in tasks)
        unticked = len(tasks) - ticked
        deliveries = sum(not done and delivery_step(line) for done, line in tasks)
        changes.append({'name': name, 'ticked': ticked, 'unticked': unticked,
                        'last_touched': _last_touched(resolved_ref, name, config, root),
                        'delivery_steps': deliveries,
                        'class': classify(ticked, unticked, deliveries)})
    counts = {kind: sum(change['class'] == kind for change in changes) for kind in CLASSES}
    return {'opted_in': 'spec' in data, 'changes_dir': config['changes_dir'],
            'archive_dir': config['archive_dir'], 'ref': ref,
            'counts': counts, 'changes': changes}


def print_report(result):
    if not result['opted_in']:
        print('Note: no [spec] table; using defaults.')
    print('Spec hygiene: ' + ', '.join(f'{kind}={result["counts"][kind]}' for kind in CLASSES))
    oldest = sorted((item for item in result['changes'] if item['class'] == 'complete-unarchived'),
                    key=lambda item: (item['last_touched'] is None,
                                      item['last_touched'] or '', item['name']))[:10]
    if oldest:
        print('Oldest complete-unarchived: ' + '; '.join(
            f'{item["name"]} ({item["last_touched"] or "unknown"})' for item in oldest))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--json', action='store_true')
    parser.add_argument('--ref')
    args = parser.parse_args(argv)
    try:
        result = report(args.ref)
        if args.json:
            print(json.dumps(result))
        else:
            print_report(result)
        return 0
    except (ValueError, OSError, KeyError, tomllib.TOMLDecodeError) as error:
        print('agent-kit spec-hygiene: ' + str(error), file=sys.stderr)
        return 2
