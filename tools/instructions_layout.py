"""Configuration and scaffold for repository-local instructions."""
from dataclasses import asdict, dataclass, field
import json
import math
import os
from pathlib import Path, PureWindowsPath
import re
import subprocess
import tomllib
from urllib.parse import quote

from generate import BEGIN, END, GUIDE, ROLES, SKILL_DIRS, section, skill_path


CONFIG_NAME = '.agent-kit-instructions.toml'
ROUTING_HEADING = '## Instruction routing'


GIT_CONTEXT = {
    'GIT_ALTERNATE_OBJECT_DIRECTORIES', 'GIT_CEILING_DIRECTORIES', 'GIT_COMMON_DIR',
    'GIT_CONFIG', 'GIT_CONFIG_COUNT', 'GIT_CONFIG_PARAMETERS', 'GIT_DIR',
    'GIT_DISCOVERY_ACROSS_FILESYSTEM', 'GIT_GRAFT_FILE', 'GIT_ICASE_PATHSPECS',
    'GIT_GLOB_PATHSPECS', 'GIT_IMPLICIT_WORK_TREE', 'GIT_INDEX_FILE',
    'GIT_LITERAL_PATHSPECS', 'GIT_NOGLOB_PATHSPECS', 'GIT_NO_REPLACE_OBJECTS',
    'GIT_OBJECT_DIRECTORY', 'GIT_PREFIX', 'GIT_REPLACE_REF_BASE', 'GIT_SHALLOW_FILE',
    'GIT_WORK_TREE',
}
RESERVED_PATHS = {
    '.agent-kit', CONFIG_NAME, GUIDE, 'agent-kit.toml', 'AGENTS.md',
    'AGENTS.override.md', 'CLAUDE.md', 'CLAUDE.local.md',
    *(Path(skill_path(tool, role)).parent.as_posix() for tool in SKILL_DIRS for role in ROLES),
    *(f'.claude/commands/agent-kit-{role}.md' for role in ROLES),
}
DECISION_ID = re.compile(r'[a-z0-9][a-z0-9_-]{0,99}')


class DuplicateDecisionID(ValueError):
    pass


@dataclass(frozen=True)
class Settings:
    rules_path: str = 'docs/rules'
    keep_existing_rules_path: bool = False
    root_budget_bytes: int = 8192
    warning_percent: int = 95
    decisions_path: str = 'docs/decisions/instructions.json'
    archive_path: str = 'docs/decisions/archive'
    nested_budget_bytes: int = 4096
    rule_budget_bytes: int = 12288
    index_budget_bytes: int = 2048
    legacy_ceiling_bytes: dict[str, int] = field(default_factory=dict)


def git_output(root, *args, data=None):
    env = {key: value for key, value in os.environ.items() if key not in GIT_CONTEXT}
    env['GIT_OPTIONAL_LOCKS'] = '0'
    return subprocess.run(['git', '-C', str(root), *args], env=env, input=data, capture_output=True, check=True).stdout


def worktree_root(directory):
    try:
        return Path(os.fsdecode(git_output(directory, 'rev-parse', '--show-toplevel')).rstrip('\n'))
    except subprocess.CalledProcessError:
        raise ValueError('instructions require a Git worktree') from None


def is_reserved_path(relative):
    path = Path(str(relative).casefold())
    return any(path.is_relative_to(name.casefold()) for name in RESERVED_PATHS)


def safe_path(root, relative):
    """Return a path under the worktree without traversing symlinks."""
    name = str(relative)
    path = Path(name)
    if (not path.parts or path.is_absolute() or PureWindowsPath(name).drive
            or '\\' in name or any(ord(char) < 32 or ord(char) == 127 for char in name)
            or any(part == '..' or part.casefold() == '.git' for part in path.parts)):
        raise ValueError(f'expected a worktree-relative path: {name!r}')
    current = Path(root)
    for index, part in enumerate(path.parts, 1):
        current /= part
        display = Path(*path.parts[:index])
        if current.is_symlink():
            raise ValueError(f'refusing symlink: {display}')
        if index < len(path.parts) and current.exists() and not current.is_dir():
            raise ValueError(f'expected a directory: {display}')
    return current


