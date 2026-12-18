"""Shared machine-local discovery for the portable runner and doctor."""
import os
import re
from pathlib import Path
import tomllib


HEAVY_CLASSES = ('xcode', 'browser-e2e', 'container', 'next-build', 'unit-test', 'install', 'batch')


def scheduler_invocation(scheduler, args, project):
    return [scheduler, '--project', project['id'], '--project-name', project['name'],
            '--project-max', str(project['max']), *args]


def config_dir():
    override = os.environ.get('AGENT_KIT_CONFIG_HOME')
    if override:
        return Path(override).expanduser()
    return Path(os.environ.get('XDG_CONFIG_HOME') or Path.home()/'.config')/'agent-kit'


def registry_path():
    path = config_dir()/'repos.toml'
    if guard := os.environ.get('AGENT_KIT_TEST_REGISTRY_GUARD'):
        guard = Path(guard)
        if str(path.resolve()) in guard.read_text().splitlines():
            guard.with_suffix('.violation').touch()
            raise AssertionError('Test attempted to access the machine registry')
    return path


def heavy_mode():
    """An explicit environment setting wins, including empty to disable scheduling."""
    if 'HEAVY_SCHEDULER' in os.environ:
        value = os.environ['HEAVY_SCHEDULER']
        source = 'HEAVY_SCHEDULER'
    else:
        path = config_dir()/'machine.toml'
        data = tomllib.loads(path.read_text()) if path.exists() else {}
        value = data.get('heavy_scheduler', '')
        source = str(path) if 'heavy_scheduler' in data else 'unconfigured'
    if not isinstance(value, str):
        raise ValueError('heavy_scheduler must be a string executable path')
    value = os.path.expanduser(value.strip())
    return {'mode': 'scheduler' if value else 'direct', 'source': source, 'path': value or None}


def preview_policy():
    path = config_dir() / 'machine.toml'
    data = tomllib.loads(path.read_text()) if path.exists() else {}
    table = data.get('preview', {})
    if not isinstance(table, dict) or set(table) - {'tailnet', 'max_lifetime_hours', 'helper_port'}:
        raise ValueError('preview must contain only tailnet, max_lifetime_hours and helper_port')
    mode = table.get('tailnet', 'auto')
    if mode not in ('auto', 'off'):
        raise ValueError('preview.tailnet must be auto or off')
    hours = table.get('max_lifetime_hours', 24)
    if type(hours) is not int or not 1 <= hours <= 8760:
        raise ValueError('preview.max_lifetime_hours must be an integer from 1 to 8760')
    helper = table.get('helper_port', 8400)
    if type(helper) is not int or not 1 <= helper <= 65535:
        raise ValueError('preview.helper_port must be an integer port')
    return mode == 'auto', hours, helper


def board_question_check_minutes():
    path = config_dir() / 'machine.toml'
    data = tomllib.loads(path.read_text()) if path.exists() else {}
    board = data.get('board', {})
    if not isinstance(board, dict):
        raise ValueError('board must be a table')
    minutes = board.get('question_check_minutes', 120)
    if type(minutes) is not int or not 1 <= minutes <= 10080:
        raise ValueError('board.question_check_minutes must be an integer from 1 to 10080')
    return minutes


def project_max(data):
    """0 means unlimited; reject booleans and invalid limits rather than silently bypassing."""
    heavy = data.get('heavy', {})
    if not isinstance(heavy, dict) or set(heavy) - {'project_max'}:
        raise ValueError('heavy must contain only project_max')
    value = heavy.get('project_max', 0)
    if type(value) is not int or value < 0:
        raise ValueError('heavy.project_max must be a nonnegative integer (0 = unlimited)')
    return value


def gate_steps(data):
    if 'gate' not in data:
        return []
    gate = data['gate']
    if not isinstance(gate, dict) or set(gate) != {'steps'}:
        raise ValueError('gate must contain a steps array')
    steps = gate['steps']
    if not isinstance(steps, list) or not steps:
        raise ValueError('gate.steps must contain at least one step')
    names = set()
    for step in steps:
        required = {'name', 'class', 'argv'}
        if not isinstance(step, dict) or set(step) - {'share_result'} != required:
            raise ValueError('each gate step needs name, class and argv')
        if type(step.get('share_result', False)) is not bool:
            raise ValueError('gate step share_result must be a boolean')
        name, command = step['name'], step['argv']
        if not isinstance(name, str) or not name.strip() or any(not c.isprintable() for c in name) or name in names:
            raise ValueError('gate step names must be printable, nonempty and unique')
        names.add(name)
        if step['class'] not in HEAVY_CLASSES:
            raise ValueError('gate step class must be one of '+', '.join(HEAVY_CLASSES))
        if (not isinstance(command, list) or not command or
                any(not isinstance(arg, str) or '\x00' in arg for arg in command) or not command[0].strip()):
            raise ValueError('gate step argv must be a nonempty array of command arguments')
    return steps


