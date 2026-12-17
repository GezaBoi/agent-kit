"""Plan same-family model upgrades for existing Paseo profiles."""
import json
import os
import re
import subprocess
import sys
import tomllib

from tools import machine_setup as setup
from tools.machine import config_dir
from tools.usage_pricing import standard_prices

CLAUDE_FAMILIES = ('opus', 'sonnet', 'haiku', 'fable', 'mythos')
_VARIANT = re.compile(r'\[|(?:^|[-_])(?:1m|long|extended)(?:$|[-_])', re.I)
_PATTERNS = {
    'claude': re.compile(r'claude-(' + '|'.join(CLAUDE_FAMILIES) + r')-([1-9]\d?)(?:-(\d{1,2}))?'),
    'codex': re.compile(r'gpt-([1-9]\d?)(?:\.(\d{1,2}))?-(astra|sol|luna|terra)'),
}
PROFILE_PATH = 'daemon.agentProfiles'


def settings():
    file = config_dir() / 'machine.toml'
    document = tomllib.loads(file.read_text()) if file.exists() else {}
    result = document.get('model_freshness', {})
    if not isinstance(result, dict):
        raise setup.SetupError('model_freshness must be a TOML table')
    if result.get('price_policy', 'ask-first') not in ('ask-first', 'allow'):
        raise setup.SetupError('model_freshness.price_policy must be ask-first or allow')
    if type(result.get('weekly', True)) is not bool:
        raise setup.SetupError('model_freshness.weekly must be true or false')
    if 'board_repo' in result and (not isinstance(result['board_repo'], str) or not result['board_repo']):
        raise setup.SetupError('model_freshness.board_repo must be a nonempty absolute path')
    return result


def variant(model):
    return _VARIANT.search(model) is not None


def version(provider, model):
    if provider not in _PATTERNS or not setup.is_id(model):
        return None
    match = _PATTERNS[provider].fullmatch(model)
    if not match:
        return None
    family, major, minor = match.groups() if provider == 'claude' else (
        match[3], match[1], match[2])
    return family, int(major), int(minor or 0)


def candidates(provider, old, models):
    current = version(provider, old)
    if current is None:
        return []
    newer = []
    for model in models:
        parsed = version(provider, model)
        if parsed is not None and parsed[0] == current[0] and parsed[1:] > current[1:]:
            newer.append((parsed[1:], model))
    return [model for _, model in sorted(newer, reverse=True)]


def catalog(home, provider):
    rows = setup.paseo_rows(home, 'models', provider, key='models')
    if rows is None:
        return None
    return {
        model: row for row in rows
        if setup.is_id(model := row.get('id', row.get('model')))
        and setup.advertised(row) and not variant(model)
    }


def cost_status(old, new):
    if old is None or new is None:
        return 'price unknown'
    if any(new[tier][component] > old[tier][component] for tier in old for component in old[tier]):
        return 'higher price'
    return 'same or lower price'


def complete_tables(provider, model):
    windows = setup.CODEX_DEFAULT_WINDOWS if provider == 'codex' else setup.CLAUDE_NATIVE_1M
    return [name for name, present in (
        ('pricing', standard_prices(provider, model) is not None),
        ('context window', model in windows),
    ) if not present]


def proposed_defaults(models):
    defaults = tomllib.loads(setup.ROUTING_FILE.read_text())
    proposals = []
    for role, options in defaults['profiles'].items():
        for provider, rows in models.items():
            current = options.get(provider)
            newer = candidates(provider, current, rows or {})
            if newer:
                proposals.append({'profile': role, 'provider': provider, 'old': current, 'new': newer[0]})
    return proposals


