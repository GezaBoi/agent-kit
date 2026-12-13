"""Local enablement and read-only status for merge train."""
from __future__ import annotations

import argparse
import contextlib
from datetime import datetime
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import stat
import tempfile
import fcntl
import selectors
import time
import tomllib
import zipfile
import io

from tools.cli import ArgumentParser

DEFAULT_CRON = '17 */4 * * *'
WORKFLOW_PATH = Path('.github/workflows/merge-train.yml')
CONFIG_PATH = Path('agent-kit.toml')
MARKER = re.compile(r'# agent-kit:merge-train-sha256 ([0-9a-f]{64})\n')
COORDINATE = re.compile(r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9](?:[A-Za-z0-9._-]{0,99})\Z')
SHA = re.compile(r'[0-9a-f]{40}\Z')
CRON_ATOM = re.compile(r'[0-9*/,-]+\Z')
MAX_API_BYTES = 1_000_000
MAX_ZIP_BYTES = 8_000_000
MAX_STATUS_BYTES = 32_000
FRESHNESS_SECONDS = 7 * 24 * 60 * 60
MAX_TRUSTED_RUNS = 20


class GitHubRequestError(ValueError):
    """An authenticated, read-only GitHub request failed."""


def validate_coordinate(value: str) -> str:
    if not isinstance(value, str) or not COORDINATE.fullmatch(value):
        raise ValueError('kit repository must be a strict OWNER/REPO coordinate')
    return value


def validate_sha(value: str) -> str:
    if not isinstance(value, str) or not SHA.fullmatch(value):
        raise ValueError('kit SHA must be a 40-character lowercase published release SHA')
    return value


def validate_cron(value: str) -> str:
    fields = value.split() if isinstance(value, str) else []
    limits = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))
    if len(fields) != 5:
        raise ValueError('cron must contain five numeric, wildcard, range, list, or step fields')
    for field, (low, high) in zip(fields, limits):
        for item in field.split(','):
            base, slash, step = item.partition('/')
            if slash and (not step.isdigit() or int(step) < 1):
                raise ValueError('cron steps must be positive integers')
            if not CRON_ATOM.fullmatch(item) or (slash and '/' in step):
                raise ValueError('cron fields contain unsupported characters')
            if base == '*':
                continue
            bounds = base.split('-')
            if len(bounds) not in (1, 2) or not all(part.isdigit() for part in bounds):
                raise ValueError('cron fields must use numeric values, ranges, lists, wildcards, or steps')
            numbers = [int(part) for part in bounds]
            if any(number < low or number > high for number in numbers) or (len(numbers) == 2 and numbers[0] > numbers[1]):
                raise ValueError('cron field value is outside its allowed range')
    return ' '.join(fields)


def render_caller(template: str, repository: str, sha: str, cron: str = DEFAULT_CRON) -> str:
    repository, sha, cron = validate_coordinate(repository), validate_sha(sha), validate_cron(cron)
    replacements = {
        '__AGENT_KIT_WORKFLOW_REPOSITORY__': repository,
        '__AGENT_KIT_WORKFLOW_SHA__': sha,
        '__AGENT_KIT_WORKFLOW_CRON__': cron,
    }
    body = template
    for token, value in replacements.items():
        if body.count(token) != 1:
            raise ValueError(f'workflow template must contain {token} exactly once')
        body = body.replace(token, value)
    if re.search(r'__[A-Z0-9_]+__', body):
        raise ValueError('workflow template contains an unresolved placeholder')
    checksum = hashlib.sha256(body.encode('utf-8')).hexdigest()
    return f'# agent-kit:merge-train-sha256 {checksum}\n{body}'


def managed_body(text: str) -> str:
    match = MARKER.match(text)
    if not match:
        raise ValueError('caller workflow is not marked as managed; refusing to overwrite it')
    body = text[match.end():]
    if hashlib.sha256(body.encode('utf-8')).hexdigest() != match.group(1):
        raise ValueError('caller workflow changed since generation; reconcile it manually before continuing')
    if not re.match(r'(?m)^name:\s+\S', body) or not re.search(r'(?m)^jobs:\s*$', body):
        raise ValueError('managed caller workflow has an unexpected structure')
    return body


