"""Read-only migration plans and explicit submission to the proposal queue."""

from collections import Counter
from dataclasses import asdict, dataclass, field, replace
import json
import os
from pathlib import Path
import re
import tomllib
from urllib.parse import quote, unquote

from generate import BEGIN, END
from tools import instructions_check as checks
from tools import instructions_layout as layout
from tools import instructions_proposals as proposals
from tools import instructions_relocation as relocation
from tools.board import slug


ROOT_GUIDE = 'AGENTS.md'
CLAUDE_GUIDE = 'CLAUDE.md'
ROUTING_HEADING = layout.ROUTING_HEADING.removeprefix('## ')
DEFAULT_SHEETS = {
    'lead': 'lead.md',
    'orchestrator': 'orchestrator.md',
    'worker': 'worker.md',
    'db': 'database.md',
    'database': 'database.md',
    'permissions': 'permissions.md',
    'ui': 'ui.md',
    'tickets': 'tickets.md',
    'domain': 'domain.md',
}
ATX = re.compile(r'^( {0,3})(#{1,6})(?:[ \t]+(.*)|$)')
FRONT_MATTER_OPEN = re.compile(r'^\ufeff?---[ \t]*\r?\n')
SETEXT = re.compile(r'^ {0,3}(=+|-+)[ \t]*$')
FENCE = re.compile(r'^ {0,3}(\x60{3,}|~{3,})(.*)$')
RAW_HTML_BLOCK = re.compile(r'^ {0,3}<(?:/?[a-z][\w-]*(?:[\s/>]|$)|[!?])', re.I)
COMMENT = re.compile(r'<!--.*?-->', re.S)
LINK_MARKUP = re.compile(r'\[|<[^>]+>|(?:https?://|mailto:)|\.md\b', re.I)
IMPORT = re.compile(r'(?:^|\s)@\S')
FRAGMENT = re.compile(r'#([^\s)\]>"\x27}]+)')


ROUTING_LABELS = {
    'instruction routing', 'routing', 'routing table', 'task guides', 'task routing',
    'topic guides', 'topic sheets', 'rule sheets', 'rules by task',
}
RULE_DIRECTORY_LABELS = {'topics', 'rules', 'guides', 'topic-guides', 'task-guides'}
HISTORY_LABELS = {'release history', 'release notes', 'version history', 'changelog', 'change log'}
TASK_COLUMNS = {'task', 'when', 'trigger', 'area', 'topic', 'scenario'}
GUIDE_COLUMNS = {'guide', 'read', 'rule', 'rules', 'file', 'path', 'sheet', 'document'}
DESCRIPTION_COLUMNS = {'contents', 'content', 'description', 'purpose', 'summary'}
REFERENCE_TOKEN = re.compile('|'.join(
    [checks.INLINE_CODE.pattern, *(pattern.pattern.removeprefix('(?<!!)')
                                  for pattern in (checks.INLINE_LINK, checks.REFERENCE_LINK, checks.SHORTCUT_LINK))]
))


@dataclass
class Plan:
    edits: list[proposals.Edit] = field(default_factory=list)
    moved: dict[str, str] = field(default_factory=dict)
    file_moves: dict[str, str] = field(default_factory=dict)
    old_rules_path: str | None = None
    emptied_directories: list[str] = field(default_factory=list)
    relocation_inventory: str | None = None
    guide_anchors: dict[str, dict[str, str]] = field(default_factory=dict)
    retained: list[str] = field(default_factory=list)
    nested: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def edit(self, path, before, after):
        if before != after:
            self.edits.append(proposals.Edit(path=path, before=before, after=after))


@dataclass(frozen=True)
class Heading:
    start: int
    level: int
    title: str
    movable: bool = False
    indented: bool = False


@dataclass(frozen=True)
class RoutingTable:
    start: int
    end: int
    columns: tuple[str, ...]
    heading: Heading | None
    rows: tuple[tuple[str | None, ...], ...]


@dataclass(frozen=True)
class ExistingRouting:
    table: RoutingTable
    targets: tuple[tuple[str | None, ...], ...]
    sheets: frozenset[str]
    priority: int


def managed_block(text):
    """Return the exact managed range, including the lines holding its markers."""
    if BEGIN not in text and END not in text:
        return None
    if text.count(BEGIN) != 1 or text.count(END) != 1:
        raise ValueError('malformed kit-managed block')
    first = re.search(rf'^{re.escape(BEGIN)}[ \t]*\r?$', text, re.M)
    last = re.search(rf'^{re.escape(END)}[ \t]*\r?$(?:\n)?', text, re.M)
    if not first or not last or first.end() >= last.start():
        raise ValueError('malformed kit-managed block')
    return first.start(), last.end()


def uncomment(line, in_comment):
    if in_comment:
        _, end, line = line.partition('-->')
        if not end:
            return '', True
        # A heading on the closing line is not a standalone Markdown heading.
        line = '    ' + line
    while '<!--' in line:
        before, _, comment = line.partition('<!--')
        _, end, after = comment.partition('-->')
        if not end:
            return before, True
        line = before + after
    return line, False


def front_matter_end(text):
    if opening := FRONT_MATTER_OPEN.match(text):
        closing = re.search(r'^(?:---|\.\.\.)[ \t]*\r?$', text[opening.end():], re.M)
        if closing is None:
            raise ValueError('unclosed YAML front matter')
        return opening.end() + closing.end()
    return 0


