"""Plan or apply one approved Main Orchestrator setup stage."""
import argparse
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import uuid

from tools import machine_setup
from tools.agents import PARENT, agent_id
from tools.orchestrator import PROJECT_LABEL, PaseoStartError, bounded_paseo, local_directory, local_paseo_home

ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = ROOT / 'core/templates/main-orchestrator'
KICKOFF = ROOT / 'core/templates/main-orchestrator-kickoff.md'
RULE = ROOT / 'core/rules/machine/main-orchestrator.md'
OWNER_QUESTIONS = ROOT / 'core/rules/owner-questions.md'
TITLE = 'Main Orchestrator'
ROLE = f'role={TITLE}'
ATTEMPT = 'agent-kit.main-launch'
PROVIDER = re.compile(r'[\w.-]+/[\w./:@-]+')
INSTRUCTION_PATHS = ('AGENTS.md', 'AGENTS.override.md', 'CLAUDE.md', 'CLAUDE.local.md', '.claude/CLAUDE.md')
IMPORT_TOKEN = re.compile(r'@(?:\./)?[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*')
IMPORT_MARKER = re.compile(r'(?<![\w.%+-])@')
MAX_INSTRUCTION_BYTES = 256 * 1024
MAX_INSTRUCTION_FILES = 64
TRANSFER_NOTICE = ('Paseo cannot move the existing session. This transfer starts a new top-level '
                   'agent with the kickoff and leaves the original session available.')


def list_files():
    return {path.relative_to(TEMPLATES): path.read_bytes()
            for path in sorted(TEMPLATES.rglob('*.md'))}


def path_type(path):
    """Check a scaffold destination without opening or reading an existing file."""
    try:
        with machine_setup.directory_fd(path.parent) as parent:
            return os.stat(path.name, dir_fd=parent, follow_symlinks=False).st_mode
    except FileNotFoundError:
        return None


def identifier(value):
    if not isinstance(value, str):
        raise ValueError('Paseo did not return a valid identifier.')
    return agent_id(value)


def instruction_bytes(path):
    try:
        with machine_setup.directory_fd(path.parent) as parent:
            fd = os.open(path.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=parent)
            with os.fdopen(fd, 'rb') as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise ValueError(f'Use a regular instruction file at {path}.')
                data = stream.read(MAX_INSTRUCTION_BYTES + 1)
                if len(data) > MAX_INSTRUCTION_BYTES:
                    raise ValueError(f'Instruction file is too large to verify: {path}')
                return data
    except FileNotFoundError:
        return None
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise ValueError(f'Instruction files cannot be symlinks: {path}') from None
        raise


def instruction_imports(path, data):
    try:
        content = data.decode('utf-8')
    except UnicodeDecodeError:
        raise ValueError(f'Use UTF-8 for Claude instructions at {path}.') from None
    for token in content.split():
        if not IMPORT_MARKER.search(token):
            continue
        parts = token[1:].split('/')
        if (not IMPORT_TOKEN.fullmatch(token) or parts[-1] == '.'
                or any(part.casefold() in ('..', '.git') for part in parts)):
            raise ValueError(f'An instruction import in {path} is unsafe or unsupported.')
        yield path.parent / token[1:]


def write_new(path, data):
    """Publish a complete file exclusively, including against concurrent editors."""
    with machine_setup.directory_fd(path.parent, create=True) as parent:
        scratch = '.setup-orchestrator-' + uuid.uuid4().hex
        fd = os.open(scratch, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent)
        try:
            with os.fdopen(fd, 'wb') as stream:
                stream.write(data)
                stream.flush()
                machine_setup.sync_fd(stream.fileno())
            os.link(scratch, path.name, src_dir_fd=parent, dst_dir_fd=parent)
            machine_setup.sync_fd(parent)
        finally:
            os.unlink(scratch, dir_fd=parent)


