"""Configuration and scaffold for repository-local instructions."""
from dataclasses import asdict, dataclass
import json
from pathlib import Path, PureWindowsPath
import subprocess
import tomllib
from urllib.parse import quote

from generate import BEGIN, END, section


CONFIG_NAME = '.agent-kit-instructions.toml'
ROUTING_HEADING = '## Instruction routing'


@dataclass(frozen=True)
class Settings:
    rules_path: str = 'docs/rules'
    root_budget_bytes: int = 8192
    warning_percent: int = 95
    decisions_path: str = 'docs/decisions/instructions.json'
    archive_path: str = 'docs/decisions/archive'


def worktree_root(directory):
    result = subprocess.run(['git', '-C', str(directory), 'rev-parse', '--show-toplevel'],
                            capture_output=True, text=True)
    if result.returncode:
        raise ValueError('instructions require a Git worktree')
    return Path(result.stdout.rstrip('\n'))


def safe_path(root, relative):
    """Return a path under the worktree without traversing symlinks."""
    name = str(relative)
    path = Path(name)
    if (not path.parts or path.is_absolute() or PureWindowsPath(name).drive
            or '\\' in name or any(ord(char) < 32 for char in name)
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
        values = tomllib.load(stream)
    unknown = values.keys() - Settings.__dataclass_fields__.keys()
    if unknown:
        raise ValueError(f'{CONFIG_NAME} has unknown settings: {", ".join(sorted(unknown))}')
    return validate_settings(root, Settings(**values))


def validate_settings(root, settings):
    for field in ('rules_path', 'decisions_path', 'archive_path'):
        value = getattr(settings, field)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f'{field} must be a nonempty worktree-relative path')
        target = safe_path(root, value)
        if target.exists() and not (target.is_file() if field == 'decisions_path' else target.is_dir()):
            raise ValueError(f'{field} has the wrong file type')
    if type(settings.root_budget_bytes) is not int or settings.root_budget_bytes <= 0:
        raise ValueError('root_budget_bytes must be a positive integer')
    if type(settings.warning_percent) is not int or not 1 <= settings.warning_percent <= 100:
        raise ValueError('warning_percent must be an integer from 1 to 100')
    rules, archive, decisions = map(Path, (settings.rules_path, settings.archive_path, settings.decisions_path))
    if rules.is_relative_to(archive) or archive.is_relative_to(rules):
        raise ValueError('rules_path and archive_path must be separate directories')
    if decisions in (rules, archive) or decisions in (*rules.parents, *archive.parents):
        raise ValueError('decisions_path must name a file')
    return settings


def config_text(settings):
    # JSON basic strings are also valid TOML basic strings with ASCII escaping disabled.
    return ''.join(f'{key} = {json.dumps(value, ensure_ascii=False)}\n'
                   for key, value in asdict(settings).items())


def root_text(project_overview=None, rules_path=Settings.rules_path):
    overview = project_overview if project_overview is not None else 'Describe the project and its essential constraints here.'
    return (f'# Project instructions\n\n{overview.rstrip()}\n\n'
            f'{ROUTING_HEADING}\n\n'
            f'Add a row for each rule or rule index in `{rules_path}`.\n\n'
            '| When | Read |\n| --- | --- |\n')


def adapter_text():
    return section('', '@AGENTS.md')


def is_adapter(text):
    return text.strip() in ('@AGENTS.md', f'{BEGIN}\n@AGENTS.md\n{END}')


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