def find_headings(text):
    """Identify reviewable headings and refuse ambiguous document boundaries."""
    block = managed_block(text)
    headings = []
    position = 0
    fence = None
    in_comment = False
    paragraph = None
    front_matter = front_matter_end(text)
    for source in text.splitlines(keepends=True):
        start, position = position, position + len(source)
        line = source.rstrip('\r\n')
        if front_matter and start < front_matter:
            continue
        if block and block[0] <= start < block[1]:
            if start == block[0]:
                if fence or in_comment:
                    raise ValueError('kit-managed block inside a fence or comment')
                headings.append(Heading(start, 0, ''))
                paragraph = None
            continue
        match = FENCE.match(line)
        if fence:
            if match and match[1][0] == fence[0] and len(match[1]) >= len(fence) and not match[2].strip():
                fence = None
            continue
        if match and not in_comment:
            fence = match[1]
            paragraph = None
            continue
        visible, in_comment = uncomment(line, in_comment)
        if RAW_HTML_BLOCK.match(visible):
            raise ValueError('raw HTML block needs manual section mapping')
        heading = ATX.match(visible)
        if heading:
            title = re.sub(r'[ \t]+#+[ \t]*$', '', heading[3] or '').strip()
            headings.append(Heading(start, len(heading[2]), title, not heading[1], bool(heading[1])))
            paragraph = None
        elif (underline := SETEXT.match(visible)) and paragraph:
            offset, lines = paragraph
            headings.append(Heading(offset, 1 if underline[1][0] == '=' else 2, ' '.join(lines)))
            paragraph = None
        elif visible.strip() and not re.match(r'^\s|^[>#]|^[-+*]\s|^\d+[.)]\s', visible):
            if paragraph is None:
                paragraph = (start, [])
            paragraph[1].append(visible.strip())
        else:
            paragraph = None
    if fence or in_comment:
        raise ValueError('unclosed Markdown fence or comment')
    return headings


def read_optional(root, relative):
    path = layout.safe_path(root, relative)
    if not path.exists():
        return None
    if not path.is_file():
        raise ValueError(f'{relative} must be a regular file')
    return path.read_bytes().decode('utf-8')


def nested_guides(root, plan):
    paths = os.fsdecode(layout.git_output(root, 'ls-files', '-z', '--cached', '--others',
                                        '--exclude-standard', '--',
                                        ':(glob)**/AGENTS.md', ':(glob)**/CLAUDE.md'))
    guides = []
    for path in sorted(set(paths.split('\0')) - {'', ROOT_GUIDE, CLAUDE_GUIDE}):
        try:
            if (body := read_optional(root, path)) is not None:
                plan.nested.append(path)
                guides.append(body)
        except (ValueError, OSError) as exc:
            plan.nested.append(path)
            guides.append(None)
            plan.notes.append(f'{path} needs manual inspection ({exc})')
    return guides


def explicit_mappings(rules_path, moves):
    mappings = {}
    rules = Path(rules_path)
    for move in moves:
        title, separator, destination = move.partition('=')
        relative = Path(destination)
        key = title.strip().casefold()
        if not key or not separator or relative.suffix != '.md':
            raise ValueError('--move requires Heading=path/to/sheet.md')
        if (not relative.is_relative_to(rules) or '..' in relative.parts
                or destination != relative.as_posix()):
            raise ValueError(f'--move destination must be relative to the worktree and under the rules path {rules_path}')
        if relative.name.casefold() in (ROOT_GUIDE.casefold(), CLAUDE_GUIDE.casefold()):
            raise ValueError('--move destination must be a rule sheet, not a nested instruction guide')
        if key in mappings:
            raise ValueError(f'duplicate --move mapping for {title.strip()}')
        mappings[key] = destination
    return mappings


def link_markup(text):
    visible = COMMENT.sub('', text)
    return LINK_MARKUP.search(visible) or IMPORT.search(visible)


def visible_lines(text):
    end = front_matter_end(text)
    if end:
        _, newline, rest = text[end:].partition('\n')
        text = '\n' * (text.count('\n', 0, end) + bool(newline)) + rest
    return dict(checks.markdown_lines(checks.project_text(text, '\n')))


def reference_definitions(lines):
    definitions = {}
    for number, line in lines.items():
        if match := checks.DEFINITION.fullmatch(line):
            definitions.setdefault(checks.label_key(match[1]), []).append((number, match[2] or match[3]))
    return definitions


def routing_tables(text):
    lines = visible_lines(text)
    definitions = {key: entries[0][1] for key, entries in reference_definitions(lines).items()}
    section_headings = iter(heading for heading in find_headings(text) if 0 < heading.level <= 2)
    next_heading = next(section_headings, None)
    section = None
    offsets = [0]
    for line in text.splitlines(keepends=True):
        offsets.append(offsets[-1] + len(line))
    for number, line in lines.items():
        cells = checks.table_cells(line)
        header = checks.table_cells(lines.get(number - 1, ''))
        if not checks.table_delimiter(cells, header):
            continue
        while next_heading is not None and next_heading.start < offsets[number - 2]:
            section = next_heading
            next_heading = next(section_headings, None)
        rows = []
        end = number + 1
        while next_cells := checks.table_cells(lines.get(end, '')):
            if checks.table_delimiter(next_cells, cells):
                break
            rows.append(tuple(value for value, _ in checks.table_destinations(lines[end], next_cells, definitions)))
            end += 1
        yield RoutingTable(number - 2, end - 1, tuple(map(checks.label_key, header)), section, tuple(rows))


def sheet_target(root, value):
    if value is not None:
        try:
            target, _ = checks.target_path(root, ROOT_GUIDE, value)
            if target and checks.is_rule_file(target) and (root / target).is_file():
                return target
        except (OSError, ValueError):
            pass
    return None


