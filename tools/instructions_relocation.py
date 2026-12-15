"""Plan link changes for rule sheets whose paths will change."""

import codecs
from collections import Counter, defaultdict
from difflib import SequenceMatcher
from functools import lru_cache
import hashlib
import html
import json
import os
from pathlib import Path
import posixpath
import re
import stat
import subprocess
import tomllib
import unicodedata
from urllib.parse import quote, unquote, urlsplit

from generate import BEGIN, END
from tools import instructions_check as checks
from tools import instructions_layout as layout


INLINE_LINK = re.compile(r'(?<![\\!])!?\[[^\]\n]*\]\(\s*' + checks.DESTINATION + checks.TITLE + r'\s*\)')
HTML_TAG = re.compile(r'''<[a-z][\w-]*(?:\s+(?:"[^"]*"|'[^']*'|[^<>"'])*)?/?>''', re.I)
HTML_ATTRIBUTE = re.compile(r'''\s+([^\s"'<>/=]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+)))?''')
HTML_CODE = re.compile(r'<(code|pre|script|style)\b[^>]*>.*?</\1\s*>', re.I | re.S)
INLINE_CODE = re.compile(r'(?<!`)(`+)(?!`).*?(?<!`)\1(?!`)', re.S)
EXTERNAL_LINK = re.compile(r'''https?://[^\s<>"']+''')
LOCAL_IMPORT = re.compile(r'(?<!\S)@([^\s<>]+\.md)(?=\s|$)', re.I)
TABLE_CELL = re.compile(r'(?:^|(?<=\|))(?P<cell>(?:\\\||[^|])+)')
COMMENTS = re.compile(r'<!--.*?(?:-->|$)', re.S)
MANAGED = re.compile(re.escape(BEGIN) + r'.*?' + re.escape(END), re.S)
FRONT_MATTER = re.compile(r'\A\ufeff?---[ \t]*\r?\n.*?^(?:---|\.\.\.)[ \t]*\r?$', re.S | re.M)
MARKDOWN_ESCAPE = re.compile(r'\\([!-/:-@\[-`{-~])')
TOML_STRING = r"""(?:"(?:\\.|[^"\\])*"|'[^']*')"""
TOML_ASSIGNMENT = re.compile(
    rf'^[ \t]*(?P<key>[\w-]+|{TOML_STRING})[ \t]*=[ \t]*'
    rf'(?P<value>{TOML_STRING}|[^#"\' \t]+)[ \t]*(?:#.*)?$'
)
BOM_ENCODINGS = (
    ((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE), 'UTF-32'),
    ((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE), 'UTF-16'),
    ((codecs.BOM_UTF8,), 'UTF-8-SIG'),
)


def repository_files(root):
    files = layout.git_output(root, 'ls-files', '-z', '--cached', '--others', '--exclude-standard')
    return sorted({path for path in os.fsdecode(files).split('\0') if path and not path.endswith('/')})


def repository_text(root, path):
    file = layout.safe_path(root, path)
    if file.is_file():
        return file.read_bytes().decode('utf-8')
    return None


def is_document(path):
    return Path(path).suffix.casefold() in ('.md', '.markdown')


def rule_file(path):
    return checks.is_rule_file(path) and not any(part.casefold() in checks.EXCLUDED_DIRS
                                                   for part in Path(path).parent.parts)


def linked_sheets(root, source, seeds, documents):
    sheets = {path for path in seeds if Path(path).is_relative_to(source)}
    pending = list(sheets)
    while pending:
        path = pending.pop()
        for _, value in document_links(documents.get(path, ''), path):
            try:
                target = local_target(value, path)[2]
                if (target and target not in sheets and Path(target).is_relative_to(source)
                        and rule_file(target) and layout.safe_path(root, target).is_file()):
                    sheets.add(target)
                    pending.append(target)
            except (OSError, ValueError):
                continue
    return sheets


def rename_target(path, destination, folder):
    if path.is_relative_to(destination):
        return path
    return destination / (folder / path if len(path.parts) == 1 else path)


def proposed_rename(root, entry, source, destination, sheets, completed):
    old, equal, new = entry.partition('=')
    if not equal or not old or not new:
        raise ValueError('--rename requires OLD=NEW')
    for path in (old, new):
        layout.safe_path(root, path)
        if Path(path).as_posix() != path:
            raise ValueError('--rename uses normalized relative paths')
    source_file = old if old in sheets else (source / old).as_posix()
    original, requested = Path(source_file), Path(new)
    if source_file in sheets:
        return source_file, rename_target(requested, destination, original.relative_to(source).parent)
    if completed and not layout.safe_path(root, source_file).exists() and not layout.safe_path(root, old).exists():
        # A retry may still use the old worktree-relative path. Only accept a
        # unique destination already reachable in the completed layout.
        parts = Path(old).parts
        candidates = {rename_target(requested, destination, Path(*parts[start:-1])).as_posix()
                      for start in range(len(parts))}
        if len(candidates & sheets) == 1:
            return None, None
    raise ValueError(f'--rename must identify one existing topic sheet: {old}')


