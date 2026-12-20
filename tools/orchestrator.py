"""Render a project orchestrator kickoff from the overlay and optionally launch it in Paseo."""
import argparse
from contextlib import contextmanager, nullcontext
import fcntl
import json
import os
from pathlib import Path
import selectors
import shlex
import signal
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
import uuid

ROOT = Path(__file__).resolve().parents[1]
if __package__ in ('', None):
    sys.path.insert(0, str(ROOT))
from generate import orchestrator_options, validate_overlay  # noqa: E402
from tools.machine import config_dir, impeccable_policy, project_context, registry_path  # noqa: E402
from tools.agents import agent_id  # noqa: E402
from tools.board_store import board_directory, ensure_private, git, repository_key  # noqa: E402

PROJECT_LABEL = 'agent-kit.project'
LAUNCH_LABEL = 'agent-kit.launch'


class PaseoStartError(ValueError):
    """The CLI process could not start, so it could not create an agent."""


def installation(context, nontechnical):
    registry = registry_path()
    entry = tomllib.loads(registry.read_text()).get('repos', {}).get(context['id']) if registry.exists() else None
    enrolled = bool(entry and context['overlay'])
    if not enrolled and not nontechnical:
        raise ValueError('repository is not enrolled; run agent-kit sync first')
    entry = entry if enrolled else {}
    return entry.get('version') or 'v'+(ROOT/'VERSION').read_text().strip(), enrolled


def items(values):
    return ', '.join(f'`{value}`' for value in values) or 'none configured'


def local_directory(variable, default):
    return Path(os.environ.get(variable) or default).expanduser().absolute()


def local_paseo_home():
    return local_directory('PASEO_HOME', Path.home()/'.paseo')


def setup_paths():
    home = Path.home()
    paths = (
        local_paseo_home()/'config.json',
        local_directory('CLAUDE_CONFIG_DIR', home/'.claude')/'settings.json',
        local_directory('CODEX_HOME', home/'.codex')/'config.toml',
        local_directory('XDG_STATE_HOME', home/'.local/state')/'agent-kit/machine-setup',
    )
    return items(paths)


def render(repo, predecessor=None, note=None, *, setup_complete=False, context=None):
    context = context or project_context(repo)
    overlay = context['overlay']
    options = orchestrator_options(overlay)
    nontechnical = options.get('audience') == 'non-technical'
    if nontechnical:
        validate_overlay(overlay)
    version, enrolled = installation(context, nontechnical)
    design = impeccable_policy(overlay)
    if not enrolled:
        design_enrollment = 'Check project design enrollment after the owner authorizes project enrollment.'
    elif design is None:
        design_enrollment = 'Check for an existing owner answer before asking about project design enrollment.'
    elif design:
        design_enrollment = 'The project opted in to Impeccable. Resume any unfinished design context setup.'
    else:
        design_enrollment = 'The project declined Impeccable. Keep the recorded decision.'
    root = subprocess.run(['git', '-C', str(repo), 'rev-parse', '--show-toplevel'],
                          capture_output=True, text=True, check=True).stdout.strip()
    previous = ''
    if predecessor:
        previous = (f'\n## Predecessor\nYou replace `{predecessor}`. Do not read its full transcript, which may be oversized; '
                    'reconstruct state from the repository, PRs, worktrees and its children. Before anything else, list them with '
                    f'`agent-kit agents children {predecessor}` and adopt them with '
                    f'`agent-kit agents reparent --from {predecessor} --to $PASEO_AGENT_ID`. Running children keep working. '
                    'Never archive the predecessor before the reparent is verified.\n')
    extra = f'\n## Launcher notes\n{note.strip()}\n' if note and note.strip() else ''
    template = (ROOT/'core/templates/orchestrator-kickoff.md').read_text()
    common, modes = template.split('<!-- mode: technical -->\n', 1)
    technical, operator = modes.split('<!-- mode: non-technical -->\n', 1)
    operator_start, rest = operator.split('<!-- machine setup -->\n', 1)
    machine_setup, operator_end = rest.split('<!-- after machine setup -->\n', 1)
    operator_end, _ = operator_end.split('<!-- first launch tour -->\n', 1)
    operator = operator_start + (
        '1. Guided setup already handled the machine stage, including any optional changes that were declined.\n'
        if setup_complete else machine_setup) + operator_end
    if nontechnical:
        defaults = tomllib.loads((ROOT/'core/templates/agent-kit.toml').read_text())
        overlay = {**defaults, **overlay}
    bootstrap_fallback = ''
    if not (ROOT/'MANIFEST.json').exists():
        bootstrap_fallback = (f' For first-time machine setup before the link exists, use '
                              f'`{shlex.quote(str(ROOT/"agent-kit"))}`.')
    local_values = dict(paseo_home=shlex.quote(str(local_paseo_home())), home=Path.home().absolute(),
                        setup_paths=setup_paths(), kit_config=config_dir().absolute()) if nontechnical else {}
    rules_source = 'are installed in this checkout' if enrolled else 'are available in the agent-kit checkout'
    prompt = (common + (operator if nontechnical else technical)).format(
        project=context['name'], repo=root, version=version, rules_source=rules_source,
        owner_questions=(ROOT/'core/rules/owner-questions.md').read_text().strip(),
        bootstrap_fallback=bootstrap_fallback, repo_arg=shlex.quote(root), design_enrollment=design_enrollment,
        owner=(options.get('owner') or 'the project owner').strip(),
        safety_prelude=overlay['safety_prelude'], workflow=overlay['workflow'], deploy_rules=overlay['deploy_rules'],
        gates=items(overlay.get('gates', [])), targeted_tests=items(overlay.get('targeted_tests', [])),
        heavy_classes=', '.join(overlay.get('heavy_classes', [])) or 'none', predecessor=previous, note=extra,
        **local_values)
    return root, context['name'], prompt, nontechnical