def routing_heading(heading):
    return heading is not None and heading.level == 2 and checks.label_key(heading.title) == ROUTING_HEADING.casefold()


def column_role(column):
    if column in TASK_COLUMNS:
        return 'task'
    if column in GUIDE_COLUMNS:
        return 'guide'
    if column in DESCRIPTION_COLUMNS:
        return 'description'
    return column


def routing_candidates(root, text, preferred):
    candidates = []
    for table in routing_tables(text):
        title = checks.label_key(table.heading.title) if table.heading else ''
        columns = set(table.columns)
        if routing_heading(table.heading):
            priority = 3
        elif title in HISTORY_LABELS or columns & {'release', 'version', 'date'} and columns & {'notes', 'changes'}:
            continue
        elif title in ROUTING_LABELS:
            priority = 2
        else:
            roles = set(map(column_role, table.columns))
            priority = int('guide' in roles and (len(table.columns) == 1 or bool(roles & {'task', 'description'})))
        targets = tuple(tuple(sheet_target(root, value) for value in links) for links in table.rows)
        sheets = frozenset(target for row in targets for target in row if target is not None)
        if priority == 3 or priority == 2 and table.rows or priority == 1 and sheets:
            candidates.append(ExistingRouting(table, targets, sheets, priority))
    if preferred:
        matching = [candidate for candidate in candidates if candidate.priority == 3 or any(
            Path(target).is_relative_to(preferred) for target in candidate.sheets)]
        candidates = matching or candidates
    highest = max((candidate.priority for candidate in candidates), default=None)
    return [candidate for candidate in candidates if candidate.priority == highest]


def detected_directories(root, settings, sheets):
    counts = Counter(parent for target in sheets for parent in Path(target).parents if parent.parts)
    best = None
    paths = []
    def rank(path):
        return counts[path], path.name.casefold() in RULE_DIRECTORY_LABELS, len(path.parts)

    for path in sorted(counts, key=rank, reverse=True):
        score = rank(path)
        if best is not None and score != best:
            break
        try:
            layout.validate_settings(root, replace(settings, rules_path=path.as_posix()))
        except ValueError:
            continue
        best = score
        paths.append(path.as_posix())
    return sorted(paths)


def describe_candidates(plan, source, candidates):
    for candidate in candidates:
        title = candidate.table.heading.title if candidate.table.heading else ' / '.join(candidate.table.columns)
        targets = ', '.join(sorted(candidate.sheets)) or 'no local rule sheets'
        plan.notes.append(f'Routing candidate {source}:{candidate.table.start + 1} ({title}) links to {targets}')


def choose_routing(root, sources, settings, preferred, plan):
    candidates = {name: routing_candidates(root, text, preferred) for name, text in sources.items()}
    if any(len(options) > 1 for options in candidates.values()):
        plan.notes.append('Multiple routing tables need owner review. Select a rules directory with --rules-path if it identifies the intended table.')
        for name, options in candidates.items():
            describe_candidates(plan, name, options)
        return None
    selected = {name: options[0] for name, options in candidates.items() if options}
    sheets = {target for candidate in selected.values() for target in candidate.sheets if relocation.rule_file(target)}
    directories = ([preferred] if preferred and sheets and all(Path(target).is_relative_to(preferred) for target in sheets)
                   else detected_directories(root, settings, sheets))
    selected_path = directories[0] if len(directories) == 1 else None
    if len(directories) > 1 or (len(selected) > 1 and not all(
        not candidate.sheets or (selected_path and any(
            Path(target).is_relative_to(selected_path) for target in candidate.sheets))
        for candidate in selected.values()
    )):
        plan.notes.append('Routing directories need owner review' + (
            f' ({", ".join(directories)})' if directories else '') + '.')
        for name, candidate in selected.items():
            describe_candidates(plan, name, [candidate])
        return None
    if len(selected) > 1 and len({
        tuple(map(column_role, candidate.table.columns)) for candidate in selected.values() if candidate.table.rows
    }) > 1:
        plan.notes.append('The routing tables use different columns. Review their rows before merging.')
        for name, candidate in selected.items():
            describe_candidates(plan, name, [candidate])
        return None
    keys = {}
    for name, candidate in selected.items():
        lines = sources[name].splitlines()
        for index in range(candidate.table.start + 2, candidate.table.end):
            cells = checks.table_cells(lines[index])
            if not cells or not cells[0]:
                continue
            key = checks.label_key(cells[0])
            keys.setdefault(key, {}).setdefault(name, []).append(f'{name}:{index + 1} {lines[index].strip()}')
    conflicts = {key: sources for key, sources in keys.items() if len(sources) > 1}
    if conflicts:
        for key, owners in conflicts.items():
            plan.notes.append(f'Routing key {key!r} occurs in both guides. Review the rows before merging.')
            plan.notes.extend(row for rows in owners.values() for row in rows)
        return None
    return selected, selected_path


def standalone_claude(text):
    if FRONT_MATTER_OPEN.match(text):
        raise ValueError('may contain document front matter')
    find_headings(text)
    adapter = None
    if block := managed_block(text):
        start, end = block
        adapter = text[start:end]
        if not layout.is_adapter(adapter):
            raise ValueError('contains a managed block with provider-specific content')
        text = text[:start] + text[end:]
    lines = text.splitlines(keepends=True)
    imports = {number for number, line in checks.markdown_lines(text)
               if line.strip() == lines[number - 1].strip() == '@AGENTS.md'}
    prose = ''.join(line for number, line in enumerate(lines, 1) if number not in imports)
    return prose, adapter or (layout.adapter_text() if imports else None)


