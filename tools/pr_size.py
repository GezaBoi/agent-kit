"""Warn-only budget for committed, hand-written PR changes; never fetch refs."""
import argparse
import fnmatch
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from .machine import project_context, pr_size

LOCKFILES = {'pnpm-lock.yaml', 'package-lock.json', 'yarn.lock', 'bun.lockb',
             'uv.lock', 'poetry.lock', 'Cargo.lock', 'Gemfile.lock', 'go.sum',
             'composer.lock'}
DEFAULT_PATTERNS = ['**/__snapshots__/**', '*.snap', '*.min.js', '*.min.css']
HEADING = re.compile(r'^ {0,3}(#{1,6})[ \t]+(.*?)(?:[ \t]+#+)?[ \t]*$')
SETEXT_UNDERLINE = re.compile(r'^ {0,3}(?:=+|-+)[ \t]*$')
FENCE = re.compile(r'^ {0,3}(`{3,}|~{3,})(.*)$')
PLACEHOLDER = re.compile(r'(?:todo|tbd|tba|n/?a|none|placeholder|reason|justification|'
                         r'(?:add|insert|provide|explain|describe)\s+(?:a |the |your )?'
                         r'(?:size )?(?:reason|justification|why(?: this PR cannot be split)?)(?: here)?)', re.I)


def git(*args, input=None, env=None):
    result = subprocess.run(['git', *args], capture_output=True, input=input,
                            env={**os.environ, 'GIT_NO_LAZY_FETCH': '1', **(env or {})})
    if result.returncode:
        raise ValueError(result.stderr.decode(errors='replace').strip() or 'git command failed')
    return result.stdout


def matches(path, patterns):
    return any(fnmatch.fnmatchcase(path, pattern) or
               (pattern.startswith('**/') and fnmatch.fnmatchcase(path, pattern[3:]))
               for pattern in patterns)


def pr_refs(number):
    try:
        result = subprocess.run(['gh', 'pr', 'view', str(number), '--json',
                                 'baseRefName,headRefName,headRefOid,body'], stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        raise ValueError('could not read PR metadata from gh') from None
    if result.returncode:
        raise ValueError('could not read PR metadata from gh')
    info = json.loads(result.stdout)
    head = info.get('headRefOid') if isinstance(info, dict) else None
    if not isinstance(head, str) or not re.fullmatch(r'[0-9a-f]{40}(?:[0-9a-f]{24})?', head):
        raise ValueError('gh did not return a valid PR head commit')
    return info, head


def comparison_refs(base, pr, config):
    head = 'HEAD'
    info = {}
    branch = git('rev-parse', '--abbrev-ref', 'HEAD').decode().strip()
    if pr:
        info, head = pr_refs(pr)
        branch = info['headRefName']
        base = base or 'origin/' + info['baseRefName']
    base = base or config.get('base') or git('symbolic-ref', 'refs/remotes/origin/HEAD').decode().strip()
    if base.startswith('-'):
        raise ValueError('base must be a ref')
    try:
        git('rev-parse', '--verify', head + '^{commit}')
    except ValueError:
        label = f'PR head commit {head}' if pr else head
        raise ValueError(f'{label} is not local; fetch it explicitly') from None
    try:
        git('rev-parse', '--verify', base + '^{commit}')
    except ValueError:
        raise ValueError(f'ref {base!r} is not resolvable locally; fetch it explicitly') from None
    # PR metadata determines exemptions even when --base overrides the diff.
    if pr:
        base_branch = info['baseRefName']
    else:
        base_branch = git('rev-parse', '--symbolic-full-name', base).decode().strip() or base
        base_branch = base_branch.removeprefix('refs/remotes/').removeprefix('refs/heads/').removeprefix('origin/')
    return base, head, branch, base_branch, info.get('body')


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


def generated_paths(files, source=None):
    if not files:
        return set()
    paths = b''.join(f['path'].encode(errors='surrogateescape') + b'\0' for f in files)
    options = ('-z', '--stdin', 'linguist-generated')
    if source is None:
        raw = git('check-attr', *options, input=paths)
    else:
        try:
            raw = git('check-attr', f'--source={source}', *options, input=paths, env={'LC_ALL': 'C'})
        except ValueError as error:
            if 'unknown option' not in str(error):
                raise
            # Older Git can read the same tree's attributes from a scratch index.
            with tempfile.TemporaryDirectory(prefix='agent-kit-pr-size-') as scratch:
                env = {'GIT_INDEX_FILE': str(Path(scratch) / 'index')}
                git('read-tree', source, env=env)
                raw = git('check-attr', '--cached', *options, input=paths, env=env)
    fields = raw.split(b'\0')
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


def has_size_justification(body):
    in_size = False
    fence = None
    paragraph = False
    has_reason = False
    body = re.sub(r'<!--.*?(?:-->|\Z)', '', body, flags=re.S)
    for line in body.splitlines():
        marker = FENCE.match(line)
        if fence:
            if marker and marker[1].startswith(fence) and not marker[2].strip():
                fence = None
            continue
        heading = HEADING.match(line)
        indented_code = not paragraph and line.startswith(('    ', '\t'))
        if (marker or heading or not line.strip() or indented_code
                or line.lstrip().startswith('>')):
            if has_reason:
                return True
            paragraph = False
            if marker:
                fence = marker[1]
            if heading:
                in_size = heading[1] == '##' and heading[2].strip().casefold() == 'size'
        elif in_size:
            if SETEXT_UNDERLINE.fullmatch(line):
                # All lines in a Setext heading belong to the next section.
                if paragraph:
                    in_size = False
                paragraph = has_reason = False
                continue
            paragraph = True
            reason = re.sub(r'^\s*[-+*]\s+\[[ xX]\]\s*', '', line)
            reason = reason.strip(' \t*-_+.!:`[]<>()')
            if (any(char.isalpha() for char in reason) and not PLACEHOLDER.fullmatch(reason)
                    and not re.match(r'^(?:todo|tbd|tba)\s*:', reason, re.I)):
                has_reason = True
    return has_reason


def report(base=None, pr=None):
    os.chdir(git('rev-parse', '--show-toplevel').decode().strip())
    data = project_context()['overlay']
    config = pr_size(data)
    base, head, branch, base_branch, body = comparison_refs(base, pr, config)
    changed, binary = diff_files(base, head)
    generated = generated_paths(changed, source=head if pr else None)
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
    justification = 'not_required'
    if status == 'split':
        if pr is None:
            justification = 'unknown'
        else:
            justification = 'present' if isinstance(body, str) and has_size_justification(body) else 'missing'
    separate = [file for file in files if matches(file['path'], config['separate'])]
    return {
        'status': status,
        'size_justification': justification,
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
    if result['size_justification'] == 'missing':
        print('Missing justification in the PR body under ## Size.')
    elif result['size_justification'] == 'unknown':
        print('PR body unknown. Use --pr N to check for a ## Size justification.')
    elif result['size_justification'] == 'present':
        print('Size justification present in the PR body.')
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
