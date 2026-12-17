"""Non-interactive setup for an agent in the owner’s Paseo chat."""

import argparse
from contextlib import redirect_stdout, nullcontext
from dataclasses import dataclass
import hashlib
import importlib
from io import StringIO
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tomllib
from typing import Callable

from generate import orchestrator_options, validate_overlay
from tools import command_link, machine_setup
from tools.orchestrator import bounded_paseo
from tools.setup import PLUGIN, RELOAD_MARKER, ROOT, board_config, supported_version

SCHEMA_VERSION = 1
AGENT_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,127}')
STEP_NAME = re.compile(r'[a-z][a-z0-9-]*(?:/[1-9][0-9]*)?')
DIGEST = re.compile(r'[0-9a-f]{64}')
INPUT_LIMIT = 64 * 1024
EXTENSIONS = ('orchestrator', 'efficiency', 'impeccable')


class SetupStop(ValueError):
    """A message safe to display in the owner’s setup chat."""


@dataclass(frozen=True)
class Step:
    """A reviewable operation. Only ready steps supply a run callback.

    Review is shown in the owner’s local preview; fingerprint is hashed locally.
    A run callback must guard writes against changes since the planner ran.
    It returns a JSON object with optional ok, stop and recovery fields.
    """

    summary: str
    state: str
    review: dict
    fingerprint: object = None
    run: Callable[[], dict] | None = None


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def bundle_digest(source):
    """Hash the plugin tree and Node dependency trees reachable by ancestor lookup."""
    roots = [source]
    for parent in source.parents:
        dependencies = parent / 'node_modules'
        if os.path.lexists(dependencies):
            if not dependencies.resolve(strict=True).is_relative_to(parent):
                raise SetupStop('An ancestor dependency directory leaves its verified local root.')
            roots.append(dependencies)
    resolved_roots = [root.resolve(strict=True) for root in roots]
    digest = hashlib.sha256()

    def visit(path, label):
        state = path.lstat()
        if stat.S_ISLNK(state.st_mode):
            target = path.resolve(strict=True)
            if not any(target.is_relative_to(root) for root in resolved_roots):
                raise SetupStop('A plugin dependency link leaves its verified local bundle. Use a self-contained plugin installation.')
            content = [os.readlink(path), str(target)]
        elif stat.S_ISREG(state.st_mode):
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, 'rb') as stream:
                before = os.fstat(stream.fileno())
                if not stat.S_ISREG(before.st_mode) or not os.path.samestat(state, before):
                    raise SetupStop('A plugin file changed during review. Generate a new plan.')
                content = hashlib.file_digest(stream, 'sha256').hexdigest()
                after = os.fstat(stream.fileno())
                if before.st_ctime_ns != after.st_ctime_ns or before.st_size != after.st_size:
                    raise SetupStop('A plugin file changed during review. Generate a new plan.')
        elif stat.S_ISDIR(state.st_mode):
            content = None
        else:
            raise SetupStop('The plugin bundle contains an unsupported file type. Verify its local source.')
        digest.update(canonical([label, state.st_mode, content]) + b'\n')
        if stat.S_ISDIR(state.st_mode):
            for child in sorted(path.iterdir()):
                visit(child, f'{label}/{child.name}')
            if state.st_ctime_ns != path.lstat().st_ctime_ns:
                raise SetupStop('The plugin bundle changed during review. Generate a new plan.')

    for root, resolved in zip(roots, resolved_roots):
        digest.update(canonical([str(root), str(resolved)]) + b'\n')
        visit(resolved, '.')
    return digest.hexdigest()


def read_inputs():
    if sys.stdin.isatty():
        raise SetupStop('Pass the setup interview as JSON on stdin from the setup entry point.')
    raw = sys.stdin.buffer.read(INPUT_LIMIT + 1)
    if len(raw) > INPUT_LIMIT:
        raise SetupStop('The setup interview exceeds the supported input size.')
    try:
        data = json.loads(raw, object_pairs_hook=machine_setup.unique_object)
        canonical(data)
    except (ValueError, RecursionError):
        raise SetupStop('Pass a valid setup interview JSON object on stdin.') from None
    if not isinstance(data, dict) or set(data) - {
        'technical_level', 'owner_name', 'providers', 'projects', 'extensions', 'rollback',
    }:
        raise SetupStop('The setup interview contains unrecognized fields.')
    if data.get('technical_level') not in ('technical', 'non-technical'):
        raise SetupStop('Choose technical or non-technical for technical_level in the setup chat.')
    owner = data.get('owner_name')
    if (not isinstance(owner, str) or not owner.strip() or len(owner) > 160
            or any(ord(char) < 32 or ord(char) == 127 for char in owner)):
        raise SetupStop('Provide a nonempty display name on one line for owner_name in the setup chat.')
    providers = data.get('providers')
    if (not isinstance(providers, list) or not providers
            or any(name not in machine_setup.PROVIDERS for name in providers)
            or len(set(providers)) != len(providers)):
        raise SetupStop('Select one or both available providers in the setup chat.')
    projects = data.get('projects', [])
    if not isinstance(projects, list) or len(projects) > 20:
        raise SetupStop('Pass projects as an array of up to 20 local Git folders.')
    for project in projects:
        if not isinstance(project, dict) or set(project) != {'path'}:
            raise SetupStop('Each project must contain its local Git folder in path.')
        path = project['path']
        if not isinstance(path, str) or not path.startswith('/') or '\0' in path:
            raise SetupStop('Use absolute local Git folder paths for projects.')
    extensions = data.get('extensions', {})
    if (not isinstance(extensions, dict) or set(extensions) - set(EXTENSIONS)
            or any(not isinstance(value, dict) for value in extensions.values())):
        raise SetupStop('Pass extension settings as objects keyed by ' + ', '.join(EXTENSIONS) + '.')
    rollback = data.get('rollback')
    if rollback is not None and (not isinstance(rollback, str) or not machine_setup.STAMP.fullmatch(rollback)):
        raise SetupStop('Use the backup stamp returned by the setup file step for rollback.')
    return {
        'technical_level': data['technical_level'], 'owner_name': owner.strip(),
        'providers': [name for name in machine_setup.PROVIDERS if name in providers],
        'projects': projects, 'extensions': extensions, 'rollback': rollback,
    }


