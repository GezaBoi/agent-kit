"""Plan link changes for rule sheets whose paths will change."""

from collections import Counter
from difflib import SequenceMatcher
import os
from pathlib import Path
import posixpath
import re
from urllib.parse import quote, unquote, urlsplit

from generate import BEGIN, END
from tools import instructions_check as checks
from tools import instructions_layout as layout


HTML_LINK = re.compile(r'''(?i)\b(?:href|src)\s*=\s*(["'])(.*?)\1''')
EXTERNAL_LINK = re.compile(r'''https?://[^\s<>"']+''')
LOCAL_IMPORT = re.compile(r'(?<!\S)@([^\s<>]+\.md)(?=\s|$)', re.I)
TABLE_CELL = re.compile(r'(?:^|(?<=\|))(?P<cell>(?:\\\||[^|])+)')
COMMENTS = re.compile(r'<!--.*?(?:-->|$)', re.S)
MANAGED = re.compile(re.escape(BEGIN) + r'.*?' + re.escape(END), re.S)


def repository_files(root):
    files = layout.git_output(root, 'ls-files', '-z', '--cached', '--others', '--exclude-standard')
    return sorted({path for path in os.fsdecode(files).split('\0') if path and not path.endswith('/')})


def repository_text(root, path):
    file = layout.safe_path(root, path)
    if file.is_file():
        return file.read_bytes().decode('utf-8')
    return None


def sheet_moves(root, files, source, destination, renames):
    """Match rename keys relative to the source directory or the worktree."""
    source, destination = Path(source), Path(destination)
    sheets = {path for path in files if Path(path).is_relative_to(source) and checks.is_rule_file(path)
              and not any(part.casefold() in checks.EXCLUDED_DIRS
                          for part in Path(path).relative_to(source).parts[:-1])}
    mapped = {}
    for entry in renames:
        old, equal, new = entry.partition('=')
        if not equal or not old or not new:
            raise ValueError('--rename requires OLD=NEW')
        layout.safe_path(root, old)
        layout.safe_path(root, new)
        if Path(old).as_posix() != old or Path(new).as_posix() != new:
            raise ValueError('--rename uses normalized relative paths')
        source_file = old if old in sheets else (source / old).as_posix()
        if source_file not in sheets or source_file in mapped:
            raise ValueError(f'--rename must identify one existing topic sheet once: {old}')
        target = Path(new)
        if not target.is_relative_to(destination):
            relative = Path(source_file).relative_to(source)
            target = destination / (relative.parent / target if len(target.parts) == 1 else target)
        if not checks.is_rule_file(target.as_posix()):
            raise ValueError(f'--rename destination must be a Markdown rule sheet: {new}')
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
    return moves


def marker_mask(text):
    return re.sub(r'[^\r\n]', ' ', text)


def link_spans(line):
    if definition := checks.DEFINITION.fullmatch(line):
        yield definition.span(2 if definition[2] is not None else 3)
        return
    for link in checks.INLINE_LINK.finditer(line):
        yield link.span(1 if link[1] is not None else 2)
    for link in HTML_LINK.finditer(line):
        yield link.span(2)
    for pattern in (checks.SEE_PATH, checks.BARE_SEE, LOCAL_IMPORT):
        for link in pattern.finditer(line):
            value = link[1].rstrip('.,;:!?') if pattern is checks.BARE_SEE else link[1]
            if checks.MARKDOWN_PATH.fullmatch(value):
                yield link.start(1), link.start(1) + len(value)
    if '|' in line:
        for cell in TABLE_CELL.finditer(line):
            raw = cell['cell']
            if match := checks.PATH_CELL.fullmatch(raw.strip()):
                group = 2 if match[2] is not None else 3
                if checks.MARKDOWN_PATH.fullmatch(match[group]):
                    start = cell.start('cell') + len(raw) - len(raw.lstrip())
                    yield start + match.start(group), start + match.end(group)