def remap_reference_line(line, visible, labels):
    definition = checks.DEFINITION.fullmatch(visible.rstrip('\r\n'))
    if definition:
        label = labels.get(checks.label_key(definition[1]))
        start, end = definition.span(1)
        return line[:start] + label + line[end:] if label else line

    parts = []
    cursor = 0
    for token in REFERENCE_TOKEN.finditer(visible):
        if ref := checks.REFERENCE_LINK.fullmatch(token[0]):
            key = checks.label_key(ref[2] or ref[1])
            label_end = token.start() + ref.end(1) + 1
        elif ref := checks.SHORTCUT_LINK.fullmatch(token[0]):
            key = checks.label_key(ref[1])
            label_end = token.end()
        else:
            continue
        if key in labels:
            parts.extend((line[cursor:label_end], f'[{labels[key]}]'))
            cursor = token.end()
    return ''.join(parts) + line[cursor:]


def merge_reference_labels(root_guide, legacy, plan):
    definitions = {}
    for name, source in ((ROOT_GUIDE, root_guide), (CLAUDE_GUIDE, legacy)):
        definitions[name] = reference_definitions(visible_lines(source))
        for key, entries in definitions[name].items():
            if len({value for _, value in entries}) > 1:
                candidates = ', '.join(f'{name}:{number} → {value}' for number, value in entries)
                plan.notes.append(f'Ambiguous Markdown reference [{key}]. Review {candidates}.')
                return None

    existing, incoming = definitions[ROOT_GUIDE], definitions[CLAUDE_GUIDE]
    reserved = existing.keys() | incoming.keys()
    labels = {}
    for key in sorted(incoming.keys() & existing.keys()):
        label = f'claude-{key}'
        suffix = 2
        while label in reserved:
            label = f'claude-{key}-{suffix}'
            suffix += 1
        labels[key] = label
        reserved.add(label)
        plan.notes.append(f'In migrated Claude prose, use [{label}] for [{key}] to retain its original destination.')
    if not labels:
        return legacy

    # Keep offsets aligned without rewriting commented references or fenced examples.
    masked = COMMENT.sub(lambda match: re.sub(r'[^\r\n]', ' ', match[0]), legacy)
    visible = visible_lines(legacy)
    return ''.join(remap_reference_line(line, mask, labels) if number in visible else line
                   for number, (line, mask) in enumerate(
                       zip(legacy.splitlines(keepends=True), masked.splitlines(keepends=True)), 1))


def linked_anchor(headings, references):
    fragments = {
        fragment.rstrip('.,;:') for fragment in FRAGMENT.findall(unquote(references).casefold())
    }
    for heading in headings:
        slug = re.sub(r'[^\w -]', '', heading.title.casefold()).replace(' ', '-')
        if slug and any(fragment == slug or fragment.startswith(slug + '-') for fragment in fragments):
            return True
    return False


def route_rows(rows, newline, *, single_column=False):
    lines = []
    for title, path in rows.items():
        label = re.sub(r'([\\[\]|*_<>~\x60])', r'\\\1', title)
        link = f'[{label}]({quote(path)})'
        columns = link if single_column else f'{label} | {link}'
        lines.append(f'| {columns} |{newline}')
    return ''.join(lines)


def table_bounds(text, table):
    lines = text.splitlines(keepends=True)
    start = sum(map(len, lines[:table.start]))
    end = sum(map(len, lines[:table.end]))
    return start, end


def preceding_routing_label(prefix, suffix, references):
    headings = find_headings(prefix)
    if headings:
        previous = headings[-1]
        heading_lines = prefix[previous.start:].splitlines()
        if (previous.level == 2 and previous.movable and checks.label_key(previous.title) in ROUTING_LABELS
                and '<!--' not in heading_lines[0] and not link_markup(heading_lines[0])
                and not any(line.strip() for line in heading_lines[1:])
                and references is not None and not linked_anchor([previous], prefix + suffix + references)):
            return previous
    return None


def table_contents(text, table, extra_rows, moved):
    start, end = table_bounds(text, table)
    body = text[start:end]
    newline = '\r\n' if body.partition('\n')[0].endswith('\r') else '\n'
    additions = extra_rows + route_rows(moved, newline, single_column=len(table.columns) == 1)
    if additions and not body.endswith('\n'):
        body += newline
    return body + additions


def adopt_table(text, table, body, references, plan):
    start, end = table_bounds(text, table)
    if routing_heading(table.heading):
        return text[:start] + body + text[end:]
    prefix = text[:start]
    if previous := preceding_routing_label(prefix, text[start:], references):
        prefix = prefix[:previous.start]
        if previous.title in plan.retained:
            plan.retained.remove(previous.title)
    newline = '\r\n' if body.partition('\n')[0].endswith('\r') else '\n'
    if prefix and prefix.splitlines()[-1].strip():
        prefix += newline
    return prefix + layout.ROUTING_HEADING + newline * 2 + body + text[end:]


def remove_table(text, table, references):
    start, end = table_bounds(text, table)
    prefix = text[:start]
    if previous := preceding_routing_label(prefix, text[start:], references):
        prefix = prefix[:previous.start]
    return prefix + text[end:]


