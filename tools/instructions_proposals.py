"""Capture, review, and apply local instruction proposals."""
import argparse
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass
from difflib import unified_diff
import hashlib
import errno
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import posixpath
import re
import secrets
import shlex
import stat
import subprocess
import sys
import tomllib
import unicodedata
from urllib.parse import unquote

from generate import BEGIN, END, GUIDE, GUIDE_HEADER, section
from tools import instructions_check as checks
from tools import instructions_relocation as relocation
from . import board, board_question_check, board_store as store
from .instructions_layout import (
    CONFIG_NAME as CONFIG,
    Settings,
    finite_json_number,
    git_output,
    is_adapter,
    relocated_ceilings,
    validate_decision_records,
    validate_settings,
)

SOURCES = ('board', 'friction', 'correction', 'migration')
QUEUE = store.INSTRUCTION_PROPOSALS
ACTIVE = ('asked', 'applying')
OWNER_PROVENANCE = 'PROJECT OWNER'
MAX_PLAN = 1024 * 1024
MAX_EDITS = 64
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
READ_FLAGS = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW


@dataclass(frozen=True)
class Edit:
    path: str
    before: str | None
    after: str | None


class StaleProposal(ValueError):
    """The worktree no longer has the reviewed preimage."""


def digest(data):
    return hashlib.sha256(data).hexdigest()


def json_bytes(data):
    return json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode('utf-8')


def text_hash(value):
    return None if value is None else digest(value.encode('utf-8'))


def path_parts(path):
    if (not isinstance(path, str) or not path or PureWindowsPath(path).drive or '\\' in path
            or any(ord(char) < 32 or ord(char) == 127 for char in path)):
        raise ValueError('expected a safe relative path')
    parts = path.split('/')
    if any(part in ('', '.', '..') for part in parts):
        raise ValueError(f'expected a safe relative path: {path}')
    return parts


def path_key(path):
    return unicodedata.normalize('NFC', path).casefold()


def kit_owned(path):
    parts = [path_key(part) for part in path_parts(path)]
    return (any(part in ('.git', '.agent-kit', GUIDE, 'agent-kit.toml',
                         'agents.override.md', 'claude.local.md') for part in parts)
            or (CONFIG in parts and path != CONFIG)
            or any(part.startswith('agent-kit-') for part in parts))