def check_regular_path(root: Path, relative: Path, *, allow_missing: bool) -> Path:
    path = root / relative
    current = root
    for part in relative.parts:
        current = current / part
        if os.path.lexists(current) and current.is_symlink():
            raise ValueError(f'refusing symlink at {current.relative_to(root)}')
    if os.path.lexists(path):
        if not path.is_file():
            raise ValueError(f'refusing non-regular path at {relative}')
    elif not allow_missing:
        raise ValueError(f'required file is missing: {relative}')
    return path


def read_safe_file(path: Path) -> bytes | None:
    if not os.path.lexists(path):
        return None
    if path.is_symlink() or not path.is_file():
        raise ValueError(f'refusing non-regular path at {path.name}')
    return path.read_bytes()


def replace_config_table(text: str, enabled: bool, *, validate: bool = True) -> str:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise ValueError(f'cannot parse agent-kit.toml: {error}') from error
    table = data.get('merge_train')
    if not isinstance(table, dict):
        raise ValueError('agent-kit.toml needs a [merge_train] table with branch_prefixes or authors, approvers, required_checks (which may be {}), digest-pinned test_image, and test_command before enabling')
    if 'enabled' in table and type(table['enabled']) is not bool:
        raise ValueError('[merge_train].enabled must be a boolean')
    start = re.search(r'(?m)^\[merge_train\]\s*(?:#.*)?$', text)
    if not start:
        raise ValueError('cannot safely locate [merge_train] table')
    end = re.search(r'(?m)^\[{1,2}[^\r\n]*\]\s*(?:#.*)?$', text[start.end():])
    finish = start.end() + end.start() if end else len(text)
    section = text[start.end():finish]
    assignment = re.compile(r'(?m)^([ \t]*enabled[ \t]*=[ \t]*)(?:true|false)([ \t]+#.*)?(\r?\n|$)')
    if assignment.search(section):
        section = assignment.sub(lambda match: f'{match.group(1)}{str(enabled).lower()}{match.group(2) or ""}{match.group(3)}', section, count=1)
    else:
        if section and not section.endswith('\n'):
            section += '\n'
        section += f'enabled = {str(enabled).lower()}\n'
    updated = text[:start.end()] + section + text[finish:]
    try:
        parsed = tomllib.loads(updated).get('merge_train')
    except tomllib.TOMLDecodeError as error:
        raise ValueError(f'updated agent-kit.toml is invalid: {error}') from error
    if not isinstance(parsed, dict):
        raise ValueError('updated agent-kit.toml has no [merge_train] table')
    if validate:
        from tools.merge_train_config import validate_merge_train
        config = validate_merge_train(parsed)
        # Keep config module authoritative for all config fields; this confirms the requested state too.
        if getattr(config, 'enabled', parsed.get('enabled')) is not enabled:
            raise ValueError('merge train config validator did not retain the enabled state')
    return updated


