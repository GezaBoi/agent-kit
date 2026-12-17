"""Guide the first local agent-kit machine and project setup."""
import argparse
from contextlib import contextmanager, nullcontext, redirect_stdout
import fcntl
from io import StringIO
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tomllib

from generate import orchestrator_options, validate_overlay
from tools import command_link, machine_setup
from tools.machine import config_dir
from tools.orchestrator import bounded_paseo, local_paseo_home

ROOT = Path(__file__).resolve().parents[1]
MIN_PASEO = (0, 20, 0)
PLUGIN = ROOT / 'plugins/work-board'
RELOAD_MARKER = machine_setup.Snapshot(b'1\n', 0o600)


def supported_version(value):
    match = re.fullmatch(r'v?(\d+)\.(\d+)\.(\d+)(-[\w.-]+)?(?:\+[\w.-]+)?', str(value))
    if not match:
        return False
    version = tuple(map(int, match.groups()[:3]))
    return version > MIN_PASEO or (version == MIN_PASEO and match[4] is None)


def approve(message):
    print(message)
    return input('Proceed? Type yes to approve [no]: ').strip().lower() == 'yes'


def command_json(command, label, *, env, timeout=15):
    output = bounded_paseo(command, label, env=env, timeout=timeout)
    try:
        return json.loads(output)
    except (ValueError, RecursionError):
        raise ValueError(f'{label} returned invalid JSON') from None


def board_config(path, *, setting='agent_kit', desired=None):
    before = machine_setup.snapshot(path)
    text = (before.data or b'').decode()
    data = tomllib.loads(text)
    board = data.get('work_board', {})
    if not isinstance(board, dict) or type(board.get('send', False)) is not bool:
        raise ValueError('Check the work_board table and send setting in machine.toml.')
    current = board.get(setting)
    if desired is None:
        if isinstance(current, str) and Path(current).is_absolute() and shutil.which(current):
            return None
        launcher = ROOT / 'agent-kit'
        link = command_link.default_destination()
        if link.is_symlink() and link.resolve() == launcher:
            launcher = link
        desired = str(launcher)
        if not shutil.which(desired):
            raise ValueError('Make the agent-kit runner executable.')
    if current == desired:
        return None
    value = json.dumps(desired, ensure_ascii=False)
    expected = {**data, 'work_board': {**board, setting: desired}}
    # Try small edits and verify the full parsed document. Never reserialize
    # unrelated settings, and leave layouts we cannot edit safely to the owner.
    table = r'''(?:work_board|"work_board"|'work_board')'''
    key = rf'''(?:{setting}|"{setting}"|'{setting}')'''
    newline = '\r\n' if '\r\n' in text else '\n'
    candidates = []
    if setting in board:
        string = r'''(?:"(?:[^"\\\r\n]|\\.)*"|'[^'\r\n]*')'''
        for match in re.finditer(rf'(?m)^([ \t]*(?:{table}[ \t]*\.[ \t]*)?{key}[ \t]*=[ \t]*)'
                                 rf'({string})(?=[ \t]*(?:#|\r?$))', text):
            candidates.append(text[:match.start(2)] + value + text[match.end(2):])
        for match in re.finditer(rf'(?<=[{{,])[ \t]*{key}[ \t]*=[ \t]*({string})(?=[ \t]*[,}}])', text):
            candidates.append(text[:match.start(1)] + value + text[match.end(1):])
    else:
        for match in re.finditer(rf'(?m)^[ \t]*\[[ \t]*{table}[ \t]*\][ \t]*(?:#[^\r\n]*)?\r?(?:\n|$)', text):
            ending = '' if match[0].endswith('\n') else newline
            candidates.append(text[:match.end()] + ending + f'{setting} = {value}' + newline + text[match.end():])
        for match in re.finditer(rf'(?m)^[ \t]*{table}[ \t]*=[ \t]*\{{', text):
            separator = '' if re.match(r'[ \t]*\}', text[match.end():]) else ', '
            candidates.append(text[:match.end()] + f' {setting} = {value}' + separator + text[match.end():])
        candidates.append(text + (newline if text else '') + '[work_board]' + newline
                          + f'{setting} = {value}' + newline)
        candidates.append(f'work_board.{setting} = {value}' + newline + text)
    for candidate in candidates:
        try:
            if tomllib.loads(candidate) == expected:
                mode = before.mode if before.data is not None else 0o600
                return machine_setup.Change(path, before, machine_setup.Snapshot(candidate.encode(), mode))
        except tomllib.TOMLDecodeError:
            continue
    raise ValueError(f'Update work_board.{setting} in machine.toml, preserving the existing settings.')


