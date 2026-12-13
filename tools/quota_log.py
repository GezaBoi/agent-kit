"""Append quota percentages to private, machine-local history."""
import argparse
import datetime as dt
import fcntl
import json
import os
from pathlib import Path
import stat

from tools.machine_setup import directory_fd


def state_directory():
    configured = Path(os.environ.get('XDG_STATE_HOME') or '.')
    root = configured if configured.is_absolute() else Path.home() / '.local/state'
    return root / 'agent-kit'


def history_path(home=None, state_dir=None):
    if state_dir is None:
        state_dir = state_directory() if home is None else home / '.local/state/agent-kit'
    return Path(state_dir).expanduser().absolute() / 'usage/quota.jsonl'


def read(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def collect(readings, timestamp=None):
    providers = readings.get('providers') if isinstance(readings, dict) else None
    if not isinstance(providers, dict):
        return []
    timestamp = timestamp or dt.datetime.now(dt.timezone.utc).isoformat()
    result = []
    for provider, data in providers.items():
        if not isinstance(data, dict):
            continue
        fetched_at, items = data.get('fetchedAt'), data.get('readings')
        if not isinstance(fetched_at, str) or not fetched_at or not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict) or item.get("kind") != "quota":
                continue
            percent = item.get('percent')
            if percent is not None and (type(percent) not in (int, float) or not 0 <= percent <= 100):
                continue
            window = item.get('window')
            window = window if isinstance(window, dict) else {}
            label = item.get('label') or window.get('label') or item.get('id')
            reset = window.get('resetsAt')
            result.append({"provider": provider, "fetchedAt": fetched_at, "logged_at": timestamp,
                           "window": label if isinstance(label, str) else None, "percent": percent,
                           "resetsAt": reset if isinstance(reset, str) or type(reset) is int else None})
    return result


def changed_rows(rows, last_fetched):
    return [row for row in rows if last_fetched.get(row["provider"]) != row["fetchedAt"]]


def record(source, target):
    rows = collect(read(source))
    if not rows:
        return 0
    with directory_fd(target.parent, create=True) as directory:
        flags = os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open(target.name, flags, 0o600, dir_fd=directory)
        with os.fdopen(fd, 'a+', encoding='utf-8') as stream:
            entry = os.fstat(stream.fileno())
            if (not stat.S_ISREG(entry.st_mode) or entry.st_nlink != 1
                    or entry.st_uid != os.getuid() or stat.S_IMODE(entry.st_mode) != 0o600):
                raise ValueError('Quota history must be a private regular file owned by the current user.')
            fcntl.flock(stream, fcntl.LOCK_EX)
            stream.seek(0)
            seen = {}
            for line in stream:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict) and isinstance(row.get('provider'), str):
                    seen[row['provider']] = row.get('fetchedAt')
            pending = changed_rows(rows, seen)
            if pending:
                stream.write(''.join(json.dumps(row, separators=(',', ':')) + '\n' for row in pending))
                stream.flush()
                os.fsync(stream.fileno())
            return len(pending)


def main(argv=None):
    parser = argparse.ArgumentParser(prog='agent-kit usage quota record', description=__doc__, allow_abbrev=False)
    parser.add_argument('--paseo-home', type=Path, default=Path(os.environ.get('PASEO_HOME') or Path.home() / '.paseo'))
    parser.add_argument('--state-dir', type=Path, default=state_directory())
    args = parser.parse_args(argv)
    count = record(args.paseo_home.expanduser() / 'usage-limits/last-readings.json',
                   history_path(state_dir=args.state_dir))
    if count:
        print(f'Appended {count} quota readings.')