class Setup:
    def __init__(self, args, technical_level=None, providers=('claude', 'codex')):
        data = local_directory('XDG_DATA_HOME', Path.home() / '.local/share')
        self.control = (Path(args.control_dir).expanduser().absolute()
                        if args.control_dir else data / 'agent-kit/control')
        if self.control == Path(self.control.anchor) or '..' in self.control.parts:
            raise ValueError('Choose an absolute control directory without parent traversal.')
        self.home = local_paseo_home()
        self.pending = (local_directory('XDG_STATE_HOME', Path.home() / '.local/state')
                        / 'agent-kit/main-orchestrator.pending')
        self.args = args
        self.providers = providers
        self.files = list_files()
        self.files[Path('AGENTS.md')] = RULE.read_bytes() + b'\n' + OWNER_QUESTIONS.read_bytes()
        if technical_level:
            self.files[Path('docs/decisions.md')] = (
                f"# Decisions\n\nOwner's preferred level of technical detail is {technical_level}. "
                'Record decisions newest first with the date, choice and reason.\n'
            ).encode()
        self.env = {key: value for key, value in os.environ.items()
                    if key not in ('PASEO_AGENT_ID', 'PASEO_HOST')}
        self.git_env = {key: value for key, value in self.env.items() if not key.startswith('GIT_')}

    def git(self, cwd, *args, check=True):
        return subprocess.run(['git', '-C', str(cwd), *args], env=self.git_env, timeout=15,
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, check=check)

    def scaffold_plan(self):
        try:
            machine_setup.check_private_directory(self.control)
        except FileNotFoundError:
            pass
        metadata = self.control / '.git'
        mode = path_type(metadata)
        if mode is not None:
            if not stat.S_ISDIR(mode):
                raise ValueError('Use a standalone control repository with a real .git directory.')
            top = self.git(self.control, 'rev-parse', '--show-toplevel').stdout.strip()
            common = self.git(self.control, 'rev-parse', '--path-format=absolute', '--git-common-dir').stdout.strip()
            if top != str(self.control) or common != str(metadata):
                raise ValueError('Use a standalone control repository with its own Git metadata.')
            if self.git(self.control, 'remote').stdout.strip():
                raise ValueError('Setup requires a local control repository without a Git remote.')
        else:
            ancestor = next(path for path in (self.control, *self.control.parents) if path.is_dir())
            if self.git(ancestor, 'rev-parse', '--git-dir', check=False).returncode == 0:
                raise ValueError('The control directory must be outside existing Git repositories.')

        create, preserve = {}, []
        for path, data in self.files.items():
            current = path_type(self.control / path)
            if current is None:
                create[str(path)] = hashlib.sha256(data).hexdigest()
            elif stat.S_ISREG(current):
                preserve.append(str(path))
            else:
                raise ValueError(f'Use a regular file for {path} before continuing.')
        return {'initialize_git': mode is None, 'create_files': create, 'preserve_files': preserve}

    def scaffold(self, plan):
        with machine_setup.directory_fd(self.control, create=True) as directory:
            machine_setup.require_private_directory(directory)
        if plan['initialize_git']:
            if path_type(self.control / '.git') is not None:
                raise ValueError('Git metadata appeared during setup. Plan again.')
            self.git(self.control, 'init', '--quiet', '--template=')
        for path in plan['create_files']:
            write_new(self.control / path, self.files[Path(path)])

    def paseo(self, *args, cwd=None, as_json=True):
        command = ['paseo', *args, '--home', str(self.home), '--json' if as_json else '--quiet']
        output = bounded_paseo(command, f'paseo {" ".join(args[:2])}', env=self.env, cwd=cwd, timeout=30)
        if as_json:
            return json.loads(output)
        return output.decode().strip()

    def rows(self, *args, cwd=None):
        rows = self.paseo(*args, cwd=cwd)
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise ValueError('Paseo returned an unexpected list.')
        return rows

    def workspace(self):
        found = [row for row in self.rows('workspace', 'ls', '--background')
                 if self.in_control(row.get('cwd'))]
        if len(found) > 1 or (found and found[0].get('isolation') != 'local'):
            raise ValueError('Paseo must have one dedicated local workspace for the control directory.')
        return identifier(found[0].get('workspaceId')) if found else None

    def in_control(self, cwd):
        return isinstance(cwd, str) and Path(cwd).is_absolute() and Path(cwd).resolve() == self.control

    def holder(self):
        rows = self.rows('agent', 'ls', '--global', '--background', '--label', ROLE)
        if len(rows) > 1:
            raise ValueError('Multiple active Main Orchestrators exist. Resolve them in Paseo first.')
        if rows and (not isinstance(rows[0].get('labels'), dict) or rows[0]['labels'].get('role') != TITLE):
            raise ValueError('Paseo did not confirm the Main Orchestrator role label.')
        return rows[0] if rows else None

    def inspect(self, identifier):
        row = self.paseo('agent', 'inspect', identifier)
        if (not isinstance(row, dict) or row.get('Id') != identifier or row.get('Archived') is not False
                or 'ParentAgentId' not in row or not isinstance(row.get('Cwd'), str)):
            raise ValueError('Could not verify the exact active Paseo agent and its parent link.')
        if row['ParentAgentId'] is not None:
            raise ValueError('The Paseo agent has a parent. Get approval to detach it and verify again.')
        return row

    def verify_workspace(self, row, workspace):
        if not workspace or row.get('workspaceId') != workspace or not self.in_control(row.get('cwd')):
            raise ValueError('The Main Orchestrator must belong to this dedicated local workspace.')
        labels = row.get('labels')
        if not isinstance(labels, dict) or labels.get(PARENT) or labels.get('parent'):
            raise ValueError('Could not verify the agent labels and independent topology.')
        agent = identifier(row.get('id'))
        if not self.in_control(self.inspect(agent)['Cwd']):
            raise ValueError('The agent inspection disagrees with its recorded workspace.')
        return agent

    def pending_operation(self):
        data = machine_setup.snapshot(self.pending, private=True).data
        if data is None:
            return None
        row = json.loads(data)
        if (not isinstance(row, dict) or row.get('control') != str(self.control)
                or row.get('home') != str(self.home) or row.get('kind') not in ('workspace', 'launch')
                or not isinstance(row.get('attempt'), str)):
            raise ValueError(f'An unresolved Main Orchestrator operation exists at {self.pending}.')
        return row

    def launch_settings(self):
        if self.args.provider:
            return {'provider': self.args.provider}
        config = self.paseo('daemon', 'config', 'get', 'daemon.agentProfiles')
        profiles = config.get('value', []) if isinstance(config, dict) else None
        if not isinstance(profiles, list) or not all(isinstance(row, dict) for row in profiles):
            raise ValueError('Could not verify local Paseo profiles. Select a provider and model explicitly.')
        for name in (TITLE, 'Orchestrator'):
            matches = [row for row in profiles if row.get('name') == name and row.get('provider') in self.providers]
            if len(matches) > 1:
                raise ValueError(f'Several Paseo profiles are named {name}. Select a provider and model explicitly.')
            if matches:
                profile = matches[0]
                provider = f'{profile["provider"]}/{profile.get("model") or ""}'
                if not PROVIDER.fullmatch(provider):
                    raise ValueError(f'The {name} profile has no usable model. Select a provider and model explicitly.')
                result = {'provider': provider, 'profile': name}
                for flag, key in (('mode', 'modeId'), ('thinking', 'thinkingOptionId')):
                    if isinstance(profile.get(key), str) and profile[key]:
                        result[flag] = profile[key]
                return result
        raise ValueError('Paseo cannot move the current session to the control workspace. '
                         'Choose a provider and model to plan a transfer.')

    def activation_plan(self):
        scaffold = self.scaffold_plan()
        if scaffold['initialize_git'] or scaffold['create_files']:
            raise ValueError('Apply the scaffold stage before planning activation.')
        pending = self.pending_operation()
        workspace, holder = self.workspace(), self.holder()
        if pending and ((pending['kind'] == 'workspace' and not workspace)
                        or (pending['kind'] == 'launch'
                            and (not holder or holder.get('labels', {}).get(ATTEMPT) != pending['attempt']))):
            raise ValueError(f'An operation may have succeeded. Check Paseo and resolve {self.pending} before retrying.')
        if holder:
            identifier = self.verify_workspace(holder, workspace)
            return {'action': 'reuse', 'agent': identifier, 'workspace': workspace, 'pending': pending}

        source = os.environ.get('PASEO_AGENT_ID')
        if not source:
            raise ValueError('Plan activation from the top-level Paseo agent that received setup.')
        source = agent_id(source)
        source_cwd = self.inspect(source)['Cwd']
        if workspace and self.in_control(source_cwd):
            scoped = self.rows('agent', 'ls', '--background', cwd=self.control)
            match = next((row for row in scoped if row.get('id') == source and row.get('workspaceId') == workspace), None)
            if match:
                self.verify_workspace(match, workspace)
                labels = match['labels']
                if PROJECT_LABEL in labels or labels.get('role') == 'Orchestrator':
                    raise ValueError('This session is assigned to a project. Use a dedicated setup session.')
                return {'action': 'adopt', 'agent': source, 'workspace': workspace, 'pending': pending,
                        'prior_role': labels.get('role')}
        return {'action': 'transfer', 'agent': source, 'workspace': workspace, 'pending': pending,
                **self.launch_settings()}

    def clear_pending(self):
        snapshot = machine_setup.snapshot(self.pending, private=True)
        machine_setup.atomic_write(self.pending, machine_setup.ABSENT, snapshot)

    def start_operation(self, kind, *args, attempt=None, as_json=True):
        write_new(self.pending, machine_setup.json_bytes({
            'kind': kind, 'attempt': attempt or uuid.uuid4().hex,
            'control': str(self.control), 'home': str(self.home),
        }))
        try:
            return self.paseo(*args, as_json=as_json)
        except PaseoStartError:
            self.clear_pending()
            raise
        except (ValueError, UnicodeError) as error:
            raise ValueError(f'{error}. Check Paseo before resolving the pending operation at {self.pending}.') from None

    def activate(self, plan):
        action, workspace, identifier = (plan[key] for key in ('action', 'workspace', 'agent'))
        if plan['pending']:
            self.clear_pending()
        if action == 'reuse':
            return identifier, None
        if action == 'adopt':
            kickoff = self.checked_instructions(plan)
            self.paseo('agent', 'update', identifier, '--name', TITLE, '--label', ROLE, as_json=False)
        else:
            if not workspace:
                self.start_operation('workspace', 'workspace', 'create', '--isolation', 'local',
                                     '--path', str(self.control), '--title', TITLE, '--no-background')
                workspace = self.workspace()
                if not workspace:
                    raise ValueError(f'Workspace creation is unresolved. Check Paseo and {self.pending}.')
                self.clear_pending()
            if self.holder():
                raise ValueError('A Main Orchestrator appeared during setup. Plan again.')
            attempt = uuid.uuid4().hex
            settings = [f'--{option}={plan[option]}' for option in ('provider', 'thinking', 'mode') if option in plan]
            kickoff = self.checked_instructions(plan)
            identifier = agent_id(self.start_operation(
                'launch', 'run', '--no-wait', '--workspace', workspace, '--cwd', str(self.control),
                '--title', TITLE, *settings, '--label', ROLE,
                '--label', f'{ATTEMPT}={attempt}', '--label', f'predecessor={identifier}',
                kickoff, attempt=attempt, as_json=False))
        holder = self.holder()
        if not holder or self.verify_workspace(holder, workspace) != identifier:
            raise ValueError('Paseo did not confirm the expected Main Orchestrator. Check before retrying.')
        if action == 'transfer':
            if holder['labels'].get(ATTEMPT) != attempt:
                raise ValueError('Paseo did not confirm the launch attempt.')
            self.clear_pending()
        return identifier, kickoff if action == 'adopt' else None

    def instruction_review(self):
        reviewed = {}
        traversed = set()

        def visit(relative, stack=(), *, imports=False):
            if relative in stack:
                raise ValueError(f'Instruction import cycle at {self.control / relative}.')
            if relative in traversed or (not imports and relative in reviewed):
                return
            path = self.control / relative
            data = instruction_bytes(path)
            if data is None:
                if stack:
                    raise ValueError(f'An instruction import from {self.control / stack[-1]} is missing.')
                return
            if relative not in reviewed:
                if len(reviewed) >= MAX_INSTRUCTION_FILES:
                    raise ValueError('Too many workspace instructions to verify safely.')
                source = 'kit-default' if data == self.files.get(relative) else 'owner-local'
                reviewed[relative] = {'path': str(path), 'sha256': hashlib.sha256(data).hexdigest(),
                                      'source': source}
            elif hashlib.sha256(data).hexdigest() != reviewed[relative]['sha256']:
                raise ValueError('Workspace instructions changed while resolving imports. Plan again.')
            if imports:
                for dependency in instruction_imports(relative, data):
                    visit(dependency, (*stack, relative), imports=True)
                traversed.add(relative)

        for name in INSTRUCTION_PATHS:
            relative = Path(name)
            visit(relative, imports=relative.name.startswith('CLAUDE'))
        return [reviewed[path] for path in sorted(reviewed)]

    def kickoff(self):
        return KICKOFF.read_bytes() + b'\n' + OWNER_QUESTIONS.read_bytes()

    def checked_instructions(self, plan):
        kickoff = self.kickoff()
        if (hashlib.sha256(kickoff).hexdigest() != plan['kickoff_sha256']
                or self.instruction_review() != plan['instructions']):
            raise ValueError('The workspace instructions changed during apply. Review a new plan before activating.')
        return kickoff.decode('utf-8')

    def plan(self):
        if self.args.stage == 'scaffold':
            stage = self.scaffold_plan()
        else:
            stage = self.activation_plan()
            stage['kickoff_sha256'] = hashlib.sha256(self.kickoff()).hexdigest()
            stage['instructions'] = self.instruction_review()
        plan = {'stage': self.args.stage, 'control_dir': str(self.control), 'details': stage}
        if self.args.stage == 'activate':
            plan['paseo_home'] = str(self.home)
            plan['pending_path'] = str(self.pending)
            if stage['action'] == 'transfer':
                plan['notice'] = TRANSFER_NOTICE
        plan['plan_id'] = hashlib.sha256(machine_setup.json_bytes(plan)).hexdigest()
        return plan

    def apply(self, approval, *, approve_transfer=False):
        with machine_setup.machine_lock():
            plan = self.plan()
            if plan['plan_id'] != approval:
                raise ValueError('The setup plan changed. Review a new plan before applying.')
            details = plan['details']
            if self.args.stage == 'scaffold':
                self.scaffold(details)
            else:
                if details['action'] == 'transfer' and not approve_transfer:
                    raise ValueError('This starts a new session. Obtain explicit owner approval for the transfer.')
                plan['main_orchestrator_id'], kickoff = self.activate(details)
                if kickoff is not None:
                    plan['kickoff'] = kickoff
            plan['applied'] = True
            return plan


