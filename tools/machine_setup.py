"""Plan, apply, or roll back machine-local agent profiles and compaction settings."""
import argparse
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import selectors
import shutil
import stat
import subprocess
import time
import tomllib

PROVIDERS = ('claude', 'codex')
ROUTING_FILE = Path(__file__).resolve().parents[1] / 'core/routing.toml'
SETTINGS = {'claude': 'autoCompactWindow', 'codex': 'model_auto_compact_token_limit'}
CLAUDE_READ_LIMIT = 'CLAUDE_CODE_FILE_READ_MAX_OUTPUT_TOKENS'
CLAUDE_COMPACT_WINDOW = 'CLAUDE_CODE_AUTO_COMPACT_WINDOW'
DEFAULT_MODES = {'claude': 'auto', 'codex': 'full-access'}
SAFE_SETTING = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9._\[\]-]{0,100}')
STAMP = re.compile(r'\d{8}T\d{6}\.\d{6}Z')
# Claude Code's native 1M models and Codex's documented default windows.
# https://code.claude.com/docs/en/model-config#extended-context
# https://learn.chatgpt.com/docs/models
CLAUDE_NATIVE_1M = {
    'claude-opus-5-5', 'claude-opus-5', 'claude-opus-4-8', 'claude-opus-4-7',
    'claude-sonnet-5', 'claude-haiku-5-5', 'claude-sonnet-5-5',
    'claude-fable-5', 'claude-fable-5-1', 'claude-fable-5-2',
}
CODEX_DEFAULT_WINDOWS = {
    'gpt-6.3-astra': 272_000, 'gpt-6.2-astra': 272_000, 'gpt-6.2-sol': 500_000, 'gpt-6.1-sol': 500_000,
}
UNAVAILABLE = {'unavailable', 'disabled', 'not-installed', 'not installed', 'error'}
THINKING = ('high', 'medium', 'low')
DISCOVERY_TIMEOUT = 4
DISCOVERY_MAX_BYTES = 256 * 1024
STAMP_FORMAT = '%Y%m%dT%H%M%S.%fZ'
RELOAD_MARKER_NAME = '.agent-kit-reload-pending'
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
DISCOVERY_LIMITS = (
    'Discovery uses Paseo provider and model availability or local CLI installation. '
    'Login, subscription entitlements, and model access are unverified.'
)


class SetupError(ValueError):
    """An error whose message can safely be emitted to operators."""


class UnsafePath(SetupError):
    """A path could not be opened without following a symlink."""


class PublishConflict(SetupError):
    """The target changed before this write published anything."""


class DurabilityError(OSError):
    """A file or directory could not be synced in this invocation."""


@dataclass(frozen=True)
class Snapshot:
    data: bytes | None
    mode: int | None = None

    def fingerprint(self):
        return None if self.data is None else {
            'sha256': hashlib.sha256(self.data).hexdigest(),
            'mode': self.mode,
        }


ABSENT = Snapshot(None)


@dataclass(frozen=True)
class Change:
    path: Path
    before: Snapshot
    after: Snapshot


def locations():
    home = Path.home()

    def directory(variable, default):
        raw = Path(os.environ.get(variable) or default).expanduser().absolute()
        return Path('/' + str(raw).lstrip('/'))

    return {
        'paseo': directory('PASEO_HOME', home / '.paseo') / 'config.json',
        'claude': directory('CLAUDE_CONFIG_DIR', home / '.claude') / 'settings.json',
        'codex': directory('CODEX_HOME', home / '.codex') / 'config.toml',
    }, directory('XDG_STATE_HOME', home / '.local/state') / 'agent-kit/machine-setup'


def is_id(value):
    return isinstance(value, str) and SAFE_SETTING.fullmatch(value) is not None


def advertised(row):
    enabled = row.get('enabled', True)
    return (enabled is not False and str(enabled).lower() != 'disabled'
            and row.get('available') is not False and row.get('installed') is not False
            and str(row.get('status', '')).lower() not in UNAVAILABLE)


def provider_availability(rows, provider):
    matching = [row for row in rows if row.get('provider', row.get('id')) == provider]
    pending = any(str(row.get('status', '')).lower() in ('loading', 'pending') for row in matching)
    available = not pending and any(
        advertised(row) and (
            row.get('available') is True or str(row.get('status', '')).lower() in ('available', 'ready')
        )
        for row in matching
    )
    return available, pending


def bounded_stdout(command, env):
    deadline = time.monotonic() + DISCOVERY_TIMEOUT
    with subprocess.Popen(command, env=env, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
        try:
            output = bytearray()
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ)
                while len(output) <= DISCOVERY_MAX_BYTES:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not selector.select(remaining):
                        return None
                    chunk = os.read(process.stdout.fileno(), min(16_384, DISCOVERY_MAX_BYTES + 1 - len(output)))
                    if not chunk:
                        status = process.wait(timeout=max(0, deadline - time.monotonic()))
                        return bytes(output) if status == 0 else None
                    output.extend(chunk)
            return None
        finally:
            if process.poll() is None:
                process.kill()


def paseo_rows(home, *args, key):
    # Pin discovery to the local home we intend to set up.
    env = {name: value for name, value in os.environ.items() if name != 'PASEO_HOST'}
    try:
        output = bounded_stdout(['paseo', 'provider', *args, '--json', '--home', str(home)], env)
        if output is None:
            return None
        rows = json.loads(output)
    except (OSError, ValueError, RecursionError, subprocess.SubprocessError):
        return None
    if isinstance(rows, dict):
        rows = rows.get(key)
    return rows if isinstance(rows, list) and all(isinstance(row, dict) for row in rows) else None