class Session:
    def __init__(self, guide, inputs, checks):
        self.guide = guide
        self.runner = guide.sync_runner
        self.inputs = inputs
        self.checks = checks
        available = {row['id'] for row in checks['providers'] if row['available']}
        if set(inputs['providers']) - available:
            raise SetupStop('A selected provider is unavailable or still loading. Rerun preflight and review the selection.')

    def planners(self):
        planners = BuiltinSteps(self).planners()
        for extension in EXTENSIONS:
            module_name = f'tools.setup_{extension}'
            try:
                module = importlib.import_module(module_name)
            except ModuleNotFoundError as error:
                if error.name != module_name:
                    raise
                continue
            for name, planner in module.steps(self).items():
                if not STEP_NAME.fullmatch(name) or name in planners or not callable(planner):
                    raise SetupStop('A setup extension registered an invalid or duplicate step.')
                planners[name] = planner
        return planners

    def project(self, index):
        """Return the Git root and common Git directory for a one-based project."""
        projects = self.inputs['projects']
        if not 1 <= index <= len(projects):
            raise SetupStop('Choose a project from the setup interview.')
        if any(key in os.environ for key in ('GIT_DIR', 'GIT_COMMON_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE')):
            raise SetupStop('Unset Git directory and index overrides before planning project setup.')
        try:
            folder = Path(projects[index - 1]['path']).resolve()
            repo, common = self.runner.identity(folder)
            if not folder.is_relative_to(repo):
                raise ValueError
            return repo, common
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            raise SetupStop('Choose an accessible local Git folder for this project and replan.') from None

    def approval(self, name, step):
        paths, backup_root = machine_setup.locations()
        return hashlib.sha256(canonical({
            'schema_version': SCHEMA_VERSION, 'step': name,
            'summary': step.summary, 'review': step.review, 'state': step.fingerprint,
            'interview': self.inputs, 'agent': os.environ['PASEO_AGENT_ID'],
            'cli_version': self.checks['cli_version'], 'daemon_version': self.checks['daemon_version'],
            'paseo_cli': shutil.which('paseo'), 'home': str(self.guide.home),
            'kit': str(Path(__file__).resolve().parents[1]),
            'kit_paths': [str(path.absolute()) for path in self.runner.locations()],
            'config_paths': {key: str(path) for key, path in paths.items()}, 'backup_root': str(backup_root),
        })).hexdigest()

    def describe(self, name, planner):
        try:
            step = planner()
        except SetupStop as error:
            step = Step('Review this step before continuing setup.', 'blocked', {'stop': str(error)})
        except (ValueError, OSError, subprocess.SubprocessError, RuntimeError):
            step = Step('Review this step before continuing setup.', 'blocked',
                        {'stop': 'Could not verify local state for this step. Check its configuration and replan.'})
        view = {'id': name, 'summary': step.summary, 'state': step.state, 'review': step.review}
        if step.state == 'ready' and callable(step.run):
            view['approval'] = self.approval(name, step)
        elif step.state not in ('complete', 'blocked') or step.run is not None:
            raise SetupStop('A setup extension returned an invalid step.')
        return step, view

    def plan(self):
        return {'steps': [self.describe(name, planner)[1] for name, planner in self.planners().items()]}

    def apply(self, name, approval):
        planner = self.planners().get(name)
        if planner is None:
            raise SetupStop('This step is unavailable. Run setup plan again.')
        step, view = self.describe(name, planner)
        if view.get('approval') != approval:
            raise SetupStop('The approval does not match the current step. Generate a new plan and review it in chat.')
        return step.run()


