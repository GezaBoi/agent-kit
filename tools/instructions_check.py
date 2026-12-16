"""Read-only validation of the repository-local instruction layout."""
from collections import deque
import json
from pathlib import Path
import os
import re
import subprocess
from urllib.parse import unquote, urlsplit

from generate import BEGIN, END
from sync import digest, state_path
from tools.instructions_layout import (CONFIG_NAME, ROUTING_HEADING, DuplicateDecisionID, decision_records,
                                       git_output, is_adapter, is_reserved_path, load_settings, safe_path)


EXCLUDED_DIRS = {'.agent-kit', '.git', '.venv', '__pycache__', 'build', 'dist', 'generated',
                 'node_modules', 'vendor'}
DESTINATION = r'(?:<([^>]+)>|((?:[^\s()<>]|\((?:[^\s()<>]|\([^\s()<>]*\))*\))+))'
TITLE = r'''(?:\s+(?:"[^"]*"|'[^']*'))?'''
DEFINITION = re.compile(r'^ {0,3}\[([^\]]+)\]:\s*' + DESTINATION + TITLE + r'\s*$')
INLINE_LINK = re.compile(r'(?<!!)\[[^\]\n]+\]\(\s*' + DESTINATION + TITLE + r'\s*\)')
REFERENCE_LINK = re.compile(r'(?<!!)\[([^\]\n]+)\]\[([^\]\n]*)\]')
SHORTCUT_LINK = re.compile(r'(?<!!)\[([^\]\n]+)\](?!\(|\[)')
SEE_PATH = re.compile(r'\bsee\s+`([^\s`#]+\.md(?:#[^\s`]*)?|[^\s`#]*#[^\s`]+)`', re.I)
BARE_SEE = re.compile(r'''\bsee\s*:?\s+([^\s`\[\]<>()"'*]+)''', re.I)
BARE_MARKDOWN_TARGET = re.compile(r'[^#]+\.md(?:#[^#]+)?', re.I)

INLINE_CODE = re.compile(r'(`+).*?\1')
FENCE = re.compile(r'^ {0,3}(`{3,}|~{3,})(.*)$')
HEADING = re.compile(r'^ {0,3}(#{1,6})\s+(.+?)\s*#*\s*$')
HTML_ANCHOR = re.compile(r'''\b(?:id|name)=["']([^"']+)["']''')
PAIR_NAMES = ('AGENTS.md', 'CLAUDE.md')
OVERRIDE = 'AGENTS.override.md'
TABLE_DELIMITER = re.compile(r':?-{3,}:?')
SETEXT = re.compile(r'^ {0,3}(=+|-+)[ \t]*$')
PATH_CELL = re.compile(r'(?:(`+)([^\s`]+)\1|([^\s`<>\[\]()]+))$')
MARKDOWN_PATH = re.compile(r'[^#]+\.md(?:#[^#]+)?', re.I)


def error_report(code, path, message):
    return {'ok': False, 'root_instruction': None, 'root_sizes': {}, 'sizes': {},
            'root_budget_bytes': None, 'warning_percent': None, 'rules': [],
            'reachable_rules': [],
            'diagnostics': [{'severity': 'error', 'code': code, 'path': path, 'message': message}]}


def project_text(text, replacement=''):
    """Omit a generated block, optionally preserving its line count."""
    if BEGIN not in text and END not in text:
        return text
    if text.count(BEGIN) != 1 or text.count(END) != 1 or text.index(BEGIN) > text.index(END):
        raise ValueError('malformed generated section')
    start, end = text.index(BEGIN), text.index(END) + len(END)
    before, after = text[:start], text[end:]
    if replacement:
        return before + replacement * text.count('\n', start, end) + after
    newline = '\r\n' if after.startswith('\r\n') else '\n'
    if after.startswith(newline):
        after = after[len(newline):]
    if not after and before.endswith(newline * 2):
        before = before[:-len(newline)]
    return before + after