def atomic_replace(path: Path, content: str, expected: bytes | None) -> None:
    current = read_safe_file(path)
    if current != expected:
        raise ValueError(f'{path.name} changed concurrently; no further changes were made')
    fd, temporary = tempfile.mkstemp(prefix='.merge-train-', dir=path.parent)
    try:
        if path.exists():
            os.fchmod(fd, stat.S_IMODE(path.stat().st_mode))
        else:
            os.fchmod(fd, 0o644)
        with os.fdopen(fd, 'wb') as stream:
            stream.write(content.encode('utf-8'))
            stream.flush()
            os.fsync(stream.fileno())
        if read_safe_file(path) != expected:
            raise ValueError(f'{path.name} changed concurrently; no further changes were made')
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def enable(root: Path, repository: str, sha: str, cron: str = DEFAULT_CRON) -> None:
    root = root.resolve()
    validate_coordinate(repository); validate_sha(sha); validate_cron(cron)
    config_path = check_regular_path(root, CONFIG_PATH, allow_missing=False)
    workflow_path = check_regular_path(root, WORKFLOW_PATH, allow_missing=True)
    config_before = read_safe_file(config_path)
    if config_before is None:
        raise ValueError('agent-kit.toml is missing')
    config_text = config_before.decode('utf-8')
    # Validate settings before touching either path, then prepare a fail-closed transaction.
    config_enabled = replace_config_table(config_text, True)
    config_disabled = replace_config_table(config_text, False, validate=False)
    template = (Path(__file__).resolve().parents[1] / 'core/templates/merge-train.yml').read_text(encoding='utf-8')
    caller = render_caller(template, repository, sha, cron)
    workflow_before = read_safe_file(workflow_path)
    if workflow_before is not None:
        managed_body(workflow_before.decode('utf-8'))
    # Disable first. A crash or later failure leaves the feature closed.
    with repository_lock(root):
        if read_safe_file(config_path) != config_before:
            raise ValueError('agent-kit.toml changed concurrently; no changes were made')
        atomic_replace(config_path, config_disabled, config_before)
        try:
            current = read_safe_file(workflow_path)
            if current != workflow_before:
                raise ValueError('merge-train.yml changed concurrently; configuration remains disabled')
            workflow_path.parent.mkdir(parents=True, exist_ok=True)
            atomic_replace(workflow_path, caller, workflow_before)
            atomic_replace(config_path, config_enabled, config_disabled.encode('utf-8'))
        except Exception:
            # Best effort fail-closed repair. Never overwrite a concurrent user edit.
            try:
                now = read_safe_file(config_path)
                if now is None:
                    raise ValueError('agent-kit.toml was removed concurrently')
                if now == config_enabled.encode('utf-8'):
                    atomic_replace(config_path, config_disabled, now)
            except Exception:
                pass
            raise


def disable(root: Path) -> bool:
    root = root.resolve()
    config_path = check_regular_path(root, CONFIG_PATH, allow_missing=True)
    workflow_path = check_regular_path(root, WORKFLOW_PATH, allow_missing=True)
    config_before = read_safe_file(config_path)
    config_disabled = None
    if config_before is not None:
        try:
            config_data = tomllib.loads(config_before.decode('utf-8'))
        except (tomllib.TOMLDecodeError, UnicodeDecodeError) as error:
            raise ValueError(f'cannot parse agent-kit.toml: {error}') from error
        table = config_data.get('merge_train')
        if isinstance(table, dict):
            if 'enabled' in table and type(table['enabled']) is not bool:
                raise ValueError('[merge_train].enabled must be a boolean')
            if table.get('enabled', False):
                config_disabled = replace_config_table(config_before.decode('utf-8'), False, validate=False)
    workflow_before = read_safe_file(workflow_path)
    managed = False
    caller_retained = False
    if workflow_before is not None:
        try:
            managed_body(workflow_before.decode('utf-8'))
            managed = True
        except (UnicodeDecodeError, ValueError):
            caller_retained = True
    if config_disabled is None and workflow_before is None:
        return False
    with repository_lock(root):
        if read_safe_file(config_path) != config_before:
            raise ValueError('agent-kit.toml changed concurrently; no changes were made')
        workflow_current = read_safe_file(workflow_path)
        remove_caller = managed and workflow_current == workflow_before
        caller_retained = workflow_current is not None and not remove_caller
        if config_disabled is not None:
            atomic_replace(config_path, config_disabled, config_before)
        if remove_caller:
            workflow_current = read_safe_file(workflow_path)
            if workflow_current == workflow_before:
                workflow_path.unlink()
            else:
                caller_retained = workflow_current is not None
    return caller_retained


@contextlib.contextmanager
def repository_lock(root: Path):
    result = subprocess.run(['git', '-C', str(root), 'rev-parse', '--git-path', 'merge-train-cli.lock'],
                            capture_output=True, text=True, timeout=5)
    if result.returncode:
        raise ValueError('cannot locate Git metadata for safe merge-train locking')
    lock_path = Path(result.stdout.strip())
    if not lock_path.is_absolute():
        lock_path = root / lock_path
    if lock_path.is_symlink():
        raise ValueError('refusing symlinked Git metadata lock path')
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def parse_args(argv=None):
    parser = ArgumentParser(prog='agent-kit merge-train', description=__doc__)
    sub = parser.add_subparsers(dest='action', required=True)
    on = sub.add_parser('enable', help='enable from prepared [merge_train] settings')
    on.add_argument('--kit-repository', required=True, metavar='OWNER/REPO')
    on.add_argument('--kit-sha', required=True, metavar='SHA')
    on.add_argument('--cron', default=DEFAULT_CRON, metavar='EXPR')
    sub.add_parser('disable', help='disable merge train and remove its intact managed caller workflow')
    poll = sub.add_parser('poll', help='run an internal poll only when locally enabled')
    poll.set_defaults(internal=True)
    status = sub.add_parser('status', help='show the latest read-only merge train gate snapshot')
    status.add_argument('--offline', action='store_true', help='show local configuration only')
    status.add_argument('--json', action='store_true', help='emit machine-readable status')
    return parser, parser.parse_args(argv)