def insert_into_routing(text, body):
    heading = next(heading for heading in find_headings(text) if routing_heading(heading))
    start = heading.start
    header_line, eol, remaining = text[start:].partition('\n')
    end = start + len(header_line) + len(eol)
    if not ATX.match(header_line):
        underline, eol, _ = remaining.partition('\n')
        end += len(underline) + len(eol)
    newline = '\r\n' if header_line.endswith('\r') else '\n'
    prefix = text[:end]
    if not prefix.endswith('\n'):
        prefix += newline
    suffix = text[end:]
    if suffix and not body.endswith('\n'):
        body += newline
    return prefix + newline + body + (newline + suffix.lstrip('\r\n') if suffix else '')


def route_text(root_guide, rows, rules_path):
    first_break = re.search(r'\r?\n', root_guide or '')
    newline = first_break[0] if first_break else '\n'
    template = layout.root_text(rules_path=rules_path)
    if root_guide is not None:
        _, marker, tail = template.partition(layout.ROUTING_HEADING)
        template = marker + tail
        if not template:
            raise ValueError('root scaffold is missing its instruction routing section')
    routing = newline.join(template.splitlines()) + newline + route_rows(rows, newline)
    return append_text(root_guide, routing, newline) if root_guide is not None else routing


def append_text(text, addition, newline='\n'):
    if not text:
        return addition
    separator = newline if text.endswith('\n') else newline * 2
    return text + separator + addition


def select_moves(root, source, headings, settings, explicit, references, plan, *, automatic):
    mappings = explicit
    if automatic and not mappings:
        mappings = {key: (Path(settings.rules_path) / filename).as_posix() for key, filename in DEFAULT_SHEETS.items()}
    sections = [heading for heading in headings if heading.level <= 2]
    counts = Counter(heading.title.casefold() for heading in sections if heading.level == 2)
    destinations = Counter(
        mappings[key].casefold() for key in counts if key in mappings
    )
    kit_block = managed_block(source)
    kept = []
    cursor = 0
    for index, heading in enumerate(sections):
        if heading.level != 2:
            continue
        title = heading.title or '(untitled H2)'
        key = heading.title.casefold()
        path = mappings.get(key)
        next_section = sections[index + 1] if index + 1 < len(sections) else None
        end = next_section.start if next_section else len(source)
        body = source[heading.start:end]
        reason = None
        if path:
            if routing_heading(heading):
                reason = 'the instruction routing section stays in the root guide'
            elif counts[key] != 1 or not heading.movable:
                reason = 'the heading is ambiguous'
            elif destinations[path.casefold()] != 1:
                reason = 'another section maps to the same rule sheet'
            elif next_section and next_section.indented:
                reason = 'the section ends at an ambiguous indented heading'
            elif next_section and next_section.level == 0 and source[
                kit_block[1]:sections[index + 2].start if index + 2 < len(sections) else len(source)
            ].strip():
                reason = 'project prose continues after the kit-managed block'
            elif link_markup(body):
                reason = 'the section contains a link, import, or inline HTML that needs manual review'
            elif references is None or linked_anchor(
                (item for item in headings if heading.start <= item.start < end),
                source[:heading.start] + source[end:] + '\n' + references,
            ):
                reason = 'a link to this heading may need manual rebasing'
            else:
                try:
                    if layout.safe_path(root, path).exists():
                        reason = f'{path} already exists'
                except ValueError as exc:
                    reason = str(exc)
        if not path and automatic and not explicit and set(re.findall(r'\w+', key)) & DEFAULT_SHEETS.keys():
            reason = 'the title does not identify a single role or area'
        if reason:
            plan.notes.append(f'{title} stays in {ROOT_GUIDE} ({reason})')
        if not path or reason:
            plan.retained.append(title)
            continue
        kept.append(source[cursor:heading.start])
        cursor = end
        plan.moved[title] = path
        plan.edit(path, None, body)
    for missing in sorted(explicit.keys() - counts.keys()):
        plan.notes.append(f'No root H2 matched the mapping for {missing}')
    kept.append(source[cursor:])
    return ''.join(kept)


def review_routing_rows(name, text, routing, rules_path, plan):
    lines = text.splitlines()
    for index, row in enumerate(routing.targets, routing.table.start + 2):
        cells = checks.table_cells(lines[index])
        if not cells or not cells[0] or not row or any(
            target is None or not Path(target).is_relative_to(rules_path) for target in row
        ):
            plan.notes.append(f'Routing row needs review and was preserved ({name}:{index + 1}): {lines[index].strip()}')


def remap_table(before, after, table):
    if before == after:
        return table
    lines = before.splitlines(keepends=True)
    original = lines[table.start:table.end]
    remaining = after.splitlines(keepends=True)
    title = table.heading.title if table.heading else None
    return next((candidate for candidate in routing_tables(after)
                 if (candidate.heading.title if candidate.heading else None) == title
                 and remaining[candidate.start:candidate.end] == original), None)


def integrate_tables(source, retained, legacy, selected, existing, references, plan):
    root_routing = selected.get(ROOT_GUIDE)
    claude_routing = selected.get(CLAUDE_GUIDE)
    root_table = remap_table(source, retained, root_routing.table) if root_routing else None
    if root_routing and root_table is None:
        raise ValueError('The routing table overlaps an ambiguous section move. Review the root guide.')
    claude_table = claude_routing.table if claude_routing else None

    if root_table:
        if claude_table and not root_table.rows:
            body = table_contents(legacy, claude_table, '', plan.moved)
            legacy = remove_table(legacy, claude_table, references)
        elif claude_table:
            additions = ''.join(legacy.splitlines(keepends=True)[claude_table.start + 2:claude_table.end])
            if additions and not additions.endswith('\n'):
                additions += '\n'
            legacy = remove_table(legacy, claude_table, references)
            body = table_contents(retained, root_table, additions, plan.moved)
        else:
            body = table_contents(retained, root_table, '', plan.moved)
        if existing and not routing_heading(root_table.heading):
            retained = insert_into_routing(remove_table(retained, root_table, references), body)
        else:
            retained = adopt_table(retained, root_table, body, references, plan)
    elif claude_table:
        body = table_contents(legacy, claude_table, '', plan.moved)
        if existing:
            retained = insert_into_routing(retained, body)
            legacy = remove_table(legacy, claude_table, references)
        else:
            legacy = adopt_table(legacy, claude_table, body, references, plan)
    return retained, legacy