def sheet_moves(root, files, sheets, source, destination, renames, *, completed=False):
    """Match rename keys relative to the source directory or the worktree."""
    source, destination = Path(source), Path(destination)
    mapped = {}
    for entry in renames:
        source_file, target = proposed_rename(root, entry, source, destination, sheets, completed)
        if source_file is None:
            continue
        if source_file in mapped:
            raise ValueError(f'--rename must identify each topic sheet once: {source_file}')
        if not rule_file(target.as_posix()):
            raise ValueError(f'--rename destination must be a Markdown rule sheet: {target}')
        mapped[source_file] = target

    moves = {}
    known = set(files)
    for old in sorted(sheets):
        target = mapped.get(old, destination / Path(old).relative_to(source)).as_posix()
        if target == old:
            continue
        if target in known or layout.safe_path(root, target).exists():
            raise ValueError(f'rule sheet destination already exists: {target}')
        layout.safe_path(root, old)
        moves[old] = target
    verify_move_destinations(root, moves)
    return moves


def verify_move_destinations(root, moves):
    if not moves:
        return
    paths = b'\0'.join(os.fsencode(path) for path in sorted(moves.values())) + b'\0'
    try:
        ignored = layout.git_output(root, 'check-ignore', '--no-index', '-z', '--stdin', data=paths)
    except subprocess.CalledProcessError as error:
        if error.returncode == 1:
            return
        raise ValueError('could not verify whether Git ignores the rule sheet destinations') from error
    if ignored:
        names = ', '.join(os.fsdecode(path) for path in ignored.split(b'\0') if path)
        raise ValueError(f'Git ignored rule sheet destination: {names}')


def emptied_directories(root, moves, source, *, recovering=False):
    candidates = {directory for path in moves for directory in Path(path).parents
                  if directory.is_relative_to(source)}
    populated = {directory for path in moves.values() for directory in Path(path).parents}
    emptied = set()
    for directory in sorted(candidates - populated, key=lambda path: (-len(path.parts), path.as_posix())):
        path = layout.safe_path(root, directory)
        if (recovering and not path.exists()) or all(
            child.relative_to(root).as_posix() in moves or child.relative_to(root) in emptied
            for child in path.iterdir()
        ):
            emptied.add(directory)
    return sorted(directory.as_posix() for directory in emptied)


def directory_targets(emptied, moves, source, destination):
    targets = {}
    for name in emptied:
        directory = Path(name)
        target = Path(destination) / directory.relative_to(source)
        if all(Path(new).is_relative_to(target) for old, new in moves.items()
               if Path(old).is_relative_to(directory)):
            targets[name] = target.as_posix()
    return targets


def marker_mask(text):
    return re.sub(r'[^\r\n]', ' ', text)


def normalized_path_text(text):
    return unicodedata.normalize('NFC', unicodedata.normalize('NFC', text).casefold())


def decoded_path_text(line):
    line = MARKDOWN_ESCAPE.sub(r'\1', line)
    line = html.unescape(unquote(html.unescape(line)))
    return normalized_path_text(MARKDOWN_ESCAPE.sub(r'\1', line))


def directory_context(line, start, end):
    left = line[start - 1:start]
    right = line[end:end + 1]
    return (left in ('\\', '/', '@', '<', '"', "'", '`')
            or right in ('\\', '/', '#', '?', ')', '>')
            or line[:start].rstrip().endswith(('(', '=', ':', '[['))
            or not line[:start].strip() and not line[end:].strip())


def audit_contents(root, path):
    parent, name = posixpath.split(path)
    directory = layout.safe_path(root, parent) if parent else root
    file = directory / name
    if file.is_symlink():
        return None
    if not file.is_file():
        return None
    with file.open('rb') as stream:
        prefix = stream.read(8192)
        for markers, encoding in BOM_ENCODINGS:
            if prefix.startswith(markers):
                return (prefix + stream.read()).decode(encoding)
        if b'\0' in prefix:
            return None
        data = prefix + stream.read()
    return None if b'\0' in data else data.decode('utf-8', errors='surrogateescape')


