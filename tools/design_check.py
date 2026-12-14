"""Run the pinned design detector over source paths in the review diff."""
import json
import os
from pathlib import Path
import subprocess
import sys

from tools.pr_size import DEFAULT_PATTERNS, git, matches

LAUNCHER = Path(__file__).resolve().parents[1]/'agent-kit'
# Built-in source formats from pinned Impeccable's detect file-system module.
WEB_SUFFIXES = ('.html', '.htm', '.css', '.scss', '.sass', '.less', '.vue', '.svelte', '.astro', '.blade.php')
SCRIPT_SUFFIXES = ('.jsx', '.tsx', '.js', '.ts', '.mjs', '.cjs')
SUFFIXES = WEB_SUFFIXES + SCRIPT_SUFFIXES
NATIVE_SUFFIXES = ('.swift', '.m', '.mm', '.storyboard', '.xib', '.kt', '.dart')
NATIVE_SURFACE_SUFFIXES = ('.h', '.java', '.kts', '.xml', '.png', '.jpg', '.jpeg', '.svg', '.webp')
ANDROID_RESOURCE_DIRS = {'anim', 'animator', 'color', 'drawable', 'font', 'interpolator',
                         'layout', 'menu', 'mipmap', 'navigation', 'raw', 'transition', 'values', 'xml'}
NATIVE_VARIANTS = tuple(f'.{platform}{suffix}' for platform in ('ios', 'android', 'native')
                        for suffix in SCRIPT_SUFFIXES)
WEB_VARIANTS = tuple('.web'+suffix for suffix in SCRIPT_SUFFIXES)
NATIVE_REQUIRED = 'not applicable (native: manual audit required)'
GENERATED_DIRS = {'node_modules', 'generated', 'dist', 'build', 'out', '.next', '.cache',
                  'coverage', '.impeccable', '.agent-kit'}
SEVERITIES = ('error', 'warning', 'advisory')


def native_asset_directory(parents):
    return (any(part.endswith('.xcassets') for part in parents)
            or any(container == 'res' and directory.split('-', 1)[0] in ANDROID_RESOURCE_DIRS
                   for container, directory in zip(parents, parents[1:])))


def review_paths(root, base, platform, surface_platforms):
    base_commit = git('-C', str(root), 'rev-parse', '--verify', '--end-of-options', base+'^{commit}').strip()
    merge_base = git('-C', str(root), 'merge-base', os.fsdecode(base_commit), 'HEAD').strip()
    # Diff against the checkout so this covers the committed range plus staged
    # and unstaged edits. With renames disabled, web scans use the destination
    # and native audits can also account for removed code.
    changed = git('-C', str(root), 'diff', '--name-status', '-z', '--no-renames',
                  '--diff-filter=ACDMT', os.fsdecode(merge_base), '--')
    fields = iter(changed.split(b'\0')[:-1])
    statuses = {name: status for status, name in zip(fields, fields, strict=True)}
    untracked = git('-C', str(root), 'ls-files', '--others', '--exclude-standard', '-z', '--')
    statuses.update(dict.fromkeys(filter(None, untracked.split(b'\0')), b'?'))
    paths, native_paths = [], []
    for field, status in sorted(statuses.items()):
        name = os.fsdecode(field)
        lower = name.lower()
        parents = Path(lower).parts[:-1]
        if (matches(lower, DEFAULT_PATTERNS)
                or GENERATED_DIRS.intersection(parents)
                or lower.endswith('.d.ts') or '.generated.' in Path(lower).name):
            continue
        path = Path(name)
        target = next((surface_platforms[str(part)] for part in (path, *path.parents)
                       if str(part) in surface_platforms), platform)
        if not lower.endswith(WEB_SUFFIXES + WEB_VARIANTS) and (
                lower.endswith(NATIVE_SUFFIXES + NATIVE_VARIANTS)
                or native_asset_directory(parents)
                or (target != 'web' and lower.endswith(SCRIPT_SUFFIXES + NATIVE_SURFACE_SUFFIXES))):
            native_paths.append(name)
            continue
        if status == b'D' or not lower.endswith(SUFFIXES):
            continue
        path = root/path
        if path.resolve() != path or not path.is_file():
            raise ValueError(f'not a regular review source file: {name!r}')
        paths.append(name)
    return paths, native_paths


def findings_report(payload, sarif):
    report = json.loads(payload)
    if sarif:
        if report['version'] != '2.1.0' or len(report['runs']) != 1:
            raise ValueError('unexpected SARIF document')
        run = report['runs'][0]
        if run['invocations'][0]['executionSuccessful'] is not True:
            raise ValueError('SARIF scan did not complete successfully')
        findings = run['results']
        key = 'level'
        levels = {'error': 'error', 'warning': 'warning', 'note': 'advisory'}
    else:
        findings = report
        key = 'severity'
        levels = {severity: severity for severity in SEVERITIES}
    if not isinstance(findings, list):
        raise ValueError('findings must be a list')
    counts = dict.fromkeys(SEVERITIES, 0)
    for finding in findings:
        counts[levels[finding[key]]] += 1
    return counts, findings


def check(root, base, *, sarif=False, platform='web', surface_platforms=None):
    paths, native_paths = review_paths(root, base, platform, surface_platforms or {})
    native_report = {}
    if native_paths:
        native_report = {'native_status': NATIVE_REQUIRED, 'native_paths': native_paths}
        print(f'Impeccable detector is {NATIVE_REQUIRED} for {len(native_paths)} native path(s).',
              file=sys.stderr)
    if not paths:
        if not native_paths:
            print('No supported source files changed in the review range.', file=sys.stderr)
        if sarif:
            print(json.dumps({'version': '2.1.0', 'runs': []}))
        else:
            print(json.dumps({'paths': [], 'findings': [], 'counts': dict.fromkeys(SEVERITIES, 0),
                              **native_report}))
        return 0
    format_flag = '--sarif' if sarif else '--json'
    result = subprocess.run([LAUNCHER, 'impeccable', 'detect', '--no-config', format_flag,
                             *(str(root/path) for path in paths)], cwd=root, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE)
    status = result.returncode
    if status not in (0, 2):
        print(f'Impeccable scan failed (exit {status}).', file=sys.stderr)
        return status if status > 0 else 128-status
    try:
        counts, findings = findings_report(result.stdout, sarif)
        if (status == 2) != bool(counts['error'] or counts['warning']):
            raise ValueError('exit status disagrees with findings')
    except (ValueError, KeyError, TypeError, IndexError):
        print('Impeccable returned no valid complete scan report. Check the managed installation and detector output.',
              file=sys.stderr)
        return status or 1
    if sarif:
        sys.stdout.write(result.stdout.decode('utf-8'))
    else:
        fields = ('file', 'line', 'antipattern', 'severity')
        summaries = [{field: finding[field] for field in fields if field in finding} for finding in findings]
        print(json.dumps({'paths': paths, 'counts': counts, 'findings': summaries, **native_report}, indent=2))
    print(f"Impeccable reported {counts['error']} errors, {counts['warning']} warnings, and "
          f"{counts['advisory']} advisories across {len(paths)} review paths.", file=sys.stderr)
    return 2 if counts['error'] else 0