def repository_documents(root, files):
    for path in files:
        if relocation.is_document(path) and not proposals.kit_owned(path):
            try:
                body = relocation.repository_text(root, path)
            except (UnicodeError, ValueError):
                continue
            if body is not None and '\0' not in body:
                yield path, body


def relocated_sheet_inventory(root, selected, source, destination, documents, plan):
    routed = {target for table in selected.values() for target in table.sheets}
    sheets = relocation.linked_sheets(root, source, routed, documents) if source else set()
    excluded = {path for path in (routed | sheets) if path not in documents or not relocation.rule_file(path)}
    if excluded:
        plan.notes.extend(f'Excluded routed sheet needs owner review: {path}' for path in sorted(excluded))
        return None
    if source and source != destination:
        other = sorted(path for path in documents if relocation.rule_file(path) and path not in sheets
                       and Path(path).is_relative_to(source))
        plan.notes.extend(f'Keep {path} in place (outside the routed sheet inventory).' for path in other)
    return sheets


def append_legacy(text, legacy):
    return append_text(text, '<!-- Migrated from CLAUDE.md -->\n\n' + legacy) if legacy and legacy.strip() else text


def plan_routing(source, retained, legacy, selected, existing, references, settings, plan):
    if selected:
        return integrate_tables(source or '', retained, legacy, selected, existing, references, plan)
    if not existing:
        return route_text(retained if source is not None else None, plan.moved, settings.rules_path), legacy
    if plan.moved:
        table = '| When | Read |\n| --- | --- |\n' + route_rows(plan.moved, '\n')
        retained = insert_into_routing(retained, table)
    return retained, legacy


def plan_anchor_rewrites(source, revised, legacy_source, legacy, incoming, plan):
    combined = append_legacy(revised, legacy)
    aliases = {ROOT_GUIDE: relocation.anchor_aliases(source, combined, revised)}
    originals = {ROOT_GUIDE: checks.anchors(source)}
    if legacy_source is not None:
        offset = combined[:-len(legacy)].count('\n') if legacy else 0
        aliases[CLAUDE_GUIDE] = relocation.anchor_aliases(legacy_source, combined, legacy, offset=offset)
        originals[CLAUDE_GUIDE] = checks.anchors(legacy_source)

    final_anchors = checks.anchors(combined)
    blocked = False
    for path, number, value, guide, fragment in incoming:
        new = aliases[guide].get(fragment)
        if new is None:
            if guide == CLAUDE_GUIDE or fragment in originals[guide] or fragment in final_anchors:
                plan.notes.append(f'{guide} anchor needs owner review ({path}:{number}): {value}')
                blocked = True
        elif guide == CLAUDE_GUIDE or new != fragment:
            plan.guide_anchors.setdefault(guide, {})[fragment] = new
            plan.notes.append(f'Rebase {guide} anchor {value} at {path}:{number} to AGENTS.md#{new}')
    if blocked:
        return None
    affected = {anchor for anchor in originals[ROOT_GUIDE] if aliases[ROOT_GUIDE].get(anchor) != anchor}
    external = {ROOT_GUIDE: affected} if affected else {}
    if legacy_source is not None:
        external[CLAUDE_GUIDE] = None
    return external


def relocate_sheets(root, plan, documents, source_dir, destination, external_guides):
    file_moves = plan.file_moves
    plan.emptied_directories = relocation.emptied_directories(root, file_moves, source_dir)
    directory_moves = relocation.directory_targets(plan.emptied_directories, file_moves, source_dir, destination)
    edits = {edit.path: edit for edit in plan.edits}
    plan.edits.clear()
    external, problems = set(), set()
    for path in sorted(documents.keys() | edits.keys()):
        if path in edits:
            before, after = edits[path].before, edits[path].after
        else:
            before = after = documents[path]
        if after is None:
            plan.edit(path, before, after)
            continue
        target = file_moves.get(path, path)
        # Root guide links already use their source-scoped anchor aliases.
        anchors = plan.guide_anchors if path not in (ROOT_GUIDE, CLAUDE_GUIDE) else {}
        revised = relocation.rewrite_links(after, path, target, file_moves, external,
                                           directory_moves=directory_moves, guide_anchors=anchors,
                                           removed=plan.emptied_directories, external_guides=external_guides,
                                           root=root, problems=problems)
        if target != path:
            plan.edit(path, before, None)
            plan.edit(target, None, revised)
        else:
            plan.edit(path, before, revised)
    if file_moves:
        plan.relocation_inventory, residual = relocation.audit_relocation(
            root, plan.edits, file_moves, plan.emptied_directories
        )
        problems.update(residual)
    if problems:
        plan.notes.extend(sorted(problems))
        return Plan(nested=plan.nested, notes=plan.notes)
    if proposals.ancestor_conflict([edit.path for edit in plan.edits]):
        raise ValueError('file edits contain duplicate or overlapping paths')
    if plan.emptied_directories:
        plan.notes.extend(f'Remove emptied directory {name}.' for name in plan.emptied_directories)
    if file_moves:
        plan.notes.append('Review and stage the moved paths separately after application.')
        plan.notes.append('External inbound links outside this checkout may need updates using the old and new sheet paths.')
    plan.notes.extend(f'External link needs review: {entry}' for entry in sorted(external))
    return plan


