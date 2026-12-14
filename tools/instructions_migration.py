"""Read-only migration plans and explicit submission to the proposal queue."""

from collections import Counter
from dataclasses import asdict, dataclass, field, replace
import json
import os
from pathlib import Path
import re
from urllib.parse import quote, unquote

from generate import BEGIN, END
from tools import instructions_check as checks
from tools import instructions_layout as layout
from tools import instructions_proposals as proposals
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


@dataclass
class Plan:
    edits: list[proposals.Edit] = field(default_factory=list)
    moved: dict[str, str] = field(default_factory=dict)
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
    rows: tuple[tuple[str | None, ...], ...]


@dataclass(frozen=True)
class ExistingRouting:
    table: RoutingTable
    targets: tuple[tuple[str | None, ...], ...]
    rules_path: str
    matched_sheets: int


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


def routing_tables(text):
    lines = visible_lines(text)
    definitions = {}
    for line in lines.values():
        if match := checks.DEFINITION.fullmatch(line):
            definitions.setdefault(checks.label_key(match[1]), match[2] or match[3])

    for number, line in lines.items():
        cells = checks.table_cells(line)
        if not checks.table_delimiter(cells, checks.table_cells(lines.get(number - 1, ''))):
            continue
        rows = []
        end = number + 1
        while next_cells := checks.table_cells(lines.get(end, '')):
            if checks.table_delimiter(next_cells, cells):
                break
            rows.append(tuple(value for value, _ in checks.destinations(lines[end], definitions)))
            end += 1
        if rows:
            yield RoutingTable(number - 2, end - 1, tuple(rows))


def sheet_target(root, value):
    if value is not None:
        try:
            target, _ = checks.target_path(root, ROOT_GUIDE, value)
            if (target and checks.is_rule_file(target) and (root / target).is_file()
                    and not set(Path(target).parent.parts) & checks.EXCLUDED_DIRS):
                return target
        except (OSError, ValueError):
            pass
    return None


def routing_layout(root, source, settings, preferred):
    candidates = []
    for table in routing_tables(source):
        targets = tuple(tuple(sheet_target(root, value) for value in links) for links in table.rows)
        sheets = {target for row in targets for target in row if target is not None}
        if not sheets:
            continue
        counts = Counter(parent for target in sorted(sheets) for parent in Path(target).parents
                         if parent.parts)
        if preferred is not None:
            candidates.append(ExistingRouting(table, targets, preferred, counts[Path(preferred)]))
            continue
        for path in sorted(counts, key=lambda path: (-counts[path], -len(path.parts), path.as_posix())):
            try:
                layout.validate_settings(root, replace(settings, rules_path=path.as_posix()))
            except ValueError:
                continue
            candidates.append(ExistingRouting(table, targets, path.as_posix(), counts[path]))
            break
    return max(candidates, key=lambda candidate: candidate.matched_sheets, default=None)


def standalone_claude(text):
    if FRONT_MATTER_OPEN.match(text):
        raise ValueError('may contain document front matter')
    if any(heading.title.casefold() == ROUTING_HEADING.casefold() for heading in find_headings(text)):
        raise ValueError('contains an existing instruction routing heading')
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


def adopt_table(text, table, rows, references, plan):
    lines = text.splitlines(keepends=True)
    start = sum(map(len, lines[:table.start]))
    end = sum(map(len, lines[:table.end]))
    newline = '\r\n' if lines[table.start].endswith('\r\n') else '\n'
    prefix = text[:start]
    headings = find_headings(prefix)
    if headings:
        previous = headings[-1]
        heading_lines = prefix[previous.start:].splitlines()
        if (previous.level == 2 and previous.movable and not link_markup(heading_lines[0])
                and not any(line.strip() for line in heading_lines[1:])
                and references is not None and not linked_anchor([previous], text[start:] + prefix + references)):
            prefix = prefix[:previous.start]
            if previous.title in plan.retained:
                plan.retained.remove(previous.title)
    if prefix and prefix.splitlines()[-1].strip():
        prefix += newline
    routing = prefix + layout.ROUTING_HEADING + newline * 2 + text[start:end]
    if rows and not routing.endswith('\n'):
        routing += newline
    single_column = len(checks.table_cells(lines[table.start + 1])) == 1
    return routing + route_rows(rows, newline, single_column=single_column) + text[end:]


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
            if counts[key] != 1 or not heading.movable:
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


