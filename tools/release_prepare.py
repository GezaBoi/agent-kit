"""Assemble and verify a local release candidate against live main."""
from collections import Counter
import json
import os
from pathlib import Path
import re
import shlex
import sys
import tempfile

from tools.release import (GATE_TIMEOUT_MINUTES, MAIN, UNRELEASED, ReleaseError,
                           acquire_live_main, ancestor, atomic, gate_timed_out, git, live_origin,
                           local_branch_tip, note_untracked_overlay, recovery_bytes,
                           prepare_receipt, ref, regular_blob, release_files, release_prior, tag_state, write_bytes)


def unreleased_entries(repo, commit):
    return set(unreleased_counts(repo, commit))


def changelog_sections(raw):
    heading = UNRELEASED.match(raw)
    if not heading:
        return b'', raw
    boundary = re.search(rb'(?m)^# ', raw[heading.end():])
    cutoff = heading.end() + boundary.start() if boundary else len(raw)
    return raw[:cutoff], raw[cutoff:]


def unreleased_counts(repo, commit):
    section, _ = changelog_sections(regular_blob(repo, commit, 'CHANGELOG.md'))
    return Counter(entry.strip() for entry in re.findall(rb'(?m)^[*+-][ \t]+([^\r\n]+)', section)
                   if entry.strip())


def entry_text(name, text):
    entry = text.strip()
    if not entry or not entry.isprintable():
        raise ReleaseError(f'branch {name!r} needs a nonempty one-line changelog entry')
    return entry


def uncredited_branches(attributed):
    claims = {}

    def claim(branch, seen):
        for entry in sorted(attributed[branch]):
            if entry in seen:
                continue
            seen.add(entry)
            if entry not in claims or claim(claims[entry], seen):
                claims[entry] = branch
                return True
        return False

    return [branch for branch in attributed if not claim(branch, set())]


def changelog_entries(repo, base, tag, tips, supplied):
    names = [name for name, _ in tips]
    entries = {}
    for spec in supplied:
        name = max((name for name in names if spec.startswith(name + '=')), key=len, default='')
        if not name or name in entries:
            raise ReleaseError('each --entry must name one of the approved branches once, as BRANCH=TEXT')
        entries[name] = entry_text(name, spec[len(name) + 1:])
    earlier = [base]
    attributed = {}
    base_entries = unreleased_entries(repo, base)
    for name, tip in tips:
        if any(ancestor(repo, tip, old) for old in earlier):
            raise ReleaseError(f'branch {name!r} is already included in the candidate')
        forks = {fork for old in earlier
                 for fork in git(repo, 'merge-base', '--all', old, tip, allowed=(0, 1)).stdout.split()}
        closest = git(repo, 'merge-base', '--independent', *(fork.decode() for fork in sorted(forks)))
        inherited = set().union(*(unreleased_entries(repo, fork.decode()) for fork in closest.stdout.split()))
        additions = unreleased_entries(repo, tip) - inherited - base_entries
        attributed[name] = additions
        earlier.append(tip)
    to_commit = {}
    claimed = {}

    def record_entry(name, entry):
        encoded = entry.encode()
        if encoded in claimed:
            raise ReleaseError(f'branches {claimed[encoded]!r} and {name!r} need distinct changelog entries')
        claimed[encoded] = name
        if encoded not in attributed[name]:
            if encoded in base_entries or any(encoded in notes for notes in attributed.values()):
                raise ReleaseError(f'branch {name!r} needs a new changelog entry unique to that branch')
            to_commit[name] = entry

    for name in names:
        if name in entries:
            record_entry(name, entries[name])
    proposed = {name: {entry.encode()} for name, entry in entries.items()}
    proposed.update((name, notes) for name, notes in attributed.items() if name not in entries)
    missing = [name for name in uncredited_branches(proposed) if name not in entries]
    if missing and not sys.stdin.isatty():
        command = ['agent-kit', 'release', 'prepare', tag]
        for name in names:
            command.extend(('--branch', name))
        for name, entry in entries.items():
            command.extend(('--entry', f'{name}={entry}'))
        for name in missing:
            command.extend(('--entry', f'{name}=CHANGELOG TEXT'))
        raise ReleaseError(f'missing changelog entry for {", ".join(missing)}; run {shlex.join(command)}')
    for name in missing:
        entries[name] = entry_text(name, input(f'Changelog entry for {name}: '))
        record_entry(name, entries[name])
    for name, entry in entries.items():
        attributed[name].add(entry.encode())
    return {name: to_commit[name] for name in names if name in to_commit}, attributed