def steps(session):
    """Expose the same staged operations to the conversational Setup Agent."""
    from tools.setup_agent import SetupStop, Step

    def planner(stage):
        options = session.inputs.get('extensions', {}).get('orchestrator', {})
        if set(options) - {'control_dir', 'provider'}:
            raise SetupStop('Use only control_dir and provider in the orchestrator setup options.')
        control, provider = options.get('control_dir'), options.get('provider')
        if control is not None and (not isinstance(control, str) or not control.startswith('/') or '\0' in control):
            raise SetupStop('Choose an absolute local path for orchestrator.control_dir.')
        if provider is not None and (not isinstance(provider, str) or not PROVIDER.fullmatch(provider)
                                     or provider.split('/', 1)[0] not in session.inputs['providers']):
            raise SetupStop('Use a PROVIDER/MODEL pair from the providers selected during the setup interview.')
        setup = Setup(argparse.Namespace(stage=stage, control_dir=control, provider=provider),
                      technical_level=session.inputs['technical_level'], providers=session.inputs['providers'])
        if setup.home != session.guide.home or 'PASEO_HOST' in os.environ:
            raise SetupStop('The verified local Paseo target changed. Run setup preflight again.')
        try:
            plan = setup.plan()
        except (ValueError, argparse.ArgumentTypeError) as error:
            raise SetupStop(str(error)) from None
        details = plan['details']
        if stage == 'scaffold':
            summary = 'Prepare the private local Git control workspace.'
            complete = not (details['initialize_git'] or details['create_files'])
        else:
            action = details['action']
            summary = {
                'adopt': 'Adopt the current top-level session as Main Orchestrator.',
                'reuse': 'Reuse the verified Main Orchestrator.',
                'transfer': 'Transfer the Main Orchestrator role to a new independent session.',
            }[action]
            complete = action == 'reuse' and not details['pending']
        if complete:
            return Step(summary, 'complete', plan)

        def run():
            try:
                return setup.apply(plan['plan_id'], approve_transfer=details.get('action') == 'transfer')
            except (ValueError, argparse.ArgumentTypeError) as error:
                raise SetupStop(str(error)) from None

        return Step(summary, 'ready', plan, plan['plan_id'], run)

    return {'orchestrator-scaffold': lambda: planner('scaffold'),
            'orchestrator-activate': lambda: planner('activate')}