def markdown_lines(text):
    fence = None
    in_comment = False
    for number, line in enumerate(text.splitlines(), 1):
        if fence:
            marker = FENCE.match(line)
            if marker and marker[1][0] == fence[0] and len(marker[1]) >= len(fence) and not marker[2].strip():
                fence = None
            continue
        if in_comment:
            _, closing, line = line.partition('-->')
            if not closing:
                continue
            in_comment = False
        while '<!--' in line:
            before, _, comment = line.partition('<!--')
            _, closing, after = comment.partition('-->')
            line = before + after
            if not closing:
                in_comment = True
                break
        if marker := FENCE.match(line):
            fence = marker[1]
        elif not line.startswith(('    ', '\t')):
            yield number, line


def label_key(label):
    return ' '.join(label.casefold().split())


def destinations(line, definitions):
    """Yield typed destinations and report unresolved explicit references."""
    for match in SEE_PATH.finditer(line):
        yield match[1], None
    masked = INLINE_CODE.sub('', line)
    for match in BARE_SEE.finditer(masked):
        token = match[1].rstrip('.,;:!?')
        if BARE_MARKDOWN_TARGET.fullmatch(token):
            yield token, None
    for match in INLINE_LINK.finditer(masked):
        yield match[1] or match[2], None
    masked = INLINE_LINK.sub('', masked)
    for match in REFERENCE_LINK.finditer(masked):
        key = label_key(match[2] or match[1])
        yield definitions.get(key), key
    masked = REFERENCE_LINK.sub('', masked)
    for match in SHORTCUT_LINK.finditer(masked):
        if key := definitions.get(label_key(match[1])):
            yield key, None


def table_cells(line):
    cells = re.split(r'(?<!\\)\|', line.strip())
    if len(cells) == 1:
        return []
    start = int(not cells[0])
    end = len(cells) - int(not cells[-1])
    return [cell.strip() for cell in cells[start:end]]


def table_delimiter(cells, previous):
    return (bool(cells) and len(previous) == len(cells)
            and all(TABLE_DELIMITER.fullmatch(cell) for cell in cells))


def table_destinations(line, cells, definitions):
    yield from destinations(line, definitions)
    for cell in cells:
        if match := PATH_CELL.fullmatch(cell):
            path = match[2] or match[3]
            if MARKDOWN_PATH.fullmatch(path):
                yield path, None


def generated_private_override(root, text):
    try:
        common = Path(os.fsdecode(git_output(root, 'rev-parse', '--path-format=absolute',
                                              '--git-common-dir')).rstrip('\n')).resolve()
        receipt = state_path(common, root.resolve())
        if receipt.is_symlink() or receipt.parent.is_symlink():
            return False
        state = json.loads(receipt.read_bytes())
        outputs = state.get('outputs') if isinstance(state, dict) else None
        if not (isinstance(outputs, dict) and state.get('mode') == 'private'
                and outputs.get(OVERRIDE) == digest(text.encode('utf-8'))):
            return False
        if git_output(root, 'ls-files', '--cached', '-z', '--', OVERRIDE):
            return False
        return git_output(root, 'check-ignore', '--', OVERRIDE) == os.fsencode(OVERRIDE) + b'\n'
    except (OSError, ValueError, subprocess.CalledProcessError):
        return False


def anchor_positions(text):
    found = set()
    previous = ''
    for number, line in markdown_lines(text):
        heading = HEADING.match(line)
        title = heading[2] if heading else previous if re.fullmatch(r' {0,3}(?:=+|-+)\s*', line) else ''
        previous = line.strip() if not heading and not title else ''
        if title:
            title = re.sub(r'\[([^\]]+)\]\([^)]*\)', r'\1', title).lower()
            slug = re.sub(r'[^\w -]', '', title).replace(' ', '-')
            anchor, occurrence = slug, 0
            while anchor in found:
                occurrence += 1
                anchor = f'{slug}-{occurrence}'
            found.add(anchor)
            yield number, anchor
        if '<' in line:
            for anchor in HTML_ANCHOR.findall(line):
                found.add(anchor)
                yield number, anchor