def commit_entries(checkout, entries):
    path = checkout/'CHANGELOG.md'
    raw = path.read_bytes()
    heading = UNRELEASED.match(raw)
    newline = b'\r\n' if b'\r\n' in raw else b'\n'
    if heading is None:
        bom = b'\xef\xbb\xbf' if raw.startswith(b'\xef\xbb\xbf') else b''
        raw = bom + b'# Unreleased' + newline * 2 + raw[len(bom):]
        heading = UNRELEASED.match(raw)
    end = heading.end()
    bullets = newline.join(f'- {entry}'.encode() for entry in entries)
    write_bytes(path, raw[:end] + newline * 2 + bullets + raw[end:], mode=0o644)
    git(checkout, 'add', '--', 'CHANGELOG.md')
    git(checkout, '-c', 'core.hooksPath=/dev/null', 'commit', '-m', 'Document release candidate changes')


def check_entries(combined, attributed):
    for branch, notes in attributed.items():
        if not notes or notes.difference(combined):
            raise ReleaseError(f'the final candidate lost the changelog entry for branch {branch!r}')
        if isinstance(combined, Counter) and any(combined[note] != 1 for note in notes):
            raise ReleaseError(f'the final candidate duplicated a changelog entry for branch {branch!r}')
    if missing := uncredited_branches(attributed):
        raise ReleaseError(f'the final candidate needs a distinct changelog entry for {", ".join(missing)}')


def check_merge(checkout, branch, tip):
    head = ref(checkout, 'HEAD')
    if (not ancestor(checkout, tip, head) or ref(checkout, 'MERGE_HEAD')
            or git(checkout, 'status', '--porcelain=v1', '-z').stdout):
        raise ReleaseError(f'merge of branch {branch!r} did not leave a clean committed candidate at {checkout}')


def merge_branch(checkout, integration, name, tip):
    merge = git(checkout, '-c', 'core.hooksPath=/dev/null', '-c', 'rerere.enabled=false',
                '-c', f'branch.{integration}.mergeOptions=',
                'merge', '--ff', '--no-commit', '--no-edit', '--no-autostash', '--no-overwrite-ignore', tip,
                allowed=(0, 1, 2, 128))
    if merge.returncode:
        conflicts = git(checkout, 'diff', '--name-only', '--diff-filter=U', '-z').stdout
        if (merge.returncode == 1 and conflicts == b'CHANGELOG.md\0'
                and ref(checkout, 'MERGE_HEAD') == tip and union_changelog(checkout)):
            git(checkout, 'add', '--', 'CHANGELOG.md')
        elif conflicts:
            paths = [repr(os.fsdecode(path)) for path in conflicts.split(b'\0') if path]
            raise ReleaseError(f'merge conflict in branch {name!r} at {checkout}: {", ".join(paths)}')
        else:
            raise ReleaseError(f'could not merge branch {name!r} at {checkout} (Git exit {merge.returncode})')
    if ref(checkout, 'MERGE_HEAD'):
        git(checkout, '-c', 'core.hooksPath=/dev/null', 'commit', '--no-edit')
    check_merge(checkout, name, tip)


def union_changelog(checkout):
    stages = {}
    for line in git(checkout, 'ls-files', '-u', '--', 'CHANGELOG.md').stdout.splitlines():
        mode, blob, stage = line.split(b'\t', 1)[0].split()
        if mode != b'100644':
            return False
        stages[stage] = git(checkout, 'cat-file', 'blob', blob.decode()).stdout
    if not {b'2', b'3'} <= stages.keys():
        return False
    sections = [changelog_sections(stages.get(stage, b'')) for stage in (b'2', b'1', b'3')]
    with tempfile.TemporaryDirectory(prefix='changelog-', dir=checkout.parent) as temp:
        paths = [Path(temp)/name for name in ('ours', 'base', 'theirs')]
        contents = []
        for options, parts in zip((('--union',), ()), zip(*sections)):
            for path, part in zip(paths, parts):
                path.write_bytes(part)
            merged = git(checkout, 'merge-file', *options, '--stdout', *map(str, paths), allowed=range(128))
            if merged.returncode:
                return False
            contents.append(merged.stdout)
    write_bytes(checkout/'CHANGELOG.md', b''.join(contents), mode=0o644)
    return True