class BuiltinSteps:
    def __init__(self, session):
        self.session = session
        self.guide = session.guide
        self.runner = session.runner
        self.inputs = session.inputs
        self.paseo_config = self.guide.home / 'config.json'

    def planners(self):
        steps = {
            'command-link': self.command_link,
            'machine-profiles': self.machine_profiles,
            'paseo-reload': self.paseo_reload,
            'owner-config': self.owner_config,
            'work-board-runner': self.work_board_runner,
            'paseo-plugins-enable': self.enable_plugins,
            'work-board-install': self.install_board,
            'work-board-activate': self.activate_board,
            'model-schedule': self.model_schedule,
        }
        for provider in self.inputs['providers']:
            steps[f'skills-{provider}'] = lambda provider=provider: self.skills(provider)
            steps[f'rules-{provider}'] = lambda provider=provider: self.rules(provider)
        for index in range(1, len(self.inputs['projects']) + 1):
            steps[f'project-register/{index}'] = lambda index=index: self.register(index)
            steps[f'project-workspace/{index}'] = lambda index=index: self.workspace(index)
        steps['setup-complete'] = self.complete
        if self.inputs['rollback']:
            steps['setup-file-rollback'] = self.rollback_file
        return steps

    def command_link(self):
        summary = 'Install the stable agent-kit command for this user.'
        plan = command_link.plan_link(ROOT / 'agent-kit')
        if plan.installed:
            return Step(summary, 'complete', {})

        def run():
            command_link.apply_link(plan)
            return {'next': 'Check PATH visibility from a new agent chat with agent-kit link --check.',
                    'recovery': 'Remove the user-local command symlink if it still points to this checkout.'}

        return Step(summary, 'ready', {'location': '~/.local/bin/agent-kit'},
                    [str(plan.source), str(plan.destination)], run)

    def machine_profiles(self):
        summary = 'Set the selected provider defaults and Paseo agent profiles.'
        if self.guide.pending_reload():
            return Step(summary, 'blocked', {'stop': 'Review and resolve the pending Paseo reload first.'})
        flags = ('--providers', ','.join(self.inputs['providers']))
        preview = self.guide.machine_setup('--dry-run', *flags)
        if not preview.get('ok'):
            return Step(summary, 'blocked', {
                'stop': 'Could not preview the Paseo profiles. Run the diagnostic command for details.',
                'diagnostic_command': f'agent-kit machine-setup --dry-run --providers {flags[1]}',
            })
        changes = preview['changed_files']
        needs_reload = preview['reload_required']
        review = {'proposed_values': preview['proposed_values'], 'providers': self.inputs['providers'],
                  'changed_files': changes, 'model_choice_reasons': preview.get('model_choice_reasons', {}),
                  'unknown_profiles': preview.get('unknown_profiles', []), 'saves_private_backup': bool(changes),
                  'queues_reload_for_separate_approval': needs_reload}
        if not changes:
            return Step(summary, 'complete', review)
        plan_id = preview['plan_id']

        def run():
            # Use the same lock order and reload journal as the human guide.
            with self.guide.reload_lock() if needs_reload else nullcontext():
                if self.guide.pending_reload():
                    raise SetupStop('Resolve the pending Paseo reload and generate a new plan.')
                if needs_reload:
                    self.guide.begin_reload()
                result = self.guide.machine_setup('--apply', '--expect-plan', plan_id, *flags)
                stamp = result.get('backup_stamp')
                if needs_reload and not stamp and not result['reload_required']:
                    machine_setup.atomic_write(self.guide.reload_marker, machine_setup.ABSENT, RELOAD_MARKER)
            response = {'ok': result['ok'], 'backup_stamp': stamp, 'changed_files': result['changed_files'],
                        'reload_pending': self.guide.pending_reload()}
            if stamp:
                response['rollback'] = {
                    'argv': ['machine-setup', '--rollback', stamp, '--json'],
                    'instruction': 'Review rollback with the owner, then pass these arguments to the same agent-kit runner. Reload local Paseo if rollback requests it.',
                }
            if not result['ok']:
                response['stop'] = 'Machine setup did not confirm completion. Review the rollback information and replan.'
            return response

        profiles = preview['proposed_values']['paseo']['daemon.agentProfiles']
        if any(profile.get('modeId') == 'full-access' for profile in profiles):
            review['permissions'] = 'The proposed Codex full-access mode can run without a filesystem sandbox or per-command approval.'
        return Step(summary, 'ready', review, plan_id, run)

    def paseo_reload(self):
        summary = 'Reload the selected local Paseo daemon and clear its pending marker.'
        if not self.guide.pending_reload():
            return Step(summary, 'complete', {})
        marker = self.guide.reload_marker
        if machine_setup.snapshot(marker, private=True) != RELOAD_MARKER:
            raise SetupStop('Paseo has an invalid reload marker. Inspect the local marker before continuing setup.')
        state = marker.lstat()
        config = machine_setup.snapshot(self.paseo_config)
        settings = machine_setup.json_object(config.data, 'Paseo configuration')
        registration = self.board_registration(settings)
        review = {'effect': 'Activate all saved settings for this daemon.'}
        if settings.get('pluginsEnabled') is True and registration and registration.get('enabled', True) is True:
            source = self.installed_board_source(registration, self.guide.plugin_row())
            review.update(source=str(source), bundle_sha256=self.board_bundle(source))
        fingerprint = [state.st_ino, state.st_ctime_ns, config.fingerprint(), review]

        def run():
            with self.guide.reload_lock():
                self.recheck(self.paseo_reload, fingerprint)
                try:
                    self.guide.finish_reload()
                except (OSError, ValueError):
                    return {'ok': False, 'stop': 'Paseo did not confirm reload completion. Check the daemon and replan.'}
            return {'reload_pending': False}

        return Step(summary, 'ready', review, fingerprint, run)

    @staticmethod
    def recheck(planner, fingerprint):
        current = planner()
        if current.state != 'ready' or current.fingerprint != fingerprint:
            raise SetupStop('Local state changed during approval. Generate a new plan.')

    def file_journal(self):
        from tools.setup_impeccable import journal_targets

        paths, machine_root = machine_setup.locations()
        return machine_root.with_name('setup-files'), {
            'machine-config': self.guide.managed_path('machine.toml'),
            'claude-rules': paths['claude'].parent / 'CLAUDE.md',
            'codex-rules': paths['codex'].parent / 'AGENTS.md',
            **journal_targets(paths),
        }

    @staticmethod
    def rollback_instruction(stamp):
        return {'step': 'setup-file-rollback', 'input': {'rollback': stamp},
                'instruction': 'Add this input to the setup interview and review a new rollback plan in chat.'}

    def write_file_with_backup(self, name, change):
        root, targets = self.file_journal()
        if change.path != targets[name]:
            raise SetupStop('The setup destination changed. Generate a new plan.')
        providers = self.inputs['providers']
        result = {'ok': False, 'backup_stamp': None, 'reload_required': False, 'changed_files': [],
                  'preset': providers[0] if len(providers) == 1 else 'mixed'}
        try:
            with machine_setup.machine_lock(), machine_setup.transaction_lock(root, fence_ancestry=True):
                if machine_setup.snapshot(change.path) != change.before:
                    raise machine_setup.SetupError('destination changed during approval')
                machine_setup.check_pending(root, targets, {name}, result)
                machine_setup.apply(root, {name: change}, result)
            result.update(ok=True, changed_files=[str(change.path)])
        except (ValueError, OSError):
            result['stop'] = 'Setup did not confirm the write. Review any backup and generate a new plan.'
        if result['backup_stamp']:
            result['rollback'] = self.rollback_instruction(result['backup_stamp'])
        return result

    def rollback_file(self):
        summary = 'Restore the files covered by a guarded setup backup.'
        stamp = self.inputs['rollback']
        root, targets = self.file_journal()
        manifest = machine_setup.published_manifest(root / stamp, targets)
        if manifest is None:
            raise SetupStop('Choose a published setup file backup from this machine.')
        files = manifest['files']
        destinations = []
        for name, saved in files.items():
            path = targets[name]
            if saved['path'] != str(path):
                raise SetupStop('The backup belongs to a different setup destination.')
            destinations.append({'destination': str(path),
                                 'operation': 'restore' if saved['before'] is not None else 'remove'})
        review = {'backup_stamp': stamp}
        review.update(destinations[0] if len(destinations) == 1 else {'files': destinations})
        if manifest['state'] == 'rolled_back':
            return Step(summary, 'complete', review)
        current = {name: machine_setup.snapshot(targets[name]).fingerprint() for name in files}
        if any(current[name] not in (saved['before'], saved['after']) for name, saved in files.items()):
            return Step(summary, 'blocked', {**review, 'stop': 'The destination has newer edits. Reconcile them locally.'})
        generation = machine_setup.journal_stamps(root)
        for newer_stamp in generation:
            if newer_stamp > stamp:
                newer = machine_setup.published_manifest(root / newer_stamp, targets)
                if (newer and newer['state'] != 'rolled_back'
                        and machine_setup.overlaps(newer, targets, files)):
                    return Step(summary, 'blocked', {**review, 'stop': 'Review and roll back the newer setup backup first.'})
        fingerprint = [manifest, current, generation]

        def run():
            result = {'ok': False, 'changed_files': [], 'backup_stamp': stamp}
            try:
                with machine_setup.machine_lock(), machine_setup.transaction_lock(root):
                    self.recheck(self.rollback_file, fingerprint)
                    machine_setup.rollback(root, targets, stamp, result)
                result['ok'] = True
            except (ValueError, OSError):
                result['stop'] = 'Setup did not confirm the rollback. Check local files and replan with the same backup stamp.'
            return result

        return Step(summary, 'ready', review, fingerprint, run)

    def file_step(self, summary, change, review, *, backup=None):
        if change is None:
            return Step(summary, 'complete', {})

        def run():
            if backup:
                return self.write_file_with_backup(backup, change)
            with machine_setup.machine_lock():
                machine_setup.atomic_write(change.path, change.after, change.before)
            return {'recovery': review['recovery']}

        return Step(summary, 'ready', {**review, 'destination': str(change.path),
                                       'operation': 'replace' if change.before.data is not None else 'new',
                                       'saves_private_backup': backup is not None},
                    [str(change.path), change.before.fingerprint(), change.after.fingerprint()], run)

    def owner_config(self):
        summary = 'Set the Work Board owner display name in the local machine configuration.'
        change = board_config(self.guide.managed_path('machine.toml'), setting='owner_name',
                              desired=self.inputs['owner_name'])
        return self.file_step(summary, change, {
            'setting': 'work_board.owner_name',
        }, backup='machine-config')

    def work_board_runner(self):
        summary = 'Set the absolute agent-kit runner path for the Work Board plugin.'
        change = board_config(self.guide.managed_path('machine.toml'))
        return self.file_step(summary, change, {
            'setting': 'work_board.agent_kit',
            'effect': 'The daemon must use the same local agent-kit configuration directory.',
        }, backup='machine-config')

    def enable_plugins(self):
        summary = 'Enable trusted plugins on the local Paseo daemon.'
        if self.guide.pending_reload():
            return Step(summary, 'blocked', {'stop': 'Review and resolve the pending Paseo reload first.'})
        if self.guide.plugin_gate():
            return Step(summary, 'complete', {})
        fingerprint = machine_setup.snapshot(self.paseo_config).fingerprint()

        def run():
            with self.guide.reload_lock():
                self.recheck(self.enable_plugins, fingerprint)
                self.guide.begin_reload()
                try:
                    self.guide.paseo('daemon', 'config', 'set', 'pluginsEnabled', 'true', as_json=False)
                    if not self.guide.plugin_gate():
                        raise ValueError
                except ValueError:
                    return {'ok': False, 'reload_pending': True,
                            'stop': 'Plugin enablement is unconfirmed. Verify the saved setting before approving reload.'}
            return {'reload_pending': True,
                    'recovery': 'Restore the previous pluginsEnabled setting in Paseo, then review the pending reload.'}

        return Step(summary, 'ready', {
            'effect': 'Enabled plugins run unsandboxed with the daemon user’s permissions after a separate reload approval.',
        }, fingerprint, run)

    def install_board(self):
        return self.board_plugin(install=True)

    def activate_board(self):
        return self.board_plugin(install=False)

    @staticmethod
    def board_registration(settings):
        entries = settings.get('plugins', {})
        if not isinstance(entries, dict):
            raise SetupStop('Paseo has an invalid saved plugin configuration. Check it before approving plugin changes.')
        entry = entries.get('work-board')
        if entry is not None and not isinstance(entry, dict):
            raise SetupStop('The saved Work Board registration is invalid.')
        return entry

    @staticmethod
    def installed_board_source(registration, row):
        if not isinstance(registration, dict) or registration.get('source') != 'directory':
            raise SetupStop('Work Board activation requires a verifiable local directory registration.')
        path = registration.get('path')
        if not isinstance(path, str) or not Path(path).is_absolute():
            raise SetupStop('Paseo could not verify an absolute registered Work Board source.')
        source = Path(path).resolve(strict=True)
        live_path = row.get('path') if row else None
        if (not isinstance(live_path, str) or not Path(live_path).is_absolute()
                or Path(live_path).resolve(strict=True) != source):
            raise SetupStop('The running Paseo daemon could not verify the saved local Work Board source.')
        return source

    @staticmethod
    def board_bundle(source):
        manifest = machine_setup.json_object(
            machine_setup.snapshot(source / 'paseo-plugin.json').data, 'plugin manifest',
        )
        if manifest.get('id') != 'work-board':
            raise SetupStop('Verify the local Work Board source and manifest before approving plugin changes.')
        return bundle_digest(source)

    def board_plugin(self, *, install):
        summary = ('Trust and path-install Work Board from this kit checkout.' if install
                   else 'Reload the installed Work Board plugin to activate it.')
        row = self.guide.plugin_row()
        if (install and row is not None) or (not install and row and row.get('status') == 'running'):
            return Step(summary, 'complete', {})
        if self.guide.pending_reload() or not self.guide.plugin_gate():
            return Step(summary, 'blocked', {'stop': 'Approve plugin enablement and resolve the pending reload first.'})
        if not install and (row is None or row.get('enabled') is not True):
            return Step(summary, 'blocked', {'stop': 'Install Work Board first, or enable its existing registration in Paseo.'})
        config = machine_setup.snapshot(self.paseo_config)
        settings = machine_setup.json_object(config.data, 'Paseo configuration')
        source = (PLUGIN.resolve(strict=True) if install
                  else self.installed_board_source(self.board_registration(settings), row))
        bundle = self.board_bundle(source)
        fingerprint = [row, str(source), bundle, config.fingerprint()]

        def run():
            with self.guide.reload_lock():
                self.recheck(self.install_board if install else self.activate_board, fingerprint)
                try:
                    operation = ('install', str(source)) if install else ('reload', 'work-board')
                    self.guide.paseo('plugin', *operation, as_json=False, timeout=60)
                except ValueError:
                    # The daemon may have accepted the operation before the CLI disconnected.
                    pass
                current = self.guide.plugin_row()
                if current is None or current.get('enabled') is not True or (
                    not install and current.get('status') != 'running'
                ):
                    return {'ok': False, 'stop': 'Work Board status is unconfirmed. Inspect its Paseo registration and logs before retrying.'}
                saved = machine_setup.json_object(machine_setup.snapshot(self.paseo_config).data, 'Paseo configuration')
                if self.installed_board_source(self.board_registration(saved), current) != source:
                    raise SetupStop('Paseo reported a different Work Board source. Inspect its registration before retrying.')
            return {'recovery': 'Use Paseo to disable Work Board, or remove the registration if setup created it.'}

        return Step(summary, 'ready', {
            'effect': 'This operation can load unsandboxed plugin code with the daemon user’s permissions.',
            'source': str(source), 'bundle_sha256': bundle,
        }, fingerprint, run)

    def skills(self, provider):
        summary = f'Install the agent-kit owner and tour skills for {provider.title()}.'
        config, _ = machine_setup.locations()
        directory = (config['claude'].parent if provider == 'claude' else Path.home() / '.agents') / 'skills'
        links = {}
        preserved = []
        for name in ('o', 'tour'):
            source = ROOT / 'core/skills' / name
            target = directory / name
            if os.path.lexists(target):
                if not target.is_symlink() or os.readlink(target) != str(source):
                    preserved.append(name)
                continue
            doc = machine_setup.snapshot(source / 'SKILL.md')
            if doc.data is None:
                raise SetupStop('Restore the skill sources in the kit checkout and replan.')
            links[name] = (str(source), doc.fingerprint())
        review = {'provider': provider, 'install': list(links), 'preserved': preserved}
        if not links:
            return Step(summary, 'complete', review)
        fingerprint = [str(directory), links]

        def run():
            with machine_setup.machine_lock():
                self.recheck(lambda: self.skills(provider), fingerprint)
                try:
                    with machine_setup.directory_fd(directory, create=True) as parent:
                        for name, (source, _) in links.items():
                            os.symlink(source, name, dir_fd=parent, target_is_directory=True)
                        machine_setup.sync_fd(parent)
                except OSError:
                    return {'ok': False, 'stop': 'Some skill links may have been created. Replan to see the remaining links.'}
            return {'recovery': 'Remove setup-created skill symlinks if they still point to this kit checkout.'}

        return Step(summary, 'ready', review, fingerprint, run)

    def rules(self, provider):
        summary = f'Install the common agent-kit rules in {provider.title()} user instructions.'
        paths, _ = machine_setup.locations()
        path = paths[provider].parent / ('CLAUDE.md' if provider == 'claude' else 'AGENTS.md')
        before = machine_setup.snapshot(path)
        old = (before.data or b'').decode()
        begin = '<!-- BEGIN agent-kit user rules -->'
        end = '<!-- END agent-kit user rules -->'
        names = ('context-hygiene', 'token-policy', 'handoff-format')
        body = '\n\n'.join((ROOT / 'core/rules' / f'{name}.md').read_text().rstrip() for name in names)
        block = begin + '\n' + body + '\n' + end
        if begin not in old and end not in old:
            updated = old + ('\n\n' if old and not old.endswith('\n\n') else '') + block + '\n'
        elif old.count(begin) == old.count(end) == 1 and old.index(begin) < old.index(end):
            updated = old[:old.index(begin)] + block + old[old.index(end) + len(end):]
        else:
            raise SetupStop('Repair the managed agent-kit rule markers in the provider’s user instructions and replan.')
        if updated == old:
            return Step(summary, 'complete', {})
        desired = machine_setup.Snapshot(updated.encode(), before.mode if before.data is not None else 0o600)
        return self.file_step(summary, machine_setup.Change(path, before, desired), {
            'provider': provider, 'rules': list(names),
            'effect': 'The provider reads the user instruction file when starting a session.',
        }, backup=f'{provider}-rules')

    def project_target(self, index):
        repo, common = self.session.project(index)
        for earlier in range(1, index):
            try:
                _, earlier_common = self.session.project(earlier)
            except SetupStop:
                continue
            if earlier_common == common:
                raise SetupStop('This Git repository is already selected in an earlier project slot.')
        return repo, common

    def project_overlay(self, repo, common, before):
        owner = self.inputs['owner_name']
        audience = self.inputs['technical_level']
        if before.data is not None:
            text = before.data.decode()
            options = orchestrator_options(tomllib.loads(text))
            if options.get('audience', 'technical') != audience or options.get('owner') != owner:
                raise SetupStop('An existing private overlay has a different owner or audience. Review it locally and replan.')
        else:
            project = common.parent.name if common.name == '.git' else repo.name
            template = (ROOT / 'core/templates/agent-kit.toml').read_text()
            assignment = 'project = ' + json.dumps(project, ensure_ascii=False)
            text = re.sub(r'^project = .*$', lambda _: assignment, template, count=1, flags=re.MULTILINE)
            text += (f'\n[orchestrator]\naudience = "{audience}"\n'
                     f'owner = {json.dumps(owner, ensure_ascii=False)}\n')
        validate_overlay(tomllib.loads(text))
        return text

    def registration_ready(self, repo, common, entry):
        mode = entry.get('mode')
        if mode not in ('private', 'shared') or not self.runner.sync_overlay_path(repo, common, mode).is_file():
            return False
        if mode == 'shared':
            return self.runner.state_path(common, repo).is_file()
        if (self.runner.git(repo, 'config', '--get', 'core.hooksPath', check=False) != str(common / 'agent-kit-hooks')
                or not (common / 'agent-kit-hook.json').is_file()
                or not os.access(common / 'agent-kit-hooks/post-checkout', os.X_OK)):
            return False
        kit = entry.get('kit')
        if not isinstance(kit, str) or not Path(kit).is_absolute():
            return False
        generation = machine_setup.json_object(
            machine_setup.snapshot(Path(kit) / 'MANIFEST.json').data, 'release manifest',
        ).get('hash')
        worktrees = set(self.runner.existing_worktrees(repo)) | {repo}
        return bool(generation) and all(
            self.materialized(worktree, common, entry.get('version'), generation) for worktree in worktrees
        )

    def materialized(self, worktree, common, version, generation):
        state = machine_setup.json_object(
            machine_setup.snapshot(self.runner.state_path(common, worktree)).data, 'worktree state',
        )
        outputs = state.get('outputs')
        if (state.get('mode') != 'private' or state.get('version') != version or state.get('hash') != generation
                or not isinstance(outputs, dict) or not outputs):
            return False
        for name, fingerprint in outputs.items():
            relative = Path(name)
            if (not relative.parts or relative.is_absolute() or '..' in relative.parts
                    or self.runner.output_symlink(worktree, relative) or not (worktree / relative).is_file()):
                return False
            with (worktree / relative).open('rb') as stream:
                if hashlib.file_digest(stream, 'sha256').hexdigest() != fingerprint:
                    return False
        return True

    def registry_entry(self, common):
        from .machine import registry_path
        machine_setup.snapshot(registry_path().absolute())
        registry = self.runner.load_registry()
        if not isinstance(registry, dict):
            raise SetupStop('Repair the repos table in the local repository registry before continuing.')
        entry = registry.get(str(common))
        if entry is not None and not isinstance(entry, dict):
            raise SetupStop('Repair this project’s entry in the local repository registry before continuing.')
        return entry

    def register(self, index):
        summary = 'Register this Git project and install its private agent instructions and hooks.'
        repo, common = self.project_target(index)
        repo = self.runner.registration_checkout(repo, common)
        target = {'project': index, 'path': str(repo)}
        entry = self.registry_entry(common)
        if entry is not None:
            if self.registration_ready(repo, common, entry):
                return Step(summary, 'complete', {**target, 'mode': entry['mode']})
            return Step(summary, 'blocked', {
                **target, 'stop': 'Run agent-kit doctor and reconcile the existing project sync locally.',
            })
        if os.path.lexists(repo / 'agent-kit.toml'):
            return Step(summary, 'blocked', {
                **target, 'stop': 'Review the existing shared overlay before registering this project.',
            })
        version = 'v' + (ROOT / 'VERSION').read_text().strip()
        commit = self.runner.git(ROOT, 'rev-parse', '--verify', f'refs/tags/{version}^{{commit}}', check=False)
        if not commit:
            return Step(summary, 'blocked', {
                **target, 'stop': 'Fetch the current release tag in the kit checkout before registering this project.',
            })
        path = self.runner.sync_overlay_path(repo, common, 'private')
        before = machine_setup.snapshot(path)
        text = self.project_overlay(repo, common, before)
        fingerprint = [str(repo), str(common), str(path), version, commit, before.fingerprint(),
                       self.runner.digest(text.encode()), sorted(str(item) for item in self.runner.existing_worktrees(repo))]

        def run():
            self.recheck(lambda: self.register(index), fingerprint)
            try:
                with redirect_stdout(StringIO()):
                    self.runner.sync(repo, 'private', version, ROOT, first_overlay=text)
                entry = self.registry_entry(common)
                if entry is None or not self.registration_ready(repo, common, entry) or not self.runner.doctor_report(repo)['ok']:
                    raise ValueError
            except (OSError, ValueError, subprocess.SubprocessError):
                return {'ok': False, 'stop': 'Project sync did not confirm completion. Run agent-kit doctor locally.',
                        'recovery': 'If registered, repair with agent-kit sync in the existing mode. Otherwise reconcile the reported conflict and replan.'}
            return {'project': index, 'mode': 'private'}

        return Step(summary, 'ready', {
            **target, 'mode': 'private', 'release': version,
            'effect': 'Set up the private overlay, Git exclusions, local hooks and generated instructions, including in existing worktrees.',
        }, fingerprint, run)

    def workspace(self, index):
        summary = 'Create a visible local Paseo workspace for this Git project.'
        repo, common = self.project_target(index)
        target = {'project': index, 'path': str(repo), 'isolation': 'local'}
        entry = self.registry_entry(common)
        if entry is None or not self.registration_ready(repo, common, entry):
            return Step(summary, 'blocked', {**target, 'stop': 'Register or repair this project before creating its workspace.'})
        if self.guide.pending_reload():
            return Step(summary, 'blocked', {**target, 'stop': 'Review and resolve the pending Paseo reload first.'})
        if self.guide.local_workspace(repo) is not None:
            return Step(summary, 'complete', target)
        fingerprint = [str(repo), str(common), entry]

        def run():
            with self.guide.reload_lock():
                self.recheck(lambda: self.workspace(index), fingerprint)
                try:
                    self.guide.paseo('workspace', 'create', '--isolation', 'local', '--path',
                                     str(repo), '--no-background', as_json=False)
                except ValueError:
                    # Check for success before allowing another create attempt.
                    pass
                if self.guide.local_workspace(repo) is None:
                    return {'ok': False, 'stop': 'Workspace creation is unconfirmed. Check Paseo before retrying.'}
            return {'project': index, 'recovery': 'Close the workspace in Paseo if it was created by this step.'}

        return Step(summary, 'ready', target, fingerprint, run)

    def complete(self):
        summary = 'Record that the owner reviewed guided setup.'
        if self.guide.pending_reload():
            return Step(summary, 'blocked', {'stop': 'Review and resolve the pending Paseo reload first.'})
        path = self.guide.managed_path(self.runner.SETUP_MARKER)
        before = machine_setup.snapshot(path)
        change = machine_setup.Change(path, before, RELOAD_MARKER) if before.data is None else None
        return self.file_step(summary, change, {
            'effect': 'Dismiss the first-install hint.',
            'recovery': 'Remove the setup-completed marker from the local agent-kit configuration directory.',
        })

    def model_schedule(self):
        from tools import model_schedule

        summary = 'Reconcile the weekly model check for the local Paseo daemon.'
        try:
            plan = model_schedule.plan()
        except machine_setup.SetupError as error:
            return Step(summary, 'blocked', {'stop': str(error)})
        if plan.action == 'needs-installed-launcher':
            return Step(summary, 'blocked', {'stop': 'Install the stable agent-kit command before scheduling.'})
        if plan.action not in ('install', 'update', 'remove'):
            return Step(summary, 'complete', plan.review())

        def run():
            return {'model_schedule': model_schedule.reconcile(expected=plan)}

        return Step(summary, 'ready', plan.review(), plan.fingerprint(), run)