def anchors(text):
    return {anchor for _, anchor in anchor_positions(text)}


def target_path(root, source, value):
    url = urlsplit(value)
    if url.scheme or url.netloc:
        return None, ''
    relative = unquote(url.path, errors='strict')
    if relative.startswith('/') or url.query:
        raise ValueError('use a relative path without a query string')
    start = root / source
    if relative:
        start = start.parent
        for part in relative.split('/'):
            if part == '..':
                if start == root:
                    raise ValueError('path escapes the worktree')
                start = start.parent
            elif part not in ('', '.'):
                start = safe_path(root, (start / part).relative_to(root))
    target = root if start == root else safe_path(root, start.relative_to(root))
    fragment = unquote(url.fragment, errors='strict')
    if not target.is_file() and (fragment or not target.is_dir()):
        raise ValueError('target file does not exist')
    return target.relative_to(root).as_posix(), fragment


def nested_inventory(root):
    pathspec = [f':(glob)**/{name}' for name in (*PAIR_NAMES, OVERRIDE)]
    pathspec.extend(f':(exclude,glob)**/{name}/**' for name in sorted(EXCLUDED_DIRS))
    inventory = git_output(root, 'ls-files', '-z', '--cached', '--others',
                           '--exclude-standard', '--', *pathspec)
    return {name for name in os.fsdecode(inventory).split('\0') if '/' in name}


def is_rule_file(relative):
    path = Path(relative)
    return (path.name.lower().endswith('.md') and path.name not in (*PAIR_NAMES, OVERRIDE)
            and not is_reserved_path(relative))


def rule_inventory(root, path):
    for directory, subdirs, files in os.walk(path, followlinks=False):
        subdirs[:] = sorted(name for name in subdirs if name.casefold() not in EXCLUDED_DIRS)
        for name in sorted(files):
            relative = (Path(directory) / name).relative_to(root).as_posix()
            if is_rule_file(relative):
                yield relative