def projected_config_paths(text, lines, files, directories):
    """Mask validated TOML path spans, leaving trailing comments visible."""
    config = tomllib.loads(text)
    rules_path = config.get('rules_path')
    ceilings = config.get('legacy_ceiling_bytes', {})
    for index, line in enumerate(lines):
        if not (match := TOML_ASSIGNMENT.fullmatch(line)):
            continue
        try:
            key, value = next(iter(tomllib.loads(line).items()))
        except tomllib.TOMLDecodeError:
            continue
        if key == 'rules_path' and value == rules_path and rules_path in directories:
            start, end = match.span('value')
        elif key in files and type(value) is int and ceilings.get(key) == value:
            start, end = match.span('key')
        else:
            continue
        lines[index] = line[:start] + marker_mask(line[start:end]) + line[end:]


def existing_stat(path):
    try:
        return path.stat()
    except FileNotFoundError:
        return None


def audit_relocation(root, edits, moves, removed):
    """Look for retiring names in text, independent of how links are written."""
    paths = set(repository_files(root))
    by_path = {edit.path: edit for edit in edits}
    retiring = set(moves) | set(removed)
    retiring_normalized = {normalized_path_text(path) for path in retiring}
    file_names = {normalized_path_text(Path(path).name) for path in moves}
    planned_files = set(moves.values()) | {edit.path for edit in edits if edit.after is not None}
    moved_origins = {new: old for old, new in moves.items()}
    planned_dirs = {parent.as_posix() for path in planned_files for parent in Path(path).parents}
    planned_paths = planned_files | planned_dirs
    names = defaultdict(set)
    identities = defaultdict(set)
    before_hits, residual = set(), set()
    decode_problems = []

    for path in retiring:
        names[normalized_path_text(Path(path).name)].add((path, False))
        if info := existing_stat(layout.safe_path(root, path)):
            identities[info.st_dev, info.st_ino].add(path)
    for path in paths:
        alias = root / path
        if not alias.is_symlink():
            continue
        try:
            target = alias.resolve(strict=False)
        except (OSError, RuntimeError) as error:
            raise ValueError(f'cannot resolve a possible relocation alias: {path}') from error
        target = Path(normalized_path_text(target.as_posix()))
        for former in retiring:
            destination = Path(normalized_path_text((root / former).as_posix()))
            if target == destination:
                hit = (path, 1, former, True)
                before_hits.add(hit)
                residual.add(hit)
            if destination.is_relative_to(target):
                names[normalized_path_text(alias.name)].add((former, True))

    alternatives = '|'.join(re.escape(name) for name in sorted(names, key=lambda x: (-len(x), x)))
    occurrence = re.compile(r'(?<![\w.-])(?:' + alternatives + r')(?![\w-])')

    def scan(path, lines):
        for number, line in enumerate(lines, 1):
            decoded = decoded_path_text(line)
            for match in occurrence.finditer(decoded):
                if match[0] in file_names or directory_context(decoded, *match.span()):
                    for former, alias in names[match[0]]:
                        yield path, number, former, alias

    @lru_cache(maxsize=16384)
    def covered(source, value):
        # A supported span is safe only when its projected destination
        # exists or is supplied by the approved edits.
        try:
            _, path, target = local_target(value, source, root, projected_dirs=planned_dirs)
            if not target or normalized_path_text(target) in retiring_normalized:
                return False
            info = existing_stat(root if target == '.' else layout.safe_path(root, target))
            if info:
                origins = identities.get((info.st_dev, info.st_ino))
                # Recovery can leave the destination temporarily hard-linked to its source.
                if origins and origins != {moved_origins.get(target)}:
                    return False
            if target in planned_paths:
                return target in planned_dirs or not path.endswith('/')
            return info is not None and (not path.endswith('/') or stat.S_ISDIR(info.st_mode))
        except (OSError, ValueError):
            return False

    for path in sorted(paths | by_path.keys()):
        edit = by_path.get(path)
        try:
            before, after = (edit.before, edit.after) if edit else (audit_contents(root, path),) * 2
        except UnicodeDecodeError as error:
            decode_problems.append(f'Cannot decode {path} as {error.encoding.upper()} at byte {error.start}: '
                                   f'{error.reason}')
            continue
        before_hits.update(scan(path, (before or '').splitlines()))
        lines = (after or '').splitlines()
        hits = set(scan(path, lines))
        if not hits:
            continue
        if path == layout.CONFIG_NAME:
            projected_config_paths(after, lines, planned_files, planned_dirs)
        elif is_document(path):
            for number, _, spans in link_lines(after, path):
                original_line = line = lines[number - 1]
                for start, end in spans:
                    if covered(path, original_line[start:end]):
                        line = line[:start] + marker_mask(line[start:end]) + line[end:]
                lines[number - 1] = line
        residual.update(scan(path, lines))

    inventory = hashlib.sha256(json.dumps(sorted(before_hits)).encode('ascii')).hexdigest()
    problems = [
        f'Unrewritten path ({path}:{number}): {target}' + (' via symlink alias' if alias else '')
        for path, number, target, alias in sorted(residual)
    ]
    return inventory, decode_problems + problems