def migration_plan(root, *, moves=(), migrate_claude=False, rules_path=None, renames=()):
    """Calculate exact text edits for a Git worktree without writing files or state."""
    root = Path(root)
    plan = Plan()
    config = read_optional(root, layout.CONFIG_NAME)
    values = tomllib.loads(config) if config is not None else {}
    configured = layout.parse_settings(root, values) if config is not None else None
    settings = configured or layout.Settings()
    if settings.keep_existing_rules_path and renames:
        raise ValueError('keep_existing_rules_path cannot be used with --rename')
    preferred = rules_path if rules_path is not None else values.get('rules_path')
    before = read_optional(root, ROOT_GUIDE)
    claude = read_optional(root, CLAUDE_GUIDE)
    guides = nested_guides(root, plan)
    source = before or ''
    try:
        headings = find_headings(source)
    except ValueError as exc:
        plan.notes.append(f'{ROOT_GUIDE} needs manual review ({exc})')
        return plan
    existing = any(routing_heading(heading) for heading in headings)
    if existing:
        plan.notes.append(f'{ROOT_GUIDE} already has instruction routing')
    if before is not None:
        plan.notes.append('The root overview and shared guidance stay in AGENTS.md.')

    legacy = adapter = None
    if claude is not None and not layout.is_adapter(claude):
        try:
            if not migrate_claude:
                plan.notes.append(f'{CLAUDE_GUIDE} has standalone content. Review a conversion with --migrate-claude')
                return plan
            legacy, adapter = standalone_claude(claude)
        except ValueError as exc:
            plan.notes.append(f'{CLAUDE_GUIDE} needs manual migration ({exc})')
            return plan

    sources = {ROOT_GUIDE: source, CLAUDE_GUIDE: legacy or ''}
    choice = choose_routing(root, sources, settings, preferred, plan)
    if choice is None:
        return plan
    selected, source_path = choice
    routed = {target for table in selected.values() for target in table.sheets}
    complete = ('rules_path' in values and ROOT_GUIDE in selected
                and routing_heading(selected[ROOT_GUIDE].table.heading)
                and source_path == settings.rules_path and all(Path(path).is_relative_to(source_path) for path in routed))
    if settings.keep_existing_rules_path and source_path and rules_path not in (None, source_path):
        raise ValueError('keep_existing_rules_path conflicts with the --rules-path destination')
    destination = rules_path
    if destination is None:
        destination = settings.rules_path
        if source_path and not complete:
            destination = source_path if settings.keep_existing_rules_path else layout.Settings.rules_path
    settings = layout.validate_settings(root, replace(settings, rules_path=destination))

    files = set(relocation.repository_files(root))
    documents = dict(repository_documents(root, sorted(files)))
    sheets = relocated_sheet_inventory(root, selected, source_path, destination, documents, plan)
    if sheets is None:
        return plan
    if not source_path and renames:
        raise ValueError('--rename requires an identified topic-sheet directory')
    if source_path and (source_path != destination or renames):
        plan.file_moves = relocation.sheet_moves(root, files, sheets, source_path, destination, renames,
                                                completed=complete and source_path == destination)
    if proposals.ancestor_conflict([*plan.file_moves, *plan.file_moves.values()]):
        raise ValueError('file edits contain duplicate or overlapping paths')
    if plan.file_moves:
        plan.old_rules_path = source_path
        settings = replace(settings, legacy_ceiling_bytes=layout.relocated_ceilings(settings.legacy_ceiling_bytes,
                                                                                    plan.file_moves))

    if legacy is not None:
        unsupported = IMPORT.search(COMMENT.sub('', legacy)) if adapter or CLAUDE_GUIDE in selected else link_markup(legacy)
        if unsupported:
            plan.notes.append(f'{CLAUDE_GUIDE} needs manual migration (contains a link or import outside the routing table)')
            return Plan(nested=plan.nested, notes=plan.notes)
        legacy = merge_reference_labels(source, legacy, plan)
        if legacy is None:
            return Plan(nested=plan.nested, notes=plan.notes)

    reference_sources = documents | {ROOT_GUIDE: source}
    guide_names = {ROOT_GUIDE}
    if legacy is not None:
        reference_sources[CLAUDE_GUIDE] = legacy
        guide_names.add(CLAUDE_GUIDE)
    incoming = [(path, number, value, guide, fragment) for path, text in reference_sources.items()
                for number, value, guide, fragment in relocation.guide_references(text, path, guide_names)]
    references = None if None in guides else '\n'.join(f'#{fragment}' for _, _, _, _, fragment in incoming)
    retained = select_moves(root, source, headings, settings, explicit_mappings(settings.rules_path, moves),
                            references, plan,
                            automatic=not selected and not existing)
    if selected:
        plan.notes.append(f'Integrate existing instruction routing using {settings.rules_path}')
        for name, routing in selected.items():
            review_routing_rows(name, sources[name], routing, source_path or settings.rules_path, plan)

    try:
        revised, legacy_tail = plan_routing(before, retained, legacy, selected, existing, references, settings, plan)
        external_guides = plan_anchor_rewrites(source, revised, legacy, legacy_tail, incoming, plan)
        if external_guides is None:
            return Plan(nested=plan.nested, notes=plan.notes)
        if plan.guide_anchors:
            rewritten_source = (relocation.rewrite_links(source, ROOT_GUIDE, ROOT_GUIDE, {}, guide_anchors=plan.guide_anchors)
                                if before is not None else None)
            rewritten_retained = relocation.rewrite_links(retained, ROOT_GUIDE, ROOT_GUIDE, {}, guide_anchors=plan.guide_anchors)
            rewritten_legacy = (relocation.rewrite_links(legacy, CLAUDE_GUIDE, ROOT_GUIDE, {}, guide_anchors=plan.guide_anchors)
                                if legacy is not None else None)
            revised, legacy_tail = plan_routing(rewritten_source, rewritten_retained, rewritten_legacy, selected,
                                                existing, references, settings, plan)
    except ValueError as exc:
        plan.notes.append(str(exc))
        return Plan(nested=plan.nested, notes=plan.notes)

    if legacy_tail and legacy_tail.strip():
        revised = append_legacy(revised, legacy_tail)
        plan.notes.append(f'Original {CLAUDE_GUIDE} prose becomes shared in {ROOT_GUIDE}. Review provider-specific instructions.')
    plan.edit(ROOT_GUIDE, before, revised)
    if claude is None or legacy is not None:
        plan.edit(CLAUDE_GUIDE, claude, adapter or layout.adapter_text())
    if configured != settings:
        after = (f'rules_path = {json.dumps(settings.rules_path, ensure_ascii=False)}\n' + config
                 if config is not None and 'rules_path' not in values
                 and settings.legacy_ceiling_bytes == configured.legacy_ceiling_bytes else layout.config_text(settings))
        plan.edit(layout.CONFIG_NAME, config, after)
    if proposals.ancestor_conflict([*(edit.path for edit in plan.edits), *plan.file_moves, *plan.file_moves.values()]):
        raise ValueError('file edits contain duplicate or overlapping paths')
    if plan.file_moves or plan.guide_anchors or external_guides:
        return relocate_sheets(root, plan, documents, source_path, settings.rules_path, external_guides)
    return plan


