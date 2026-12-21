"""Reconcile and run the local weekly model check."""
from argparse import Namespace
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import subprocess

from tools import board, board_store, command_link, machine_setup as setup, model_freshness as freshness
from tools.machine import config_dir
from tools.usage_pricing import standard_prices

ROOT = Path(__file__).resolve().parents[1]
CRON = '0 7 * * 1'
SCHEDULE_PREFIX = 'agent-kit-weekly-models-'
CHECK_COMMAND = ('machine-setup', '--check-models', '--apply', '--scheduled-models')


def state_directory(home, root):
    key = hashlib.sha256(os.fsencode(home.resolve())).hexdigest()[:20]
    return root / ('models-' + key)


def save(path, data, before=None):
    if before is None:
        before = setup.snapshot(path, private=True)
    desired = setup.Snapshot(setup.json_bytes(data), 0o600)
    if desired != before:
        setup.atomic_write(path, desired, before)


def cheap_model(home):
    providers = setup.paseo_rows(home, 'ls', key='providers') or []
    prices = []
    for provider in setup.PROVIDERS:
        available, _ = setup.provider_availability(providers, provider)
        if not available:
            continue
        for model in freshness.catalog(home, provider) or {}:
            rate = standard_prices(provider, model)
            if rate:
                prices.append((rate['standard']['input'] + rate['standard']['output'],
                               rate['long']['input'] + rate['long']['output'], provider, model))
    if not prices:
        raise setup.SetupError('No available Claude or Codex model has known pricing for the weekly check.')
    _, _, provider, model = min(prices)
    return provider, model


def current_schedule(home, name):
    rows = freshness.paseo_json(home, 'schedule', 'ls', '--all')
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise setup.SetupError('Paseo schedules are unavailable.')
    matches = [row for row in rows if row.get('name') == name]
    if not matches:
        return None
    if len(matches) != 1 or not setup.is_id(matches[0].get('id')):
        raise setup.SetupError('The managed model schedule could not be identified.')
    identifier = matches[0]['id']
    details = freshness.paseo_json(home, 'schedule', 'inspect', identifier)
    if not isinstance(details, dict) or details.get('id') != identifier or details.get('name') != name:
        raise setup.SetupError('The managed model schedule could not be verified.')
    return details


def matches(schedule, prompt, provider, model, mode, cwd):
    target = schedule.get('target') or {}
    config = target.get('config') or {}
    cadence = schedule.get('cadence') or {}
    return (
        schedule.get('prompt') == prompt
        and schedule.get('status') == 'active'
        and schedule.get('expiresAt') is None and schedule.get('maxRuns') is None
        and cadence.get('type') == 'cron' and cadence.get('expression') == CRON
        and cadence.get('timezone') == 'UTC'
        and target.get('type') == 'new-agent' and config.get('archiveOnFinish') is True
        and config.get('provider') == provider and config.get('model') == model
        and config.get('modeId') == mode
        and config.get('cwd') == str(cwd)
    )


@dataclass(frozen=True)
class SchedulePlan:
    action: str
    home: Path
    state: Path
    before: setup.Snapshot
    name: str | None = None
    current_id: str | None = None
    provider: str | None = None
    model: str | None = None
    mode: str | None = None
    prompt: str | None = None

    def review(self):
        information = {'effect': self.action, 'timezone': 'UTC', 'cron': CRON}
        if self.provider:
            information.update(provider=self.provider, model=self.model, mode=self.mode,
                               archive_on_finish=True, working_directory='private model check state',
                               command=' '.join(CHECK_COMMAND))
        return information

    def fingerprint(self):
        return [self.review(), self.before.fingerprint(), self.current_id, str(self.state), self.prompt]


def schedule_locations():
    paths, root = setup.locations()
    home = paths['paseo'].parent
    return home, state_directory(home, root)