def prepare_release(repo, common, tag, branch_names, supplied_entries, controller):
    if 'HEAVY_JOB_CLASS' in os.environ:
        raise ReleaseError('release prepare needs its own scheduler admission; run it outside the heavy job')
    if git(repo, 'rev-parse', '--is-shallow-repository').stdout.strip() != b'false':
        raise ReleaseError('release prepare requires a complete Git history')
    if recovery_bytes(common/f'agent-kit-release-{tag}.json') is not None:
        raise ReleaseError(f'a release recovery record already exists for {tag}; resume or abort that attempt')
    origin, refs = live_origin(repo)
    if any(tag_state(repo, tag, refs)):
        raise ReleaseError('target tag already exists')
    base = refs[MAIN]
    acquire_live_main(repo, base)
    branch = f'integrate-{tag[1:]}'
    if local_branch_tip(repo, branch):
        raise ReleaseError(f'integration branch {branch!r} already exists')
    if len(set(branch_names)) != len(branch_names):
        raise ReleaseError('each approved branch may appear only once')
    tips = [(name, local_branch_tip(repo, name)) for name in branch_names]
    _, last_release = release_prior(repo, tag, base, refs)
    for name, tip in tips:
        if not tip or not git(repo, 'merge-base', base, tip, allowed=(0, 1)).stdout:
            raise ReleaseError(f'branch {name!r} is missing or has no common history with live main')
        if last_release and not ancestor(repo, last_release, tip):
            raise ReleaseError(f'branch {name!r} predates the last release; merge origin/main into {name} first')
    entries, attributed = changelog_entries(repo, base, tag, tips, supplied_entries)
    note_untracked_overlay(repo)
    checkout = Path(tempfile.mkdtemp(prefix='agent-kit-prepare-')).resolve()/'candidate'
    git(repo, '-c', 'core.hooksPath=/dev/null', 'worktree', 'add', '--detach', str(checkout), base)
    print(f'Preparing {branch} from live origin/main {base}\nWorktree {checkout}', flush=True)
    for name, tip in tips:
        print(f'Merge {name} at {tip}', flush=True)
        merge_branch(checkout, branch, name, tip)
    existing = unreleased_entries(checkout, ref(checkout, 'HEAD'))
    for name, entry in entries.items():
        if entry.encode() in existing:
            raise ReleaseError(f'branch {name!r} needs a new changelog entry unique to that branch')
    if entries:
        commit_entries(checkout, entries.values())
    candidate = ref(checkout, 'HEAD')
    check_merge(checkout, branch, candidate)
    for name, tip in tips:
        if not ancestor(checkout, tip, candidate):
            raise ReleaseError(f'approved branch {name!r} is missing from the final candidate')
    check_entries(unreleased_counts(checkout, candidate), attributed)
    release_files(checkout, tag, candidate)
    release_prior(checkout, tag, candidate, refs)
    print(f'Run the complete candidate gate for {candidate}', flush=True)
    if gate_timed_out(repo, {'tag': tag, 'candidate': candidate}, complete=True, controller=controller):
        raise ReleaseError(f'full unittest gate timed out after {GATE_TIMEOUT_MINUTES} min; no test result')
    if ref(checkout, 'HEAD') != candidate:
        raise ReleaseError('integration checkout changed during verification')
    check_merge(checkout, branch, candidate)
    current_origin, current_refs = live_origin(repo)
    if current_origin != origin or current_refs[MAIN] != base or any(tag_state(repo, tag, current_refs)):
        raise ReleaseError('live origin/main or the target tag changed during verification; prepare again')
    release_prior(checkout, tag, candidate, current_refs)
    receipt = {'tag': tag, 'base': base, 'candidate': candidate, 'controller': controller}
    atomic(prepare_receipt(common, tag), json.dumps(receipt, indent=2) + '\n')
    git(repo, 'update-ref', '--no-deref', f'refs/heads/{branch}', candidate, '0' * len(candidate))
    print(f'{branch} at {candidate}: complete candidate gate passed')