def discover(home, requested, requested_providers=None):
    rows = paseo_rows(home, 'ls', key='providers')
    if rows is None:
        providers = {name: {} for name in PROVIDERS if shutil.which(name)}
        source = 'installed local CLIs (Paseo provider discovery unavailable)'
    else:
        providers = {
            name: row for row in rows for name in PROVIDERS
            if row.get('provider', row.get('id')) == name and advertised(row)
        }
        source = 'Paseo provider availability'
    if requested_providers is not None:
        selected = tuple(part.strip() for part in requested_providers)
        if not selected or len(set(selected)) != len(selected) or any(p not in PROVIDERS for p in selected):
            raise SetupError('--providers must be a comma-separated list of claude and/or codex')
        preset = 'mixed' if len(selected) == 2 else selected[0]
        reason = f'explicit providers {", ".join(selected)} using {source}'
    elif requested == 'auto':
        if not providers:
            raise SetupError('no available Claude or Codex provider detected')
        preset = 'mixed' if len(providers) == 2 else next(iter(providers))
        reason = f'auto selected {preset} using {source}'
    else:
        preset = requested
        reason = f'explicit {preset} preset using {source}'
    if requested_providers is None:
        selected = PROVIDERS if preset == 'mixed' else (preset,)
    if any(provider not in providers for provider in selected):
        raise SetupError(f'{preset} preset requires available providers: {", ".join(selected)}')
    return preset, reason, {name: providers[name] for name in selected}


def models_for(home, provider, legacy_fallbacks):
    rows = paseo_rows(home, 'models', provider, key='models')
    if rows is None:
        # The release's documented fallback aliases are resolved by provider CLIs.
        return {model: {} for model in legacy_fallbacks[provider]}, False
    models = {}
    for row in rows:
        model = row.get('id', row.get('model'))
        if is_id(model) and advertised(row):
            models[model] = row
    if not models:
        raise SetupError(f'Paseo reported no selectable {provider} models')
    return models, True


def claude_model(models, family, fallbacks):
    from tools.model_freshness import version

    preferred = family
    if family in models:
        return family, family
    if parsed := version('claude', family):
        family = parsed[0]
    for choice in (family, *fallbacks[family]):
        candidates = [(parsed[1:], model) for model in models
                      if (parsed := version('claude', model)) and parsed[0] == choice]
        if candidates or choice in models:
            model = max(candidates)[1] if candidates else choice
            return model, preferred if choice == family else choice
    raise SetupError(f'no available Claude model matches {family} or its configured fallback chain; '
                     'check Paseo model availability or update routing preferences')


def codex_model(models, preferred, fallbacks):
    from tools.model_freshness import version

    parsed = version('codex', preferred)
    if parsed:
        compatible = [(candidate, model) for model in models
                      if (candidate := version('codex', model)) and candidate[0] == parsed[0]]
        if preferred in models:
            return preferred, preferred
        if compatible:
            chosen = max(compatible)[1]
            return chosen, chosen
    for model in (preferred, *fallbacks):
        if model in models:
            return model, model
    raise SetupError(f'no available Codex model matches {preferred} or its configured fallback chain; '
                     'check Paseo model availability or update routing preferences')


def thinking_options(row):
    options = row.get('thinkingOptionIds', row.get('thinkingOptions'))
    if isinstance(options, str):
        options = [part.strip() for part in options.split(',')]
    if not isinstance(options, list):
        return None
    ids = [item.get('id') if isinstance(item, dict) else item for item in options]
    return ids if all(is_id(item) for item in ids) else None


def thinking_option(row, desired):
    default = row.get('defaultThinkingOptionId')
    options = thinking_options(row)
    if options is None:
        options = [default]
    for candidate in (desired, default, *THINKING):
        if is_id(candidate) and candidate in options and candidate not in ('off', 'none'):
            return candidate
    return None


def profile_mode(provider, row):
    wanted = DEFAULT_MODES[provider]
    modes = row.get('modes')
    if isinstance(modes, list):
        ids = [mode.get('id') if isinstance(mode, dict) else mode for mode in modes]
    elif isinstance(modes, str):
        # The CLI presents modes as one string of human-readable labels.
        ids = [mode.strip().lower().replace(' ', '-').removesuffix('-mode') for mode in modes.split(',')]
    else:
        return None
    if wanted in ids:
        return wanted
    default = row.get('defaultModeId', row.get('defaultMode'))
    return default if is_id(default) and default in ids else None


def model_window(provider, model, row):
    for key in ('contextWindow', 'contextWindowTokens', 'context_window', 'context_window_tokens'):
        value = row.get(key)
        if type(value) is int and value > 0:
            return value
    if provider == 'claude':
        if model.endswith('[1m]') or model in CLAUDE_NATIVE_1M:
            return 1_000_000
    return CODEX_DEFAULT_WINDOWS.get(model, 200_000) if provider == 'codex' else 200_000