def claude_fragment(value, source):
    try:
        url = urlsplit(value)
        if url.scheme or url.netloc or not url.fragment:
            return None
        path = unquote(url.path, errors='strict')
        target = (posixpath.normpath(path.lstrip('/') if path.startswith('/') else
                                     posixpath.join(posixpath.dirname(source), path)) if path else source)
        return unquote(url.fragment, errors='strict') if target == 'CLAUDE.md' else None
    except ValueError:
        return None


def rebase_link(value, source, final_source, moves, claude_anchors):
    try:
        url = urlsplit(value)
        if url.scheme or url.netloc:
            return value
        original_path = unquote(url.path, errors='strict')
    except ValueError:
        return value

    absolute = original_path.startswith('/')
    fragment = claude_fragment(value, source) if claude_anchors else None
    if fragment in claude_anchors:
        path = '' if not url.path else (
            '/AGENTS.md' if absolute else posixpath.relpath('AGENTS.md', posixpath.dirname(final_source) or '.'))
        query = '?' + url.query if url.query else ''
        return f'{path}{query}#{quote(claude_anchors[fragment])}'
    if not url.path:
        return value
    old = posixpath.normpath(original_path.lstrip('/') if absolute else
                             posixpath.join(posixpath.dirname(source), original_path))
    if old == '..' or old.startswith('../'):
        return value
    updated = moves.get(old, old)
    if source == final_source and updated == old:
        return value
    path = '/' + updated if absolute else posixpath.relpath(updated, posixpath.dirname(final_source) or '.')
    if original_path.endswith('/') and not path.endswith('/'):
        path += '/'
    if original_path.startswith('./') and not path.startswith(('.', '/')):
        path = './' + path
    if path == original_path:
        return value
    return quote(path) + value[len(url.path):]


def link_lines(text):
    masked = MANAGED.sub(lambda match: marker_mask(match[0]), text)
    masked = COMMENTS.sub(lambda match: marker_mask(match[0]), masked)
    return dict(checks.markdown_lines(masked))


def claude_references(text, source):
    for number, content in link_lines(text).items():
        for start, end in sorted(set(link_spans(content))):
            value = content[start:end]
            if fragment := claude_fragment(value, source):
                yield number, value, fragment


def migrated_claude_anchors(original, combined, remainder):
    """Map retained headings to the anchors assigned in the combined guide."""
    if not remainder:
        return {}
    offset = combined[:-len(remainder)].count('\n')
    matches = SequenceMatcher(None, original.splitlines(), remainder.splitlines(), autojunk=False)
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
        if original_count[anchor] == 1 and len(candidates) == 1 and combined_count[candidates[0]] == 1:
            aliases[anchor] = candidates[0]
    return aliases


def rewrite_links(text, source, final_source, moves, external=None, *, claude_anchors=None):
    """Rewrite document links while retaining labels, titles, and targets."""
    migrating_claude = claude_anchors is not None
    claude_anchors = claude_anchors or {}
    visible = link_lines(text)
    output = []
    for number, line in enumerate(text.splitlines(keepends=True), 1):
        content = visible.get(number)
        if content is None:
            output.append(line)
            continue
        if external is not None:
            for match in EXTERNAL_LINK.finditer(content):
                url = match[0].rstrip('.,;:)')
                try:
                    path = unquote(urlsplit(url).path)
                except ValueError:
                    continue
                if (any(path.endswith('/' + old) for old in moves)
                        or migrating_claude and path.endswith('/CLAUDE.md') and urlsplit(url).fragment):
                    external.add(f'{source}:{number} {url}')
        cursor = 0
        parts = []
        for start, end in sorted(set(link_spans(content))):
            if start < cursor:
                continue
            value = line[start:end]
            replacement = rebase_link(value, source, final_source, moves, claude_anchors)
            if replacement != value:
                parts.extend((line[cursor:start], replacement))
                cursor = end
        output.append(''.join(parts) + line[cursor:])
    return ''.join(output)