def link_spans(line, visible, *, table=False, claude=False):
    if definition := checks.DEFINITION.fullmatch(visible):
        yield definition.span(2 if definition[2] is not None else 3)
        return
    for link in INLINE_LINK.finditer(visible):
        yield link.span(1 if link[1] is not None else 2)
    for tag in HTML_TAG.finditer(visible):
        for attr in HTML_ATTRIBUTE.finditer(tag[0]):
            if attr[1].casefold() in ('href', 'src') and attr.lastindex > 1:
                yield tag.start() + attr.start(attr.lastindex), tag.start() + attr.end(attr.lastindex)
    patterns = (checks.SEE_PATH, checks.BARE_SEE)
    if claude:
        patterns += (LOCAL_IMPORT,)
    for pattern in patterns:
        for link in pattern.finditer(line if pattern is checks.SEE_PATH else visible):
            value = link[1].rstrip('.,;:!?') if pattern is checks.BARE_SEE else link[1]
            if visible[link.start()].strip() and checks.MARKDOWN_PATH.fullmatch(value):
                yield link.start(1), link.start(1) + len(value)
    if table:
        for cell in TABLE_CELL.finditer(line):
            raw = cell['cell']
            if match := checks.PATH_CELL.fullmatch(raw.strip()):
                group = 2 if match[2] is not None else 3
                if checks.MARKDOWN_PATH.fullmatch(match[group]):
                    start = cell.start('cell') + len(raw) - len(raw.lstrip())
                    yield start + match.start(group), start + match.end(group)


def local_target(value, source, root=None, *, projected_dirs=()):
    url = urlsplit(value)
    if url.scheme or url.netloc:
        return url, '', None
    path = unquote(url.path, errors='strict')
    if not path:
        return url, path, source
    parts = [] if path.startswith('/') else source.split('/')[:-1]
    for part in path.split('/'):
        if part == '..':
            if not parts:
                raise ValueError('link escapes the worktree')
            directory = '/'.join(parts)
            if root is not None and directory not in projected_dirs:
                if not layout.safe_path(root, directory).is_dir():
                    raise ValueError('link traverses a missing directory')
            parts.pop()
        elif part not in ('', '.'):
            parts.append(part)
    return url, path, '/'.join(parts) or '.'


def link_lines(text, source):
    masked = text
    for pattern in (MANAGED, COMMENTS, HTML_CODE, FRONT_MATTER):
        masked = pattern.sub(lambda match: marker_mask(match[0]), masked)
    lines = dict(checks.markdown_lines(masked))
    # Mask code spans within each paragraph. Blank lines and omitted fenced
    # blocks interrupt a paragraph, so backticks cannot pair across them.
    code = {}
    paragraph = []
    for number in range(1, max(lines, default=0) + 2):
        line = lines.get(number, '')
        if line.strip():
            paragraph.append(number)
        elif paragraph:
            body = '\n'.join(lines[index] for index in paragraph)
            body = INLINE_CODE.sub(lambda match: marker_mask(match[0]), body)
            code.update(zip(paragraph, body.split('\n')))
            paragraph.clear()
    tables = set()
    for number, line in code.items():
        if checks.table_delimiter(checks.table_cells(line), checks.table_cells(code.get(number - 1, ''))):
            row = number + 1
            while checks.table_cells(code.get(row, '')):
                tables.add(row)
                row += 1
    for number, visible in code.items():
        spans = link_spans(lines[number], visible, table=number in tables, claude=Path(source).name == 'CLAUDE.md')
        yield number, visible, sorted(set(spans))


def document_links(text, source):
    lines = text.splitlines()
    for number, _, spans in link_lines(text, source):
        for start, end in spans:
            yield number, lines[number - 1][start:end]


def guide_references(text, source, guides):
    for number, value in document_links(text, source):
        try:
            url, _, target = local_target(value, source)
            if target in guides and url.fragment:
                yield number, value, target, unquote(url.fragment, errors='strict')
        except ValueError:
            continue


