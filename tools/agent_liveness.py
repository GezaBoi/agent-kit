"""Last-known agent activity from local persisted records."""
from datetime import datetime
import json
import os
from pathlib import Path
import stat


LIVE_STATUSES = frozenset(('initializing', 'running'))
RECORD_LIMIT = 1024 * 1024


def activity_time(value):
    if isinstance(value, str):
        try:
            stamp = datetime.fromisoformat(value)
            if stamp.utcoffset() is not None:
                return stamp
        except ValueError:
            pass
    return None


def read_record(path, identifier):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > RECORD_LIMIT:
                return None
            raw = stream.read(RECORD_LIMIT + 1)
        if len(raw) > RECORD_LIMIT:
            return None
        row = json.loads(raw)
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(row, dict) or row.get('id', identifier) != identifier:
        return None
    if any(row.get(key) is not None and not isinstance(row[key], str) for key in ('status', 'lastStatus')):
        return None
    return {
        'status': row.get('status') or row.get('lastStatus'),
        'archived': any(row.get(key) for key in ('archived', 'archivedAt', 'archived_at')),
        'last_activity_at': (activity_time(row.get('lastActivityAt')) or activity_time(row.get('updatedAt'))
                             or activity_time(row.get('createdAt'))),
    }


def read_agent_activity(identifiers):
    """Resolve exact IDs once across providers. Ambiguous and unreadable IDs are omitted."""
    identifiers = {identifier for identifier in identifiers if isinstance(identifier, str) and identifier}
    if not identifiers:
        return {}
    directory = Path(os.environ.get('PASEO_HOME') or Path.home()/'.paseo').expanduser()/'agents'
    seen = set()
    result = {}
    for path in directory.rglob('*.json'):
        identifier = path.stem
        if identifier not in identifiers:
            continue
        if identifier in seen:
            result.pop(identifier, None)
            continue
        seen.add(identifier)
        row = read_record(path, identifier)
        if row is not None:
            result[identifier] = row
    return result
