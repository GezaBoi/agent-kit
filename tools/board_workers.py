"""Resolve the agent doing the work from the board and local Paseo evidence."""
from contextlib import suppress
from pathlib import Path

from .agent_liveness import LIVE_STATUSES, read_agent_activity


ORCHESTRATOR_ROLES = frozenset(('orchestrator', 'project orchestrator', 'main orchestrator',
                               'project-orchestrator', 'main-orchestrator'))


def candidate(item):
    claim = item.get('claim')
    identity = (claim.get('by_identity') if claim else item.get('owner_identity')) or {}
    if identity.get('kind') == 'agent':
        return identity.get('id'), identity.get('host'), True
    if identity.get('kind') not in ('legacy', None):
        return None, None, False
    return (claim.get('by') if claim else item.get('owner')), None, False


def read(items):
    # Keep assigned owners in this scan for the existing ownership diagnostics.
    identifiers = {identifier for item in items if isinstance(item, dict)
                   for identifier in (item.get('owner'), candidate(item)[0])
                   if isinstance(identifier, str) and identifier}
    return read_agent_activity(identifiers, include_missing=True)


def project(item, activity, repository_key, repository_matches):
    if item.get('status') == 'done':
        return None
    identifier, host, typed = candidate(item)
    if not identifier:
        return None
    record = activity.get(identifier) or {}
    if not item.get('claim') and any(
        isinstance(role, str) and role.casefold() in ORCHESTRATOR_ROLES
        for role in (item.get('role'), record.get('role'))
    ):
        return None
    if host and record.get('host') != host:
        from .board_store import board_directory, origin_host
        local = None
        with suppress(OSError, ValueError):
            local = origin_host(board_directory(), create=False)
        if host != local:
            record = {}
    if cwd := record.get('cwd'):
        if not Path(cwd).is_absolute() or not repository_matches(Path(cwd), repository_key):
            record = {}
    if not typed and (not record or record.get('missing')):
        return None
    raw_status = record.get('status')
    status = ('inactive' if record.get('archived') else raw_status if raw_status in LIVE_STATUSES
              else 'inactive' if raw_status in ('idle', 'closed', 'stopped', 'error') else 'unknown')
    agent = {'kind': 'agent', 'id': identifier}
    if host:
        agent['host'] = host
    if title := record.get('title'):
        agent['name'] = title
    worker = {'agent': agent, 'status': status}
    if last_activity := record.get('last_activity_at'):
        worker['last_activity_at'] = last_activity.isoformat()
    return worker