def migration_plan(root, *, moves=(), migrate_claude=False, rules_path=None):
    """Calculate exact text edits for a Git worktree without writing files or state."""
    root = Path(root)
    plan = Plan()
    configured = layout.load_settings(root, required=False)
    settings = configured or layout.Settings()
    preferred = rules_path if rules_path is not None else configured.rules_path if configured else None
    before = read_optional(root, ROOT_GUIDE)
    claude = read_optional(root, CLAUDE_GUIDE)
    guides = nested_guides(root, plan)
    try:
        headings = find_headings(before or '')
    except ValueError as exc:
        plan.notes.append(f'{ROOT_GUIDE} needs manual review ({exc})')
        return plan
    if any(heading.level == 2 and heading.title.casefold() == ROUTING_HEADING.casefold()
           for heading in headings):
        plan.notes.append(f'{ROOT_GUIDE} already has instruction routing')
        return plan

    if before is not None:
        plan.notes.append('The root overview and shared guidance stay in AGENTS.md.')

    legacy = adapter = None
    if claude is not None:
        try:
            if not layout.is_adapter(claude.replace('\r\n', '\n')):
                if not migrate_claude:
                    plan.notes.append(f'{CLAUDE_GUIDE} has standalone content. Review a conversion with --migrate-claude')
                    return plan
                legacy, adapter = standalone_claude(claude)
        except ValueError as exc:
            plan.notes.append(f'{CLAUDE_GUIDE} needs manual migration ({exc})')
            return plan

    root_routing = routing_layout(root, before or '', settings, preferred)
    legacy_routing = routing_layout(root, legacy or '', settings, preferred)
    if legacy is not None:
        lines = legacy.splitlines(keepends=True)
        if legacy_routing:
            table = legacy_routing.table
            lines = [line for line in lines[:table.start] + lines[table.end:]
                     if not checks.DEFINITION.fullmatch(line.rstrip('\r\n'))]
        prose = ''.join(lines)
        unsupported = IMPORT.search(COMMENT.sub('', prose)) if adapter else link_markup(prose)
        if unsupported:
            plan.notes.append(f'{CLAUDE_GUIDE} needs manual migration (contains a link or import outside the routing table)')
            return plan

    routing = root_routing or legacy_routing
    selected = preferred if preferred is not None else routing.rules_path if routing else settings.rules_path
    settings = layout.validate_settings(root, replace(settings, rules_path=selected))
    explicit = explicit_mappings(settings.rules_path, moves)

    # A nested link to AGENTS.md might point to its local guide. Treat it as
    # a possible root reference unless it can be ruled out without rebasing.
    references = None if None in guides else '\n'.join(
        text for text in [*guides, claude or ''] if 'agents.md#' in unquote(text).casefold()
    )
    retained = select_moves(root, before or '', headings, settings, explicit, references, plan, automatic=routing is None)
    if routing:
        table = routing.table
        guide = before if root_routing else legacy
        lines = guide.splitlines(keepends=True)
        plan.notes.append(f'Convert the existing routing table to {layout.ROUTING_HEADING} using {settings.rules_path}')
        for index, row in enumerate(routing.targets, table.start + 2):
            key = checks.table_cells(lines[index])[0]
            if not key or not row or any(target is None or not Path(target).is_relative_to(settings.rules_path)
                                         for target in row):
                plan.notes.append(f'Routing row needs review and was preserved: {lines[index].strip()}')
        if root_routing:
            original_table = lines[table.start:table.end]
            remaining_lines = retained.splitlines(keepends=True)
            table = next((candidate for candidate in routing_tables(retained)
                          if remaining_lines[candidate.start:candidate.end] == original_table), None)
            if table is None:
                plan.notes.append('The routing table overlaps an ambiguous section move. Review the root guide.')
                return Plan(nested=plan.nested, notes=plan.notes)
            revised = adopt_table(retained, table, plan.moved, references, plan)
        else:
            revised = retained
            legacy = adopt_table(legacy, table, plan.moved, references, plan)
    else:
        revised = route_text(retained if before is not None else None, plan.moved, settings.rules_path)
    if legacy is not None:
        revised = append_text(revised, '<!-- Migrated from CLAUDE.md -->\n\n' + legacy)
        plan.notes.append(f'Original {CLAUDE_GUIDE} prose becomes shared in {ROOT_GUIDE}. Review provider-specific instructions.')
    plan.edit(ROOT_GUIDE, before, revised)
    if claude is None or legacy is not None:
        plan.edit(CLAUDE_GUIDE, claude, adapter or layout.adapter_text())
    if configured != settings:
        plan.edit(layout.CONFIG_NAME, read_optional(root, layout.CONFIG_NAME), layout.config_text(settings))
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
    plan = migration_plan(root, moves=args.move, migrate_claude=args.migrate_claude, rules_path=args.rules_path)
    diff = proposals.render_diff(plan.edits)
    measurements = [measurement(edit) for edit in plan.edits]
    proposal = None
    if args.submit and plan.edits:
        proposal = proposals.submit(root, deliverable=args.deliverable, source='migration',
                                    source_ref='instructions-plan', edits=plan.edits, reissue=args.reissue)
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
    parser.add_argument('--rules-path', metavar='PATH', help='override the detected rule-sheet directory')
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