def compact_limit(provider, window):
    cap, percentage = (300_000, 65) if provider == 'claude' else (250_000, 60)
    return max(1, min(cap, window * percentage // 100))


def routing(home, preset, providers, *, require_catalog=False):
    from tools.model_freshness import version

    try:
        defaults = tomllib.loads(ROUTING_FILE.read_text())
        machine_file = Path(os.environ.get('AGENT_KIT_CONFIG_HOME') or
                            Path(os.environ.get('XDG_CONFIG_HOME') or Path.home()/'.config')/'agent-kit')/'machine.toml'
        machine = tomllib.loads(machine_file.read_text()) if machine_file.exists() else {}
    except (OSError, ValueError):
        raise SetupError('could not read routing configuration safely') from None
    roles = defaults.get('profiles')
    fallbacks = defaults.get('fallbacks')
    routing_config = machine.get('routing', {})
    override = routing_config.get('profiles', {}) if isinstance(routing_config, dict) else None
    if not isinstance(roles, dict) or not isinstance(override, dict) or not isinstance(fallbacks, dict):
        raise SetupError('routing profiles must be TOML tables')
    claude_fallbacks = fallbacks.get('claude')
    codex_fallbacks = fallbacks.get('codex')
    legacy_fallbacks = defaults.get('legacy_catalog_fallbacks')
    if (not isinstance(claude_fallbacks, dict)
            or any(not isinstance(claude_fallbacks.get(family), list)
                   or any(item not in ('opus', 'sonnet', 'haiku', 'fable') for item in claude_fallbacks[family])
                   for family in ('opus', 'sonnet', 'haiku', 'fable'))
            or not isinstance(codex_fallbacks, dict)
            or not isinstance(codex_fallbacks.get('chain'), list)
            or any(not is_id(item) for item in codex_fallbacks['chain'])
            or not isinstance(legacy_fallbacks, dict)
            or any(not isinstance(legacy_fallbacks.get(provider), list)
                   or not legacy_fallbacks[provider]
                   or any(not is_id(item) for item in legacy_fallbacks[provider])
                   for provider in PROVIDERS)):
        raise SetupError('routing fallback chains and legacy aliases are invalid')
    roles = {**roles, **override}
    discovered = {provider: models_for(home, provider, legacy_fallbacks) for provider in providers}
    if require_catalog:
        for provider, (_, catalog_available) in discovered.items():
            if not catalog_available:
                raise SetupError(
                    f'Paseo model catalog is unavailable for explicitly selected provider {provider}. '
                    'Refresh the local Paseo provider/model catalog and retry. In manual setup, '
                    f'--preset {preset} offers legacy aliases that you can check yourself.'
                )
    models = {provider: value[0] for provider, value in discovered.items()}
    profiles = []
    unknown_thinking = set()
    windows = {}
    reasons = {}
    for role, spec in roles.items():
        if not isinstance(spec, dict):
            raise SetupError(f'invalid routing profile: {role}')
        family, codex_preference, effort = spec.get('claude'), spec.get('codex'), spec.get('thinking', 'medium')
        if effort not in THINKING:
            raise SetupError(f'invalid thinking preference for {role}')
        provider = preset
        if preset == 'mixed':
            provider = spec.get('mixed')
            if provider not in providers:
                raise SetupError(f'invalid mixed provider preference for {role}; select an available Claude or Codex provider')
        parsed_claude = version('claude', family)
        if provider == 'claude' and family not in claude_fallbacks and (
            parsed_claude is None or parsed_claude[0] not in claude_fallbacks
        ):
            raise SetupError(f'invalid Claude routing preference for {role}')
        if provider == 'codex' and not is_id(codex_preference):
            raise SetupError(f'invalid Codex routing preference for {role}')
        model, matched = (claude_model(models[provider], family, claude_fallbacks) if provider == 'claude'
                          else codex_model(models[provider], codex_preference, codex_fallbacks['chain']))
        preference = family if provider == 'claude' else codex_preference
        if discovered[provider][1]:
            if matched == preference:
                reasons[role] = f'{provider}: selected advertised model {model} because it matches the configured preference {preference}'
            else:
                reasons[role] = (f'{provider}: configured preference {preference} was unavailable; selected advertised '
                                 f'fallback model {model} matching {matched}')
        else:
            reasons[role] = (f'{provider}: selected legacy fallback {model} for preference {preference} because '
                             'Paseo model catalog discovery was unavailable; verify model and subscription access')
        row = models[provider][model]
        profile = {'name': role, 'provider': provider, 'model': model}
        if thinking_options(row) is None:
            unknown_thinking.add(role)
        mode = profile_mode(provider, providers[provider])
        if mode:
            profile['modeId'] = mode
        thinking = thinking_option(row, effort)
        if thinking:
            profile['thinkingOptionId'] = thinking
        profiles.append(profile)
        if provider not in windows:
            windows[provider] = model_window(provider, model, row)
    # Size each provider's setting from its first assigned role. The runtime clamps it
    # to the selected model's context limit when a worker has a smaller window.
    settings = {provider: compact_limit(provider, window) for provider, window in windows.items()}
    return profiles, settings, unknown_thinking, reasons


def sync_fd(fd):
    try:
        os.fsync(fd)
    except OSError:
        raise DurabilityError('could not sync setup data to disk') from None


@contextmanager
def directory_fd(path, *, create=False, fence_ancestry=False):
    if not path.is_absolute() or '..' in path.parts:
        raise SetupError('setup paths must be absolute and cannot contain parent traversal')
    fd = os.open(path.anchor, DIR_FLAGS)
    try:
        for component in path.parts[1:]:
            try:
                if create:
                    try:
                        os.mkdir(component, 0o700, dir_fd=fd)
                    except FileExistsError:
                        pass
                    else:
                        if not fence_ancestry:
                            sync_fd(fd)
                if fence_ancestry:
                    sync_fd(fd)
                child = os.open(component, DIR_FLAGS, dir_fd=fd)
            except NotADirectoryError:
                raise UnsafePath('a setup parent path is a symlink or is not a directory. '
                                 'Use a real path with no symlink components, such as /private/tmp on macOS.') from None
            except OSError as error:
                if error.errno == errno.ELOOP:
                    raise UnsafePath('a setup parent path is a symlink. Use a real path, such as /private/tmp on macOS.') from None
                raise
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def fence_parent(path):
    try:
        with directory_fd(path.parent, fence_ancestry=True) as parent:
            sync_fd(parent)
    except FileNotFoundError:
        # The nearest existing ancestor was synced before the failed open.
        pass


def check_parents(path):
    try:
        with directory_fd(path.parent):
            pass
    except FileNotFoundError:
        pass


def read_snapshot(parent, name, private=False):
    try:
        entry = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if not stat.S_ISREG(entry.st_mode):
            raise UnsafePath('setup files must be regular files without symlinks. Use the real path.')
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    except FileNotFoundError:
        return ABSENT
    with os.fdopen(fd, 'rb') as file:
        entry = os.fstat(file.fileno())
        mode = stat.S_IMODE(entry.st_mode)
        if not stat.S_ISREG(entry.st_mode):
            raise SetupError('setup files must be regular files')
        if mode & 0o7000:
            raise SetupError('setup files cannot have special permission mode bits')
        if private and (mode != 0o600 or entry.st_uid != os.getuid()):
            raise SetupError('backup files must be private and owned by the current user')
        return Snapshot(file.read(), mode)


def snapshot(path, private=False):
    try:
        with directory_fd(path.parent) as parent:
            return read_snapshot(parent, path.name, private)
    except FileNotFoundError:
        return ABSENT


def json_bytes(data):
    return (json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + '\n').encode()


def unique_object(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError('duplicate JSON key')
    return result


def json_object(data, label):
    if data is None:
        return {}
    try:
        value = json.loads(data, object_pairs_hook=unique_object)
        if isinstance(value, dict):
            return value
    except (ValueError, RecursionError):
        pass
    raise SetupError(f'invalid {label} JSON object')


def paseo_config(data, profiles, unknown_thinking):
    config = json_object(data, 'Paseo config')
    config.setdefault('version', 1)
    daemon = config.setdefault('daemon', {})
    if not isinstance(daemon, dict):
        raise SetupError('Paseo daemon config must be an object')
    existing = daemon.setdefault('agentProfiles', [])
    if not isinstance(existing, list) or not all(isinstance(row, dict) for row in existing):
        raise SetupError('Paseo daemon.agentProfiles must be a list of objects')
    for proposal in profiles:
        name = proposal['name']
        matches = [row for row in existing if row.get('name') == name]
        if len(matches) > 1:
            raise SetupError(f'duplicate Paseo role profile: {name}')
        if matches:
            row = matches[0]
            if (name in unknown_thinking and row.get('provider') == proposal['provider']
                    and row.get('model') == proposal['model'] and 'thinkingOptionId' in row):
                # Retain the old value without printing it in the preview.
                proposal.pop('thinkingOptionId', None)
            elif 'thinkingOptionId' not in proposal:
                row.pop('thinkingOptionId', None)
        else:
            profile_id = 'agent_profile_agent_kit_' + name.lower().replace(' ', '_')
            if any(row.get('id') == profile_id for row in existing):
                raise SetupError(f'Paseo role profile ID is already in use: {name}')
            row = {'id': profile_id}
            existing.append(row)
        row.update(proposal)
    return config


def update_json(data, new, label):
    if data is not None and json_object(data, label) == new:
        return data
    return json_bytes(new)


def update_toml(data, key, value):
    try:
        content = (data or b'').decode()
        parsed = tomllib.loads(content)
    except ValueError:
        raise SetupError('invalid Codex TOML config') from None
    if type(parsed.get(key)) is int and parsed[key] == value:
        return data
    if key not in parsed:
        newline = '\r\n' if '\r\n' in content else '\n'
        return f'{key} = {value}{newline}'.encode() + (data or b'')

    # Replace only a root assignment. Validate the candidate against the entire
    # parsed document, including nested tables and multiline strings.
    assignment = re.compile(rf'(?m)^([ \t]*(?:{key}|"{key}"|\'{key}\')[ \t]*=[ \t]*)([^\r\n]*)')
    for match in assignment.finditer(content):
        raw = match[2]
        # A hash inside a quoted value is not a comment. A parsed prefix
        # identifies the first real comment, or the end of the assignment.
        for end in [*(marker.start() for marker in re.finditer('#', raw)), len(raw)]:
            literal = raw[:end].rstrip(' \t')
            try:
                tomllib.loads('value = ' + literal)
                candidate = content[:match.start(2)] + str(value) + raw[len(literal):] + content[match.end():]
                if repr(tomllib.loads(candidate)) == repr({**parsed, key: value}):
                    return candidate.encode()
                break
            except ValueError:
                continue
    raise SetupError(f'cannot safely edit the root Codex {key} assignment')


def plan(paths, preset, requested_providers=None):
    home = paths['paseo'].parent
    with named_root('PASEO_HOME'):
        check_parents(paths['paseo'])
    preset, reason, providers = discover(home, preset, requested_providers)
    profiles, settings, unknown_thinking, reasons = routing(
        home, preset, providers, require_catalog=requested_providers is not None)
    proposed = {'paseo': {'daemon.agentProfiles': profiles}}
    selected = ['paseo', *providers]
    roots = {'paseo': 'PASEO_HOME', 'claude': 'CLAUDE_CONFIG_DIR', 'codex': 'CODEX_HOME'}
    originals = {}
    for name in selected:
        with named_root(roots[name]):
            originals[name] = snapshot(paths[name])

    data = originals['paseo'].data
    existing_config = json_object(data, 'Paseo config') if data else {}
    existing_daemon = existing_config.get('daemon', {})
    if not isinstance(existing_daemon, dict):
        raise SetupError('Paseo daemon config must be an object')
    existing_profiles = existing_daemon.get('agentProfiles', [])
    if not isinstance(existing_profiles, list) or not all(isinstance(row, dict) for row in existing_profiles):
        raise SetupError('Paseo daemon.agentProfiles must be a list of objects')
    known_roles = {row['name'] for row in profiles}
    unknown_profiles = sorted(row['name'] for row in existing_profiles
                              if isinstance(row, dict) and isinstance(row.get('name'), str)
                              and row['name'] not in known_roles)
    replacements = {'paseo': update_json(data, paseo_config(data, profiles, unknown_thinking), 'Paseo config')}
    for provider, limit in settings.items():
        key = SETTINGS[provider]
        proposed[provider] = {key: limit}
        data = originals[provider].data
        if provider == 'claude':
            merged = json_object(data, 'Claude settings')
            env = merged.setdefault('env', {})
            if not isinstance(env, dict):
                raise SetupError('Claude settings env must be an object')
            managed_env = {CLAUDE_READ_LIMIT: '15000', CLAUDE_COMPACT_WINDOW: str(limit)}
            for name in managed_env:
                if name in env and not isinstance(env[name], str):
                    raise SetupError(f'Claude settings env.{name} must be a string')
            proposed[provider]['env'] = managed_env
            env.update(managed_env)
            merged[key] = limit
            replacements[provider] = update_json(data, merged, 'Claude settings')
        else:
            proposed[provider]['tool_output_token_limit'] = 12_000
            for setting, value in proposed[provider].items():
                data = update_toml(data, setting, value)
            replacements[provider] = data
    changes = {
        name: Change(paths[name], originals[name], Snapshot(replacements[name], 0o600))
        for name in selected if originals[name].data != replacements[name]
    }
    return preset, reason, proposed, changes, originals, reasons, unknown_profiles


@contextmanager
def named_root(name):
    try:
        yield
    except UnsafePath as error:
        raise SetupError(f'{name}: {error}') from None


def require_private_directory(fd):
    entry = os.fstat(fd)
    if stat.S_IMODE(entry.st_mode) != 0o700 or entry.st_uid != os.getuid():
        raise SetupError('backup directories must be private and owned by the current user')


def check_private_directory(path):
    with directory_fd(path) as fd:
        require_private_directory(fd)


def atomic_write(path, desired, expected=None):
    with directory_fd(path.parent, create=desired.data is not None) as parent:
        if expected is None:
            expected = read_snapshot(parent, path.name)
        scratch = None
        try:
            if desired.data is not None:
                name = '.machine-setup-' + secrets.token_hex(16)
                fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                             0o600, dir_fd=parent)
                scratch = name
                with os.fdopen(fd, 'wb') as file:
                    file.write(desired.data)
                    file.flush()
                    os.fchmod(file.fileno(), desired.mode)
                    sync_fd(file.fileno())

            try:
                with directory_fd(path.parent) as current:
                    if not os.path.samestat(os.fstat(parent), os.fstat(current)):
                        raise PublishConflict('configuration parent directory changed before publication')
                if read_snapshot(parent, path.name) != expected:
                    raise PublishConflict('configuration changed before publication')
            except (UnsafePath, FileNotFoundError) as error:
                raise PublishConflict(f'configuration path changed before publication: {error}'
                                      if isinstance(error, UnsafePath)
                                      else 'configuration parent directory disappeared before publication') from None
            # The dirfd anchors the operation. POSIX offers no portable content
            # compare-and-swap against editors that ignore our transaction lock.
            if scratch is None:
                os.unlink(path.name, dir_fd=parent)
            else:
                os.replace(scratch, path.name, src_dir_fd=parent, dst_dir_fd=parent)
                scratch = None
            sync_fd(parent)
        finally:
            if scratch is not None:
                os.unlink(scratch, dir_fd=parent)


@contextmanager
def machine_lock():
    # The system temporary directory has a stable inode across separate HOME,
    # TMPDIR and XDG_STATE_HOME values. A coarse lock covers every setup target.
    # Resolve the system anchor itself (e.g. /tmp -> /private/tmp on macOS).
    with directory_fd(Path('/tmp').resolve(strict=True)) as shared:
        fcntl.flock(shared, fcntl.LOCK_EX)
        yield


@contextmanager
def paseo_reload_lock(home):
    # Match the lock order used by guided setup: Paseo home before machine lock.
    with directory_fd(home, create=True) as directory:
        if not os.path.samestat(os.fstat(directory), Path('/tmp').stat()):
            fcntl.flock(directory, fcntl.LOCK_EX)
        yield


def reload_confirmed(result):
    return (isinstance(result, dict) and not result.get('error')
            and all(result.get(field) is not False for field in ('ok', 'success', 'reloaded'))
            and result.get('restartRequired') is not True)


@contextmanager
def transaction_lock(root, *, fence_ancestry=False):
    # A previous invocation may have created an ancestor and failed to sync
    # its parent. Fence the entire chain even when every mkdir returns EEXIST.
    with directory_fd(root, create=True, fence_ancestry=fence_ancestry) as parent:
        require_private_directory(parent)
        fd = os.open('lock', os.O_RDONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                     0o600, dir_fd=parent)
        try:
            entry = os.fstat(fd)
            if (not stat.S_ISREG(entry.st_mode) or stat.S_IMODE(entry.st_mode) != 0o600
                    or entry.st_uid != os.getuid()):
                raise SetupError('backup lock must be a private regular file')
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)


def journal_stamps(root):
    try:
        with directory_fd(root) as fd:
            require_private_directory(fd)
            return sorted(name for name in os.listdir(fd) if STAMP.fullmatch(name))
    except FileNotFoundError:
        return []


def plan_id(paths, root, requested, resolved, proposed, originals):
    with named_root('XDG_STATE_HOME'):
        generation = journal_stamps(root)
    payload = {
        'version': 1, 'requested_preset': requested, 'resolved_preset': resolved,
        'state_root': str(root), 'journal_generation': generation,
        'files': {name: {'path': str(paths[name]), 'before': state.fingerprint()}
                  for name, state in originals.items()},
        'proposed_values': proposed,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(',', ':'), ensure_ascii=True)
    return hashlib.sha256(canonical.encode()).hexdigest()


def save_manifest(directory, manifest):
    atomic_write(directory / 'manifest.json', Snapshot(json_bytes(manifest), 0o600))


def reserve_backup(root, result):
    stamps = journal_stamps(root)
    now = datetime.now(timezone.utc)
    if stamps:
        previous = datetime.strptime(stamps[-1], STAMP_FORMAT).replace(tzinfo=timezone.utc)
        now = max(now, previous + timedelta(microseconds=1))
    with directory_fd(root) as parent:
        while True:
            stamp = now.strftime(STAMP_FORMAT)
            try:
                os.mkdir(stamp, 0o700, dir_fd=parent)
            except FileExistsError:
                now += timedelta(microseconds=1)
            else:
                result['backup_stamp'] = stamp
                sync_fd(parent)
                return root / stamp


def save_backup(directory, changes, preset):
    manifest = {'version': 1, 'state': 'pending', 'preset': preset, 'files': {}}
    for name, change in changes.items():
        before = change.before
        if before.data is not None:
            atomic_write(directory / f'{name}.before', Snapshot(before.data, 0o600))
        manifest['files'][name] = {
            'path': str(change.path), 'before': before.fingerprint(), 'after': change.after.fingerprint(),
        }
    save_manifest(directory, manifest)
    return manifest


def apply(root, changes, result, *, after_write=None):
    try:
        directory = reserve_backup(root, result)
        manifest = save_backup(directory, changes, result['preset'])
    except (OSError, SetupError):
        stamp = result['backup_stamp']
        if stamp is None:
            raise SetupError('could not reserve a backup journal; no settings changed') from None
        if snapshot(root / stamp / 'manifest.json', private=True).data is not None:
            raise SetupError('backup journal published; resolve it with --rollback before another apply') from None
        raise SetupError('backup reservation abandoned before journal publication; no settings changed') from None
    attempted = {}
    try:
        for name, change in changes.items():
            if snapshot(change.path) != change.before:
                raise SetupError(f'configuration changed during apply: {name}')
            attempted[name] = change
            try:
                atomic_write(change.path, change.after, change.before)
            except PublishConflict:
                attempted.pop(name)
                raise
        if after_write is not None:
            after_write()
        manifest['state'] = 'applied'
        save_manifest(directory, manifest)
    except DurabilityError:
        result['reload_required'] = 'paseo' in attempted
        result['changed_files'] = [
            str(change.path) for change in attempted.values() if snapshot(change.path) == change.after
        ]
        raise SetupError('apply could not sync its writes; recover with --rollback and the backup stamp') from None
    except (OSError, SetupError):
        remaining = []
        for name, change in reversed(list(attempted.items())):
            try:
                current = snapshot(change.path)
                if current == change.after:
                    atomic_write(change.path, change.before, change.after)
                elif current != change.before:
                    remaining.append(name)
            except (OSError, SetupError):
                remaining.append(name)
        result['changed_files'] = [str(changes[name].path) for name in remaining]
        result['reload_required'] = 'paseo' in attempted
        if remaining:
            raise SetupError('apply failed; restoration incomplete; retry with --rollback and the backup stamp') from None
        manifest['state'] = 'rolled_back'
        try:
            save_manifest(directory, manifest)
        except (OSError, SetupError):
            raise SetupError('apply failed; files restored, but the backup needs finalizing with --rollback') from None
        raise SetupError('apply failed; written configuration files were restored') from None


def load_manifest(directory, paths):
    check_private_directory(directory)
    source = snapshot(directory / 'manifest.json', private=True)
    manifest = json_object(source.data, 'backup manifest')
    files = manifest.get('files')
    if (manifest.get('version') != 1 or manifest.get('preset') not in (*PROVIDERS, 'mixed', 'check-models')
            or manifest.get('state') not in ('pending', 'applied', 'rolled_back')
            or not isinstance(files, dict) or not files or files.keys() - paths.keys()
            or (manifest['preset'] == 'check-models' and files.keys() != {'paseo'})
            or any(not isinstance(row, dict) or not isinstance(row.get('path'), str)
                   or 'before' not in row or not isinstance(row.get('after'), dict)
                   for row in files.values())):
        raise SetupError('invalid backup manifest')
    return manifest


def published_manifest(directory, paths):
    if snapshot(directory / 'manifest.json', private=True).data is None:
        return None
    return load_manifest(directory, paths)


def overlaps(manifest, paths, names):
    return any(name in names and row['path'] == str(paths[name])
               for name, row in manifest['files'].items())


def check_pending(root, paths, originals, result):
    for stamp in journal_stamps(root):
        manifest = published_manifest(root / stamp, paths)
        if manifest and manifest['state'] == 'pending' and overlaps(manifest, paths, originals):
            result['backup_stamp'] = stamp
            raise SetupError(f'backup {stamp} may be incomplete; use --rollback before applying again')


def rollback(root, paths, stamp, result):
    directory = root / stamp
    check_private_directory(directory)
    manifest = published_manifest(directory, paths)
    if manifest is None:
        raise SetupError('backup reservation was abandoned before journal publication')
    if manifest['state'] == 'rolled_back':
        result['reload_required'] = 'paseo' in manifest['files']
        fence_parent(directory / 'manifest.json')
        raise SetupError('backup has already been rolled back')
    files = manifest['files']
    if any(str(paths[name]) != row['path'] for name, row in files.items()):
        raise SetupError('backup does not match the current configuration paths')
    for newer_stamp in journal_stamps(root):
        if newer_stamp <= stamp:
            continue
        newer = published_manifest(root / newer_stamp, paths)
        if newer and newer['state'] != 'rolled_back' and overlaps(newer, paths, files):
            raise SetupError(f'newer backup {newer_stamp} covers these paths; roll it back first')
    affected = {}
    # A prior invocation may have restored the visible Paseo file without
    # syncing its parent. Disk state alone cannot establish what Paseo loaded.
    result['reload_required'] = 'paseo' in files
    for name, row in files.items():
        before = row['before']
        restore = ABSENT
        if before is not None:
            saved = snapshot(directory / f'{name}.before', private=True)
            mode = before.get('mode') if isinstance(before, dict) else None
            if type(mode) is not int or not 0 <= mode <= 0o777 or saved.data is None:
                raise SetupError('backup contents are missing or invalid')
            restore = Snapshot(saved.data, mode)
            if restore.fingerprint() != before:
                raise SetupError('backup contents failed verification')
        current = snapshot(paths[name])
        if current != restore and current.fingerprint() != row['after']:
            raise SetupError(f'rollback conflict: {name} has changes since setup')
        affected[name] = Change(paths[name], current, restore)

    result['preset'] = manifest['preset']
    result['reason'] = 'restore the verified state before setup'
    try:
        fence_parent(directory / 'manifest.json')
        for name, change in reversed(list(affected.items())):
            if snapshot(change.path) != change.before:
                raise SetupError(f'configuration changed during rollback: {name}')
            if change.before == change.after:
                fence_parent(change.path)
                continue
            atomic_write(change.path, change.after, change.before)
            result['changed_files'].append(str(change.path))
        manifest['state'] = 'rolled_back'
        save_manifest(directory, manifest)
    except (OSError, SetupError):
        raise SetupError('rollback was interrupted; retry with the same backup stamp') from None


def report(result, changes, as_json):
    if as_json:
        print(json.dumps(result, indent=2))
        return
    if not result['ok']:
        print('machine-setup: ' + result['error'])
    else:
        print(result['reason'])
    if result['action'] == 'dry-run':
        for name, change in changes.items():
            print(f'--- {change.path}')
            print(f'+++ {change.path} (proposed)')
            print('- [existing values redacted]' if change.before.data is not None else '- [file absent]')
            for key, value in result['proposed_values'][name].items():
                if key == 'daemon.agentProfiles':
                    for profile in value:
                        print(f'+ {key} {json.dumps(profile)}')
                else:
                    print(f'+ {key} = {json.dumps(value)}')
        for role, reason in result.get('model_choice_reasons', {}).items():
            print(f'Model choice {role}: {reason}')
        if result.get('unknown_profiles'):
            print('Unknown Paseo profiles preserved: ' + ', '.join(result['unknown_profiles']))
    else:
        for path in result['changed_files']:
            print(path)
    if result['ok'] and not result['changed_files']:
        print('No file changes.')
    if result['backup_stamp']:
        print('Backup stamp ' + result['backup_stamp'])
    if result['reload_required']:
        print('A running Paseo daemon needs a reload to activate the profile changes.')


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog='agent-kit machine-setup', description=__doc__, allow_abbrev=False,
        epilog=(DISCOVERY_LIMITS + ' Avoid other config writers during apply or rollback. '
                'An independent writer can still race the final check and atomic replacement.'),
    )
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument('--preset', choices=('auto', 'claude', 'codex', 'mixed'), default='auto')
    selection.add_argument('--providers', help='select available providers explicitly (claude,codex)')
    operation = parser.add_mutually_exclusive_group()
    operation.add_argument('--dry-run', action='store_true', help='preview managed changes (default)')
    operation.add_argument('--apply', action='store_true', help='write settings and create a private backup')
    operation.add_argument('--rollback', metavar='STAMP', help='restore a previous setup backup')
    parser.add_argument('--expect-plan', metavar='PLAN_ID', help='apply only the matching preview')
    parser.add_argument('--check-models', action='store_true', help='preview or apply same-family model upgrades')
    parser.add_argument('--approve-upgrade', action='append', default=[], metavar='PROVIDER:OLD:NEW',
                        help='approve a specific held candidate from the matching model preview')
    parser.add_argument('--scheduled-models', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--model-report', action='store_true', help='show the latest scheduled model check')
    parser.add_argument('--json', action='store_true', help='emit a machine-readable result')
    args = parser.parse_args(argv)
    action = 'rollback' if args.rollback is not None else 'apply' if args.apply else 'dry-run'
    result = {
        'ok': True, 'action': action, 'preset': None, 'reason': None, 'changed_files': [],
        'backup_stamp': None, 'reload_required': False, 'proposed_values': {},
    }
    paths, root = locations()
    if args.check_models or args.scheduled_models or args.model_report or args.approve_upgrade:
        from tools import model_freshness, model_schedule
        try:
            if args.model_report:
                if (args.check_models or args.scheduled_models or args.approve_upgrade or args.expect_plan
                        or args.apply or args.dry_run or args.rollback or args.providers or args.preset != 'auto'):
                    raise SetupError('--model-report must be used on its own')
                return model_schedule.latest(paths['paseo'].parent, root, args.json)
            if (not args.check_models or args.rollback or args.providers or args.preset != 'auto'
                    or (args.scheduled_models and (not args.apply or args.expect_plan))
                    or (args.approve_upgrade and not args.expect_plan)
                    or (args.expect_plan is not None and
                        (not args.apply or not re.fullmatch(r'[0-9a-f]{64}', args.expect_plan)))):
                raise SetupError('model checks use --check-models [--apply [--expect-plan PLAN_ID '
                                 '[--approve-upgrade PROVIDER:OLD:NEW]]]')
            if args.scheduled_models:
                return model_schedule.run(args, paths, root)
            result = model_freshness.run(args, paths, root)
            if args.json:
                print(json.dumps(result, indent=2))
            else:
                model_freshness.print_report(result)
            return 0 if result['ok'] else 2
        except (ValueError, OSError, RecursionError) as error:
            message = str(error) if isinstance(error, SetupError) else 'could not check models safely'
            if args.json:
                print(json.dumps({'ok': False, 'error': message}))
            else:
                print(message)
            return 2
    changes = {}
    try:
        if args.expect_plan is not None and (not args.apply or not re.fullmatch(r'[0-9a-f]{64}', args.expect_plan)):
            raise SetupError('--expect-plan requires --apply and a valid plan ID')
        if action == 'rollback':
            if not STAMP.fullmatch(args.rollback):
                raise SetupError('invalid backup stamp')
            if args.preset != 'auto' or args.providers is not None:
                raise SetupError('rollback uses the original backup preset')
            result['backup_stamp'] = args.rollback
            check_private_directory(root)
            with machine_lock(), transaction_lock(root):
                rollback(root, paths, args.rollback, result)
        else:
            result['discovery_limits'] = DISCOVERY_LIMITS
            requested_providers = args.providers.split(',') if args.providers is not None else None
            preset, reason, proposed, changes, originals, reasons, unknown_profiles = plan(
                paths, args.preset, requested_providers)
            identifier = plan_id(paths, root, args.preset, preset, proposed, originals)
            result.update(preset=preset, reason=reason, proposed_values=proposed, plan_id=identifier,
                          model_choice_reasons=reasons, unknown_profiles=unknown_profiles)
            if args.apply:
                check_pending(root, paths, originals, result)
            if args.expect_plan is not None and args.expect_plan != identifier:
                raise SetupError('approved plan no longer matches; run a new preview')
            if args.apply:
                with machine_lock():
                    check_pending(root, paths, originals, result)
                    if args.expect_plan is not None:
                        locked = plan(paths, args.preset, requested_providers)
                        locked_id = plan_id(paths, root, args.preset, locked[0], locked[2], locked[4])
                        if locked_id != identifier:
                            raise SetupError('approved plan no longer matches; run a new preview')
                    for name, old in originals.items():
                        if snapshot(paths[name]) != old:
                            raise SetupError(f'configuration changed during planning: {name}')
                    if changes:
                        with transaction_lock(root, fence_ancestry=True):
                            if args.expect_plan is not None and plan_id(
                                paths, root, args.preset, preset, proposed, originals,
                            ) != identifier:
                                raise SetupError('approved plan no longer matches; run a new preview')
                            for name, old in originals.items():
                                if snapshot(paths[name]) != old:
                                    raise SetupError(f'configuration changed during planning: {name}')
                            apply(root, changes, result)
            result['changed_files'] = [str(change.path) for change in changes.values()]
            result['reload_required'] = 'paseo' in changes
    except (ValueError, OSError, RecursionError) as error:
        # External command output and parser/OS exceptions can contain secrets.
        if isinstance(error, SetupError):
            message = str(error)
        elif isinstance(error, FileNotFoundError) and action == 'rollback':
            message = 'backup stamp not found'
        else:
            message = 'could not read or write machine configuration safely'
        result.update(ok=False, error=message)
        if result['reason'] is None:
            result['reason'] = message
    report(result, changes, args.json)
    return 0 if result['ok'] else 2