def main(argv=None):
    parser, args = parse_args(argv)
    try:
        root = repo_root(Path.cwd())
        if args.action == 'enable':
            enable(root, args.kit_repository, args.kit_sha, args.cron)
            print('Merge train enabled. Review agent-kit.toml and .github/workflows/merge-train.yml before committing.')
        elif args.action == 'disable':
            caller_retained = disable(root)
            if caller_retained:
                print('Merge train disabled; caller workflow retained because it is edited or unmanaged.')
            else:
                print('Merge train disabled.')
        elif args.action == 'poll':
            if not local_poll_enabled(root):
                print('Merge train polling skipped: local opt-in or managed caller workflow is absent.')
                return 0
            from tools.merge_train_routing import poll as routing_poll
            return routing_poll(root)
        else:
            return status(root, offline=args.offline, as_json=args.json)
    except (OSError, UnicodeError, ValueError, ImportError, subprocess.TimeoutExpired) as error:
        parser.error(str(error))
    return 0


def repo_root(path: Path) -> Path:
    result = subprocess.run(['git', '-C', str(path), 'rev-parse', '--show-toplevel'],
                            capture_output=True, text=True, timeout=5)
    if result.returncode:
        raise ValueError('run merge-train from inside a Git repository')
    return Path(result.stdout.strip()).resolve()


def caller_details(text: str | None) -> dict:
    if text is None:
        return {'repository': None, 'sha': None, 'cron': None}
    body = managed_body(text)
    uses = re.search(r'(?m)^\s+uses:\s*([A-Za-z0-9._-]+/[A-Za-z0-9._-]+/\.github/workflows/merge-train\.yml)@([0-9a-f]{40})\s*$', body)
    schedule = re.search(r'(?m)^\s+- cron:\s*["\']?([^"\'\n#]+)["\']?\s*(?:#.*)?$', body)
    if not uses or not schedule:
        raise ValueError('managed caller workflow does not contain a release pin and schedule')
    repo = uses.group(1).removesuffix('/.github/workflows/merge-train.yml')
    validate_coordinate(repo)
    cron = validate_cron(schedule.group(1).strip())
    return {'repository': repo, 'sha': uses.group(2), 'cron': cron}


def run_readonly(command: list[str], limit: int, timeout: int = 12) -> bytes:
    try:
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except OSError as error:
        raise GitHubRequestError('GitHub CLI request failed or timed out') from error
    selector = selectors.DefaultSelector()
    selector.register(process.stdout, selectors.EVENT_READ)
    result = bytearray()
    deadline = time.monotonic() + timeout
    try:
        while selector.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise GitHubRequestError('GitHub CLI request timed out')
            for key, _ in selector.select(remaining):
                chunk = os.read(key.fd, min(8192, limit + 1 - len(result)))
                if not chunk:
                    selector.unregister(key.fileobj)
                    continue
                result.extend(chunk)
                if len(result) > limit:
                    raise ValueError('GitHub response exceeded the size limit')
        returncode = process.wait(timeout=max(0.1, deadline - time.monotonic()))
    except subprocess.TimeoutExpired as error:
        process.kill()
        process.wait()
        raise GitHubRequestError('GitHub CLI request timed out') from error
    except Exception:
        process.kill()
        process.wait()
        raise
    finally:
        selector.close()
        if process.stdout:
            process.stdout.close()
    if returncode:
        raise GitHubRequestError('GitHub CLI request failed; check authentication and repository access')
    return bytes(result)


def api_json(endpoint: str) -> dict:
    raw = run_readonly(['gh', 'api', '--hostname', 'github.com', endpoint], MAX_API_BYTES)
    try:
        data = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError('GitHub returned invalid JSON') from error
    if not isinstance(data, dict):
        raise ValueError('GitHub returned an unexpected response')
    return data


