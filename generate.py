#!/usr/bin/env python3
"""Deterministic core + overlay adapters. Only the marked AGENTS section is owned."""
import argparse
import json
from pathlib import Path
import tomllib

BEGIN, END = '<!-- agent-kit:begin -->', '<!-- agent-kit:end -->'
ROLES = ('orchestrator', 'lead', 'implementer', 'reviewer', 'risk-reviewer', 'watcher')
FIELDS = {'spec', 'pr_watch', 'pr_size', 'schema_version', 'project', 'safety_prelude', 'workflow', 'deploy_rules', 'gates', 'targeted_tests', 'heavy_classes', 'profiles', 'heavy', 'friction', 'disposable', 'preserve', 'disposable_if_identical', 'evidence_dir', 'auto_evacuate', 'never_evacuate', 'orchestrator'}

def orchestrator_options(overlay):
    options = overlay.get('orchestrator', {})
    if not isinstance(options, dict) or set(options) - {'audience', 'owner'}:
        raise ValueError('orchestrator must be a table containing only audience and owner')
    audience = options.get('audience', 'technical')
    if audience not in ('technical', 'non-technical'):
        raise ValueError('orchestrator.audience must be technical or non-technical')
    owner = options.get('owner')
    if ('owner' in options or audience == 'non-technical') and (
        not isinstance(owner, str) or not owner.strip()
    ):
        raise ValueError('orchestrator.owner must be nonempty text')
    return options


def overlay(path):
    data = tomllib.loads(Path(path).read_text())
    validate_overlay(data)
    return data


def validate_overlay(data):
    nontechnical = orchestrator_options(data).get('audience') == 'non-technical'
    version = data.get('schema_version', 1 if nontechnical else None)
    if set(data) - FIELDS or type(version) is not int or version != 1:
        raise ValueError('unknown overlay field or unsupported schema_version')
    for key in ('project', 'safety_prelude', 'workflow', 'deploy_rules'):
        if nontechnical and key not in data:
            continue
        value = data.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f'{key} must be a nonempty string')
    for key in ('gates', 'targeted_tests', 'heavy_classes'):
        if nontechnical and key not in data:
            continue
        value = data.get(key)
        if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
            raise ValueError(f'{key} must be a list of strings')
    if not isinstance(data.get('profiles', {}), dict) or not all(isinstance(x, str) for x in data.get('profiles', {}).values()):
        raise ValueError('profiles must map roles to names')
    from tools.machine import project_max, janitor_paths
    from tools.machine import pr_size, spec
    pr_size(data)
    from tools.machine import pr_watch
    pr_watch(data)
    spec(data)
    project_max(data)
    for key in ('disposable', 'preserve', 'disposable_if_identical', 'never_evacuate'):
        janitor_paths(data, key)
    if 'auto_evacuate' in data and type(data['auto_evacuate']) is not bool:
        raise ValueError('auto_evacuate must be a boolean')
    if 'evidence_dir' in data:
        # Overlays are validated from temporary copies outside any repository;
        # the worktree check runs where the directory is used.
        from tools.machine import evidence_directory
        evidence_directory(data)
    from tools.friction_store import validate_config
    validate_config(data)

def section(old, body):
    if old.count(BEGIN) != old.count(END) or old.count(BEGIN) > 1:
        raise ValueError('malformed generated section')
    block = BEGIN + '\n' + body.rstrip() + '\n' + END
    if BEGIN not in old:
        return old.rstrip() + ('\n\n' if old.strip() else '') + block + '\n'
    first, rest = old.split(BEGIN)
    _, last = rest.split(END)
    return first + block + last

def outputs(repo, kit, config, private=False):
    repo, kit = Path(repo), Path(kit)
    data = overlay(config)
    rules = {p.stem: p.read_text().strip() for p in sorted((kit/'core/rules').glob('*.md'))}
    if 'pr_size' in data:
        for role in ('lead', 'implementer', 'reviewer'):
            rules[role] += '\n\n' + (kit/f'core/pr-size/{role}.md').read_text().strip()
    if 'spec' in data:
        from tools.machine import spec as machine_spec
        for role in ('lead', 'implementer', 'reviewer'):
            rules[role] += '\n\n' + (kit/f'core/spec/{role}.md').read_text().strip().format(**machine_spec(data))
    rendered_overlay = '\n'.join(f'{key}: {json.dumps(value, ensure_ascii=False)}' for key, value in data.items())
    tools = str(kit/'tools') if private else '.agent-kit/tools'
    body = (kit/'core/templates/AGENTS-section.md').read_text().format(rules='\n\n'.join(rules.values()), overlay=rendered_overlay, tools=tools)
    out = {}
    if private:
        base = (repo/'AGENTS.md').read_text() if (repo/'AGENTS.md').exists() else ''
        out['AGENTS.override.md'] = section(base, body)
        # Local Claude memory suppresses AGENTS auto-discovery in some versions.
        local = (repo/'CLAUDE.local.md').read_text() if (repo/'CLAUDE.local.md').exists() else ''
        if not (repo/'CLAUDE.md').exists() and (repo/'AGENTS.md').exists() and '@AGENTS.md' not in local:
            local = '@AGENTS.md\n\n' + local
        out['CLAUDE.local.md'] = section(local, body)
    else:
        old = (repo/'AGENTS.md').read_text() if (repo/'AGENTS.md').exists() else ''
        out['AGENTS.md'] = section(old, body)
        old = (repo/'CLAUDE.md').read_text() if (repo/'CLAUDE.md').exists() else ''
        out['CLAUDE.md'] = section(old, '@AGENTS.md')
    for role in ROLES:
        role_rules = rules[role] + ('\n\n'+rules.get('friction','') if role in ('lead','orchestrator') else '')
        text = role_rules + '\n\n' + rules['context-hygiene'] + '\n\n' + rules['token-policy'] + '\n\n' + rules['handoff-format'] + '\n\n' + rendered_overlay
        for tool in ('.claude', '.codex', '.agents'):
            out[f'{tool}/skills/agent-kit-{role}/SKILL.md'] = (kit/'core/templates/skill.md').read_text().format(role=role, rules=text)
        out[f'.claude/commands/agent-kit-{role}.md'] = (kit/'core/templates/command.md').read_text().format(role=role, rules=text)
    return out

def generate(repo, kit, config, private=False, check=False):
    out = outputs(repo, kit, config, private)
    drift = [name for name, value in out.items() if not (Path(repo)/name).exists() or (Path(repo)/name).read_text() != value]
    if not check:
        for name in drift:
            path = Path(repo)/name
            if path.is_symlink():
                raise ValueError(f'refusing symlink: {path}')
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(out[name])
    return drift

if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('repo', type=Path); p.add_argument('--kit', type=Path, default=Path(__file__).resolve().parent)
    p.add_argument('--overlay', type=Path); p.add_argument('--check', action='store_true')
    a = p.parse_args()
    drift = generate(a.repo, a.kit, a.overlay or a.repo/'agent-kit.toml', check=a.check)
    if drift: print('\n'.join(drift))
    raise SystemExit(bool(drift) if a.check else 0)