def plan(paths, policy, approvals):
    before = setup.snapshot(paths['paseo'])
    config = setup.json_object(before.data, 'Paseo config')
    daemon = config.get('daemon', {})
    profiles = daemon.get('agentProfiles', []) if isinstance(daemon, dict) else None
    if not isinstance(profiles, list) or not all(isinstance(row, dict) for row in profiles):
        raise setup.SetupError('Paseo daemon.agentProfiles must be a list of objects')
    home = paths['paseo'].parent
    provider_rows = setup.paseo_rows(home, 'ls', key='providers') or []
    providers = {row.get('provider') for row in profiles if row.get('provider') in setup.PROVIDERS}
    providers.update(provider for provider in setup.PROVIDERS if any(
        row.get('provider', row.get('id')) == provider and setup.advertised(row) for row in provider_rows
    ))
    models = {provider: catalog(home, provider) for provider in sorted(providers)}
    observed = {(provider, model) for provider, rows in models.items() for model in rows or {}}
    profiles_report = []
    applied = []
    held = set()
    for profile in profiles:
        provider, old = profile.get('provider'), profile.get('model')
        name = profile.get('name')
        row = {
            'profile': name if isinstance(name, str) else '(unnamed)',
            'provider': provider if setup.is_id(provider) else 'unknown',
            'old': old if setup.is_id(old) else 'unknown',
        }
        profiles_report.append(row)
        if provider not in setup.PROVIDERS or not setup.is_id(old):
            row['status'] = 'unknown model'
            continue
        if variant(old):
            row['status'] = 'long-context variant'
            continue
        if re.fullmatch(r'[a-z0-9][a-z0-9.-]*', old):
            observed.add((provider, old))
        newer = candidates(provider, old, models[provider] or {})
        row['newer'] = newer
        if version(provider, old) is None:
            row['status'] = 'unknown model'
        elif models[provider] is None:
            row['status'] = 'provider catalog unavailable'
        elif not newer:
            row['status'] = 'current'
        else:
            new = newer[0]
            key = f'{provider}:{old}:{new}'
            old_price, new_price = standard_prices(provider, old), standard_prices(provider, new)
            status = cost_status(old_price, new_price)
            row.update(new=new, candidate=key, old_price=old_price, new_price=new_price, price_status=status)
            effort = profile.get('thinkingOptionId')
            if effort and effort not in (setup.thinking_options(models[provider][new]) or []):
                row['status'] = 'configured reasoning is not advertised for the candidate'
            elif status != 'same or lower price' and policy == 'ask-first':
                held.add(key)
                row['status'] = 'held for owner'
            else:
                row['status'] = 'eligible'
            if row['status'] == 'eligible' or (row['status'] == 'held for owner' and key in approvals):
                profile['model'] = new
                applied.append(key)
    gaps = [{'provider': provider, 'model': model, 'missing': missing}
            for provider, model in sorted(observed) if (missing := complete_tables(provider, model))]
    report = {
        'profiles': profiles_report, 'table_gaps': gaps, 'shipped_default_proposals': proposed_defaults(models),
        'unavailable_catalogs': [provider for provider, rows in models.items() if rows is None],
        'unknown_models': [{'provider': provider, 'model': model} for provider, rows in models.items()
                           for model in sorted(rows or {}) if version(provider, model) is None],
        'paseo_discovery_available': bool(provider_rows), 'price_policy': policy, 'eligible_changes': applied,
    }
    if approvals - held:
        raise setup.SetupError('approved candidate is no longer held in the current plan')
    after = setup.Snapshot(setup.json_bytes(config), before.mode) if applied else before
    return report, before, after


def paseo_json(home, *args):
    env = os.environ.copy()
    env.pop('PASEO_HOST', None)
    try:
        output = setup.bounded_stdout(['paseo', *args, '--json', '--home', str(home)], env)
        return json.loads(output) if output is not None else None
    except (OSError, ValueError, RecursionError, subprocess.SubprocessError):
        return None


def busy(home):
    rows = paseo_json(home, 'ls', '--global', '--background')
    if not isinstance(rows, list):
        return True
    own = os.environ.get('PASEO_AGENT_ID')
    for row in rows:
        if not isinstance(row, dict):
            return True
        identifier = row.get('id', row.get('agentId'))
        if own and identifier == own:
            continue
        if row.get('archivedAt'):
            continue
        if row.get('status') not in ('idle', 'closed', 'error', 'completed', 'archived'):
            return True
    return False


def reload_profiles(home, *, restore=False):
    result = paseo_json(home, 'reload')
    return (
        setup.reload_confirmed(result)
        and isinstance(result.get('appliedPaths'), list)
        and (restore or PROFILE_PATH in result['appliedPaths'])
        and all(isinstance(result.get(key), list) and PROFILE_PATH not in result[key]
                for key in ('restartRequiredPaths', 'overrideControlledPaths'))
    )