def main(argv=None):
    parser = argparse.ArgumentParser(prog='agent-kit setup-orchestrator', description=__doc__, allow_abbrev=False)
    operation = parser.add_mutually_exclusive_group(required=True)
    operation.add_argument('--plan', action='store_true', help='show the current read-only plan')
    operation.add_argument('--apply', metavar='PLAN_ID', help='apply this exact owner-approved plan')
    parser.add_argument('--stage', choices=('scaffold', 'activate'), default='scaffold')
    parser.add_argument('--control-dir', metavar='PATH', help='standalone private control repository')
    parser.add_argument('--provider', metavar='PROVIDER/MODEL', help='model selected for an approved transfer')
    parser.add_argument('--approve-transfer', action='store_true', help='explicitly authorize a new top-level session')
    parser.add_argument('--json', action='store_true', help='emit the plan or result as JSON')
    args = parser.parse_args(argv)
    if args.provider and not PROVIDER.fullmatch(args.provider):
        parser.error('--provider must be a PROVIDER/MODEL pair')
    if args.approve_transfer and (not args.apply or args.stage != 'activate'):
        parser.error('--approve-transfer requires --stage activate --apply')
    if 'PASEO_HOST' in os.environ:
        parser.error('Unset PASEO_HOST before running machine-local setup.')
    try:
        setup = Setup(args)
        plan = setup.plan() if args.plan else setup.apply(args.apply, approve_transfer=args.approve_transfer)
        print(json.dumps(plan, indent=2) if args.json else describe(plan))
        return 0
    except (ValueError, OSError, subprocess.SubprocessError, argparse.ArgumentTypeError,
            KeyError, TypeError) as error:
        print(f'setup-orchestrator: {error}', file=sys.stderr)
        return 2