def bounded_paseo(command, label, *, env=None, cwd=None, after_start='', timeout=4, limit=256 * 1024):
    deadline = time.monotonic() + timeout
    try:
        process = subprocess.Popen(
            command, env=env, cwd=cwd,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True,
        )
    except OSError:
        raise PaseoStartError(f'{label} could not start') from None
    with process, selectors.DefaultSelector() as selector:
        try:
            output = bytearray()
            selector.register(process.stdout, selectors.EVENT_READ)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not selector.select(remaining):
                    raise ValueError(f'{label} timed out{after_start}')
                chunk = os.read(process.stdout.fileno(), min(65536, limit - len(output) + 1))
                if not chunk:
                    break
                output.extend(chunk)
                if len(output) > limit:
                    raise ValueError(f'{label} exceeded its output limit{after_start}')
            try:
                code = process.wait(timeout=max(0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                raise ValueError(f'{label} timed out{after_start}') from None
        finally:
            if process.returncode is None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
    if code:
        raise ValueError(f'{label} failed (exit {code}){after_start}')
    return output


def local_paseo_rows(home, *args):
    label = 'paseo ' + ' '.join(args[:1] if args[0] == 'ls' else args[:2])
    output = bounded_paseo(['paseo', *args, '--json', '--home', str(home)], label)
    try:
        rows = json.loads(output)
    except (ValueError, RecursionError):
        raise ValueError(f'{label} returned invalid JSON') from None
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ValueError(f'{label} returned unexpected JSON')
    return rows


def workspace(root, home=None):
    if home is None:
        result = subprocess.run(['paseo', 'workspace', 'ls', '--json'], capture_output=True, text=True)
        if result.returncode:
            raise ValueError(f'paseo workspace ls failed (exit {result.returncode})')
        rows = json.loads(result.stdout)
    else:
        rows = local_paseo_rows(home, 'workspace', 'ls')
        for row in rows:
            if row.get('isolation') == 'local' and (
                not isinstance(row.get('cwd'), str) or not isinstance(row.get('workspaceId'), str)
            ):
                raise ValueError('paseo workspace ls returned an invalid local workspace')
    found = [row['workspaceId'] for row in rows
             if row.get('isolation') == 'local' and Path(row.get('cwd', '')).resolve() == Path(root).resolve()]
    if len(found) != 1:
        if home is not None and not found:
            raise ValueError(f'no local Paseo workspace at {root}; open one in the selected local daemon first')
        raise ValueError(f'{len(found)} local Paseo workspaces at {root}; pass --workspace')
    return found[0]


def bootstrap_provider(home, *, tour, required):
    rows = local_paseo_rows(home, 'provider', 'ls')
    for provider in (('claude', 'codex') if tour else ('codex', 'claude')):
        if any(row.get('provider') == provider and row.get('status') == 'available'
               and row.get('enabled') == 'Enabled' for row in rows):
            return provider
    if required:
        raise ValueError('no available Codex or Claude provider in Paseo for machine setup')
    return None


def existing_orchestrators(common, key, home):
    rows = local_paseo_rows(home, 'ls', '--global', '--all', '--label', 'role=Orchestrator')
    matched = []
    identities = {}
    for row in rows:
        labels, cwd = row.get('labels'), row.get('cwd')
        if not isinstance(labels, dict) or labels.get('role') != 'Orchestrator':
            raise ValueError('paseo ls returned an invalid orchestrator label')
        if not isinstance(cwd, str) or not Path(cwd).expanduser().is_absolute():
            raise ValueError('paseo ls returned an invalid orchestrator cwd')
        if labels.get(PROJECT_LABEL) != key:
            if cwd not in identities:
                # Git resolves both the root checkout and linked worktrees to one identity.
                directory = git(Path(cwd).expanduser(), 'rev-parse', '--path-format=absolute', '--git-common-dir')
                identities[cwd] = Path(directory).resolve() if directory else None
            if identities[cwd] != common:
                continue
        try:
            agent_id(row.get('id'))
        except (argparse.ArgumentTypeError, TypeError):
            raise ValueError('paseo ls returned an invalid orchestrator ID') from None
        matched.append(row)
    return matched


@contextmanager
def launch_history(key):
    directory = board_directory().parent/'orchestrator'
    ancestor = directory
    while not ancestor.is_dir():
        ancestor = ancestor.parent
    if git(ancestor, 'rev-parse', '--absolute-git-dir') is not None:
        raise ValueError('orchestrator state must be outside Git repositories')
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    ensure_private(directory.lstat(), 0o700, stat.S_ISDIR)
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(directory/(key+'.lock'), flags, 0o600), 'r+') as lock:
        ensure_private(os.fstat(lock.fileno()), 0o600, stat.S_ISREG)
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield directory/(key+'.state')


def write_history(path, value):
    fd, temporary = tempfile.mkstemp(prefix='.launch-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as stream:
            stream.write(value + '\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def read_history(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd) as stream:
        ensure_private(os.fstat(stream.fileno()), 0o600, stat.S_ISREG)
        value = stream.read(34).strip()
    valid = (value == 'seen' if path.suffix == '.state'
             else len(value) == 32 and all(char in '0123456789abcdef' for char in value))
    if not valid:
        raise ValueError('invalid project orchestrator launch history')
    return value


def first_launch_tour(root):
    template = (ROOT/'core/templates/orchestrator-kickoff.md').read_text()
    fallback = ''
    if not (ROOT/'MANIFEST.json').exists():
        fallback = (f' If the link is unavailable during first-time setup, use '
                    f'`{shlex.quote(str(ROOT/"agent-kit"))}` for the tour commands.')
    return template.split('<!-- first launch tour -->\n', 1)[1].format(
        tour_skill=ROOT/'core/skills/tour/SKILL.md',
        tour_fallback=fallback, repo_arg=shlex.quote(root))


def main(argv=None):
    p = argparse.ArgumentParser(prog='agent-kit orchestrator', description=__doc__, allow_abbrev=False)
    p.add_argument('repo', type=Path)
    p.add_argument('--predecessor', type=agent_id, help='agent being replaced; its children are adopted first')
    p.add_argument('--note', help='extra launcher context appended to the kickoff')
    p.add_argument('--launch', action='store_true', help='create the agent with paseo run (default: print the kickoff)')
    p.add_argument('--setup-complete', action='store_true',
                   help='guided setup already handled the machine stage; reuse an existing project orchestrator')
    p.add_argument('--workspace', help='Paseo workspace ID (default: the single local workspace at the repository root)')
    p.add_argument('--title')
    for option in ('provider', 'thinking', 'mode'):
        p.add_argument('--'+option, help=f'default: [orchestrator].{option} in machine.toml')
    a = p.parse_args(argv)
    if a.setup_complete and a.predecessor:
        p.error('--setup-complete cannot be combined with --predecessor')
    context = project_context(a.repo)
    root, project, prompt, nontechnical = render(
        a.repo, a.predecessor, a.note, setup_complete=a.setup_complete, context=context)
    if not a.launch:
        print(prompt)
        return 0
    remote = 'PASEO_HOST' in os.environ
    if remote and (nontechnical or a.setup_complete):
        raise ValueError('machine onboarding is local; unset PASEO_HOST before launch')
    home = None if remote else local_paseo_home()
    common = Path(context['id'])
    key = repository_key(common)
    with launch_history(key) if home is not None else nullcontext() as history:
        return launch(a, root, project, prompt, nontechnical, home, common, key, history)


def launch(a, root, project, prompt, nontechnical, home, common, key, history):
    tour = False
    if history is not None:
        seen = read_history(history) is not None
        pending = history.with_suffix('.pending')
        pending_id = read_history(pending)
        if a.setup_complete or (not a.predecessor and (not seen or pending_id)):
            rows = existing_orchestrators(common, key, home)
            active = [row for row in rows if not row.get('archivedAt')]
            if a.setup_complete and len(active) > 1:
                raise ValueError('multiple active project orchestrators; choose which one to keep in Paseo')
            if pending_id:
                if any(row['labels'].get(LAUNCH_LABEL) == pending_id for row in rows):
                    write_history(history, 'seen')
                    pending.unlink()
                    seen = True
                elif not (a.setup_complete and active):
                    raise ValueError(f'an earlier launch is unconfirmed. Verify it has settled with '
                                     f'paseo ls --home {shlex.quote(str(home))} --global --all '
                                     f'--label {LAUNCH_LABEL}={pending_id}. '
                                     f'If no agent was created, clear {pending} before retrying')
            elif not seen and rows:
                write_history(history, 'seen')
                seen = True
            if a.setup_complete and active:
                print(active[0]['id'])
                return 0
        tour = not a.predecessor and not seen

    return create_orchestrator(a, root, project, prompt, nontechnical, home, key, history, tour)


def create_orchestrator(a, root, project, prompt, nontechnical, home, key, history, tour):
    machine = config_dir()/'machine.toml'
    defaults = tomllib.loads(machine.read_text()).get('orchestrator', {}) if machine.exists() else {}
    configured_provider = defaults.get('provider')
    if (a.provider and configured_provider
            and a.provider.split('/', 1)[0] != str(configured_provider).split('/', 1)[0]):
        defaults = {}
    command = ['paseo', 'run', '--no-wait', '-q',
               '--workspace', a.workspace or workspace(root, home if nontechnical else None), '--cwd', root,
               '--title', a.title or f'Orchestrator · {project}', '--label', 'role=Orchestrator']
    if nontechnical:
        command += ['--home', str(home)]
    if history is not None:
        command += ['--label', f'{PROJECT_LABEL}={key}']
    if a.predecessor:
        command += ['--label', 'predecessor='+a.predecessor]
    for option in ('provider', 'thinking', 'mode'):
        value = getattr(a, option) or defaults.get(option)
        if option == 'provider' and not value and (nontechnical or tour):
            value = bootstrap_provider(home, tour=tour, required=nontechnical)
        if value:
            command += ['--'+option, str(value)]
    # paseo run labels the calling agent as parent; a project orchestrator stands outside every cascade.
    env = {key: value for key, value in os.environ.items() if key != 'PASEO_AGENT_ID'}
    attempt = None
    if tour or a.setup_complete:
        # A retry can reconcile a lost CLI response against the agent created by this attempt.
        attempt = uuid.uuid4().hex
        command += ['--label', f'{LAUNCH_LABEL}={attempt}']
    command.append(prompt + first_launch_tour(root) if tour else prompt)
    if home is None:
        result = subprocess.run(command, capture_output=True, text=True, env=env)
        if result.returncode:
            raise ValueError(f'paseo run failed (exit {result.returncode}): {result.stderr.strip()[:300]}')
        output = result.stdout
    else:
        pending = history.with_suffix('.pending')
        after_start = (f'. The agent may have started. Check paseo ls --home {shlex.quote(str(home))} --global --all '
                       'before trying again')
        if attempt:
            write_history(pending, attempt)
        try:
            captured = bounded_paseo(command, 'paseo run', env=env, after_start=after_start,
                                     timeout=30 if a.setup_complete or not nontechnical else 4)
        except PaseoStartError:
            if attempt:
                pending.unlink()
            raise
        try:
            output = agent_id(captured.decode().strip())
        except (UnicodeDecodeError, argparse.ArgumentTypeError):
            raise ValueError(f'paseo run returned an invalid agent ID{after_start}') from None
        write_history(history, 'seen')
        if attempt:
            pending.unlink()
    print(output.strip())
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        print('agent-kit orchestrator: '+str(exc), file=sys.stderr)
        raise SystemExit(2)