def plan():
    home, state = schedule_locations()
    before = setup.snapshot(state / 'schedule.json', private=True)
    enabled = freshness.settings().get('weekly', True)
    binding = setup.json_object(before.data, 'model schedule state')
    name = binding.get('name')
    if before.data is not None and (
        not isinstance(name, str) or not re.fullmatch(SCHEDULE_PREFIX + '[0-9a-f]{16}', name)
    ):
        raise setup.SetupError('The managed model schedule marker is invalid.')
    if not enabled and name is None:
        return SchedulePlan('disabled', home, state, before)

    launcher = None
    if enabled:
        try:
            launcher = command_link.installed_launcher(ROOT / 'agent-kit')
        except ValueError:
            return SchedulePlan('needs-installed-launcher', home, state, before)

    current = current_schedule(home, name) if name else None
    identifier = current['id'] if current else None
    if not enabled:
        return SchedulePlan('remove', home, state, before, name, identifier)
    if current and current['status'] == 'paused':
        return SchedulePlan('paused', home, state, before, name, identifier)

    paseo = shutil.which('paseo')
    if not paseo or not Path(paseo).is_absolute():
        raise setup.SetupError('Paseo CLI is unavailable; retry the weekly model check setup when it is available.')
    provider, model = cheap_model(home)
    mode = 'full-access' if provider == 'codex' else 'bypassPermissions'
    python = command_link.background_python()
    env = {
        'AGENT_KIT_PYTHON': python, 'PASEO_HOME': str(home),
        'PATH': str(Path(paseo).parent) + os.pathsep + os.defpath,
        'AGENT_KIT_CONFIG_HOME': str(config_dir().absolute()),
        'XDG_STATE_HOME': str(state.parent.parent.parent),
    }
    argv = ['env', '-u', 'PASEO_HOST', *(f'{key}={value}' for key, value in env.items()),
            str(launcher), *CHECK_COMMAND]
    if any(any(ord(character) < 32 or ord(character) == 127 for character in value) for value in argv):
        raise setup.SetupError('Weekly model check paths must not contain control characters.')
    prompt = 'Run this command once, then finish. The command writes the report.\n\n' + shlex.join(argv)
    action = 'install' if current is None else (
        'current' if matches(current, prompt, provider, model, mode, state) else 'update'
    )
    return SchedulePlan(action, home, state, before, name, identifier, provider, model, mode, prompt)


def reconcile(expected=None):
    planned = plan() if expected is None else expected
    if planned.action not in ('install', 'update', 'remove'):
        return None
    with setup.transaction_lock(planned.state, fence_ancestry=True):
        checked = plan()
        if checked != planned:
            raise setup.SetupError('The weekly model schedule inputs changed. Review the current setup plan.')
        home, state = planned.home, planned.state
        marker = state / 'schedule.json'
        name = planned.name or (SCHEDULE_PREFIX + secrets.token_hex(8))
        if planned.action == 'remove':
            if planned.current_id:
                freshness.paseo_json(home, 'schedule', 'delete', planned.current_id)
                if current_schedule(home, name) is not None:
                    raise setup.SetupError('Paseo did not remove the managed model schedule.')
            setup.atomic_write(marker, setup.ABSENT, planned.before)
            return 'Weekly model check removed.'

        flags = ('--cron', CRON, '--timezone', 'UTC', '--provider', f'{planned.provider}/{planned.model}',
                 '--mode', planned.mode, '--archive-on-finish', '--cwd', str(state))
        if planned.action == 'install':
            # Reserve ownership before asking Paseo to create the job.
            save(marker, {'name': name}, planned.before)
            freshness.paseo_json(home, 'schedule', 'create', '--name', name, *flags, planned.prompt)
        else:
            freshness.paseo_json(home, 'schedule', 'update', planned.current_id, *flags,
                                 '--prompt', planned.prompt, '--no-max-runs', '--no-expires-in')
        verified = current_schedule(home, name)
        if not verified or not matches(
            verified, planned.prompt, planned.provider, planned.model, planned.mode, state
        ):
            raise setup.SetupError('Paseo did not confirm the managed weekly model schedule.')
        return 'Weekly model check scheduled.'


def reconcile_note():
    try:
        return reconcile()
    except setup.SetupError as error:
        return str(error)
    except (OSError, ValueError, subprocess.SubprocessError):
        return 'Could not reconcile the weekly model check safely.'


def board_target(options):
    path = Path(options.get('board_repo', str(ROOT))).expanduser()
    if not path.is_absolute():
        raise setup.SetupError('model_freshness.board_repo must be an absolute path')
    try:
        root, common, repo = board_store.context(path)
    except ValueError:
        if 'board_repo' in options:
            raise setup.SetupError('Configured model-freshness Work Board checkout is unavailable.') from None
        return None
    board = board_store.read_board(board_store.board_directory(), repo['repository_key'])
    if board is None and 'board_repo' not in options:
        return None
    return root, common, repo