def preflight(guide):
    result = {
        'ok': False, 'schema_version': SCHEMA_VERSION, 'action': 'preflight',
        'cli_version': None, 'daemon_version': None, 'providers': [],
        'gh_available': shutil.which('gh') is not None,
    }

    def stop(message):
        return {**result, 'stop': message}

    agent = os.environ.get('PASEO_AGENT_ID', '')
    if not AGENT_ID.fullmatch(agent):
        return stop('Open an agent chat on the machine being set up and invoke the setup entry point there.')
    if 'PASEO_HOST' in os.environ:
        return stop('Open the setup agent on the target machine with local Paseo targeting and PASEO_HOST unset.')
    if not shutil.which('git'):
        return stop('Install Git on the setup machine and rerun preflight in the setup chat.')
    try:
        cli = bounded_paseo(['paseo', '--version'], 'Paseo CLI version', env=guide.env).decode().strip()
    except (ValueError, UnicodeError):
        cli = None
    if not supported_version(cli):
        return stop('Install or update the Paseo CLI to 0.20.0 or later and rerun preflight.')
    result['cli_version'] = cli

    try:
        status = guide.paseo('status')
    except ValueError:
        status = None
    if (not isinstance(status, dict) or status.get('connectedDaemon') != 'reachable'
            or status.get('localDaemon') != 'running' or not supported_version(status.get('daemonVersion'))):
        return stop('Start or update the local Paseo daemon for this chat to 0.20.0 or later, then rerun preflight.')
    result['daemon_version'] = status['daemonVersion']
    try:
        current = guide.paseo('agent', 'inspect', agent)
    except ValueError:
        current = None
    current = {key.lower(): value for key, value in current.items()} if isinstance(current, dict) else {}
    if (current.get('id') != agent or current.get('archived')
            or current.get('archivedat') or current.get('archived_at')):
        return stop('The selected local daemon could not verify this setup agent. Reopen the setup chat on the target daemon.')

    try:
        rows = guide.paseo('provider', 'ls')
        if isinstance(rows, dict):
            rows = rows.get('providers')
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise ValueError
    except ValueError:
        return stop('Paseo provider availability could not be verified. Check provider setup and rerun preflight.')
    for name in machine_setup.PROVIDERS:
        matching = [row for row in rows if row.get('provider', row.get('id')) == name]
        pending = any(str(row.get('status', '')).lower() in ('loading', 'pending') for row in matching)
        available = not pending and any(
            machine_setup.advertised(row) and (
                row.get('available') is True or str(row.get('status', '')).lower() in ('available', 'ready')
            )
            for row in matching
        )
        result['providers'].append({'id': name, 'available': available, 'pending': pending,
                                    'cli_available': shutil.which(name) is not None})
    if not any(provider['available'] for provider in result['providers']):
        if any(provider['pending'] for provider in result['providers']):
            return stop('Paseo is still detecting providers. Wait for discovery and rerun preflight.')
        return stop('Enable Claude or Codex on this Paseo daemon and rerun preflight.')
    return {**result, 'ok': True}