def run(args, paths, root):
    policy = settings().get('price_policy', 'ask-first')
    report, before, after = plan(paths, policy, set(args.approve_upgrade))
    originals = {'paseo': before}
    # Approval always refers to the unmodified preview, including its rates and held candidates.
    identifier = setup.plan_id(paths, root, 'check-models', 'check-models',
                               {key: value for key, value in report.items() if key != 'eligible_changes'}, originals)
    if args.expect_plan is not None and identifier != args.expect_plan:
        raise setup.SetupError('approved plan no longer matches; run a new model check')
    result = {'ok': True, 'action': 'check-models', 'preset': 'check-models',
              'plan_id': identifier, 'backup_stamp': None, 'changed_files': [],
              'reload_required': False, **report}
    if not args.apply or before == after:
        return result
    home = paths['paseo'].parent
    with setup.paseo_reload_lock(home), setup.machine_lock(), setup.transaction_lock(root, fence_ancestry=True):
        if os.path.lexists(home / setup.RELOAD_MARKER_NAME):
            result['deferred'] = 'Guided setup has a reload waiting for approval. Resolve it before applying model changes.'
            return result
        if setup.snapshot(paths['paseo']) != before:
            raise setup.SetupError('Paseo configuration changed during planning; run a new model check')
        if args.expect_plan is not None and setup.plan_id(
            paths, root, 'check-models', 'check-models',
            {key: value for key, value in report.items() if key != 'eligible_changes'}, originals
        ) != identifier:
            raise setup.SetupError('approved plan no longer matches; run a new model check')
        setup.check_pending(root, paths, originals, result)
        deferred = 'Paseo has active agents or their status could not be verified; retry on the next run.'
        if args.scheduled_models and busy(home):
            result['deferred'] = deferred
            return result
        if not args.scheduled_models:
            print('Warning: applying will reload the local Paseo daemon configuration.', file=sys.stderr)
        change = setup.Change(paths['paseo'], before, after)
        attempted = False

        def reload_after_write():
            nonlocal attempted
            if args.scheduled_models and busy(home):
                result['deferred'] = deferred
                raise setup.SetupError(deferred)
            attempted = True
            if not reload_profiles(home):
                raise setup.SetupError('Paseo did not confirm the profile reload')

        try:
            setup.apply(root, {'paseo': change}, result, after_write=reload_after_write)
        except setup.SetupError as error:
            result.update(ok=False, error=str(error))
            if result.get('deferred') and setup.snapshot(paths['paseo']) == before:
                result.update(ok=True, reload_required=False)
                result.pop('error')
            if attempted and setup.snapshot(paths['paseo']) == before:
                result['reload_required'] = (args.scheduled_models and busy(home)) or not reload_profiles(
                    home, restore=True)
                result['error'] = 'Paseo profile reload failed; the original config was restored.'
                if result['reload_required']:
                    result['error'] += ' Reload of the restored config could not be confirmed.'
            return result
        result.update(changed_files=[str(paths['paseo'])], reloaded=True)
    return result


def print_report(result):
    for row in result['profiles']:
        print(f"{row['profile']} ({row['provider']}): {row['old']} — {row['status']}")
        if row.get('newer'):
            print('  Newer: ' + ', '.join(row['newer']))
            print(f"  {row['price_status']}: {row['old_price'] or 'unknown'} → {row['new_price'] or 'unknown'} USD per million")
    if not result['paseo_discovery_available']:
        print('Paseo provider discovery unavailable.')
    for provider in result['unavailable_catalogs']:
        print(f'Paseo {provider} catalog unavailable.')
    for row in result['unknown_models']:
        print(f"{row['provider']}/{row['model']}: unknown model format.")
    for gap in result['table_gaps']:
        print(f"{gap['provider']}/{gap['model']} missing from: {', '.join(gap['missing'])}")
    for proposal in result['shipped_default_proposals']:
        print(f"Shipped {proposal['profile']} ({proposal['provider']}): {proposal['old']} → {proposal['new']}")
    for key in ('deferred', 'error'):
        if result.get(key):
            print(result[key])
    if result.get('reloaded'):
        print(f"Reloaded Paseo. Backup: {result['backup_stamp']}")
    print(f"Plan: {result['plan_id']}")