def load_settings(root, required=True):
    path = safe_path(root, CONFIG_NAME)
    if not path.exists():
        if required:
            raise ValueError(f'{CONFIG_NAME} is missing; run `agent-kit instructions init` to opt in')
        return None
    if not path.is_file():
        raise ValueError(f'expected a regular file: {CONFIG_NAME}')
    with path.open('rb') as stream:
        return parse_settings(root, tomllib.load(stream))


def parse_settings(root, values):
    unknown = values.keys() - Settings.__dataclass_fields__.keys()
    if unknown:
        raise ValueError(f'{CONFIG_NAME} has unknown settings: {", ".join(sorted(unknown))}')
    return validate_settings(root, Settings(**values))


def validate_settings(root, settings):
    if type(settings.keep_existing_rules_path) is not bool:
        raise ValueError('keep_existing_rules_path must be a boolean')
    for field in ('rules_path', 'decisions_path', 'archive_path'):
        value = getattr(settings, field)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f'{field} must be a nonempty worktree-relative path')
        target = safe_path(root, value)
        if is_reserved_path(value):
            raise ValueError(f'{field} cannot use reserved instruction or kit output path {value!r}')
        if target.exists() and not (target.is_file() if field == 'decisions_path' else target.is_dir()):
            raise ValueError(f'{field} has the wrong file type')
    for key in ('root_budget_bytes', 'nested_budget_bytes', 'rule_budget_bytes', 'index_budget_bytes'):
        value = getattr(settings, key)
        if type(value) is not int or value <= 0:
            raise ValueError(f'{key} must be a positive integer')
    ceilings = settings.legacy_ceiling_bytes
    if not isinstance(ceilings, dict):
        raise ValueError('legacy_ceiling_bytes must be a table of path-specific byte ceilings')
    for name, ceiling in sorted(ceilings.items()):
        safe_path(root, name)
        if Path(name).as_posix() != name or type(ceiling) is not int or ceiling <= 0:
            raise ValueError('legacy ceilings need normalized worktree-relative paths and positive integers')
    if type(settings.warning_percent) is not int or not 1 <= settings.warning_percent <= 100:
        raise ValueError('warning_percent must be an integer from 1 to 100')
    rules, archive, decisions = map(Path, (settings.rules_path, settings.archive_path, settings.decisions_path))
    if rules.is_relative_to(archive) or archive.is_relative_to(rules):
        raise ValueError('rules_path and archive_path must be separate directories')
    if decisions in (rules, archive) or decisions in (*rules.parents, *archive.parents):
        raise ValueError('decisions_path must name a file')
    return settings


def validate_decision_records(records):
    if not isinstance(records, list):
        raise ValueError('decision register must contain a JSON array')
    identifiers = set()
    for index, record in enumerate(records, 1):
        if not isinstance(record, dict):
            raise ValueError(f'decision record {index} must be an object')
        identifier = record.get('id')
        if not isinstance(identifier, str) or not DECISION_ID.fullmatch(identifier):
            raise ValueError(f'decision record {index} needs a lowercase slug ID')
        if identifier in identifiers:
            raise DuplicateDecisionID(f'duplicate decision ID {identifier!r}')
        identifiers.add(identifier)
        rationale = record.get('rationale')
        if not isinstance(rationale, str) or not rationale.strip():
            raise ValueError(f'decision {identifier!r} needs a nonblank rationale')
        measurement = record.get('measurement')
        if not (isinstance(measurement, str) and measurement.strip()
                or type(measurement) is int
                or type(measurement) is float and math.isfinite(measurement)
                or isinstance(measurement, dict) and measurement):
            raise ValueError(f'decision {identifier!r} needs a nonblank string, finite number or nonempty object measurement')
    return records