def integration_config(overlay):
    from .merge_train_approval import LOGIN
    import subprocess

    if 'integration' not in overlay:
        return None
    settings = overlay['integration']
    if not isinstance(settings, dict) or set(settings) != {'base', 'approvers'}:
        raise ValueError('integration requires base and approvers')
    base, approvers = settings['base'], settings['approvers']
    if (not isinstance(base, str) or not base or base.startswith(('-', 'refs/'))
            or subprocess.run(['git', 'check-ref-format', f'refs/heads/{base}'],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode):
        raise ValueError('integration.base must name a branch')
    if (not isinstance(approvers, list) or not approvers
            or any(not isinstance(login, str) or not LOGIN.fullmatch(login) for login in approvers)
            or len({login.lower() for login in approvers}) != len(approvers)):
        raise ValueError('integration.approvers must contain distinct GitHub logins')
    return settings


def deploy_targets(overlay):
    import subprocess

    if 'deploy' not in overlay:
        return {}
    settings = overlay['deploy']
    if not isinstance(settings, dict) or settings.keys() != {'targets'}:
        raise ValueError('deploy requires a targets table')
    targets = settings['targets']
    if not isinstance(targets, dict) or not targets:
        raise ValueError('deploy.targets must declare at least one target')
    for name, target in targets.items():
        if (not re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,99}', name)
                or not isinstance(target, dict) or target.keys() != {'ref', 'argv'}):
            raise ValueError('each deploy target needs a slug, ref and argv')
        ref, argv = target['ref'], target['argv']
        if (not isinstance(ref, str) or not ref.startswith(('refs/heads/', 'refs/tags/'))
                or '\0' in ref or subprocess.run(['git', 'check-ref-format', ref],
                                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode):
            raise ValueError('deploy ref must be a full Git branch or tag ref')
        if (not isinstance(argv, list) or not argv or any(not isinstance(arg, str) or '\0' in arg for arg in argv)
                or not argv[0].strip()):
            raise ValueError('deploy argv must be a nonempty array of command arguments')
    return targets


def disposable(data):
    """Extra repository-relative globs; defaults live in the janitor, never here."""
    return janitor_paths(data, 'disposable')


def worktree_cleanup_mode(data):
    policy = data.get('worktree_cleanup', {})
    if not isinstance(policy, dict) or set(policy) - {'mode'}:
        raise ValueError('worktree_cleanup must be a table containing only mode')
    mode = policy.get('mode', 'auto')
    if mode not in ('auto', 'report-only', 'off'):
        raise ValueError('worktree_cleanup.mode must be auto, report-only or off')
    return mode


def janitor_paths(data, key):
    value = data.get(key, [])
    if not isinstance(value, list) or any(not isinstance(item, str) or not item.strip()
            or item.startswith(('/', '~', '!')) or '\\' in item or '\x00' in item
            or re.match(r'^[A-Za-z]:', item)
            or any(part == '..' for part in item.split('/')) for item in value):
        raise ValueError(f'{key} must be a list of nonempty repository-relative paths')
    return list(value)


def private_overlay_path(common):
    import hashlib
    return config_dir()/'overlays'/(hashlib.sha256(str(common).encode()).hexdigest()[:24]+'.toml')


def project_overlay_path(root, common, *, entry=None, primary_only=False):
    """Resolve the same overlay for reading and for project-level updates."""
    config = root/'agent-kit.toml'
    if entry is None:
        registry = registry_path()
        entry = tomllib.loads(registry.read_text()).get('repos', {}).get(str(common), {}) if registry.exists() else {}
    if entry.get('mode') == 'private':
        config = private_overlay_path(common)
        if not config.exists():
            raise ValueError('private project overlay is missing; run agent-kit sync')
    elif primary_only:
        if entry and (entry.get('mode') != 'shared' or not config.is_file()):
            raise ValueError('primary shared project overlay is missing or its registry entry is invalid')
    elif not config.exists():
        # A linked checkout may have no overlay of its own. Prefer the registry's
        # shared checkout, then the canonical checkout for an ordinary repository.
        canonical = Path(entry['repo']) if entry.get('repo') else Path(common).parent
        if (canonical/'agent-kit.toml').exists():
            config = canonical/'agent-kit.toml'
    return config


def _project_overlay_for(root, common, *, primary_only=False):
    config = project_overlay_path(root, common, primary_only=primary_only)
    return tomllib.loads(config.read_text()) if config.exists() else {}


def impeccable_policy(overlay):
    """None is unasked. False records an explicit project decline."""
    design = overlay.get('design', {})
    if not isinstance(design, dict) or set(design) - {'impeccable'}:
        raise ValueError('design must be a table containing only impeccable')
    value = design.get('impeccable')
    if 'impeccable' in design and type(value) is not bool:
        raise ValueError('design.impeccable must be a boolean')
    return value


def project_context(cwd=None, *, git_executable='git', overlay=None, check_evidence=True, primary_only=False):
    """Common Git directory is identity; overlay project is a display name, never a key."""
    import subprocess
    cwd = Path(cwd or Path.cwd()).resolve()
    machine = config_dir()/'machine.toml'
    default = project_max(tomllib.loads(machine.read_text())) if machine.exists() else 0
    def git(*args):
        result = subprocess.run([git_executable, '-C', str(cwd), *args], text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        return result.stdout.strip() if result.returncode == 0 else None
    common = git('rev-parse', '--path-format=absolute', '--git-common-dir')
    root = git('rev-parse', '--show-toplevel')
    if not common or (not root and git('rev-parse', '--is-bare-repository') != 'true'):
        return {'id': 'directory:'+str(cwd), 'name': cwd.name, 'max': default, 'overlay': {}}
    common = str(Path(common).resolve())
    root = Path(root or common)
    data = _project_overlay_for(root, common, primary_only=primary_only) if overlay is None else overlay
    worktree_cleanup_mode(data)
    for key in ('disposable', 'preserve', 'disposable_if_identical', 'never_evacuate'):
        janitor_paths(data, key)
    if 'auto_evacuate' in data and type(data['auto_evacuate']) is not bool:
        raise ValueError('auto_evacuate must be a boolean')
    if check_evidence and 'evidence_dir' in data:
        evidence_directory(data, root)
    impeccable_policy(data)
    pr_size(data)
    pr_watch(data)
    spec(data)
    if 'heavy' in data: project_max(data)
    limit = project_max(data) if 'project_max' in data.get('heavy', {}) else default
    name = data.get('project') or (Path(common).parent.name if Path(common).name == '.git' else Path(common).name)
    if not isinstance(name, str) or not name.strip():
        raise ValueError('project name must be nonempty text')
    return {'id': common, 'name': name, 'max': limit, 'overlay': data}


def registered_project(name):
    """Match labels from locally registered overlays; never infer numeric PRs as projects."""
    import hashlib
    registry=registry_path()
    entries=tomllib.loads(registry.read_text()).get('repos',{}) if registry.exists() else {}
    for common,entry in entries.items():
        if entry.get('mode')=='private':
            path=config_dir()/'overlays'/(hashlib.sha256(common.encode()).hexdigest()[:24]+'.toml')
        else: path=Path(entry['repo'])/'agent-kit.toml'
        if path.exists():
            if tomllib.loads(path.read_text()).get('project')==name: return True
    return False


def evidence_directory(data, repo=None):
    """Expand and validate evidence_dir; with a repo, also reject paths inside its worktrees."""
    import subprocess
    value = data.get('evidence_dir')
    if not isinstance(value, str) or not value.strip():
        raise ValueError('project has no valid evidence_dir configured')
    def expand(match):
        key = match[1]
        if key not in os.environ:
            raise ValueError('evidence_dir environment variable is unset: '+key)
        return os.environ[key]
    value = os.path.expanduser(re.sub(r'\$\{([^}]+)\}', expand, value))
    if not Path(value).is_absolute():
        raise ValueError('evidence_dir must expand to an absolute path')
    raw = Path(value)
    if any(part.is_symlink() for part in (raw, *raw.parents)):
        raise ValueError('evidence_dir cannot contain symlinks')
    destination = raw.resolve()
    if repo is None:
        return destination
    result = subprocess.run(['git', '-C', str(repo), 'worktree', 'list', '--porcelain', '-z'],
                            capture_output=True, text=True, check=True)
    for field in result.stdout.split('\0'):
        if field.startswith('worktree '):
            root = Path(field[9:]).resolve()
            if destination.is_relative_to(root):
                raise ValueError('evidence_dir must be outside every repository worktree')
    return destination


def pr_size(data):
    table = data.get('pr_size', {})
    keys = {'target', 'split_above', 'exclude', 'separate', 'exempt_branches', 'exempt_bases', 'base'}
    if not isinstance(table, dict) or set(table) - keys:
        raise ValueError('pr_size must contain only target, split_above, exclude, separate, exempt_branches, exempt_bases, base')
    result = {'target':400, 'split_above':1000, 'exclude':[], 'separate':[], 'exempt_branches':[], 'exempt_bases':[], **table}
    for key in ('target', 'split_above'):
        if type(result[key]) is not int or result[key] < 0:
            raise ValueError(f'pr_size.{key} must be a nonnegative integer')
    if result['split_above'] < result['target']:
        raise ValueError('pr_size.split_above must be >= target')
    for key in ('exclude', 'separate'):
        janitor_paths({key:result[key]}, key)
    for key in ('exempt_branches', 'exempt_bases'):
        if not isinstance(result[key], list) or any(not isinstance(x,str) or not x.strip() or '\x00' in x for x in result[key]):
            raise ValueError(f'pr_size.{key} must be a list of nonempty globs')
    if 'base' in result and (not isinstance(result['base'],str) or not result['base'].strip() or result['base'].startswith('-') or '\x00' in result['base']):
        raise ValueError('pr_size.base must be a nonempty ref')
    return result


def pr_watch(data):
    table = data.get('pr_watch', {})
    if not isinstance(table, dict) or set(table) - {'codex_request', 'review_carryover_verifier'}:
        raise ValueError('pr_watch must contain only codex_request and review_carryover_verifier')
    result = {'codex_request': 'off', **table}
    if result['codex_request'] not in ('off', 'on-demand'):
        raise ValueError('pr_watch.codex_request must be off or on-demand')
    if 'review_carryover_verifier' in result:
        argv = result['review_carryover_verifier']
        if not isinstance(argv, list) or not argv or any(not isinstance(x, str) or not x.strip() or '\x00' in x for x in argv):
            raise ValueError('pr_watch.review_carryover_verifier must be a nonempty argv list')
    return result



def project_overlay(cwd=None, *, identity=None):
    """Discover only the overlay; unrelated machine settings are not required.

    Used by optional PR-watch policy. Discovery failures are handled by its
    caller, while an explicitly discovered pr_watch table is still validated.
    """
    import subprocess
    if identity is not None:
        root, common = identity
        return _project_overlay_for(root, str(common))
    cwd = Path(cwd or Path.cwd()).resolve()
    def git(*args):
        return subprocess.run(['git', '-C', str(cwd), *args], text=True, timeout=30,
                              check=True, capture_output=True).stdout.strip()
    common = str(Path(git('rev-parse', '--path-format=absolute', '--git-common-dir')).resolve())
    root = Path(git('rev-parse', '--show-toplevel'))
    return _project_overlay_for(root, common)

DEFAULT_DELIVERY_ACTIONS = [
    'open PR', 'open a PR', 'open the PR', 'create PR', 'create a PR', 'create the PR',
    'open pull request', 'open a pull request', 'open the pull request',
    'create pull request', 'create a pull request', 'create the pull request',
    'merge', 'deploy', 'release', 'tag', 'push branch', 'push the branch',
    'run CI', 'wait for CI', 'request review',
]


def spec(data):
    """Validate the optional spec-tool paths and return their effective defaults."""
    table = data.get('spec', {})
    keys = {'tool', 'changes_dir', 'archive_dir', 'tasks_file', 'delivery_actions'}
    if not isinstance(table, dict) or set(table) - keys:
        raise ValueError('spec must contain only tool, changes_dir, archive_dir, tasks_file, delivery_actions')
    result = {'tool': '', 'changes_dir': 'openspec/changes',
              'archive_dir': None, 'tasks_file': 'tasks.md',
              'delivery_actions': list(DEFAULT_DELIVERY_ACTIONS), **table}
    actions = result['delivery_actions']
    if not isinstance(actions, list) or any(not isinstance(x, str) or not x.strip() or '\x00' in x or '\n' in x for x in actions):
        raise ValueError('spec.delivery_actions must be a list of nonempty action phrases')
    for key in keys - {'archive_dir', 'delivery_actions'}:
        if not isinstance(result[key], str):
            raise ValueError(f'spec.{key} must be a string')
    if result['archive_dir'] is None:
        result['archive_dir'] = result['changes_dir'].rstrip('/') + '/archive'
    if not isinstance(result['archive_dir'], str):
        raise ValueError('spec.archive_dir must be a string')
    if ('spec' in data and not result['tool'].strip()) or '\x00' in result['tool']:
        raise ValueError('spec.tool must be a nonempty string')
    for key in ('changes_dir', 'archive_dir', 'tasks_file'):
        janitor_paths({key: [result[key]]}, key)
    return result