def anchor_aliases(original, combined, retained, *, offset=0):
    """Map original anchors by matching the lines that survived integration."""
    matches = SequenceMatcher(None, original.splitlines(), retained.splitlines(), autojunk=False)
    positions = {old + step + 1: offset + new + step + 1 for old, new, size in matches.get_matching_blocks()
                 for step in range(size)}
    original_anchors = list(checks.anchor_positions(original))
    combined_anchors = list(checks.anchor_positions(combined))
    original_count = Counter(anchor for _, anchor in original_anchors)
    combined_count = Counter(anchor for _, anchor in combined_anchors)
    by_line = {}
    for line, anchor in combined_anchors:
        by_line.setdefault(line, []).append(anchor)
    aliases = {}
    for line, anchor in original_anchors:
        candidates = by_line.get(positions.get(line), ())
        if anchor in candidates:
            candidate = anchor
        else:
            candidate = candidates[0] if len(candidates) == 1 else None
        if original_count[anchor] == 1 and combined_count[candidate] == 1:
            aliases[anchor] = candidate
    return aliases


def rebase_link(value, source, final_source, moves, directory_moves, guide_anchors, removed, root):
    source_changed = posixpath.dirname(source) != posixpath.dirname(final_source)
    try:
        url, old_path, old = local_target(value, source)
    except ValueError:
        if source_changed:
            raise
        return value
    if old is None:
        return value
    if old in removed and old not in directory_moves:
        raise ValueError('the removed directory has no equivalent destination')

    updated = moves.get(old, directory_moves.get(old, old))
    fragment = unquote(url.fragment, errors='strict') if old in guide_anchors else None
    revised_anchor = guide_anchors.get(old, {}).get(fragment)
    if revised_anchor is not None:
        updated = 'AGENTS.md'
    affects_relative_path = source_changed and old_path and not old_path.startswith('/')
    if updated == old and revised_anchor in (None, fragment) and not affects_relative_path:
        return value

    if root is not None and (old in moves or old in directory_moves or affects_relative_path):
        local_target(value, source, root)
        original = root if old == '.' else layout.safe_path(root, old)
        if not (original.is_file() or original.is_dir()) or old_path.endswith('/') and not original.is_dir():
            raise ValueError('the original link target is missing or has the wrong type')

    if not old_path and (updated == final_source or updated == old):
        path = ''
    elif old_path.startswith('/'):
        path = '/' + ('' if updated == '.' else updated)
    else:
        path = posixpath.relpath(updated, posixpath.dirname(final_source) or '.')
    if old_path.endswith('/') and not path.endswith('/'):
        path += '/'
    if old_path.startswith('./') and not path.startswith(('.', '/')):
        path = './' + path
    result = quote(path) if path != old_path else url.path
    if revised_anchor is None:
        result += value[len(url.path):]
    else:
        query = '?' + url.query if url.query else ''
        result += f'{query}#{quote(revised_anchor)}'
    if local_target(result, final_source)[2] != (updated if path else final_source):
        raise ValueError('the rewritten path would resolve to a different target')
    return result


def rewrite_links(text, source, final_source, moves, external=None, *, directory_moves=None,
                  guide_anchors=None, removed=(), external_guides=None, root=None, problems=None):
    """Rewrite supported document links while retaining labels and target identity."""
    if not is_document(source):
        return text
    directory_moves = directory_moves or {}
    guide_anchors = guide_anchors or {}
    external_guides = external_guides or {}
    visible = {number: (content, spans) for number, content, spans in link_lines(text, source)}
    output = []
    for number, line in enumerate(text.splitlines(keepends=True), 1):
        if number not in visible:
            output.append(line)
            continue
        content, spans = visible[number]
        if external is not None:
            for match in EXTERNAL_LINK.finditer(content):
                url = match[0].rstrip('.,;:)')
                try:
                    location = urlsplit(url)
                    path = unquote(location.path).rstrip('/')
                    fragment = unquote(location.fragment)
                except ValueError:
                    continue
                if (any(path.endswith('/' + old) for old in (*moves, *removed))
                        or fragment and any(path.endswith('/' + guide) and (anchors is None or fragment in anchors)
                                            for guide, anchors in external_guides.items())):
                    external.add(f'{source}:{number} {url}')
        cursor = 0
        parts = []
        for start, end in spans:
            if start < cursor:
                continue
            value = line[start:end]
            try:
                replacement = rebase_link(value, source, final_source, moves, directory_moves, guide_anchors,
                                          removed, root)
            except (OSError, ValueError) as error:
                if problems is not None:
                    problems.add(f'Link needs owner review ({source}:{number}): {value} ({error})')
                continue
            if replacement != value:
                parts.extend((line[cursor:start], replacement))
                cursor = end
        output.append(''.join(parts) + line[cursor:])
    return ''.join(output)