def board_entries(result, home):
    entries = {}
    groups = {row['candidate']: row for row in result.get('profiles', []) if row['status'] == 'held for owner'}
    for key, row in groups.items():
        price = f"{row['old_price'] or 'unknown'} → {row['new_price'] or 'unknown'} USD per million"
        entries[key] = (
            f"Review {row['old']} → {row['new']}",
            f"{row['price_status']}. {price}. Run agent-kit machine-setup --check-models for the current plan. "
            f"If you approve, use --apply --expect-plan with its ID and --approve-upgrade {key}.",
        )
    gaps = result.get('table_gaps', [])
    if gaps:
        missing = '; '.join(f"{row['provider']}/{row['model']} ({', '.join(row['missing'])})" for row in gaps)
        entries['tables:' + missing] = ('Review missing model pricing and context data',
                                        'Verify the vendor documentation for these models and update the kit tables. ' + missing)
    for key, entry in entries.items():
        digest = hashlib.sha256(os.fsencode(home.resolve()) + b'\0' + key.encode()).hexdigest()[:24]
        yield 'model-freshness-' + digest, entry


def publish(options, result, home):
    entries = dict(board_entries(result, home))
    if not entries:
        return None
    target = board_target(options)
    if target is None:
        return 'No Work Board is configured for model freshness.'
    root, common, repo = target
    directory = board_store.board_directory()
    with board_store.transaction(directory, repo, root, common, preserve_repository=True) as data:
        for slug, (title, reason) in entries.items():
            if slug in data['items']:
                continue
            stamp = board_store.iso(board_store.now())
            item = board.add(Namespace(title=title, goal=None, next=reason, about=[]),
                             None, 'Model freshness', root, stamp, slug)
            item['updated_at'] = stamp
            board.transition(item, 'waiting_on_owner', stamp)
            owner = data['repository']['project_owner']
            item['owner_wait'] = {'for': owner, 'reason': reason, 'since': stamp,
                                  'for_identity': {'kind': 'owner', 'name': owner}}
            actor = board_store.local_agent('agent-kit', board_store.origin_host(directory))
            board_store.record_activity(item, 'Model freshness report', stamp, None, actor)
            board_store.implicit_goal(data['goals'], item)
            data['items'][slug] = item
    return 'Work Board checked for held upgrades and table gaps.'


def latest(home, root, as_json):
    snapshot = setup.snapshot(state_directory(home, root) / 'latest.json', private=True)
    if snapshot.data is None:
        raise setup.SetupError('No scheduled model report has been saved.')
    result = setup.json_object(snapshot.data, 'scheduled model report')
    if as_json:
        print(json.dumps(result, indent=2))
    else:
        freshness.print_report(result)
        if result.get('board_report'):
            print(result['board_report'])
    return 0


def run(args, paths, root):
    options = freshness.settings()
    if not options.get('weekly', True):
        return 0
    home = paths['paseo'].parent
    state = state_directory(home, root)
    with setup.transaction_lock(state, fence_ancestry=True):
        before = setup.snapshot(state / 'latest.json', private=True)
        previous = setup.json_object(before.data, 'scheduled model report')
        result = freshness.run(args, paths, root)
        result['checked_at'] = datetime.now(timezone.utc).isoformat()
        try:
            result['board_report'] = publish(options, result, home)
        except (ValueError, KeyError, OSError, subprocess.SubprocessError):
            result.update(ok=False, board_report='Work Board delivery failed; see the saved model report.')
        save(state / 'latest.json', result, before)
        changed_issues = dict(board_entries(result, home)) != dict(board_entries(previous, home))
        fallback = result.get('board_report') == 'No Work Board is configured for model freshness.'
        if result.get('board_report') and (not result['ok'] or (fallback and changed_issues)):
            print(result['board_report'])
        if (not result['ok'] or result['changed_files'] or (fallback and changed_issues)
                or result.get('deferred') != previous.get('deferred')):
            freshness.print_report(result)
    return 0 if result['ok'] else 2