class Check:
    def __init__(self, root, settings):
        self.root = root
        self.settings = settings
        self.rules = set(rule_inventory(root, safe_path(root, settings.rules_path)))
        self.diagnostics = []
        self.documents = {}
        self.sizes = {}
        self.anchor_cache = {}

    def add(self, code, path, message, *, line=None, severity='error'):
        issue = dict(severity=severity, code=code, path=path, message=message)
        if line is not None:
            issue['line'] = line
        self.diagnostics.append(issue)

    def read(self, name):
        if name not in self.documents:
            text = None
            try:
                path = safe_path(self.root, name)
                if path.is_file():
                    data = path.read_bytes()
                    text = data.decode('utf-8')
                    project = project_text(text) if name != OVERRIDE else text
                    size = len(project.encode('utf-8')) if Path(name).name == 'AGENTS.md' else len(data)
                    self.documents[name] = (text, size)
                    return self.documents[name]
                if path.exists():
                    raise ValueError('expected a regular file')
            except (OSError, ValueError) as error:
                self.add('invalid_instruction', name, str(error))
            self.documents[name] = (None, None)
        return self.documents[name]

    def check_pair(self, agents, claude, inventory=None):
        canonical = self.read(agents)[0] if inventory is None or agents in inventory else None
        adapter = self.read(claude)[0] if inventory is None or claude in inventory else None
        if canonical is None and adapter is None and '/' in agents:
            return False
        for name, partner, text in ((agents, claude, canonical), (claude, agents, adapter)):
            if text is None:
                self.add('uncovered_provider_file', partner if '/' in partner else name,
                         f'expected {name} alongside {partner}')
        if adapter is not None and not is_adapter(adapter):
            self.add('invalid_adapter', claude, 'expected a pure @AGENTS.md adapter for this directory')
        return canonical is not None

    def link(self, source, line, destination, reference, route=False):
        code = 'invalid_route' if route else 'invalid_reference'
        if destination is None:
            self.add('undefined_reference', source, f'undefined Markdown reference [{reference}]', line=line)
            return None
        try:
            target, fragment = target_path(self.root, source, destination)
            if route and target not in self.rules:
                raise ValueError('routing targets must be live Markdown rule files')
            if target and fragment:
                if target not in self.anchor_cache:
                    text = safe_path(self.root, target).read_text(encoding='utf-8')
                    self.anchor_cache[target] = anchors(text)
                if fragment not in self.anchor_cache[target]:
                    self.add('missing_anchor', source, f'{destination}: anchor does not exist', line=line)
                    return None
            return target, fragment
        except (OSError, ValueError) as error:
            self.add(code, source, f'{destination}: {error}', line=line)
            return None

    def references(self, name, *, routes=False):
        text, _ = self.read(name)
        if text is None:
            return set()
        lines = list(markdown_lines(text if name == OVERRIDE else project_text(text, '\n')))
        definitions = {}
        for number, line in lines:
            if match := DEFINITION.fullmatch(line):
                key = label_key(match[1])
                if key in definitions:
                    self.add('duplicate_reference', name, f'duplicate Markdown reference [{key}]', line=number)
                else:
                    definitions[key] = match[2] or match[3]
        active = found = in_table = False
        previous, previous_number, previous_line = [], 0, ''
        route_keys, edges = set(), set()
        for number, line in lines:
            if DEFINITION.fullmatch(line):
                continue
            consecutive = number == previous_number + 1
            if routes:
                heading = HEADING.match(line)
                if heading and len(heading[1]) <= 2:
                    active = len(heading[1]) == 2 and f'## {heading[2]}'.casefold() == ROUTING_HEADING.casefold()
                elif (consecutive and previous_line.strip() and '|' not in previous_line
                      and not HEADING.match(previous_line) and (underline := SETEXT.fullmatch(line))):
                    active = underline[1][0] == '-' and f'## {previous_line.strip()}'.casefold() == ROUTING_HEADING.casefold()
                found |= active
            cells = table_cells(line) if active else []
            delimiter = consecutive and table_delimiter(cells, previous)
            is_row = active and consecutive and in_table and bool(cells) and not delimiter
            in_table = delimiter or is_row
            previous, previous_number, previous_line = cells, number, line
            links = list(table_destinations(line, cells, definitions) if is_row else destinations(line, definitions))
            if is_row:
                key = label_key(cells[0])
                if not key or not links:
                    self.add('invalid_route', name, 'each routing row needs a key and a rule link or path', line=number)
                if key in route_keys:
                    self.add('duplicate_route', name, f'duplicate routing key {cells[0]!r}', line=number)
                route_keys.add(key)
            for value, reference in links:
                result = self.link(name, number, value, reference, route=is_row)
                if result and result[0] in self.rules and (is_row or not routes):
                    edges.add(result[0])
        if routes and not found:
            self.add('missing_routing', name, f'expected {ROUTING_HEADING}')
        return edges

    def reach(self, entries, graph):
        reached = set()
        queue = deque(sorted(entries))
        while queue:
            name = queue.popleft()
            if name not in reached:
                reached.add(name)
                queue.extend(sorted(graph[name] - reached))
        return reached

    def budget(self, name, category):
        _, size = self.read(name)
        if size is None:
            return
        self.sizes[name] = size
        limit = getattr(self.settings, f'{category}_budget_bytes')
        ceiling = max(limit, self.settings.legacy_ceiling_bytes.get(name, limit))
        if size > ceiling:
            remedy = ('Keep active instructions intact when splitting or focusing this file. '
                      'Move superseded material to the archive.')
            self.add(f'{category}_budget_exceeded', name, f'{size} bytes exceeds {ceiling} bytes. {remedy}')
        elif size > limit:
            self.add('legacy_budget_warning', name,
                     f'{size} bytes exceeds the {limit}-byte budget within the recorded {ceiling}-byte ceiling',
                     severity='warning')
        elif size * 100 >= limit * self.settings.warning_percent:
            self.add(f'{category}_budget_warning', name, f'{size} of {limit} bytes used', severity='warning')

    def effective_instruction(self, canonical, override):
        override_text, _ = self.read(override)
        if not override_text or not override_text.strip():
            return canonical
        # Private sync owns the entire root override, including its copy of AGENTS.md.
        if override == OVERRIDE and generated_private_override(self.root, override_text):
            return canonical
        canonical_text, _ = self.read(canonical)
        if canonical_text is not None:
            base = project_text(canonical_text).strip().splitlines()
            local = override_text if override == OVERRIDE else project_text(override_text)
            if base != local.strip().splitlines():
                self.add('stale_override', override, f'Project text differs from {canonical}. '
                         'Align the override with the project instructions in its directory.')
        return override

    def check_decisions(self):
        try:
            decision_records(self.root, self.settings)
        except DuplicateDecisionID as error:
            self.add('duplicate_decision_id', self.settings.decisions_path, str(error))
        except (OSError, ValueError) as error:
            self.add('invalid_decision_register', self.settings.decisions_path, str(error))

    def run(self):
        canonical, adapter = PAIR_NAMES
        self.check_pair(canonical, adapter)
        effective = self.effective_instruction(canonical, OVERRIDE)
        self.check_decisions()

        entries = [canonical] if effective == canonical else [canonical, effective]
        root_sizes = {name: size for name in entries if (size := self.read(name)[1]) is not None}
        for name in entries:
            self.budget(name, 'root')

        graph = {}
        for name in sorted(self.rules):
            category = 'index' if Path(name).name.casefold() in {'index.md', 'readme.md'} else 'rule'
            self.budget(name, category)
            graph[name] = self.references(name)
        reachable = set(self.rules)
        for name in entries:
            reached = self.reach(self.references(name, routes=True), graph)
            for rule in sorted(self.rules - reached):
                self.add('unreachable_rule', rule, f'no routing path from {name}')
            reachable &= reached

        inventory = nested_inventory(self.root)
        directories = {Path(name).parent for name in inventory}
        for directory in sorted(directories):
            agents, claude, override = ((directory / name).as_posix() for name in (*PAIR_NAMES, OVERRIDE))
            paired = self.check_pair(agents, claude, inventory)
            nested_effective = self.effective_instruction(agents, override)
            if paired:
                self.budget(agents, 'nested')
                self.references(agents)
            if nested_effective == override:
                if agents not in inventory and claude not in inventory:
                    self.add('uncovered_provider_file', override, f'expected {agents} and {claude} beside the override')
                self.budget(override, 'nested')
                self.references(override)
        diagnostics = sorted(self.diagnostics, key=lambda issue: (
            issue['path'], issue.get('line', 0), issue['code'], issue['message']))
        return {'ok': not any(issue['severity'] == 'error' for issue in diagnostics),
                'root_instruction': effective, 'root_sizes': root_sizes, 'sizes': self.sizes,
                'root_budget_bytes': self.settings.root_budget_bytes,
                'warning_percent': self.settings.warning_percent,
                'rules': sorted(self.rules), 'reachable_rules': sorted(reachable), 'diagnostics': diagnostics}


def check(root):
    root = Path(root)
    try:
        settings = load_settings(root, required=False)
    except (OSError, ValueError) as error:
        return error_report('invalid_config', CONFIG_NAME, str(error))
    if settings is None:
        return error_report('missing_config', CONFIG_NAME,
                            'run agent-kit instructions init to opt in to an instruction layout')
    try:
        return Check(root, settings).run()
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        return error_report('check_failed', CONFIG_NAME, str(error))