def describe(plan):
    details = plan['details']
    lines = [f'{plan["stage"].capitalize()} at {plan["control_dir"]}']
    if plan['stage'] == 'scaffold':
        if details['initialize_git']:
            lines.append('  Initialize local Git without a remote.')
        lines.extend(f'  Create {path}' for path in details['create_files'])
        lines.extend(f'  Preserve {path}' for path in details['preserve_files'])
    else:
        lines.append(f'  {details["action"].capitalize()} from agent {details["agent"]}.')
        if 'notice' in plan:
            lines.append('  ' + plan['notice'])
        if details['workspace']:
            lines.append(f'  Use local Paseo workspace {details["workspace"]}.')
        else:
            lines.append('  Create a dedicated local Paseo workspace.')
        if details.get('provider'):
            profile = f' from the {details["profile"]} profile' if 'profile' in details else ''
            lines.append(f'  Use {details["provider"]}{profile}.')
        lines.extend(f'  {row["path"]} ({row["source"]}, sha256 {row["sha256"]})'
                     for row in details['instructions'])
    if plan.get('applied'):
        lines.append('Applied.')
        if 'main_orchestrator_id' in plan:
            lines.append(f'Main Orchestrator ID {plan["main_orchestrator_id"]}')
        if 'kickoff' in plan:
            lines.append(plan['kickoff'])
    else:
        lines.append(f'Plan ID {plan["plan_id"]}')
    return '\n'.join(lines)