def main(argv, guide):
    action = argv[0]
    parser = argparse.ArgumentParser(prog=f'agent-kit setup {action}', allow_abbrev=False)
    parser.add_argument('--json', action='store_true', required=action != 'apply',
                        help='emit a machine-readable result')
    if action == 'apply':
        parser.add_argument('step', metavar='STEP')
        parser.add_argument('--approve', required=True, metavar='DIGEST', help='approval from the reviewed step')
    args = parser.parse_args(argv[1:])
    if action == 'preflight':
        result = preflight(guide)
    else:
        result = {'schema_version': SCHEMA_VERSION, 'action': action, 'ok': False}
        try:
            if action == 'apply':
                if not STEP_NAME.fullmatch(args.step) or not DIGEST.fullmatch(args.approve):
                    raise SetupStop('Pass a valid step name and its approval digest from setup plan.')
                result['step'] = args.step
            inputs = read_inputs()
            checks = preflight(guide)
            if not checks['ok']:
                raise SetupStop(checks['stop'])
            session = Session(guide, inputs, checks)
            details = session.plan() if action == 'plan' else session.apply(args.step, args.approve)
            result.update({'ok': True, **details})
        except SetupStop as error:
            result['stop'] = str(error)
        except (ValueError, OSError, subprocess.SubprocessError, RuntimeError, ImportError):
            result['stop'] = 'Setup could not verify completion. Check local state and generate a new plan before retrying.'
    print(json.dumps(result, indent=2))
    return 0 if result['ok'] else 2
