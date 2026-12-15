"""Plan link changes for rule sheets whose paths will change."""

from collections import Counter
from difflib import SequenceMatcher
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import posixpath
import re
import subprocess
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
# The audit treats these as path boundaries, independent of document syntax.
PATH_TOKEN = re.compile(r'''[^\s<>()\[\]{}"'`|\\=,:;?!#]+''')
QUOTED_PATH = re.compile(r"""<([^<>]+)>|"([^"]+)"|'([^']+)'""")
REMOTE_URL = re.compile(r'''\bhttps?://[^\s<>()\[\]{}"'`|\\]+''', re.I)


def repository_files(root, *, tracked_only=False):
    options = () if tracked_only else ('--others', '--exclude-standard')
    files = layout.git_output(root, 'ls-files', '-z', '--cached', *options)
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


def audit_path_tokens(text, spellings):
    for number, line in enumerate(text.splitlines(), 1):
        line = REMOTE_URL.sub(lambda match: marker_mask(match[0]), line)
        for match in PATH_TOKEN.finditer(line):
            yield number, match[0]
        for match in QUOTED_PATH.finditer(line):
            value = match[match.lastindex]
            if not PATH_TOKEN.fullmatch(value):
                yield number, value
        if spellings:
            for match in spellings.finditer(unquote(line)):
                yield number, match[0]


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
        if b'\0' in prefix:
            return None
        data = prefix + stream.read()
    return None if b'\0' in data else data.decode('utf-8', errors='surrogateescape')


def audit_relocation(root, edits, moves, removed):
    """Compare local path occurrences in the captured and proposed checkout."""
    old_paths = {root / path: path for path in (*moves, *removed)}
    basenames = {path.name for path in old_paths}
    tracked = set(repository_files(root, tracked_only=True))
    paths = set(repository_files(root))
    aliases = {path for path in paths if (root / path).is_symlink()}
    basenames.update(Path(path).name for path in aliases)
    edit_by_path = {edit.path: edit for edit in edits}

    def file_identity(path):
        try:
            stat = path.stat()
        except (FileNotFoundError, NotADirectoryError):
            return None
        return stat.st_dev, stat.st_ino

    identities = {identity: name for path, name in old_paths.items() if (identity := file_identity(path))}

    def former_target(path, through_alias):
        if path in old_paths:
            return old_paths[path]
        if through_alias and path.is_relative_to(root):
            return identities.get(file_identity(path))
        return None

    @lru_cache(maxsize=16384)
    def resolve(path):
        try:
            return path.resolve(strict=False)
        except (OSError, RuntimeError) as error:
            raise ValueError(f'cannot resolve a possible relocation reference: {path.relative_to(root)}') from error

    alias_targets = {alias: resolve(root / alias) for alias in aliases}
    spellings = set(old_paths)
    spellings.update(root / alias / old.relative_to(target) for alias, target in alias_targets.items()
                     for old in old_paths if old.is_relative_to(target))

    @lru_cache(maxsize=16384)
    def locate(parent, value):
        raw = unquote(value).removeprefix('@')
        if posixpath.basename(raw) not in ('.', '..'):
            raw = raw.rstrip('.')
        if not raw or '/' not in raw and raw not in basenames:
            return ()
        relative = raw.lstrip('/')
        candidates = [root / relative]
        if not raw.startswith('/'):
            candidates.append(root / parent / relative)
        elif Path(raw).is_relative_to(root):
            candidates.append(Path(raw))
        targets = set()
        for candidate in dict.fromkeys(candidates):
            lexical = Path(posixpath.normpath(candidate))
            if not lexical.is_relative_to(root):
                continue
            physical = resolve(candidate)
            through_alias = physical != lexical or candidate.is_symlink()
            if target := former_target(physical, through_alias):
                targets.add((target, through_alias))
            elif lexical in old_paths:
                targets.add((old_paths[lexical], False))
        return tuple(sorted(targets))

    @lru_cache(maxsize=1024)
    def literal_spellings(parent):
        # A filename can contain characters that normally separate tokens.
        exceptional = {name for path in spellings for name in (
            path.relative_to(root).as_posix(), posixpath.relpath(path, root / parent)
        ) if not PATH_TOKEN.fullmatch(name)}
        if exceptional:
            forms = '|'.join(re.escape(name) for name in sorted(exceptional, key=lambda x: (-len(x), x)))
            return re.compile(r'(?<![\w/.-])(?:' + forms + r')(?![\w/.-])')
        return None

    def references(path, text, whole_file):
        if text is None:
            return set()
        parent = posixpath.dirname(path)
        tokens = (audit_path_tokens(text, literal_spellings(parent)) if whole_file
                  else document_links(text, path))
        return {(path, number, target, alias) for number, value in tokens for target, alias in locate(parent, value)}

    before_hits, residual = set(), set()
    moved_paths = moves.keys() | set(moves.values())
    for path in sorted(paths | edit_by_path.keys()):
        edit = edit_by_path.get(path)
        whole_file = path in tracked or path in moved_paths
        if not (whole_file or is_document(path)):
            continue
        if edit is not None:
            before, after = edit.before, edit.after
        else:
            before = after = audit_contents(root, path)
        hits = references(path, before, whole_file)
        before_hits.update(hits)
        residual.update(hits if before == after else references(path, after, whole_file))

    # A Git-visible symlink is also a reference in its own right.
    for alias, target in alias_targets.items():
        if name := former_target(target, through_alias=True):
            hit = (alias, 1, name, True)
            before_hits.add(hit)
            residual.add(hit)

    inventory = hashlib.sha256(json.dumps(sorted(before_hits)).encode('ascii')).hexdigest()
    problems = [
        f'Unrewritten path ({path}:{number}): {target}' + (' via symlink alias' if alias else '')
        for path, number, target, alias in sorted(residual)
    ]
    return inventory, problems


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


def local_target(value, source, root=None):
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
            if root is not None and not layout.safe_path(root, '/'.join(parts)).is_dir():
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
