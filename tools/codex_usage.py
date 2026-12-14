"""Read Codex usage records and quota observations from local session logs."""
import datetime as dt
import json
from pathlib import Path
import re


SESSION_SUFFIX = re.compile(r'([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})$', re.I)


def session_uuid(stem):
    match = SESSION_SUFFIX.search(stem)
    return match[1] if match else None


def as_object(value):
    return value if isinstance(value, dict) else {}


def token_counts(raw):
    keys = ('input_tokens', 'cached_input_tokens', 'cache_write_input_tokens', 'output_tokens')
    total, cached, writes, output = (raw.get(key, 0) for key in keys)
    if any(type(n) is not int or n < 0 for n in (total, cached, writes, output)):
        return None
    return max(0, total - cached), cached, writes, output


def weekly_quota(payload, timestamp):
    limits = as_object(payload.get('rate_limits'))
    if limits.get('limit_id') not in (None, 'codex'):
        return None
    for name in ('secondary', 'primary'):
        window = as_object(limits.get(name))
        percent = window.get('used_percent')
        if window.get('window_minutes') == 7 * 24 * 60 and type(percent) in (int, float) and 0 <= percent <= 100:
            return dict(percent=percent, timestamp=timestamp, resetsAt=window.get('resets_at'),
                        primaryOnly=name == 'primary' and not limits.get('secondary'))
    return None


def read_codex(root, start, end, day_for, epoch, missing):
    sessions = root / 'sessions'
    rows, seen, session_ids, disk_days = [], set(), set(), set()
    files_scanned = 0
    newest_quota = None
    for path in sorted(sessions.rglob('*.jsonl')) + sorted((root / 'archived_sessions').glob('*.jsonl')):
        try:
            if dt.datetime.fromtimestamp(path.stat().st_mtime).date() < start:
                continue
            with path.open(encoding='utf-8', errors='replace') as stream:
                files_scanned += 1
                suffix = session_uuid(path.stem)
                sid = suffix or path.stem
                if suffix:
                    session_ids.add(sid)
                relative = path.relative_to(root).parts
                if relative[0] == 'sessions' and len(relative) >= 5:
                    try:
                        disk_days.add(dt.date(*(int(part) for part in relative[1:4])))
                    except ValueError:
                        pass
                cwd, model, previous_usage = '', 'unknown', None
                replay_origins = set()
                for line in stream:
                    try:
                        event = as_object(json.loads(line))
                    except ValueError:
                        continue
                    payload = as_object(event.get('payload'))
                    kind = event.get('type')
                    timestamp = event.get('timestamp')
                    if kind == 'session_meta':
                        sid = str(payload.get('id') or sid)
                        cwd = payload.get('cwd') or cwd
                        session_ids.add(sid)
                    elif kind == 'turn_context':
                        model = payload.get('model') or model
                        cwd = payload.get('cwd') or cwd
                    day = day_for(timestamp)
                    if day is None or not start <= day <= end:
                        continue
                    disk_days.add(day)
                    if kind == 'token_usage_record':
                        usage = as_object(payload.get('usage') or payload.get('turn_token_usage'))
                        row_sid = str(payload.get('thread_id') or sid)
                        if row_sid != sid:
                            replay_origins.add(row_sid)
                        response = payload.get('response_id')
                        event_key = (row_sid, str(response)) if response else None
                    elif kind == 'event_msg' and payload.get('type') == 'token_count':
                        observation = weekly_quota(payload, timestamp)
                        when = epoch(timestamp)
                        if observation and when is not None and (newest_quota is None or when > newest_quota[0]):
                            newest_quota = when, observation
                        info = as_object(payload.get('info'))
                        usage = as_object(info.get('last_token_usage'))
                        totals = as_object(info.get('total_token_usage'))
                        row_sid = sid
                        serialized_total = json.dumps(totals, sort_keys=True) if totals else None
                        event_key = (row_sid, serialized_total) if serialized_total else None
                    else:
                        continue
                    counts = token_counts(usage)
                    if not counts or not any(counts):
                        continue
                    when = epoch(timestamp)
                    if (kind == 'event_msg' and previous_usage and counts == previous_usage[0]
                            and when is not None and previous_usage[1] is not None
                            and 0 <= when - previous_usage[1] <= 60):
                        previous_usage = None
                        continue
                    if kind == 'token_usage_record':
                        previous_usage = counts, when
                    identity = (kind, event_key or (row_sid, timestamp, counts))
                    if identity in seen:
                        continue
                    if kind == 'event_msg' and any(
                        (kind, (origin, serialized_total) if serialized_total else (origin, timestamp, counts)) in seen
                        for origin in replay_origins
                    ):
                        continue
                    seen.add(identity)
                    session_ids.add(row_sid)
                    rows.append(dict(provider='codex', sid=row_sid, source=str(path), cwd=cwd,
                                     model=payload.get('model') or model, day=day, ts=timestamp, tok=counts))
        except OSError:
            missing.append(str(path))
    return rows, dict(filesScanned=files_scanned, diskDays=disk_days, sessionIds=session_ids,
                      weeklyQuota=newest_quota[1] if newest_quota else None)
