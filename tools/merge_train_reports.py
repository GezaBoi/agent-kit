"""Verify report artifacts against trusted GitHub Actions run metadata."""
from __future__ import annotations

from collections.abc import Callable
import json
import re
import zipfile
from io import BytesIO


WORKFLOW_PATH = '.github/workflows/merge-train.yml'
REPORT_FILENAME = 'merge-train-culprit.json'
MAX_ARCHIVE_BYTES = 1_000_000
MAX_REPORT_BYTES = 16_384
EVENTS = frozenset({
    'pull_request_target', 'schedule', 'workflow_dispatch', 'workflow_run',
})
REPOSITORY_RE = re.compile(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z')
SHA_RE = re.compile(r'[0-9a-f]{40}\Z')
ALLOWED_REASONS = frozenset({'test-failure', 'merge-conflict'})
__all__ = ['EVENTS', 'WORKFLOW_PATH', 'attest_report', 'trusted_run']


def _positive_int(value):
    return (isinstance(value, int) and not isinstance(value, bool)
            and 0 < value <= 9_223_372_036_854_775_807)


def _safe_repository(value):
    if not isinstance(value, str) or REPOSITORY_RE.fullmatch(value) is None:
        return False
    owner, name = value.split('/')
    return owner not in ('.', '..') and name not in ('.', '..')


def _record(value):
    return isinstance(value, dict)


def _unique_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError('duplicate JSON key')
        value[key] = item
    return value


def _valid_payload(raw, *, repository, number, head, reason, run_id, run_attempt):
    try:
        value = json.loads(raw.decode('utf-8'), object_pairs_hook=_unique_object)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return False
    if not _record(value) or set(value) != {
        'schema_version', 'repository', 'number', 'head', 'reason', 'run_id', 'run_attempt'
    }:
        return False
    return (
        type(value['schema_version']) is int and value['schema_version'] == 1
        and isinstance(value['repository'], str) and value['repository'] == repository
        and _positive_int(value['number']) and value['number'] == number
        and isinstance(value['head'], str) and SHA_RE.fullmatch(value['head']) is not None
        and value['head'] == head
        and isinstance(value['reason'], str) and value['reason'] in ALLOWED_REASONS
        and value['reason'] == reason
        and _positive_int(value['run_id']) and value['run_id'] == run_id
        and _positive_int(value['run_attempt']) and value['run_attempt'] == run_attempt
    )


def trusted_run(run, *, workflow_id, repository, default_branch,
                require_success=True) -> bool:
    """Check shared workflow, repository, event, and branch provenance."""
    if (not _record(run) or not _positive_int(workflow_id)
            or not _safe_repository(repository)
            or not isinstance(default_branch, str) or not default_branch
            or len(default_branch) > 1024 or type(require_success) is not bool):
        return False
    event = run.get('event')
    path = run.get('path')
    allowed_paths = {
        WORKFLOW_PATH,
        f'{WORKFLOW_PATH}@{default_branch}',
        f'{WORKFLOW_PATH}@refs/heads/{default_branch}',
    }
    if (not _positive_int(run.get('workflow_id')) or run['workflow_id'] != workflow_id
            or not isinstance(path, str) or path not in allowed_paths
            or not _record(run.get('repository'))
            or run['repository'].get('full_name') != repository
            or run.get('status') != 'completed'
            or not isinstance(event, str) or event not in EVENTS):
        return False
    if require_success and run.get('conclusion') != 'success':
        return False
    # pull_request_target loads the workflow from the default branch, while
    # REST head_branch can still report the PR source branch.
    return event == 'pull_request_target' or run.get('head_branch') == default_branch


def _archive_matches(data, *, repository, number, head, reason, run_id, run_attempt):
    if not isinstance(data, bytes) or len(data) > MAX_ARCHIVE_BYTES:
        return False
    try:
        with zipfile.ZipFile(BytesIO(data)) as archive:
            members = archive.infolist()
            if len(members) != 1:
                return False
            member = members[0]
            if (member.filename != REPORT_FILENAME or member.is_dir()
                    or member.flag_bits & 0x1 or member.file_size > MAX_REPORT_BYTES
                    or member.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)):
                return False
            with archive.open(member) as report:
                raw = report.read(MAX_REPORT_BYTES + 1)
            if len(raw) > MAX_REPORT_BYTES or len(raw) != member.file_size:
                return False
    except (EOFError, OSError, RuntimeError, ValueError, NotImplementedError,
            zipfile.BadZipFile, zipfile.LargeZipFile):
        return False
    return _valid_payload(raw, repository=repository, number=number, head=head,
                          reason=reason, run_id=run_id, run_attempt=run_attempt)


def attest_report(*, repository: str, default_branch: str, number: int, head: str,
                  reason: str, run_id: int, run_attempt: int,
                  read_json: Callable[[str], object],
                  read_bytes: Callable[[str], bytes]) -> bool:
    """Return whether the exact report is attested by this trusted run attempt.

    The workflow resource is fetched by its fixed filename and supplies the trusted
    numeric ID. Artifact paths contain only validated repository and numeric IDs.
    GitHub documents that pull_request_target runs use the base branch for
    ``github.ref`` while ``github.head_ref`` identifies the PR source branch; the
    REST ``head_branch`` therefore may name that PR source. The registered workflow
    ID/path bind these runs to the repository's trusted default-branch workflow.
    GitHub documents both that the workflow file must exist on the default branch
    and that the event's SHA is the default branch's last commit. We therefore do
    not compare that event SHA with the candidate head embedded in the report.
    See https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows
    and https://docs.github.com/en/actions/reference/workflows-and-actions/contexts.
    """
    if (not _safe_repository(repository)
            or not isinstance(default_branch, str) or not default_branch
            or len(default_branch) > 1024
            or not _positive_int(number) or not isinstance(head, str)
            or SHA_RE.fullmatch(head) is None or not isinstance(reason, str)
            or reason not in ALLOWED_REASONS or not _positive_int(run_id)
            or not _positive_int(run_attempt)):
        return False

    workflow = read_json(f'repos/{repository}/actions/workflows/merge-train.yml')
    if not _record(workflow):
        return False
    workflow_id = workflow.get('id')
    if (not _positive_int(workflow_id) or workflow.get('path') != WORKFLOW_PATH):
        return False

    run = read_json(f'repos/{repository}/actions/runs/{run_id}/attempts/{run_attempt}')
    if (not _record(run) or not _positive_int(run.get('id')) or run['id'] != run_id
            or not _positive_int(run.get('run_attempt'))
            or run['run_attempt'] != run_attempt
            or not trusted_run(run, workflow_id=workflow_id, repository=repository,
                               default_branch=default_branch)):
        return False

    expected_name = f'merge-train-culprit-{run_attempt}'
    artifacts_response = read_json(
        f'repos/{repository}/actions/runs/{run_id}/artifacts?name={expected_name}')
    if not _record(artifacts_response) or not isinstance(artifacts_response.get('artifacts'), list):
        return False
    matches = [item for item in artifacts_response['artifacts']
               if _record(item) and item.get('name') == expected_name]
    if len(matches) != 1:
        return False
    artifact = matches[0]
    artifact_id = artifact.get('id')
    size = artifact.get('size_in_bytes')
    if (not _positive_int(artifact_id) or artifact.get('expired') is not False
            or not _positive_int(size) or size > MAX_ARCHIVE_BYTES):
        return False
    archive = read_bytes(f'repos/{repository}/actions/artifacts/{artifact_id}/zip')
    return _archive_matches(archive, repository=repository, number=number, head=head,
                            reason=reason, run_id=run_id, run_attempt=run_attempt)
