"""Render a project orchestrator kickoff from the overlay and optionally launch it in Paseo."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tomllib

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'tools'))
from machine import config_dir, project_context  # noqa: E402
from agents import agent_id  # noqa: E402


def installation(context):
    registry = config_dir()/'repos.toml'
    entry = tomllib.loads(registry.read_text()).get('repos', {}).get(context['id']) if registry.exists() else None
    if not entry or not context['overlay']:
        raise ValueError('repository is not enrolled; run agent-kit sync first')
    return Path(entry.get('kit') or ROOT), entry.get('version') or 'v'+(ROOT/'VERSION').read_text().strip()


def items(values):
    return ', '.join(f'`{value}`' for value in values) or 'none configured'


def render(repo, predecessor=None, note=None):
    context = project_context(repo)
    kit, version = installation(context)
    overlay = context['overlay']
    root = subprocess.run(['git', '-C', str(repo), 'rev-parse', '--show-toplevel'],
                          capture_output=True, text=True, check=True).stdout.strip()
    previous = ''
    if predecessor:
        previous = (f'\n## Predecessor\nYou replace `{predecessor}`. Do not read its full transcript, which may be oversized; '
                    'reconstruct state from the repository, PRs, worktrees and its children. Before anything else, list them with '
                    f'`{kit}/agent-kit agents children {predecessor}` and adopt them with '
                    f'`{kit}/agent-kit agents reparent --from {predecessor} --to $PASEO_AGENT_ID`. Running children keep working. '
                    'Never archive the predecessor before the reparent is verified.\n')
    extra = f'\n## Launcher notes\n{note.strip()}\n' if note and note.strip() else ''
    template = (ROOT/'core/templates/orchestrator-kickoff.md').read_text()
    return root, context['name'], template.format(
        project=context['name'], repo=root, version=version, kit=kit,
        safety_prelude=overlay['safety_prelude'], workflow=overlay['workflow'], deploy_rules=overlay['deploy_rules'],
        gates=items(overlay.get('gates', [])), targeted_tests=items(overlay.get('targeted_tests', [])),
        heavy_classes=', '.join(overlay.get('heavy_classes', [])) or 'none', predecessor=previous, note=extra)


def workspace(root):
    result = subprocess.run(['paseo', 'workspace', 'ls', '--json'], capture_output=True, text=True)
    if result.returncode:
        raise ValueError(f'paseo workspace ls failed (exit {result.returncode})')
    found = [row['workspaceId'] for row in json.loads(result.stdout)
             if row.get('isolation') == 'local' and Path(row.get('cwd', '')).resolve() == Path(root).resolve()]
    if len(found) != 1:
        raise ValueError(f'{len(found)} local Paseo workspaces at {root}; pass --workspace')
    return found[0]


def main(argv=None):
    p = argparse.ArgumentParser(prog='agent-kit orchestrator', description=__doc__, allow_abbrev=False)
    p.add_argument('repo', type=Path)
    p.add_argument('--predecessor', type=agent_id, help='agent being replaced; its children are adopted first')
    p.add_argument('--note', help='extra launcher context appended to the kickoff')
    p.add_argument('--launch', action='store_true', help='create the agent with paseo run (default: print the kickoff)')
    p.add_argument('--workspace', help='Paseo workspace ID (default: the single local workspace at the repository root)')
    p.add_argument('--title')
    for option in ('provider', 'thinking', 'mode'):
        p.add_argument('--'+option, help=f'default: [orchestrator].{option} in machine.toml')
    a = p.parse_args(argv)
    root, project, prompt = render(a.repo, a.predecessor, a.note)
    if not a.launch:
        print(prompt)
        return 0
    machine = config_dir()/'machine.toml'
    defaults = tomllib.loads(machine.read_text()).get('orchestrator', {}) if machine.exists() else {}
    command = ['paseo', 'run', '--no-wait', '-q', '--workspace', a.workspace or workspace(root), '--cwd', root,
               '--title', a.title or f'Orchestrator · {project}', '--label', 'role=Orchestrator']
    if a.predecessor:
        command += ['--label', 'predecessor='+a.predecessor]
    for option in ('provider', 'thinking', 'mode'):
        value = getattr(a, option) or defaults.get(option)
        if value:
            command += ['--'+option, str(value)]
    # paseo run labels the calling agent as parent; a project orchestrator stands outside every cascade.
    env = {key: value for key, value in os.environ.items() if key != 'PASEO_AGENT_ID'}
    result = subprocess.run([*command, prompt], capture_output=True, text=True, env=env)
    if result.returncode:
        raise ValueError(f'paseo run failed (exit {result.returncode}): {result.stderr.strip()[:300]}')
    print(result.stdout.strip())
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        print('agent-kit orchestrator: '+str(exc), file=sys.stderr)
        raise SystemExit(2)