def measurement(edit):
    def size(text):
        return None if text is None else len(text.encode('utf-8'))

    return {'path': edit.path, 'before_bytes': size(edit.before), 'after_bytes': size(edit.after)}


def run(args):
    if args.submit != bool(args.deliverable):
        raise ValueError('--submit and --deliverable must be provided together')
    if args.reissue and not args.submit:
        raise ValueError('--reissue requires --submit')
    root = layout.worktree_root(args.root).resolve()
    plan = migration_plan(root, moves=args.move, migrate_claude=args.migrate_claude,
                          rules_path=args.rules_path, renames=args.rename)
    diff = proposals.render_diff(plan.edits, file_moves=plan.file_moves)
    measurements = [measurement(edit) for edit in plan.edits]
    proposal = None
    if args.submit and plan.edits:
        proposal = proposals.submit(root, deliverable=args.deliverable, source='migration',
                                    source_ref='instructions-plan', edits=plan.edits, reissue=args.reissue,
                                    file_moves=plan.file_moves, old_rules_path=plan.old_rules_path,
                                    guide_anchors=plan.guide_anchors, emptied_directories=plan.emptied_directories,
                                    relocation_inventory=plan.relocation_inventory,
                                    migration_notes=plan.notes if plan.file_moves or plan.guide_anchors else ())
    if args.json:
        report = {**asdict(plan), 'measurements': measurements, 'diff': diff}
        if proposal is not None:
            report['proposal'] = proposal
        print(json.dumps(report, ensure_ascii=False))
        return
    print('Instruction migration plan')
    for title, path in plan.moved.items():
        print(f'  Move {title} to {path}')
    for title in plan.retained:
        print(f'  Keep {title} in {ROOT_GUIDE}')
    for path in plan.nested:
        print(f'  Keep nested guide {path}')
    for note in plan.notes:
        print(f'  {note}')
    for entry in measurements:
        before = 'new' if entry['before_bytes'] is None else f'{entry["before_bytes"]} bytes'
        print(f'  {entry["path"]} ({before} → {entry["after_bytes"]} bytes)')
    if diff:
        print(diff, end='' if diff.endswith('\n') else '\n')
    else:
        print('No file edits proposed.')
    if proposal is not None:
        print(f'Proposal {proposal["id"]} for {proposal["deliverable"]} is {proposal["status"]}.')


def register(subparsers):
    parser = subparsers.add_parser('plan', help='preview an instruction layout migration')
    parser.add_argument('--root', '--project', type=Path, default=Path.cwd(), metavar='PATH')
    parser.add_argument('--rules-path', metavar='PATH', help='override the rule-sheet destination directory')
    parser.add_argument('--rename', action='append', default=[], metavar='OLD=NEW',
                        help='rename a topic sheet. Repeat to rename multiple sheets')
    parser.add_argument('--move', action='append', default=[], metavar='HEADING=PATH',
                        help='map a root H2 to a rule sheet. Repeat to map multiple sections')
    parser.add_argument('--migrate-claude', action='store_true',
                        help='include standalone root Claude instructions in the shared root guide')
    parser.add_argument('--json', action='store_true', help='show the plan as JSON')
    parser.add_argument('--submit', action='store_true', help='queue the displayed edits for review')
    parser.add_argument('--reissue', action='store_true',
                        help='submit an identical discarded or invalidated batch for another review')
    parser.add_argument('--deliverable', type=slug, metavar='SLUG', help='Work Board deliverable for --submit')
    parser.set_defaults(func=run)