@contextmanager
def target_parent(root, path, *, create=False):
    """Open directories by descriptor so symlinks are rejected at every step."""
    *parents, name = path_parts(path)
    fd = os.open(root, DIR_FLAGS)
    try:
        for part in parents:
            try:
                child = os.open(part, DIR_FLAGS, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    yield None, name
                    return
                with suppress(FileExistsError):
                    os.mkdir(part, dir_fd=fd)
                os.fsync(fd)
                child = os.open(part, DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
            try:
                os.stat('.git', dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                raise ValueError(f'path crosses a nested repository: {path}')
        yield fd, name
    finally:
        os.close(fd)


def read_at(parent, name):
    if parent is None:
        return None, None
    try:
        fd = os.open(name, READ_FLAGS, dir_fd=parent)
    except FileNotFoundError:
        return None, None
    with os.fdopen(fd, 'rb') as stream:
        mode = os.fstat(stream.fileno()).st_mode
        if not stat.S_ISREG(mode):
            raise ValueError(f'expected a regular file: {name}')
        data = stream.read(MAX_PLAN + 1)
    if len(data) > MAX_PLAN:
        raise ValueError(f'file exceeds the proposal limit: {name}')
    return data.decode('utf-8'), stat.S_IMODE(mode)


def read_text(root, path):
    with target_parent(root, path) as (parent, name):
        return read_at(parent, name)[0]


def managed_block(text):
    text = text or ''
    if BEGIN not in text and END not in text:
        return None
    if text.count(BEGIN) != 1 or text.count(END) != 1 or text.index(BEGIN) > text.index(END):
        raise ValueError('malformed agent-kit managed block')
    return text[text.index(BEGIN):text.index(END) + len(END)]


def validate_managed(edit, source):
    before, after = managed_block(edit.before), managed_block(edit.after)
    if (any((text or '').startswith(GUIDE_HEADER.rstrip()) for text in (edit.before, edit.after))
            or (before != after and not (
                before is None and source == 'migration'
                and PurePosixPath(edit.path).name == 'CLAUDE.md'
                and edit.after == section('', '@AGENTS.md')))):
        raise ValueError(f'cannot edit agent-kit managed content: {edit.path}')


def layout(root, text):
    data = tomllib.loads(text or '')
    unknown = data.keys() - Settings.__dataclass_fields__.keys()
    if unknown:
        raise ValueError(f'unknown instruction layout settings: {", ".join(sorted(unknown))}')
    settings = validate_settings(root, Settings(**data))
    paths = (settings.rules_path, settings.decisions_path, settings.archive_path)
    for path in paths:
        path_parts(path)
        if kit_owned(path) or path == CONFIG:
            raise ValueError(f'invalid instruction layout path: {path}')
    return paths


def ancestor_conflict(paths):
    parts = sorted(tuple(path_key(part) for part in path_parts(path)) for path in paths)
    return any(right[:len(left)] == left for left, right in zip(parts, parts[1:]))


def decode_edits(rows):
    if not isinstance(rows, (list, tuple)) or not 1 <= len(rows) <= MAX_EDITS:
        raise ValueError(f'provide one to {MAX_EDITS} exact file edits')
    edits = []
    for row in rows:
        if not isinstance(row, dict) or set(row) != {'path', 'before', 'after'}:
            raise ValueError('each edit requires path, before, and after')
        edit = Edit(**row)
        path_parts(edit.path)
        if (edit.before == edit.after or any(
                value is not None and (not isinstance(value, str) or '\0' in value)
                for value in (edit.before, edit.after))):
            raise ValueError(f'edit must change exact UTF-8 text: {edit.path}')
        edits.append(edit)
    if ancestor_conflict([edit.path for edit in edits]):
        raise ValueError('file edits contain duplicate or overlapping paths')
    if len(json_bytes(rows)) > MAX_PLAN:
        raise ValueError('exact edit batch exceeds the proposal limit')
    return edits


def decision_records(text):
    records = (json.loads(text, parse_float=finite_json_number, parse_constant=finite_json_number)
               if text is not None else [])
    return validate_decision_records(records)


def validate_decisions(edit, docs):
    before, after = decision_records(edit.before), decision_records(edit.after)
    if json_bytes(after[:len(before)]) != json_bytes(before) or len(after) <= len(before):
        raise ValueError('proposal must append to the decision register')
    for row in after[len(before):]:
        if not any(has_decision_link(doc, edit.path, row['id']) for doc in docs):
            raise ValueError(f'add a one-line link to the decision register for {row["id"]}')


def has_decision_link(doc, register_path, identifier):
    if doc.after is None:
        return False
    old_lines = (doc.before or '').splitlines()
    for line in doc.after.splitlines():
        if line in old_lines:
            continue
        for label, target in re.findall(r'\[([^\]]+)\]\(([^)]+)\)', line):
            target_path, _, fragment = target.strip('<>').partition('#')
            target_path = unquote(target_path)
            parent = posixpath.dirname(doc.path)
            if (posixpath.normpath(posixpath.join(parent, target_path)) == register_path
                    and (identifier == fragment or identifier in label.split())):
                return True
    return False


def validate_edits(edits, source, paths, checker, file_moves=None, guide_anchors=None, directory_moves=None):
    rules, decisions, archive = map(PurePosixPath, paths)
    file_moves = file_moves or {}
    docs = []
    register_edit = None
    for edit in edits:
        path = PurePosixPath(edit.path)
        if kit_owned(edit.path):
            raise ValueError(f'kit-owned path: {edit.path}')
        validate_managed(edit, source)
        if edit.path == CONFIG and source == 'migration' and edit.after is not None:
            if edit.before is not None:
                before, after = (asdict(Settings(**tomllib.loads(text))) for text in (edit.before, edit.after))
                before.pop('rules_path')
                after.pop('rules_path')
                before['legacy_ceiling_bytes'] = relocated_ceilings(before['legacy_ceiling_bytes'], file_moves)
                if before != after:
                    raise ValueError('migration can only change rules_path and move exact legacy ceiling entries')
            continue
        if edit.path in file_moves:
            continue
        if path == decisions:
            register_edit = edit
        elif path.suffix.casefold() == '.md' and path.is_relative_to(archive) and edit.before is None:
            continue
        elif path.name in ('AGENTS.md', 'CLAUDE.md') or (path.suffix.casefold() == '.md' and path.is_relative_to(rules)):
            docs.append(edit)
        elif edit.path != checker:
            if not ((file_moves or guide_anchors) and edit.before is not None
                    and edit.after == relocation.rewrite_links(edit.before, edit.path, edit.path,
                                                               file_moves, guide_anchors=guide_anchors,
                                                               directory_moves=directory_moves)):
                raise ValueError(f'path is outside the instruction proposal layout: {edit.path}')
    if checker is not None:
        path = PurePosixPath(checker)
        script = path.parts[0] in ('tools', 'scripts') and path.suffix in ('.py', '.sh', '.js', '.ts')
        workflow = path.parent == PurePosixPath('.github/workflows') and path.suffix in ('.yaml', '.yml')
        if not (script or workflow) or not any(edit.path == checker and edit.after is not None for edit in edits):
            raise ValueError('checker placement requires an edit to a script or workflow file')
    if register_edit:
        validate_decisions(register_edit, docs)


def validate_file_moves(file_moves, old_rules_path, source, rules_path, edits, guide_anchors, directory_moves):
    if not file_moves:
        return
    if source != 'migration' or not isinstance(file_moves, dict) or not old_rules_path:
        raise ValueError('file moves require an instruction migration')
    path_parts(old_rules_path)
    if kit_owned(old_rules_path):
        raise ValueError('cannot move kit-owned files')
    by_path = {edit.path: edit for edit in edits}
    used = set()
    for old, new in file_moves.items():
        path_parts(old)
        path_parts(new)
        original, revised = by_path.get(old), by_path.get(new)
        if (old in used or new in used or old == new
                or not PurePosixPath(old).is_relative_to(old_rules_path)
                or not PurePosixPath(new).is_relative_to(rules_path)
                or PurePosixPath(old).suffix.casefold() != '.md'
                or PurePosixPath(new).suffix.casefold() != '.md'
                or not original or original.before is None or original.after is not None
                or not revised or revised.before is not None or revised.after is None):
            raise ValueError(f'expected paired source removal and destination addition for {old} → {new}')
        if revised.after != relocation.rewrite_links(original.before, old, new, file_moves,
                                                     guide_anchors=guide_anchors, directory_moves=directory_moves):
            raise ValueError(f'only link rewrites may accompany a rule sheet move: {old}')
        used.update((old, new))


def validate_guide_anchors(guide_anchors, source, edits):
    if not guide_anchors:
        return
    guides = {edit.path: edit for edit in edits if edit.path in ('AGENTS.md', 'CLAUDE.md')}
    after = guides.get('AGENTS.md')
    if source != 'migration' or not after or not after.after:
        raise ValueError('guide anchor rewrites require a migration of the shared guide')
    after_anchors = checks.anchors(after.after)
    for guide, aliases in guide_anchors.items():
        before = guides.get(guide)
        if (not before or not before.before or guide == 'CLAUDE.md' and not is_adapter(before.after or '')
                or not aliases.keys() <= checks.anchors(before.before)
                or not set(aliases.values()) <= after_anchors):
            raise ValueError(f'guide anchor rewrites require matching anchors for {guide}')


def project_text(text):
    if not text:
        return ''
    block = managed_block(text)
    if block is None:
        return text
    # Keep a separator so an excerpt cannot span the removed managed block.
    return text.replace(block, '\0')


def archive_edits(edits, archive, directory, source, source_ref):
    if not isinstance(archive, (list, tuple)) or len(archive) > MAX_EDITS:
        raise ValueError('archive requires a list of removed excerpts')
    by_path = {edit.path: edit for edit in edits}
    day = store.now().date().isoformat()
    result = []
    for row in archive:
        if not isinstance(row, dict) or set(row) != {'path', 'text'} or not isinstance(row['path'], str):
            raise ValueError('each archive excerpt requires path and text')
        edit, excerpt = by_path.get(row['path']), row['text']
        if (edit is None or not edit.before or not isinstance(excerpt, str) or not excerpt.strip()
                or '\0' in excerpt
                or project_text(edit.before).count(excerpt) <= project_text(edit.after).count(excerpt)):
            raise ValueError('archive excerpt must be removed project-owned text from the same batch')
        identifier = digest(json_bytes([source, source_ref, edit.path, excerpt]))[:12]
        body = (f'# Archived instruction {identifier}\n\n'
                f'- Date: {day}\n- Source: {source} {source_ref}\n- Original path: {edit.path}\n\n'
                f'{excerpt}')
        result.append(Edit(f'{directory}/{day}-{identifier}.md', None, body))
    return result


def patch_lines(text):
    *lines, final = (text or '').split('\n')
    return [line + '\n' for line in lines] + ([final] if final else [])


def render_diff(edits, file_moves=None):
    """Render a review patch while preserving line terminators and file existence."""
    output = []
    file_moves = file_moves or {}
    by_path = {edit.path: edit for edit in edits}
    destinations = set(file_moves.values())
    for edit in edits:
        if edit.path in destinations:
            continue
        after = edit.after
        old_name = '/dev/null' if edit.before is None else f'a/{edit.path}'
        new_name = '/dev/null' if after is None else f'b/{edit.path}'
        if new := file_moves.get(edit.path):
            new_name = f'b/{new}'
            output.append(f'diff --git {old_name} {new_name}\nrename from {edit.path}\nrename to {new}\n')
            after = by_path[new].after
        lines = list(unified_diff(patch_lines(edit.before), patch_lines(after), old_name, new_name))
        if not lines and edit.path not in file_moves:
            lines = [f'--- {old_name}\n', f'+++ {new_name}\n']
        for line in lines:
            output.append(line if line.endswith('\n') else line + '\n\\ No newline at end of file\n')
    return ''.join(output)


def branch_at(root):
    branch = store.git(root, 'symbolic-ref', '-q', 'HEAD')
    head = store.git(root, 'rev-parse', '--verify', 'HEAD') if not branch else None
    if not branch and not head:
        raise ValueError('cannot identify the proposal branch')
    return branch or f'detached:{head}'


def directory_identity(path):
    info = path.stat(follow_symlinks=False)
    birthtime = getattr(info, 'st_birthtime_ns', getattr(info, 'st_birthtime', None))
    return [info.st_dev, info.st_ino, birthtime]


def checkout_identity(root):
    git_dir = git_output(root, 'rev-parse', '--absolute-git-dir').removesuffix(b'\n')
    metadata = Path(os.fsdecode(git_dir)).resolve(strict=True)
    return {'git_dir': str(metadata), 'filesystem': directory_identity(metadata)}


def scope_for(root, repo):
    try:
        identity = checkout_identity(root)
    except (OSError, subprocess.CalledProcessError) as exc:
        raise ValueError('cannot identify the proposal checkout') from exc
    return {'repository_key': repo['repository_key'], 'worktree': str(root), 'branch': branch_at(root),
            'checkout_identity': identity}


def same_checkout(filesystem, original):
    if isinstance(original, list):
        # Earlier queue records stored only the device and inode.
        return filesystem[:2] == original
    return filesystem == original['filesystem']


def matches_scope(recorded, current):
    if recorded == current:
        return True
    identity = recorded['checkout_identity']
    return (isinstance(identity, list)
            and recorded == (current | {'checkout_identity': identity})
            and same_checkout(current['checkout_identity']['filesystem'], identity))


def require_scope(proposal, scope):
    if not matches_scope(proposal['scope'], scope):
        raise ValueError('proposal is bound to another checkout or branch')


def question_id(batch_digest, previous=None):
    issued = digest(json_bytes([batch_digest, previous])) if previous else batch_digest
    return 'q-ins-' + issued[:16]


def lookup(data, identifier):
    if identifier not in data.get(QUEUE, {}):
        raise ValueError(f'unknown instruction proposal: {identifier}')
    proposal = data[QUEUE][identifier]
    payload = proposal.get('payload') if isinstance(proposal, dict) else None
    if not isinstance(payload, dict):
        raise ValueError('invalid instruction proposal payload')
    expected = digest(json_bytes(payload))
    if (proposal.get('digest') != expected or identifier != question_id(expected, proposal.get('reissued_from'))
            or proposal.get('id') != identifier):
        raise ValueError('instruction proposal digest does not match the stored batch')
    return proposal


def exact_edits(payload):
    rows = []
    for stored in payload['edits']:
        row = {key: stored[key] for key in ('path', 'before', 'after')}
        if any(stored[key+'_hash'] != text_hash(row[key]) for key in ('before', 'after')):
            raise ValueError('instruction proposal file digest does not match the stored snapshot')
        rows.append(row)
    return decode_edits(rows)


def snapshot_hash(root, path):
    try:
        return text_hash(read_text(root, path))
    except (ValueError, OSError) as exc:
        raise StaleProposal(f'{path} cannot be read safely: {exc}') from exc


def revalidate_relocation(root, payload, edits):
    moves = payload['file_moves']
    if not payload.get('relocation_inventory'):
        raise StaleProposal('the proposal has no reviewed inbound path inventory')
    try:
        relocation.verify_move_destinations(root, moves)
        inventory, residual = relocation.audit_relocation(root, edits, moves, payload['emptied_directories'])
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        raise StaleProposal(str(exc)) from exc
    if residual:
        raise StaleProposal('\n'.join(residual))
    if inventory != payload['relocation_inventory']:
        raise StaleProposal('inbound paths changed since preview')


def preflight(root, payload, edits, *, recovering=False):
    config_hash = snapshot_hash(root, CONFIG)
    config_edit = next((edit for edit in edits if edit.path == CONFIG), None)
    if (config_hash != payload['config_hash']
            and not (recovering and config_edit and config_hash == text_hash(config_edit.after))):
        raise StaleProposal(f'{CONFIG} changed since capture')
    try:
        index = git_output(root, 'ls-files', '--stage', '-z')
    except subprocess.CalledProcessError as exc:
        raise ValueError('cannot verify tracked repository boundaries') from exc
    gitlinks = [path_key(os.fsdecode(record.partition(b'\t')[2]))
                for record in index.split(b'\0') if record.startswith(b'160000 ')]
    moves = payload.get('file_moves', {})
    emptied = payload.get('emptied_directories', [])
    if emptied and not set(emptied) <= set(relocation.emptied_directories(
        root, moves, payload['old_rules_path'], recovering=recovering
    )):
        raise StaleProposal('the directories emptied by relocation changed since capture')
    originals = {edit.path: text_hash(edit.before) for edit in edits if edit.path in moves}
    intermediate = {new: originals[old] for old, new in moves.items()}
    for edit in edits:
        key = path_key(edit.path)
        if any(key == link or key.startswith(link + '/') for link in gitlinks):
            raise ValueError(f'path crosses a Git submodule: {edit.path}')
        current = snapshot_hash(root, edit.path)
        if current == text_hash(edit.before) or (recovering and (
            current == text_hash(edit.after) or (edit.path in intermediate and current == intermediate[edit.path])
        )):
            continue
        raise StaleProposal(f'{edit.path} changed since capture')
    if moves:
        revalidate_relocation(root, payload, edits)


def summary(proposal):
    payload = proposal['payload']
    return ({key: proposal[key] for key in ('id', 'digest', 'status', 'captured_at')}
            | {key: payload[key] for key in ('scope', 'deliverable', 'source', 'source_ref')}
            | {'files': [edit['path'] for edit in payload['edits']]}
            | {key: proposal[key] for key in ('reissued_from', 'abandonment') if key in proposal})


def submit(root, *, deliverable, source, source_ref, edits, by=None, archive=(), checker=None, reissue=False,
           file_moves=None, old_rules_path=None, guide_anchors=None, emptied_directories=(),
           relocation_inventory=None, migration_notes=()):
    """Store a complete, worktree-bound edit batch without asking or applying it."""
    if (source not in SOURCES or not isinstance(source_ref, str) or not source_ref.strip()
            or len(source_ref) > 512 or any(ord(char) < 32 or ord(char) == 127 for char in source_ref)):
        raise ValueError('provide a recognized source and a single-line source reference')
    if not isinstance(deliverable, str) or not store.SLUG.fullmatch(deliverable):
        raise ValueError('provide a named board deliverable')
    if checker is not None:
        path_parts(checker)
    if by is not None and not board.agent_id(by):
        raise ValueError('invalid proposal author agent ID')
    root, common, repo = store.context(Path(root))
    with store.transaction(store.board_directory(), repo, root, common, preserve_repository=True) as data:
        board.locate(data['items'], deliverable)
        config = read_text(root, CONFIG)
        edits = decode_edits([asdict(edit) for edit in edits])
        config_edit = next((edit for edit in edits if edit.path == CONFIG), None)
        proposed_config = config_edit.after if source == 'migration' and config_edit else config
        if proposed_config is None:
            raise ValueError(f'{CONFIG} is missing; opt in or submit a migration that creates it')
        paths = layout(root, proposed_config)
        edits += archive_edits(edits, archive, paths[2], source, source_ref)
        edits = decode_edits([asdict(edit) for edit in edits])
        file_moves = file_moves or {}
        validate_guide_anchors(guide_anchors, source, edits)
        directory_moves = relocation.directory_targets(emptied_directories, file_moves, old_rules_path, paths[0])
        validate_file_moves(file_moves, old_rules_path, source, paths[0], edits, guide_anchors, directory_moves)
        if relocation.emptied_directories(root, file_moves, old_rules_path) != list(emptied_directories):
            raise StaleProposal('the directories emptied by relocation changed since preview')
        validate_edits(edits, source, paths, checker, file_moves, guide_anchors, directory_moves)
        payload = {'scope': scope_for(root, repo), 'deliverable': deliverable, 'source': source,
                   'source_ref': source_ref, 'config_hash': text_hash(config), 'checker': checker,
                   'edits': [asdict(edit) | {'before_hash': text_hash(edit.before),
                                            'after_hash': text_hash(edit.after)} for edit in edits]}
        if file_moves:
            payload.update(file_moves=file_moves, old_rules_path=old_rules_path,
                           emptied_directories=list(emptied_directories), relocation_inventory=relocation_inventory)
        if guide_anchors:
            payload['guide_anchors'] = guide_anchors
        if migration_notes:
            payload['migration_notes'] = list(migration_notes)
        preflight(root, payload, edits)
        batch_digest = digest(json_bytes(payload))
        identifier = question_id(batch_digest)
        queue = data.setdefault(QUEUE, {})
        previous = None
        while identifier in queue:
            old = lookup(data, identifier)
            if old['digest'] != batch_digest or old.get('reissued_from') != previous:
                raise ValueError('instruction proposal ID collision')
            next_id = question_id(batch_digest, identifier)
            if next_id not in queue and (not reissue or old['status'] not in ('discarded', 'invalidated')):
                return summary(old)
            previous, identifier = identifier, next_id
        queue[identifier] = {'id': identifier, 'digest': batch_digest, 'status': 'pending',
                             'captured_at': store.iso(store.now()), 'captured_by': by, 'payload': payload}
        if previous is not None:
            queue[identifier]['reissued_from'] = previous
        return summary(queue[identifier])


def review(proposal, edits):
    payload = proposal['payload']
    root_arg = shlex.quote(payload['scope']['worktree'])
    question = (f'Apply instruction proposal {proposal["id"]} for {payload["deliverable"]}?\n\n'
                f'Source: {payload["source"]} {payload["source_ref"]}\n'
                f'SHA-256: {proposal["digest"]}\n'
                f'Exact diff: agent-kit instructions proposal-show {proposal["id"]} --root {root_arg}\n'
                'Recommendation: Yes.')
    if 'issued_owner' in proposal:
        owner = json.dumps(proposal['issued_owner'], ensure_ascii=False) if proposal['issued_owner'] else 'unconfigured'
        question += f'\nConfigured owner at issuance: {owner}.'
    if payload.get('migration_notes'):
        question += '\n\n' + '\n'.join(payload['migration_notes'])
    patch = render_diff(edits, payload.get('file_moves'))
    if patch and len(patch) <= 2000:
        question += '\n\n' + patch
    return question


def board_question(data, proposal, edits):
    item = board.locate(data['items'], proposal['payload']['deliverable'])
    found = [question for question in item['questions'] if question['id'] == proposal['id']]
    if len(found) != 1:
        raise ValueError('cannot find the reviewed board question')
    question = found[0]
    shape = {'text': review(proposal, edits), 'choices': ['Yes', 'No'], 'free_text_allowed': False,
             'asked_by': proposal['asked_by'], 'asked_at': proposal['asked_at']}
    if any(question.get(key) != value for key, value in shape.items()):
        raise ValueError('board question does not match the reviewed proposal')
    return item, question


def configured_owner(root, common):
    return (store.overlay_owner_name(store.project_overlay(identity=(root, common)))
            or store.configured_owner_name())


def owner_choice(question, proposal, current_owner):
    answer = question.get('answer')
    if (not isinstance(answer, dict) or answer.get('other') is True or answer.get('text') not in ('Yes', 'No')
            or not isinstance(answer.get('at'), str) or answer['at'] < question['asked_at']):
        return None
    recorded_by = answer.get('by')
    if recorded_by == OWNER_PROVENANCE or (current_owner and recorded_by == current_owner == proposal.get('issued_owner')):
        return answer['text']
    return None


def activity(data, item, stamp, by, note):
    agent = by or board.agent_id(os.environ.get('PASEO_AGENT_ID', '')) or 'agent-kit'
    identity = store.local_agent(agent, store.origin_host(store.board_directory()))
    event = {'at': stamp, 'agent': by, 'text': note, 'actor_identity': identity}
    item['activity'] = [event, *item['activity'][:9]]
    item['updated_at'] = stamp
    if goal := data['goals'].get(store.goal_id(item)):
        goal['updated_at'] = stamp


def finish(data, proposal, item, question, status, *, note_suffix=None, actor=None):
    stamp = store.iso(store.now())
    note = f'Instruction proposal {proposal["id"]} {status}'
    if note_suffix:
        note += ' ' + note_suffix
    if question is not None and question.get('resolution') is None:
        question['resolution'] = {'note': note, 'at': stamp}
    proposal['status'] = status
    activity(data, item, stamp, actor, note)


def proposal_next(root, *, by=None):
    root, common, repo = store.context(Path(root))
    result = None
    pending_checks = False
    pending_reminders = False
    with store.transaction(store.board_directory(), repo, root, common, preserve_repository=True) as data:
        queue = data.get(QUEUE, {})
        scope = scope_for(root, repo)
        for identifier, proposal in queue.items():
            if proposal['status'] not in ACTIVE:
                continue
            checked = lookup(data, identifier)
            item, question = board_question(data, checked, exact_edits(checked['payload']))
            review_root = Path(checked['payload']['scope']['worktree'])
            if checked['status'] == 'asked' and owner_choice(question, checked, configured_owner(review_root, common)) == 'No':
                finish(data, checked, item, question, 'declined')
            else:
                raise ValueError(f'active instruction proposal: {identifier}')
        for identifier, proposal in queue.items():
            if proposal['status'] != 'pending' or not matches_scope(proposal['payload']['scope'], scope):
                continue
            checked = lookup(data, identifier)
            payload = checked['payload']
            edits = exact_edits(payload)
            try:
                preflight(root, payload, edits)
            except StaleProposal:
                continue
            item = board.locate(data['items'], payload['deliverable'])
            timestamp = store.now()
            stamp = store.iso(timestamp)
            checked['issued_owner'] = configured_owner(root, common)
            args = argparse.Namespace(verb='ask', deliverable=payload['deliverable'], by=by, id=identifier,
                                      text=review(checked, edits), choice=['Yes', 'No'], free_text=False,
                                      schedule={}, follow_up=None, project_owner=checked['issued_owner'])
            actor, *_ = board.actor_context(args)
            _, asked = board.ask(item, args, stamp, actor)
            board.triage_question(item, argparse.Namespace(verb='with-owner', question_id=identifier), stamp, actor)
            checked.update(status='asked', asked_by=asked['question']['asked_by'], asked_at=stamp)
            _, pending_checks = board_question_check.reconcile(item, timestamp, board_question_check.timeout())
            pending_reminders = board.reminders_pending({'items': {item['deliverable']: item}}, timestamp)
            activity(data, item, stamp, actor, f'Asked about instruction proposal {identifier}')
            result = summary(checked)
            break
    if pending_checks:
        board.launch_question_checks(root, repo['repository_key'])
    if pending_reminders:
        board.wake_reminders()
    return result


def write_edit(root, edit):
    with target_parent(root, edit.path, create=edit.before is None) as (parent, name):
        current, mode = read_at(parent, name)
        if current == edit.after:
            return
        if current != edit.before or parent is None:
            raise StaleProposal(f'{edit.path} changed during application')
        if edit.after is None:
            os.unlink(name, dir_fd=parent)
        else:
            temp = '.instruction-proposal-' + secrets.token_hex(16)
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            fd = os.open(temp, flags, 0o666 if mode is None else 0o600, dir_fd=parent)
            try:
                with os.fdopen(fd, 'wb') as stream:
                    if mode is not None:
                        os.fchmod(stream.fileno(), mode & 0o777)
                    stream.write(edit.after.encode('utf-8'))
                    stream.flush()
                    os.fsync(stream.fileno())
                if edit.before is None:
                    os.link(temp, name, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
                else:
                    if read_at(parent, name)[0] != edit.before:
                        raise StaleProposal(f'{edit.path} changed during application')
                    os.replace(temp, name, src_dir_fd=parent, dst_dir_fd=parent)
            finally:
                with suppress(FileNotFoundError):
                    os.unlink(temp, dir_fd=parent)
        os.fsync(parent)


def write_relocation(root, old, new):
    # Create the destination with the original permissions and keep the source
    # until the rewritten destination is safely in place.
    with target_parent(root, old.path) as (source, old_name):
        with target_parent(root, new.path, create=True) as (destination, new_name):
            current, _ = read_at(destination, new_name)
            if current is None:
                if read_at(source, old_name)[0] != old.before:
                    raise StaleProposal(f'{old.path} changed during relocation')
                os.link(old_name, new_name, src_dir_fd=source, dst_dir_fd=destination, follow_symlinks=False)
                os.fsync(destination)
    write_edit(root, Edit(new.path, old.before, new.after))
    write_edit(root, old)


def finish_relocations(root, payload):
    if 'emptied_directories' in payload:
        directories = {PurePosixPath(path) for path in payload['emptied_directories']}
    else:
        base = PurePosixPath(payload['old_rules_path'])
        directories = {parent for old in payload['file_moves'] for parent in PurePosixPath(old).parents
                       if parent.is_relative_to(base)}
    for directory in sorted(directories, key=lambda path: (-len(path.parts), path.as_posix())):
        with target_parent(root, directory.as_posix()) as (parent, name):
            if parent is not None:
                with suppress(FileNotFoundError):
                    try:
                        os.rmdir(name, dir_fd=parent)
                    except OSError as exc:
                        if exc.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                            raise
                    else:
                        os.fsync(parent)


def proposal_apply(root, identifier):
    root, common, repo = store.context(Path(root))
    directory = store.board_directory()
    # Persist the journal before the first write. The second transaction holds
    # the same project lock over all revalidation and filesystem writes.
    for apply in (False, True):
        error = None
        with store.transaction(directory, repo, root, common, preserve_repository=True) as data:
            proposal = lookup(data, identifier)
            payload = proposal['payload']
            require_scope(payload, scope_for(root, repo))
            status = proposal['status']
            if status == 'applied':
                return summary(proposal)
            if status not in ACTIVE:
                raise ValueError(f'instruction proposal is {status}')
            edits = exact_edits(payload)
            item, question = board_question(data, proposal, edits)
            if status == 'applying':
                if (question['answer'] != proposal.get('journal_answer')
                        or owner_choice(question, proposal, proposal.get('issued_owner')) != 'Yes'):
                    raise ValueError('recorded owner answer changed after application began')
                choice = 'Yes'
            else:
                choice = owner_choice(question, proposal, configured_owner(root, common))
            if choice == 'No' and status == 'asked':
                finish(data, proposal, item, question, 'declined')
                error = ValueError('instruction proposal was declined')
            elif choice != 'Yes':
                raise ValueError('application requires Yes from the configured owner or explicit owner record')
            else:
                try:
                    preflight(root, payload, edits, recovering=status == 'applying')
                except StaleProposal as exc:
                    if not payload.get('file_moves'):
                        raise
                    # Preserve a journal if an interrupted application may
                    # already have changed the checkout.
                    if status == 'applying' and any(snapshot_hash(root, edit.path) != text_hash(edit.before)
                                                   for edit in edits):
                        raise
                    finish(data, proposal, item, question, 'invalidated', note_suffix='before relocation. New preview required.')
                    error = StaleProposal(f'{exc}\nRun a new preview before requesting approval.')
                if error is None and apply:
                    moves = payload.get('file_moves', {})
                    if moves:
                        by_path = {edit.path: edit for edit in edits}
                        for old, new in moves.items():
                            write_relocation(root, by_path[old], by_path[new])
                    moved_paths = moves.keys() | set(moves.values())
                    for edit in edits:
                        if edit.path not in moved_paths:
                            write_edit(root, edit)
                    for edit in edits:
                        if read_text(root, edit.path) != edit.after:
                            raise StaleProposal(f'{edit.path} changed during application')
                    if moves:
                        finish_relocations(root, payload)
                    finish(data, proposal, item, question, 'applied')
                    return summary(proposal)
                if error is None and status == 'asked':
                    proposal.update(status='applying', journal_answer=question['answer'])
        if error is not None:
            raise error


def check_abandoned(root, scope, repo):
    if scope['repository_key'] != repo['repository_key']:
        raise ValueError('abandoned proposal belongs to another repository')
    worktree = Path(scope['worktree'])
    original = scope['checkout_identity']
    if isinstance(original, dict):
        try:
            filesystem = directory_identity(Path(original['git_dir']))
        except FileNotFoundError:
            pass
        else:
            if same_checkout(filesystem, original):
                raise ValueError('the original proposal checkout still exists')
    try:
        registrations = git_output(root, 'worktree', 'list', '--porcelain', '-z')
    except subprocess.CalledProcessError as exc:
        raise ValueError('cannot verify that the abandoned checkout was removed') from exc
    replacement = False
    for field in registrations.split(b'\0'):
        if not field.startswith(b'worktree '):
            continue
        registered = Path(os.fsdecode(field[9:])).resolve()
        try:
            registered.stat()
        except FileNotFoundError:
            if registered == worktree:
                raise ValueError('the original proposal checkout is still registered in Git')
            continue
        try:
            current = checkout_identity(registered)
        except (OSError, subprocess.CalledProcessError) as exc:
            raise ValueError(f'cannot verify registered checkout identity: {registered}') from exc
        if same_checkout(current['filesystem'], original):
            raise ValueError('the original proposal checkout still exists')
        if registered == worktree:
            replacement = True
    try:
        mode = worktree.lstat().st_mode
    except FileNotFoundError:
        return
    if not replacement or not stat.S_ISDIR(mode):
        raise ValueError('the original proposal path exists without a verified replacement checkout')


def proposal_discard(root, identifier, *, abandoned=False, reason=None, by=None):
    if not abandoned and (reason is not None or by is not None):
        raise ValueError('--reason and --by require --abandoned')
    actor = None
    if abandoned:
        actor = board.agent_id(by or os.environ.get('PASEO_AGENT_ID', ''))
        if (not actor or not reason or not reason.strip() or len(reason) > 512
                or len(reason.splitlines()) != 1):
            raise ValueError('abandoned discard requires an agent ID and a single-line reason')
    root, common, repo = store.context(Path(root))
    with store.transaction(store.board_directory(), repo, root, common, preserve_repository=True) as data:
        proposal = lookup(data, identifier)
        payload = proposal['payload']
        status = proposal['status']
        if status == 'applying':
            raise ValueError('an application journal is active and requires recovery')
        if status not in ('pending', 'asked'):
            raise ValueError(f'cannot discard an instruction proposal that is {status}')
        if abandoned:
            check_abandoned(root, payload['scope'], repo)
            item = board.locate(data['items'], payload['deliverable'])
            question = board_question(data, proposal, exact_edits(payload))[1] if status == 'asked' else None
            note = f'after checkout removal by {actor}. Reason: {reason.strip()}'
            finish(data, proposal, item, question, 'discarded', note_suffix=note, actor=actor)
            proposal['abandonment'] = {'at': item['updated_at'], 'by': actor, 'reason': reason.strip()}
        else:
            require_scope(payload, scope_for(root, repo))
            if status == 'asked':
                item, question = board_question(data, proposal, exact_edits(payload))
                if question['answer'] is None:
                    raise ValueError('an open proposal requires a board answer before discard')
                choice = owner_choice(question, proposal, configured_owner(root, common))
                finish(data, proposal, item, question, 'declined' if choice == 'No' else 'discarded')
            else:
                proposal['status'] = 'discarded'
        return summary(proposal)


def read_queue(root):
    root, _, repo = store.context(Path(root))
    data = store.read_board(store.board_directory(), repo['repository_key'])
    return root, repo, data or {}


def read_plan(path):
    if path == '-':
        raw = sys.stdin.buffer.read(MAX_PLAN + 1)
    else:
        with Path(path).open('rb') as stream:
            raw = stream.read(MAX_PLAN + 1)
    if len(raw) > MAX_PLAN:
        raise ValueError('input plan exceeds the proposal limit')
    plan = json.loads(raw)
    if not isinstance(plan, dict) or set(plan) - {'edits', 'archive', 'checker'}:
        raise ValueError('plan requires edits and can include archive excerpts and a checker path')
    return plan


def run_command(args):
    try:
        if args.proposal_command == 'propose':
            plan = read_plan(args.plan)
            result = submit(args.root, deliverable=args.deliverable, source=args.source, source_ref=args.source_ref,
                            edits=decode_edits(plan.get('edits')), by=args.by,
                            archive=plan.get('archive', ()), checker=plan.get('checker'), reissue=args.reissue)
        elif args.proposal_command == 'proposal-next':
            result = proposal_next(args.root, by=args.by)
        elif args.proposal_command == 'proposal-apply':
            result = proposal_apply(args.root, args.id)
        elif args.proposal_command == 'proposal-discard':
            result = proposal_discard(args.root, args.id, abandoned=args.abandoned,
                                      reason=args.reason, by=args.by)
        else:
            root, repo, data = read_queue(args.root)
            if args.proposal_command == 'proposal-show':
                proposal = lookup(data, args.id)
                require_scope(proposal['payload'], scope_for(root, repo))
                sys.stdout.write(review(proposal, []) + '\n\n' + render_diff(exact_edits(proposal['payload']), proposal['payload'].get('file_moves')))
                return 0
            result = [summary(lookup(data, key)) for key in data.get(QUEUE, {})]
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except (ValueError, OSError) as exc:
        print(f'instructions: {exc}', file=sys.stderr)
        return 2


def register(subparsers):
    """Register proposal commands on an instructions CLI."""
    commands = {
        'propose': 'capture a private instruction proposal',
        'proposal-list': 'list the repository instruction proposals',
        'proposal-show': 'show the exact proposal diff',
        'proposal-next': 'ask about the oldest eligible proposal in this checkout',
        'proposal-apply': 'apply an exact owner-approved batch',
        'proposal-discard': 'discard a pending or answered batch before application',
    }
    for name, help_text in commands.items():
        cmd = subparsers.add_parser(name, help=help_text)
        cmd.add_argument('--root', type=Path, default=Path.cwd(), help='Git checkout or a directory within it')
        cmd.set_defaults(func=run_command, proposal_command=name)
        if name in ('propose', 'proposal-next', 'proposal-discard'):
            cmd.add_argument('--by', help='agent ID')
        if name == 'propose':
            cmd.add_argument('deliverable')
            cmd.add_argument('--source', choices=SOURCES, required=True)
            cmd.add_argument('--source-ref', required=True)
            cmd.add_argument('--plan', required=True, help='JSON input path, or - for stdin')
            cmd.add_argument('--reissue', action='store_true', help='recapture an identical discarded batch for a new question')
        if name == 'proposal-discard':
            cmd.add_argument('--abandoned', action='store_true', help='discard a proposal for a removed checkout')
            cmd.add_argument('--reason', help='record why an abandoned proposal was discarded')
        if name in ('proposal-show', 'proposal-apply', 'proposal-discard'):
            cmd.add_argument('id', help='proposal and board question ID')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    register(parser.add_subparsers(required=True))
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == '__main__':
    sys.exit(main())
