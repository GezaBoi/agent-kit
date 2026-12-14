"""Read Codex usage records and quota observations from local session logs."""
import datetime as dt
import json
import re
from itertools import chain

from tools.usage_records import ReadDiagnostics, as_object, jsonl_rows, text, token_fields, transcript_streams


SESSION_SUFFIX = re.compile(r'([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})$', re.I)


def session_uuid(stem):
    match = SESSION_SUFFIX.search(stem)
    return match[1] if match else None


def token_counts(raw, diagnostics):
    keys = ('input_tokens', 'cached_input_tokens', 'cache_write_input_tokens', 'output_tokens')
    counts = token_fields(raw, keys, diagnostics)
    if counts is None:
        return None
    total, cached, writes, output = counts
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


def read_codex(root, start, end, day_for, epoch, missing, diagnostics=None):
    diagnostics = diagnostics if diagnostics is not None else ReadDiagnostics()
    rows, seen, session_ids, disk_days = [], set(), set(), set()
    files_scanned = 0
    newest_quota = None
    streams = chain(transcript_streams(root, 'sessions', missing=missing),
                    transcript_streams(root, 'archived_sessions', recursive=False, missing=missing))
    for path, stream in streams:
        try:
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
            for event in jsonl_rows(stream, diagnostics):
                payload = event.get('payload', {})
                if not isinstance(payload, dict):
                    diagnostics.malformed_rows += 1
                    continue
                kind = event.get('type')
                timestamp = event.get('timestamp')
                if kind == 'session_meta':
                    sid = text(payload.get('id'), sid)
                    cwd = text(payload.get('cwd'), cwd)
                    session_ids.add(sid)
                elif kind == 'turn_context':
                    model = text(payload.get('model'), model)
                    cwd = text(payload.get('cwd'), cwd)
                day = day_for(timestamp)
                if day is None or not start <= day <= end:
                    continue
                disk_days.add(day)
                if kind == 'token_usage_record':
                    usage = payload.get('usage')
                    if usage is None or usage == {}:
                        usage = payload.get('turn_token_usage')
                    row_sid = text(payload.get('thread_id'), sid)
                    if row_sid != sid:
                        replay_origins.add(row_sid)
                    response = text(payload.get('response_id'))
                    event_key = (row_sid, response) if response else None
                elif kind == 'event_msg' and payload.get('type') == 'token_count':
                    observation = weekly_quota(payload, timestamp)
                    when = epoch(timestamp)
                    if observation and when is not None and (newest_quota is None or when > newest_quota[0]):
                        newest_quota = when, observation
                    info = as_object(payload.get('info'))
                    usage = info.get('last_token_usage')
                    totals = info.get('total_token_usage')
                    if totals is not None and token_counts(totals, diagnostics) is None:
                        continue
                    row_sid = sid
                    serialized_total = json.dumps(totals, sort_keys=True) if totals else None
                    event_key = (row_sid, serialized_total) if serialized_total else None
                else:
                    continue
                if usage is None:
                    continue
                counts = token_counts(usage, diagnostics)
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
                                 model=text(payload.get('model'), model), day=day, ts=timestamp, tok=counts))
        except OSError:
            missing.append(str(path))
    return rows, dict(filesScanned=files_scanned, diskDays=disk_days, sessionIds=session_ids,
                      weeklyQuota=newest_quota[1] if newest_quota else None)