def finite_json_number(value):
    number = float(value)
    if not math.isfinite(number):
        raise ValueError('decision register numbers must be finite')
    return number


def decision_records(root, settings):
    path = safe_path(root, settings.decisions_path)
    if not path.exists():
        return []
    if not path.is_file():
        raise ValueError('decision register must be a regular file')
    with path.open(encoding='utf-8') as stream:
        return validate_decision_records(json.load(stream, parse_float=finite_json_number,
                                                   parse_constant=finite_json_number))


def config_text(settings):
    values = asdict(settings)
    if not values['keep_existing_rules_path']:
        values.pop('keep_existing_rules_path')
    ceilings = values.pop('legacy_ceiling_bytes')
    text = ''.join(f'{key} = {json.dumps(value, ensure_ascii=False)}\n' for key, value in values.items())
    if ceilings:
        text += '\n[legacy_ceiling_bytes]\n' + ''.join(
            f'{json.dumps(name, ensure_ascii=False)} = {ceiling}\n'
            for name, ceiling in sorted(ceilings.items()))
    return text


def relocated_ceilings(ceilings, moves):
    relocated = {moves.get(path, path): limit for path, limit in ceilings.items()}
    if len(relocated) != len(ceilings):
        raise ValueError('a moved sheet would overwrite an existing legacy byte ceiling')
    return relocated


def root_text(project_overview=None, rules_path=Settings.rules_path):
    overview = project_overview if project_overview is not None else 'Describe the project and its essential constraints here.'
    return (f'# Project instructions\n\n{overview.rstrip()}\n\n'
            f'{ROUTING_HEADING}\n\n'
            f'Add a row for each rule or rule index in `{rules_path}`.\n\n'
            '| When | Read |\n| --- | --- |\n')


def adapter_text():
    return section('', '@AGENTS.md')


def is_adapter(text):
    return text.replace('\r\n', '\n').strip() in ('@AGENTS.md', f'{BEGIN}\n@AGENTS.md\n{END}')


def scaffold(root, *, rules_path=None):
    """Create the initial layout, declining to adopt existing instruction files."""
    existing = load_settings(root, required=False)
    if existing is not None:
        if rules_path is not None and Path(rules_path) != Path(existing.rules_path):
            raise ValueError(f'{CONFIG_NAME} already configures rules_path as {existing.rules_path!r}')
        return []
    for name in ('AGENTS.md', 'CLAUDE.md', 'AGENTS.override.md', 'CLAUDE.local.md'):
        if safe_path(root, name).exists():
            raise ValueError(f'{name} already exists; use the instructions migration workflow')
    settings = validate_settings(root, Settings() if rules_path is None else Settings(rules_path=rules_path))
    rules = safe_path(root, settings.rules_path)
    if rules.exists() and (not rules.is_dir() or any(rules.iterdir())):
        raise ValueError(f'{settings.rules_path} already has content; use the instructions migration workflow')
    starter = f'{settings.rules_path}/verification.md'
    overview = ('Describe the project and its essential constraints here.\n\n'
                'Read the nearest directory instructions before changing a file. '
                'Use the routing table to find the rules for the current task.')
    outputs = {
        'AGENTS.md': root_text(overview, settings.rules_path)
        + f'| Verifying changes | [Verification]({quote(starter)}) |\n',
        'CLAUDE.md': adapter_text(),
        starter: ('# Verification\n\n'
                  'Use the project’s documented verification commands. Run the checks '
                  'that cover the behavior you changed and record the results.\n'),
        CONFIG_NAME: config_text(settings),
    }
    created = []
    try:
        for name, content in outputs.items():
            path = safe_path(root, name)
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open('x', encoding='utf-8', newline='\n') as stream:
                created.append(path)
                stream.write(content)
    except (OSError, ValueError):
        for path in reversed(created):
            path.unlink()
        raise
    return list(outputs)