class Guide:
    def __init__(self, sync_runner):
        self.sync_runner = sync_runner
        self.home = local_paseo_home()
        self.reload_marker = self.home / '.agent-kit-reload-pending'
        self.env = {key: value for key, value in os.environ.items()
                    if key not in ('PASEO_HOST', 'PASEO_AGENT_ID')}
        self.checks = {}
        self.providers = []
        self.ready = False
        self.machine_preview = None
        self.board_change = None
        self.path_link = None
        self.skill_links = []
        self.plugin = None
        self.plugins_enabled = None
        self.repo = None
        self.common = None

    def check(self, name, status, detail):
        self.checks[name] = {'status': status, 'detail': detail}

    def paseo(self, *args, as_json=True, timeout=15):
        label = 'paseo ' + ' '.join(args[:2] if args[0] in ('plugin', 'workspace', 'daemon', 'provider') else args[:1])
        command = ['paseo', *args, '--home', str(self.home)]
        if as_json:
            return command_json([*command, '--json'], label, env=self.env, timeout=timeout)
        return bounded_paseo(command, label, env=self.env, timeout=timeout)

    def machine_setup(self, *args):
        output = StringIO()
        with redirect_stdout(output):
            machine_setup.main([*args, '--json'])
        return json.loads(output.getvalue())

    def launch(self, workspace, provider):
        command = [sys.executable, '-B', str(ROOT / 'sync.py'), 'orchestrator', str(self.repo),
                   '--launch', '--workspace', workspace, '--provider', provider, '--setup-complete']
        # The orchestrator owns launch output and the check-before-retrying error.
        result = subprocess.run(command, env=self.env, stdin=subprocess.DEVNULL, check=False)
        if result.returncode:
            raise ValueError('The orchestrator launch was not confirmed. Check Paseo before trying again.')

    def rows(self, *args):
        rows = self.paseo(*args)
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise ValueError(f'paseo {args[0]} returned unexpected JSON')
        return rows

    def plugin_row(self):
        found = [row for row in self.rows('plugin', 'ls') if row.get('id') == 'work-board']
        if len(found) > 1:
            raise ValueError('Paseo returned multiple work-board registrations.')
        return found[0] if found else None

    def plugin_gate(self):
        result = self.paseo('daemon', 'config', 'get', 'pluginsEnabled')
        if not isinstance(result, dict) or (result.get('set') is not False and type(result.get('value')) is not bool):
            raise ValueError('Could not verify Paseo pluginsEnabled.')
        return result.get('value') is True

    def managed_path(self, name):
        return config_dir().absolute() / name

    def pending_reload(self):
        return os.path.lexists(self.reload_marker)

    @contextmanager
    def reload_lock(self):
        # Serialize approved writes/reloads for this Paseo home. The shared
        # machine-setup transaction uses its own lock on the system temp root.
        with machine_setup.directory_fd(self.home, create=True) as directory:
            if not os.path.samestat(os.fstat(directory), Path('/tmp').stat()):
                fcntl.flock(directory, fcntl.LOCK_EX)
            yield

    def begin_reload(self):
        machine_setup.atomic_write(self.reload_marker, RELOAD_MARKER, machine_setup.ABSENT)

    def finish_reload(self):
        if machine_setup.snapshot(self.reload_marker, private=True) != RELOAD_MARKER:
            raise ValueError(f'Could not verify the pending reload marker at {self.reload_marker}.')
        result = self.paseo('reload')
        if (not isinstance(result, dict) or result.get('error')
                or result.get('ok') is False or result.get('success') is False
                or result.get('reloaded') is False or result.get('restartRequired') is True):
            raise ValueError('Paseo did not confirm the configuration reload.')
        machine_setup.atomic_write(self.reload_marker, machine_setup.ABSENT, RELOAD_MARKER)

    def recover_reload(self):
        if not self.pending_reload():
            return
        if not approve(f'Reload local Paseo at {self.home} to activate a previous configuration change. '
                       f'After a confirmed reload, remove {self.reload_marker}.'):
            return
        with self.reload_lock():
            if self.pending_reload():
                self.finish_reload()
        self.check('Paseo reload', 'ready', 'The previous configuration change was reloaded.')
        self.discover_board()

    def reload_detail(self, *, machine_plan=False):
        detail = f'Record pending reload at {self.reload_marker} before writing, then reload Paseo and clear it on success.'
        if machine_plan:
            detail += ' Also clear the marker if the apply fails before any settings are written.'
        return detail

    def blocked(self):
        return (not self.ready or not self.providers or self.checks['Git']['status'] != 'ready'
                or 'PASEO_HOST' in os.environ)

    def discover(self):
        if 'PASEO_HOST' in os.environ:
            self.check('PASEO_HOST', 'blocked', 'Unset PASEO_HOST before guided setup. The guide targets a local daemon.')
        self.check('Python', 'ready', f'{sys.version.split()[0]} (3.11+ required).')
        try:
            bounded_paseo(['git', '--version'], 'Git', env=self.env)
        except ValueError:
            self.check('Git', 'blocked', 'Install Git and put it on PATH.')
        else:
            self.check('Git', 'ready', 'Git is available.')
        gh = shutil.which('gh')
        self.check('GitHub CLI (optional)', 'ready' if gh else 'optional',
                   'gh is available.' if gh else 'Install gh if you need GitHub PR features.')

        try:
            cli = bounded_paseo(['paseo', '--version'], 'Paseo CLI version', env=self.env).decode().strip()
        except (ValueError, UnicodeError):
            cli = None
        cli_ready = supported_version(cli)
        self.check('Paseo CLI', 'ready' if cli_ready else 'blocked',
                   f'{cli}.' if cli_ready else 'Install or update the Paseo CLI to 0.20.0 or later.')
        daemon_ready = False
        if cli:
            try:
                status = self.paseo('status')
            except ValueError:
                status = {}
            if isinstance(status, dict):
                daemon = status.get('daemonVersion')
                daemon_ready = (supported_version(daemon)
                                and status.get('connectedDaemon') in ('reachable', None)
                                and status.get('localDaemon') in ('running', None))
        self.check('Paseo daemon', 'ready' if daemon_ready else 'blocked',
                   f'{daemon} at {self.home}.' if daemon_ready else
                   f'Start or update the local Paseo daemon at {self.home} to 0.20.0 or later.')
        self.ready = cli_ready and daemon_ready
        if self.pending_reload():
            self.check('Paseo reload', 'pending', f'Approve a local reload to clear {self.reload_marker}.')
        try:
            providers = self.rows('provider', 'ls') if self.ready else []
        except ValueError:
            providers = []
        for provider in ('claude', 'codex'):
            available = any(row.get('provider', row.get('id')) == provider and machine_setup.advertised(row)
                            for row in providers)
            if available:
                self.providers.append(provider)
            installed = shutil.which(provider) is not None
            self.check(provider.title(), 'ready' if available else 'unavailable',
                       'Available in Paseo. Login and model access are unverified.' if available else
                       'CLI found. Check that the provider is available in local Paseo.' if installed else
                       f'Install or enable {provider.title()} in Paseo if you want to use it.')

        if self.ready:
            self.discover_board()
            if self.providers:
                self.discover_machine_profiles()
            else:
                self.check('Machine profiles', 'blocked', 'Make Claude or Codex available in the local Paseo daemon.')
        else:
            self.check('Work Board', 'blocked', 'Requires a compatible local Paseo CLI and daemon.')
            self.check('Machine profiles', 'blocked', 'Requires a compatible local Paseo CLI and daemon.')
        self.discover_skills()
        self.discover_link()

    def discover_machine_profiles(self):
        self.machine_preview = None
        try:
            self.machine_preview = self.machine_setup('--dry-run')
            if not self.machine_preview.get('ok'):
                self.check('Machine profiles', 'blocked', self.machine_preview['error'])
            else:
                changed = self.machine_preview['changed_files']
                self.check('Machine profiles', 'pending' if changed else 'ready',
                           'Review the proposed settings.' if changed else 'Local profiles and settings match.')
        except ValueError as error:
            self.check('Machine profiles', 'blocked', str(error))

    def discover_board(self):
        path = self.managed_path('machine.toml')
        visibility = (f'Paseo must read {path}. Daemon visibility is unverified. '
                      'Use the same agent-kit config directory in the daemon and the shell '
                      '(AGENT_KIT_CONFIG_HOME, or the agent-kit directory under XDG_CONFIG_HOME).')
        try:
            self.board_change = board_config(path)
        except (OSError, ValueError):
            self.check('Board runner path', 'blocked', 'Check machine.toml and set work_board.agent_kit to an absolute executable.')
        else:
            self.check('Board runner path', 'pending' if self.board_change else 'unverified',
                       visibility if self.board_change else f'An absolute runner path is configured locally. {visibility}')
        try:
            self.plugin = self.plugin_row()
            if self.plugin is None or self.plugin.get('enabled') is True:
                self.plugins_enabled = self.plugin_gate()
            if self.plugin is None:
                self.check('Work Board', 'pending', 'Install Work Board from this checkout and reload the plugin.')
            elif self.plugin.get('enabled') is not True:
                self.check('Work Board', 'blocked', 'Work Board is installed and disabled. Enable it from Paseo if desired.')
            elif self.plugin.get('status') == 'running' and self.plugins_enabled:
                self.check('Work Board', 'running', 'The Work Board plugin is installed and running.')
            else:
                self.check('Work Board', 'pending', 'Work Board is installed. Reload it to check that it starts.')
        except ValueError as error:
            self.check('Work Board', 'blocked', str(error))

    def discover_skills(self):
        claude = Path(os.environ.get('CLAUDE_CONFIG_DIR') or Path.home() / '.claude').expanduser().absolute()
        for name in ('o', 'tour'):
            source = ROOT / 'core/skills' / name
            target = claude / 'skills' / name
            if target.is_symlink() and target.resolve() == source.resolve() and (source / 'SKILL.md').is_file():
                self.check(f'/{name} skill', 'ready', f'Linked at {target}.')
            elif os.path.lexists(target):
                self.check(f'/{name} skill', 'preserved', f'Existing entry at {target}.')
            elif (source / 'SKILL.md').is_file():
                self.skill_links.append((name, source, target))
                self.check(f'/{name} skill', 'pending', f'Link {target} to {source}.')
            else:
                self.check(f'/{name} skill', 'unavailable', f'Skill source is missing at {source}.')

    def discover_link(self):
        try:
            self.path_link = command_link.plan_link(ROOT / 'agent-kit')
        except (OSError, ValueError) as error:
            self.check('Command link', 'unavailable', str(error))
            return
        link = self.path_link
        if link.installed:
            self.report_link_installed()
        else:
            self.check('Command link', 'pending', f'Link {link.destination} to {link.source}.')

    def report_link_installed(self):
        link = self.path_link
        verify = shlex.join([str(link.destination), 'link', '--check'])
        self.check('Command link', 'installed',
                   f'Linked at {link.destination}. Verify PATH visibility from each Paseo agent with {verify}.')

    def install_link(self):
        link = self.path_link
        if link and not link.installed:
            if approve(f'Link {link.destination} to {link.source}.'):
                command_link.apply_link(link)
                self.report_link_installed()

    def preview(self):
        actions = []
        checks = self.report_checks()
        if self.blocked():
            return {'ok': False, 'checks': checks, 'machine_setup': None, 'actions': actions}
        if self.path_link and not self.path_link.installed:
            actions.append(f'Link {self.path_link.destination} to {self.path_link.source}.')
        if self.pending_reload():
            actions.append(f'Reload the previously saved Paseo configuration and clear {self.reload_marker} on success.')
        if self.board_change:
            actions.append(f'Set the Work Board launcher in {self.board_change.path}.')
        if self.checks['Work Board']['status'] == 'pending':
            if self.plugins_enabled is False:
                actions.append('Enable trusted unsandboxed plugins on the local daemon. ' + self.reload_detail())
            if self.plugin is None:
                actions.append(f'Trust and install {PLUGIN}, then reload Work Board.')
            else:
                actions.append('Reload the installed Work Board plugin.')
        if self.machine_preview and self.machine_preview.get('ok') and self.machine_preview['changed_files']:
            actions.append('Refresh the machine-setup preview, apply the approved plan, and save a rollback backup.'
                           + (' ' + self.reload_detail(machine_plan=True) if self.machine_preview['reload_required'] else ''))
        actions.extend(f'Link {target} to {source}.' for _, source, target in self.skill_links)
        actions.append('Reconcile the weekly model check unless opted out in machine.toml.')
        if not os.path.lexists(self.managed_path(self.sync_runner.SETUP_MARKER)):
            actions.append('Record that guided machine setup was reviewed and dismiss the first-install hint.')
        actions.append('Optionally set up a Git project, create or reuse a local workspace, and start its orchestrator.')
        return {'ok': True, 'checks': checks, 'machine_setup': self.machine_preview, 'actions': actions}

    def show_machine_plan(self):
        proposed = self.machine_preview['proposed_values']
        print(json.dumps(proposed, indent=2))
        if any(profile.get('modeId') == 'full-access'
               for profile in proposed.get('paseo', {}).get('daemon.agentProfiles', [])):
            print('Codex full-access runs commands without a filesystem sandbox or per-command approval.')

    def machine_profiles(self):
        if self.pending_reload():
            return
        # Plugin enablement and installation can change the config that the
        # machine plan fingerprints and backs up.
        self.discover_machine_profiles()
        plan = self.machine_preview
        if not plan or not plan.get('ok') or not plan['changed_files']:
            return
        print('Proposed machine settings')
        print(plan['reason'])
        for path in plan['changed_files']:
            print(f'  {path}')
        self.show_machine_plan()
        needs_reload = plan['reload_required']
        if not approve('Apply these settings and save a private rollback backup.'
                       + (' ' + self.reload_detail(machine_plan=True) if needs_reload else '')):
            return
        with self.reload_lock() if needs_reload else nullcontext():
            if self.pending_reload():
                raise ValueError('A previous Paseo reload is pending. Run setup again to review it.')
            if needs_reload:
                self.begin_reload()
            result = self.machine_setup('--apply', '--expect-plan', plan['plan_id'])
            if result.get('backup_stamp'):
                print('Rollback with ' + shlex.join([str(ROOT / 'agent-kit'), 'machine-setup',
                                                     '--rollback', result['backup_stamp']]))
                print('After rollback, reload local Paseo if the command requests it.')
            if not result.get('ok'):
                # machine-setup reserves a backup stamp before writing settings.
                if needs_reload and result['backup_stamp'] is None and result['reload_required'] is False:
                    try:
                        machine_setup.atomic_write(self.reload_marker, machine_setup.ABSENT, RELOAD_MARKER)
                    except (OSError, machine_setup.SetupError):
                        print(f'Could not confirm removal of the pending reload marker at {self.reload_marker}.')
                raise ValueError(result['error'])
            if needs_reload:
                self.finish_reload()
        self.check('Machine profiles', 'ready', 'Applied the approved settings.')

    def board_runner(self):
        change = board_config(self.managed_path('machine.toml'))
        if not change:
            return
        launcher = tomllib.loads(change.after.data.decode())['work_board']['agent_kit']
        default = Path.home() / '.config/agent-kit/machine.toml'
        confirm_path = (
            'Confirm that the local Paseo daemon uses this configuration path before approving. '
            if change.path != default else ''
        )
        if approve(f'Set work_board.agent_kit in {change.path} to {launcher}. ' + confirm_path):
            with machine_setup.machine_lock():
                machine_setup.atomic_write(change.path, change.after, change.before)
            self.check('Board runner path', 'unverified',
                       f'The absolute runner path is configured in {change.path}. '
                       'Daemon visibility is unverified. Align the daemon’s config root with this path.')

    def work_board(self):
        if self.pending_reload() or self.checks['Work Board']['status'] != 'pending':
            return
        if self.plugins_enabled is False:
            if not approve(f'Enable trusted plugins for the local Paseo daemon at {self.home}. '
                           'Enabled plugins run unsandboxed with the daemon user’s permissions. ' + self.reload_detail()):
                return
            with self.reload_lock():
                if self.pending_reload():
                    raise ValueError('A previous Paseo reload is pending. Run setup again to review it.')
                if not self.plugin_gate():
                    self.begin_reload()
                    self.paseo('daemon', 'config', 'set', 'pluginsEnabled', 'true', as_json=False)
                    self.finish_reload()
                if self.plugin is not None:
                    self.plugin = self.plugin_row()
                    if self.plugin and self.plugin.get('enabled') is not True:
                        self.check('Work Board', 'preserved', 'Work Board is installed and disabled.')
                        return
                    if self.plugin and self.plugin.get('status') == 'running':
                        self.check('Work Board', 'running', 'Work Board is installed and running.')
                        return
        if self.plugin is None:
            if not approve(f'Trust and path-install the unsandboxed Work Board plugin from {PLUGIN}, then reload it.'):
                return
        elif not approve('Reload the installed Work Board plugin to activate it.'):
            return
        with self.reload_lock():
            if self.pending_reload():
                raise ValueError('A previous Paseo reload is pending. Run setup again to review it.')
            current = self.plugin_row()
            if current != self.plugin:
                self.check('Work Board', 'preserved', 'Work Board registration changed during setup.')
                return
            if self.plugin is None:
                self.paseo('plugin', 'install', str(PLUGIN), as_json=False, timeout=60)
                current = self.plugin_row()
                if current is None or current.get('enabled') is not True:
                    raise ValueError('Paseo did not report an enabled Work Board installation.')
            self.paseo('plugin', 'reload', 'work-board', as_json=False, timeout=60)
            current = self.plugin_row()
        if current is None or current.get('enabled') is not True or current.get('status') != 'running':
            raise ValueError('Work Board did not reach running status. Check Paseo plugin logs before retrying.')
        self.check('Work Board', 'running', 'Work Board is installed and running.')

    def install_skills(self):
        for name, source, target in self.skill_links:
            if approve(f'Link the Claude /{name} skill at {target} to {source}.'):
                target.parent.mkdir(parents=True, exist_ok=True)
                try:
                    target.symlink_to(source, target_is_directory=True)
                except FileExistsError:
                    self.check(f'/{name} skill', 'preserved', f'Existing entry at {target}.')
                else:
                    self.check(f'/{name} skill', 'ready', f'Linked at {target}.')

    def record_completion(self):
        if self.pending_reload():
            return
        path = self.managed_path(self.sync_runner.SETUP_MARKER)
        if not os.path.lexists(path) and approve(f'Record that you reviewed guided machine setup at {path}. '
                                                'This dismisses the first-install hint.'):
            with machine_setup.machine_lock():
                if not os.path.lexists(path):
                    machine_setup.atomic_write(path, machine_setup.Snapshot(b'1\n', 0o600), machine_setup.ABSENT)

    def model_schedule(self):
        from tools.model_schedule import reconcile_note
        if note := reconcile_note():
            print(f'Model freshness: {note}')

    def local_workspace(self, repo=None):
        repo = self.repo if repo is None else repo
        found = []
        for row in self.rows('workspace', 'ls'):
            if row.get('isolation') != 'local':
                continue
            cwd, workspace = row.get('cwd'), row.get('workspaceId')
            if not isinstance(cwd, str) or not isinstance(workspace, str) or not workspace:
                raise ValueError('Paseo returned an invalid local workspace.')
            if Path(cwd).resolve() == repo:
                found.append(workspace)
        if len(found) > 1:
            raise ValueError('Several local workspaces match this folder. Choose one in Paseo.')
        return found[0] if found else None

    def enroll(self, common):
        runner = self.sync_runner
        self.repo = runner.registration_checkout(self.repo, common)
        version = 'v' + (ROOT / 'VERSION').read_text().strip()
        if not runner.git(ROOT, 'rev-parse', '--verify', f'refs/tags/{version}^{{commit}}', check=False):
            raise ValueError(f'Local release tag {version} is missing. Fetch it in the agent-kit checkout and rerun setup.')
        owner = input('Project owner’s display name (blank to skip the project): ').strip()
        if not owner:
            return False
        mode = input('Project instructions [private/shared] (default private): ').strip().lower() or 'private'
        if mode not in ('private', 'shared'):
            raise ValueError('Choose private or shared when you rerun setup.')
        project = common.parent.name if common.name == '.git' else self.repo.name
        destination = self.repo / 'agent-kit.toml'
        if mode == 'private':
            if os.path.lexists(destination):
                raise ValueError('agent-kit.toml already exists in the project. Preserve it and reconcile the existing overlay before private setup.')
            name = runner.digest(str(common).encode())[:24] + '.toml'
            destination = self.managed_path('overlays') / name
        if destination.is_symlink():
            raise ValueError('The project overlay is a symlink. Use the real path.')
        if destination.exists():
            text = destination.read_text()
            options = orchestrator_options(tomllib.loads(text))
            if options.get('audience') != 'non-technical' or options.get('owner') != owner:
                raise ValueError('The existing overlay uses a different owner or audience. Review it before rerunning setup.')
            purpose = f'Preserve the existing overlay at {destination}.'
        else:
            text = (f'project = {json.dumps(project, ensure_ascii=False)}\n\n[orchestrator]\n'
                    f'audience = "non-technical"\nowner = {json.dumps(owner, ensure_ascii=False)}\n')
            purpose = f'Write a non-technical overlay for {project} and owner {owner} at {destination}.'
        validate_overlay(tomllib.loads(text))
        effects = ('Install local Git hooks and excluded instructions, including in existing worktrees.'
                   if mode == 'private' else 'Write shareable instructions and vendor the pinned release in the repository.')
        if not approve(f'Sync {self.repo} in {mode} mode, pinned to {version} from {ROOT}. {purpose} {effects}'):
            return False
        runner.sync(self.repo, mode, version, ROOT, first_overlay=text)
        return True

    def project(self):
        if self.pending_reload():
            raise ValueError('Approve the pending Paseo reload before setting up or launching the first project.')
        folder = input('First project’s Git folder (blank to skip): ').strip()
        if not folder:
            return
        runner = self.sync_runner
        try:
            self.repo, self.common = runner.identity(Path(folder).expanduser())
        except subprocess.CalledProcessError:
            raise ValueError('Choose a folder inside an existing Git repository.') from None
        common = self.common
        chosen = runner.load_registry().get(str(common))
        if chosen:
            print(f'{self.repo} is already registered. Keeping its current sync and overlay.')
        elif not self.enroll(common):
            return
        if not runner.doctor_report(self.repo)['ok']:
            raise ValueError('Project doctor found issues. Review the repair command in the summary.')
        from tools.machine import project_overlay

        options = orchestrator_options(project_overlay(identity=(self.repo, common)))
        if options.get('audience') != 'non-technical':
            raise ValueError('The registered project uses technical onboarding. Review its overlay before launching a guided tour.')
        workspace = self.local_workspace()
        if workspace is None:
            if not approve(f'Create a visible local Paseo workspace for {self.repo}.'):
                return
            if self.local_workspace() is None:
                self.paseo('workspace', 'create', '--isolation', 'local', '--path',
                           str(self.repo), '--no-background', as_json=False)
            workspace = self.local_workspace()
            if workspace is None:
                raise ValueError('Paseo did not confirm a local workspace. Check the workspace list before retrying.')
        else:
            print('Reusing the local Paseo workspace.')
        provider = self.providers[0]
        if approve(f'Launch the project orchestrator with {provider.title()} in the local Paseo workspace, '
                   'or reuse the active project orchestrator.'):
            with self.reload_lock():
                if self.pending_reload():
                    raise ValueError('Approve the pending Paseo reload before launching the project.')
                self.launch(workspace, provider)

    def summary(self):
        print('\nDoctor summary')
        for name, item in self.report_checks().items():
            status = 'not applied' if item['status'] == 'pending' else item['status']
            print(f'  {name} [{status}] {item["detail"]}')
        if self.repo is not None:
            try:
                report = self.sync_runner.doctor_report(self.repo)
                print('  Project: ready.' if report['ok'] else '  Project: needs attention.')
                for error in report['errors']:
                    print(f'    {error}')
                if not report['ok']:
                    entry = self.sync_runner.load_registry().get(str(self.common))
                    if entry:
                        repair = [str(ROOT / 'agent-kit'), 'sync', str(self.repo), '--mode', entry['mode'],
                                  '--version', entry['version'], '--source', str(ROOT)]
                        print('    Review the errors, then repair the existing installation with ' + shlex.join(repair))
            except (OSError, ValueError, subprocess.SubprocessError):
                print('  Project: doctor could not read the local installation.')
        else:
            print('  Project: no project selected.')
        if self.repo is not None and not self.pending_reload():
            print('\nIf the project is open in Paseo, type /tour in Claude to revisit the tour.')
        print('\nRun ' + shlex.join([str(ROOT / 'agent-kit'), 'setup']) + ' to revisit skipped steps.')

    def report_checks(self):
        checks = self.checks.copy()
        if self.pending_reload():
            detail = f'Approve the local reload to activate saved settings and clear {self.reload_marker}.'
            for name in ('Machine profiles', 'Work Board', 'Paseo reload'):
                checks[name] = {'status': 'pending reload', 'detail': detail}
        return checks

    def run(self):
        print(f'Guided setup for local Paseo at {self.home}.')
        if self.blocked():
            self.summary()
            return 2
        for name, item in self.report_checks().items():
            print(f'  {name} [{item["status"]}] {item["detail"]}')
        stages = (
            ('Command link', self.install_link), ('Paseo reload', self.recover_reload),
            ('Board runner path', self.board_runner),
            ('Work Board', self.work_board), ('Machine profiles', self.machine_profiles),
            ('Claude skills', self.install_skills),
            ('Setup marker', self.record_completion), ('Project', self.project),
            ('Weekly model check', self.model_schedule),
        )
        try:
            for name, stage in stages:
                try:
                    stage()
                except (ValueError, OSError, subprocess.SubprocessError) as error:
                    detail = str(error) if isinstance(error, ValueError) else 'Could not complete the local step.'
                    self.check(name, 'needs attention', detail)
                    print(f'{name}: {detail}')
        except (EOFError, KeyboardInterrupt):
            print('\nSetup interrupted. You can run it again to continue.')
            self.summary()
            return 2
        self.summary()
        return 2 if any(item['status'] == 'needs attention' for item in self.checks.values()) else 0


def main(argv, sync_runner):
    if argv and argv[0] in ('preflight', 'plan', 'apply'):
        from tools.setup_agent import main as agent_main

        return agent_main(argv, Guide(sync_runner))
    parser = argparse.ArgumentParser(
        prog='agent-kit setup', description=__doc__, allow_abbrev=False,
        epilog='Agent setup commands: preflight --json, plan --json, apply STEP --approve DIGEST.',
    )
    parser.add_argument('--dry-run', action='store_true', help='show the local plan without prompting or writing')
    parser.add_argument('--json', action='store_true', help='show the read-only local plan as JSON')
    args = parser.parse_args(argv)
    guide = Guide(sync_runner)
    guide.discover()
    if args.json:
        print(json.dumps(guide.preview(), indent=2))
    elif args.dry_run:
        for name, item in guide.report_checks().items():
            print(f'{name} [{item["status"]}] {item["detail"]}')
        preview = guide.preview()
        if preview['ok']:
            print('\nProposed actions with explicit approval')
            for action in preview['actions']:
                print(f'  {action}')
            if guide.machine_preview and guide.machine_preview.get('ok') and guide.machine_preview['changed_files']:
                guide.show_machine_plan()
    else:
        return guide.run()
    return 2 if guide.blocked() else 0