def canonical_origin(root: Path) -> str:
    result = subprocess.run(['git', '-C', str(root), 'remote', 'get-url', 'origin'],
                            capture_output=True, text=True, timeout=5)
    if result.returncode:
        raise ValueError('repository has no trusted canonical origin')
    url = result.stdout.strip()
    match = re.fullmatch(r'(?:https://github\.com/|git@github\.com:)([A-Za-z0-9._-]+/[A-Za-z0-9._-]+?)(?:\.git)?', url)
    if not match:
        raise ValueError('origin is not a canonical github.com OWNER/REPO URL')
    return validate_coordinate(match.group(1))


def download_artifact(repository: str, artifact_id: int) -> bytes:
    endpoint = f'repos/{repository}/actions/artifacts/{artifact_id}/zip'
    return run_readonly(['gh', 'api', '--hostname', 'github.com', endpoint], MAX_ZIP_BYTES, timeout=20)


def parse_snapshot(archive: bytes) -> dict:
    try:
        with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
            files = [item for item in bundle.infolist() if item.filename == 'merge-train-status.json' and not item.is_dir()]
            if len(files) != 1 or files[0].file_size > MAX_STATUS_BYTES:
                raise ValueError('artifact must contain one bounded merge-train-status.json')
            snapshot = json.loads(bundle.read(files[0]))
    except (zipfile.BadZipFile, KeyError, RuntimeError, OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError('status artifact is invalid') from error
    if not isinstance(snapshot, dict):
        raise ValueError('status snapshot must be an object')
    expected_keys = {'schema_version', 'enabled', 'eligible_count', 'min_batch',
                     'max_wait_hours', 'oldest_wait_hours', 'reason', 'observed_at'}
    if set(snapshot) != expected_keys:
        raise ValueError('status snapshot has unexpected or missing keys')
    if type(snapshot.get('schema_version')) is not int or snapshot.get('schema_version') != 1 or type(snapshot.get('enabled')) is not bool:
        raise ValueError('status snapshot has an unsupported schema')
    reason = snapshot.get('reason')
    if reason not in ('disabled', 'empty', 'waiting', 'ready'):
        raise ValueError('status snapshot has an invalid gate reason')
    for key in ('eligible_count', 'min_batch', 'max_wait_hours'):
        if type(snapshot.get(key)) is not int or snapshot[key] < 0:
            raise ValueError(f'status snapshot has invalid {key}')
    oldest = snapshot.get('oldest_wait_hours')
    if oldest is not None and (isinstance(oldest, bool) or not isinstance(oldest, (int, float)) or not math.isfinite(oldest) or oldest < 0):
        raise ValueError('status snapshot has invalid oldest_wait_hours')
    observed = snapshot.get('observed_at')
    if not isinstance(observed, str) or not re.fullmatch(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z', observed):
        raise ValueError('status snapshot observed_at must be ISO-8601 UTC')
    return snapshot


def latest_trusted_snapshot(root: Path) -> dict:
    from tools.merge_train_reports import EVENTS, WORKFLOW_PATH as TRUSTED_WORKFLOW_PATH, trusted_run

    origin = canonical_origin(root)
    repo_data = api_json(f'repos/{origin}')
    source_name = repo_data.get('full_name')
    if not isinstance(source_name, str):
        raise ValueError('GitHub returned an invalid canonical repository name')
    repository = validate_coordinate(source_name)
    if repository.casefold() != origin.casefold():
        raise ValueError('GitHub repository identity does not match the configured origin')
    default_branch = repo_data.get('default_branch')
    if not isinstance(default_branch, str) or not re.fullmatch(r'[A-Za-z0-9._/-]{1,200}', default_branch):
        raise ValueError('GitHub returned an invalid default branch')
    workflow = api_json(f'repos/{repository}/actions/workflows/merge-train.yml')
    if (not isinstance(workflow.get('id'), int) or isinstance(workflow.get('id'), bool)
            or workflow.get('id') <= 0 or workflow.get('path') != TRUSTED_WORKFLOW_PATH):
        raise ValueError('merge-train workflow is absent or invalid on the canonical origin')
    workflow_id = workflow['id']
    trusted_runs = {}
    for event in sorted(EVENTS):
        runs = api_json(f'repos/{repository}/actions/workflows/{workflow_id}/runs?event={event}&status=completed&per_page=20')
        run_rows = runs.get('workflow_runs')
        if not isinstance(run_rows, list) or len(run_rows) > 20:
            raise ValueError('GitHub returned an invalid workflow run listing')
        for run in run_rows:
            if (not isinstance(run, dict) or run.get('event') != event
                    or not trusted_run(run, workflow_id=workflow_id, repository=repository,
                                       default_branch=default_branch, require_success=False)):
                continue
            run_id = run.get('id')
            created = run.get('created_at')
            if (type(run_id) is not int or run_id <= 0 or not isinstance(created, str)
                    or not re.fullmatch(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z', created)):
                continue
            try:
                created_epoch = datetime.fromisoformat(created.replace('Z', '+00:00')).timestamp()
            except ValueError:
                continue
            trusted_runs[run_id] = (created_epoch, run)
    ordered_runs = sorted(trusted_runs.values(), key=lambda item: item[0], reverse=True)[:MAX_TRUSTED_RUNS]
    if not ordered_runs:
        raise ValueError('no prior trusted completed default-branch run')
    newest_created = ordered_runs[0][1]['created_at']
    newer_without_snapshot = False
    for _, selected in ordered_runs:
        run_id = selected['id']
        expected_url = f'https://github.com/{repository}/actions/runs/{run_id}'
        if not isinstance(selected.get('html_url'), str) or selected['html_url'].casefold() != expected_url.casefold():
            newer_without_snapshot = True
            continue
        try:
            artifacts = api_json(f'repos/{repository}/actions/runs/{run_id}/artifacts?name=merge-train-status&per_page=100')
        except GitHubRequestError:
            newer_without_snapshot = True
            continue
        rows = artifacts.get('artifacts')
        if not isinstance(rows, list) or len(rows) > 100:
            raise ValueError('GitHub returned an invalid artifact listing')
        matching = []
        for item in rows:
            if (not isinstance(item, dict) or type(item.get('id')) is not int or item['id'] <= 0
                    or not isinstance(item.get('name'), str) or type(item.get('expired')) is not bool
                    or item['id'] > 9_223_372_036_854_775_807
                    or type(item.get('size_in_bytes')) is not int or item['size_in_bytes'] < 0
                    or item['size_in_bytes'] > 9_223_372_036_854_775_807):
                raise ValueError('GitHub returned a malformed artifact listing entry')
            if (item['name'] == 'merge-train-status' and not item['expired']
                    and 0 < item['size_in_bytes'] <= MAX_ZIP_BYTES):
                matching.append(item)
        if len(matching) != 1:
            newer_without_snapshot = True
            continue
        try:
            snapshot = parse_snapshot(download_artifact(repository, matching[0]['id']))
            observed_epoch = datetime.fromisoformat(snapshot['observed_at'].replace('Z', '+00:00')).timestamp()
        except (ValueError, GitHubRequestError):
            newer_without_snapshot = True
            continue
        age = time.time() - observed_epoch
        snapshot['freshness_seconds'] = max(0, int(age))
        snapshot['fresh'] = 0 <= age <= FRESHNESS_SECONDS
        snapshot['trusted_run_id'] = run_id
        snapshot['trusted_run_created_at'] = selected['created_at']
        snapshot['newest_trusted_run_created_at'] = newest_created
        snapshot['newer_trusted_run_without_snapshot'] = newer_without_snapshot
        snapshot['repository'] = repository
        snapshot['default_branch'] = default_branch
        snapshot['actions_url'] = selected['html_url']
        return snapshot
    raise ValueError('no usable merge-train-status artifact on the newest trusted runs')


def status(root: Path, offline=False, as_json=False):
    config_path = check_regular_path(root, CONFIG_PATH, allow_missing=True)
    workflow_path = check_regular_path(root, WORKFLOW_PATH, allow_missing=True)
    if config_path.exists():
        try:
            parsed_config = tomllib.loads(config_path.read_text(encoding='utf-8'))
        except (tomllib.TOMLDecodeError, UnicodeDecodeError) as error:
            raise ValueError(f'cannot parse agent-kit.toml: {error}') from error
    else:
        parsed_config = {}
    table = parsed_config.get('merge_train')
    if not isinstance(table, dict):
        table = None
    enabled_value = table.get('enabled', False) if table is not None else False
    enabled = enabled_value is True
    details = {'repository': None, 'sha': None, 'cron': None}
    caller_problem = None
    caller_present = workflow_path.exists()
    if caller_present:
        try:
            details = caller_details(workflow_path.read_text(encoding='utf-8'))
        except (OSError, UnicodeError, ValueError) as error:
            caller_problem = str(error)
    config_problem = None
    if enabled:
        try:
            from tools.merge_train_config import validate_merge_train
            validate_merge_train(table)
        except (ImportError, ValueError) as error:
            config_problem = str(error)
    elif type(enabled_value) is not bool:
        config_problem = 'merge_train.enabled must be a boolean'
    if not enabled and config_problem is None:
        availability = 'disabled'
    elif config_problem:
        availability = 'invalid-settings'
    elif not caller_present:
        availability = 'caller-missing'
    elif caller_problem or details['sha'] is None:
        availability = 'caller-inconsistent'
    else:
        availability = 'configured-unverified'
    local = {'config_source': 'local-unverified', 'trusted': False, 'availability': availability,
             'enabled': enabled, 'caller_release_repository': details['repository'],
             'caller_release_sha': details['sha'], 'configured_schedule': details['cron'],
             'problem': config_problem or caller_problem}
    result = {'local': local, 'snapshot': None,
              'gate': 'no prior trusted run' if enabled else 'disabled',
              'snapshot_freshness': 'unavailable'}
    if enabled and not offline:
        try:
            snapshot = latest_trusted_snapshot(root)
            result['snapshot'] = snapshot
            if snapshot['fresh']:
                result['snapshot_freshness'] = 'fresh'
            else:
                result['snapshot_freshness'] = 'stale'
            if snapshot['fresh']:
                reason = snapshot['reason']
                if reason == 'ready':
                    result['gate'] = f"gate opened; {snapshot['eligible_count']} eligible (minimum {snapshot['min_batch']}), oldest wait {snapshot['oldest_wait_hours']}h"
                elif reason == 'waiting':
                    result['gate'] = f"{snapshot['eligible_count']} of {snapshot['min_batch']} eligible, oldest {snapshot['oldest_wait_hours']}h of {snapshot['max_wait_hours']}h"
                else:
                    result['gate'] = reason
            else:
                result['gate'] = 'snapshot stale; no current trusted gate state'
        except ValueError as error:
            result['gate'] = str(error)
    if as_json:
        print(json.dumps(result, sort_keys=True))
    else:
        print(f"Local configuration ({local['config_source']}): enabled={local['enabled']}; caller release {local['caller_release_repository'] or 'unset'}@{local['caller_release_sha'] or 'unset'}; schedule {local['configured_schedule'] or 'unset'}")
        print(f"Gate snapshot ({result['snapshot_freshness']}): {result['gate']}")
        if result['snapshot']:
            print(f"Observed at {result['snapshot']['observed_at']} from trusted run {result['snapshot']['actions_url']}")
            if result['snapshot']['newer_trusted_run_without_snapshot']:
                print('A newer trusted run had no usable status artifact; showing the newest usable snapshot.')
    return 0


def local_poll_enabled(root: Path) -> bool:
    try:
        config_path = check_regular_path(root, CONFIG_PATH, allow_missing=True)
        workflow_path = check_regular_path(root, WORKFLOW_PATH, allow_missing=True)
        if not config_path.exists() or not workflow_path.exists():
            return False
        data = tomllib.loads(config_path.read_text(encoding='utf-8'))
        table = data.get('merge_train')
        if not isinstance(table, dict) or table.get('enabled') is not True:
            return False
        from tools.merge_train_config import validate_merge_train
        validate_merge_train(table)
        caller_details(workflow_path.read_text(encoding='utf-8'))
        return True
    except (OSError, UnicodeError, tomllib.TOMLDecodeError, ValueError):
        return False


if __name__ == '__main__':
    raise SystemExit(main())
