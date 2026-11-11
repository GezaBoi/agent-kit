"""Warn-only budget for committed, hand-written PR changes; never fetch refs."""
import argparse
import fnmatch
import json
import os
import subprocess
import sys

from .machine import project_context, pr_size

LOCKFILES = {'pnpm-lock.yaml', 'package-lock.json', 'yarn.lock', 'bun.lockb',
             'uv.lock', 'poetry.lock', 'Cargo.lock', 'Gemfile.lock', 'go.sum',
             'composer.lock'}
DEFAULT_PATTERNS = ['**/__snapshots__/**', '*.snap', '*.min.js', '*.min.css']


def git(*args, input=None):
    result = subprocess.run(['git', *args], capture_output=True, input=input)
    if result.returncode:
        raise ValueError(result.stderr.decode(errors='replace').strip() or 'git command failed')
    return result.stdout


def matches(path, patterns):
    return any(fnmatch.fnmatchcase(path, pattern) or
               (pattern.startswith('**/') and fnmatch.fnmatchcase(path, pattern[3:]))
               for pattern in patterns)


def pr_refs(number):
    result = subprocess.run(['gh', 'pr', 'view', str(number), '--json',
                             'baseRefName,headRefName'], capture_output=True, text=True)
    if result.returncode:
        raise ValueError(result.stderr.strip() or 'gh pr view failed')
    info = json.loads(result.stdout)
    branch = info['headRefName']
    # Prefer the local head branch, then its origin tracking ref.
    for candidate in ('refs/heads/' + branch, 'refs/remotes/origin/' + branch):
        result = subprocess.run(['git', 'rev-parse', '--verify', candidate + '^{commit}'],
                                capture_output=True)
        if result.returncode == 0:
            return info, candidate
    raise ValueError(f'PR head ref {branch!r} is not local; fetch it explicitly')


def comparison_refs(base, pr, config):
    head = 'HEAD'
    branch = git('rev-parse', '--abbrev-ref', 'HEAD').decode().strip()
    if pr:
        info, head = pr_refs(pr)
        branch = info['headRefName']
        base = base or 'origin/' + info['baseRefName']
    base = base or config.get('base') or git('symbolic-ref', 'refs/remotes/origin/HEAD').decode().strip()
    if base.startswith('-'):
        raise ValueError('base must be a ref')
    for ref in (base, head):
        try:
            git('rev-parse', '--verify', ref + '^{commit}')
        except ValueError:
            raise ValueError(f'ref {ref!r} is not resolvable locally; fetch it explicitly')
    # PR metadata determines exemptions even when --base overrides the diff.
    if pr:
        base_branch = info['baseRefName']
    else:
        base_branch = git('rev-parse', '--symbolic-full-name', base).decode().strip() or base
        base_branch = base_branch.removeprefix('refs/remotes/').removeprefix('refs/heads/').removeprefix('origin/')
    return base, head, branch, base_branch


def diff_files(base, head):
    merge_base = git('merge-base', base, head).decode().strip()
    raw = git('diff', '--numstat', '-z', '--no-renames', merge_base + '...' + head, '--')
    files = []
    binary = 0
    for record in raw.split(b'\0'):
        if not record:
            continue
        additions, deletions, name = record.split(b'\t', 2)
        if additions == b'-':
            binary += 1
            continue
        files.append({'path': name.decode(errors='surrogateescape'),
                      'lines': int(additions) + int(deletions)})
    return files, binary


def generated_paths(files):
    if not files:
        return set()
    paths = b''.join(f['path'].encode(errors='surrogateescape') + b'\0' for f in files)
    fields = git('check-attr', '-z', '--stdin', 'linguist-generated', input=paths).split(b'\0')
    return {fields[i].decode(errors='surrogateescape')
            for i in range(0, len(fields) - 1, 3)
            if fields[i + 2] not in (b'unspecified', b'unset', b'false')}


def exclusion_reason(path, config, generated):
    if path.rsplit('/', 1)[-1] in LOCKFILES or matches(path, DEFAULT_PATTERNS):
        return 'default'
    if matches(path, config['exclude']):
        return 'overlay'
    if path in generated:
        return 'generated'
    return None


def report(base=None, pr=None):
    os.chdir(git('rev-parse', '--show-toplevel').decode().strip())
    data = project_context()['overlay']
    config = pr_size(data)
    base, head, branch, base_branch = comparison_refs(base, pr, config)
    changed, binary = diff_files(base, head)
    generated = generated_paths(changed)
    files = []
    excluded = {'default': 0, 'overlay': 0, 'generated': 0}
    excluded_files = 0
    for file in changed:
        reason = exclusion_reason(file['path'], config, generated)
        if reason:
            excluded[reason] += file['lines']
            excluded_files += 1
        else:
            files.append(file)
    total = sum(file['lines'] for file in files)
    if total <= config['target']:
        status = 'ok'
    elif total <= config['split_above']:
        status = 'large'
    else:
        status = 'split'
    if matches(branch, config['exempt_branches']) or matches(base_branch, config['exempt_bases']):
        status = 'exempt'
    separate = [file for file in files if matches(file['path'], config['separate'])]
    return {
        'status': status,
        'counted_lines': total,
        'separate': {'patterns': config['separate'],
                     'lines': sum(file['lines'] for file in separate), 'files': len(separate)},
        'excluded_lines': excluded,
        'counted_files': len(files),
        'excluded_files': excluded_files,
        'binary_files': binary,
        'top_files': sorted(files, key=lambda file: (-file['lines'], file['path']))[:5],
        'base': base,
        'head': branch,
        'opted_in': 'pr_size' in data,
        'target': config['target'],
        'split_above': config['split_above'],
    }


def print_report(result):
    if not result['opted_in']:
        print('Note: project has not opted in to [pr_size]; using defaults.')
    print(f"{result['status']}: {result['counted_lines']} counted lines in {result['counted_files']} files; "
          f"excluded {result['excluded_lines']} in {result['excluded_files']} files; "
          f"{result['binary_files']} binary files")
    separate = result['separate']
    if separate['patterns']:
        print(f"of which separate ({' '.join(separate['patterns'])}): "
              f"{separate['lines']} lines in {separate['files']} files")
    for file in result['top_files']:
        print(f"  {file['lines']:>6}  {file['path']}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base')
    parser.add_argument('--pr', type=int)
    parser.add_argument('--json', action='store_true')
    parser.add_argument('--strict', action='store_true')
    args = parser.parse_args(argv)
    try:
        if args.pr is not None and args.pr <= 0:
            raise ValueError('--pr must be positive')
        result = report(args.base, args.pr)
        if args.json:
            print(json.dumps(result))
        else:
            print_report(result)
        return int(args.strict and result['status'] == 'split')
    except (ValueError, OSError, KeyError) as error:
        print('agent-kit pr-size: ' + str(error), file=sys.stderr)
        return 2
