"""Decode Codex rollouts for the usage report and context audit."""
import datetime as dt
import json
import math
import re
from bisect import bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from itertools import chain
from pathlib import Path

from tools.usage_records import ReadDiagnostics, as_object, jsonl_rows, text, token_fields, transcript_streams


SESSION_SUFFIX = re.compile(r'([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})$', re.I)
TOKEN_KEYS = ('input_tokens', 'cached_input_tokens', 'cache_write_input_tokens', 'output_tokens')
ZERO = (0,) * len(TOKEN_KEYS)


def session_uuid(stem):
    match = SESSION_SUFFIX.search(stem)
    return match[1] if match else None


def partition(counts):
    total, cached, writes, output = counts
    uncached = total - cached - writes
    return (uncached, cached, writes, output) if uncached >= 0 else None


def counters(raw, diagnostics, *, snapshot=False):
    if raw is None:
        return None
    counts = token_fields(raw, TOKEN_KEYS, diagnostics)
    if counts is None:
        return None
    if not snapshot and partition(counts) is None:
        diagnostics.invalid_counters += 1
        return None
    if snapshot:
        if TOKEN_KEYS[0] in raw and partition(counts) is None:
            diagnostics.invalid_counters += 1
            return None
        return tuple(count if key in raw else None for key, count in zip(TOKEN_KEYS, counts))
    return counts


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


def timestamp_order(value):
    try:
        if type(value) in (int, float):
            return value / 1000 if value > 10**11 else value
        return dt.datetime.fromisoformat(str(value).replace('Z', '+00:00')).timestamp()
    except (ValueError, TypeError, OSError, OverflowError):
        return None


@dataclass(eq=False)
class UsageEvent:
    path: Path
    sid: str
    order: tuple
    timestamp: object
    day: dt.date | None
    cwd: str
    turn: str | None
    segment: tuple
    response: str | None
    model: str
    explicit_model: str | None
    native: bool
    last: tuple | None
    total: tuple | None
    copy_key: tuple | None
    thread_total: tuple | None
    epoch: int = 0

    @property
    def response_key(self):
        return (self.sid, self.response) if self.response else None


@dataclass(eq=False)
class Call:
    event: UsageEvent
    tokens: tuple
    members: list = field(default_factory=list)
    snapshot_key: tuple | None = None

    @property
    def model(self):
        ordered = [self.event, *self.members]
        return next((e.explicit_model for e in ordered if e.explicit_model), self.event.model)


@dataclass
class Rollout:
    path: Path
    sid: str
    cwd: str = ''
    initial_cwd: str = ''
    forked_from: str | None = None
    usage: list = field(default_factory=list)
    compactions: list = field(default_factory=list)
    tools: list = field(default_factory=list)


@dataclass
class Decoded:
    calls: list = field(default_factory=list)
    tools: list = field(default_factory=list)
    compactions: Counter = field(default_factory=Counter)
    session_ids: set = field(default_factory=set)
    disk_days: set = field(default_factory=set)
    quota: tuple | None = None
    files_scanned: int = 0


def tool_arguments(payload):
    raw = payload.get('arguments', payload.get('input'))
    if payload.get('type') == 'custom_tool_call':
        return {'command': text(raw, '')}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (ValueError, RecursionError):
            return {}
    return as_object(raw)


def _read_rollout(path, stream, diagnostics, day_for, in_window, decoded, safe_tool):
    suffix = session_uuid(path.stem)
    rollout = Rollout(path, suffix or path.stem)
    if suffix:
        decoded.session_ids.add(suffix)
    model, turn, turn_number = 'unknown', None, 0
    when = float('-inf')
    copies = Counter()
    for index, event in enumerate(jsonl_rows(stream, diagnostics)):
        payload = event.get('payload', {})
        if not isinstance(payload, dict):
            diagnostics.malformed_rows += 1
            continue
        kind, subtype = event.get('type'), payload.get('type')
        timestamp = event.get('timestamp')
        current_time = timestamp_order(timestamp)
        if current_time is not None:
            when = max(when, current_time)
        order = (when, str(path), index)
        day = day_for(timestamp)
        if in_window(day):
            decoded.disk_days.add(day)
        if kind == 'session_meta':
            rollout.sid = text(payload.get('id'), rollout.sid)
            rollout.cwd = text(payload.get('cwd'), rollout.cwd)
            rollout.initial_cwd = rollout.cwd
            rollout.forked_from = text(payload.get('forked_from_id'), rollout.forked_from)
            decoded.session_ids.add(rollout.sid)
        elif kind == 'turn_context':
            model = text(payload.get('model'), model)
            rollout.cwd = text(payload.get('cwd'), rollout.cwd)
            turn_number += 1
            turn = text(payload.get('turn_id'))
        elif kind == 'compacted' or (kind == 'response_item' and subtype == 'compaction'):
            rollout.compactions.append((order, day))

        sid = text(payload.get('thread_id'), rollout.sid)
        response = text(payload.get('response_id'))
        turn_id = text(payload.get('turn_id'), turn)
        segment = path, turn_number
        native = kind == 'token_usage_record'
        if native or (kind == 'event_msg' and subtype == 'token_count'):
            if not native and in_window(day) and current_time is not None:
                quota = weekly_quota(payload, timestamp)
                if quota and (decoded.quota is None or current_time > decoded.quota[0]):
                    decoded.quota = current_time, quota
            info = as_object(payload.get('info'))
            raw_total = info.get('total_token_usage') if not native else None
            if raw_total == {}:
                raw_total = None
            total = counters(raw_total, diagnostics, snapshot=True)
            if raw_total is not None and total is None:
                continue
            usage = payload.get('usage')
            if usage is None or usage == {}:
                usage = payload.get('turn_token_usage')
            if usage is None or usage == {}:
                usage = info.get('last_token_usage')
            last = counters(usage, diagnostics)
            if total is None and not (last and any(last)):
                continue
            # Exact copies can be joined across files. The occurrence distinguishes
            # a later reset to the same snapshot at the same timestamp.
            copy_key = None
            if not native and total is not None and current_time is not None:
                signature = current_time, response, turn_id, total, last
                copies[signature] += 1
                copy_key = (*signature, copies[signature])
            rollout.usage.append(UsageEvent(
                path, sid, order, timestamp, day, rollout.cwd, turn_id, segment, response, model,
                text(payload.get('model')), native, last, total, copy_key,
                counters(payload.get('thread_token_usage'), diagnostics) if native else None,
            ))
        elif safe_tool and kind == 'response_item':
            call_id = text(payload.get('call_id'))
            if not call_id:
                continue
            if subtype in ('custom_tool_call', 'function_call'):
                args = tool_arguments(payload)
                command = text(args.get('cmd'), text(args.get('command'), ''))
                workdir = text(args.get('workdir')) or text(args.get('cwd'))
                tool = safe_tool(payload.get('name'), command, '', args.get('file_path') or args.get('path'),
                                 cwd=rollout.cwd, workdir=workdir)
                rollout.tools.append((sid, call_id, (response, turn_id, segment, order, tool), None))
            elif subtype in ('custom_tool_call_output', 'function_call_output'):
                output = safe_tool('', '', payload.get('output', payload.get('content', '')))
                rollout.tools.append((sid, call_id, None, (day, order, output)))
    return rollout


def _advance(current, previous, last, compacted):
    """Return the usable increment, coverage-gap flag, and reset flag."""
    baseline = previous or ZERO
    differences = tuple(None if new is None else new - (old or 0)
                        for new, old in zip(current, baseline))
    observed = [value for value in differences if value is not None]
    reset = False
    if not observed:
        return last, True, reset
    if min(observed) < 0:
        reset = max(observed) <= 0 or bool(compacted and last and all(
            new is None or new == recent for new, recent in zip(current, last)))
        if not reset:
            return last, True, reset
        differences = current
        baseline = ZERO
    elif max(observed) == 0:
        return ZERO, False, reset

    if last and all(delta is None or delta == recent for delta, recent in zip(differences, last)):
        return last, False, reset
    if any(new is None and old for new, old in zip(current, baseline)):
        return last, True, reset
    delta = tuple(value or 0 for value in differences)
    if partition(delta) is None:
        return last, True, reset
    if last and previous is None:
        # A leading total larger than its last response may include earlier
        # history absent from the log. The last response is safely dateable.
        return last, True, reset
    return delta, bool(last), reset


def _account(events, compactions, in_window, diagnostics):
    native = {}
    for event in events:
        if event.native and event.response_key and event.last and any(event.last):
            native.setdefault(event.response_key, event)

    previous, previous_epoch = None, 0
    pending, consumed, calls = [], set(), []
    claimed = {}
    copies = {}
    marks = iter(compactions)
    mark = next(marks, None)
    epoch = 0
    for event in events:
        while mark is not None and mark < event.order:
            epoch += 1
            mark = next(marks, None)
        event.epoch = epoch
        if event.copy_key and event.copy_key in copies:
            original = copies[event.copy_key]
            if original:
                original.members.append(event)
            continue

        counts, gap, reset = event.last, False, False
        if event.total is not None:
            counts, gap, reset = _advance(event.total, previous, event.last, epoch != previous_epoch)
            if previous is None or reset:
                previous = ZERO
            # A partial snapshot can carry forward known counters. Add an
            # omitted component only when the last response validates it.
            increment = counts if counts and not gap else ZERO
            previous = tuple(new if new is not None else old if not delta else (old or 0) + delta
                             for new, old, delta in zip(event.total, previous, increment))
            if reset or gap or (counts and any(counts)):
                previous_epoch = epoch

        matching_native = native.get(event.response_key) if not event.native else None
        if matching_native and (counts is None or any(counts) or event.total is None):
            if (gap or (counts and counts != matching_native.last)) and in_window(event.day):
                diagnostics.incomplete_codex += 1
            consumed.add(matching_native)
            if reset or gap:
                pending.clear()
            claimed.setdefault(matching_native, []).append(event)
            continue
        if gap and in_window(event.day):
            diagnostics.incomplete_codex += 1

        if not counts or not any(counts):
            if reset or gap:
                pending.clear()
            if event.copy_key:
                copies[event.copy_key] = None
            continue
        if event.native:
            if event.response_key and event is not native.get(event.response_key):
                # Keep the canonical native event in the ledger only once.
                continue
            call = Call(event, partition(counts))
            calls.append(call)
            if event not in consumed:
                pending.append(call)
            continue

        # A legacy rollup can mirror native responses without exposing their
        # IDs. Match only a complete counter advance in the same interval and
        # turn. Indistinguishable overlap is accounted once; incompatible IDs
        # and unverified last-only rows remain independent.
        matching = []
        for call in pending:
            direct = call.event
            if direct in consumed or (reset and direct.epoch != epoch):
                continue
            if event.response and direct.response and event.response != direct.response:
                continue
            if event.turn and direct.turn and event.turn != direct.turn:
                continue
            if (event.segment == direct.segment or (event.turn and event.turn == direct.turn)
                    or (direct.thread_total is not None and direct.thread_total == event.total)):
                matching.append(call)
        if (event.total is not None and not gap and matching
                and (not event.response or len(matching) == 1)
                and counts == tuple(sum(values) for values in zip(*(c.event.last for c in matching)))):
            if not event.response and in_window(event.day):
                diagnostics.inferred_codex_mirrors += 1
            mirror = matching[0] if len(matching) == 1 else None
            if mirror:
                mirror.members.append(event)
            if event.copy_key:
                copies[event.copy_key] = mirror
        else:
            snapshot_key = (event.copy_key, counts) if event.copy_key else None
            call = Call(event, partition(counts), snapshot_key=snapshot_key)
            calls.append(call)
            if event.copy_key:
                copies[event.copy_key] = call
        if event.total is not None:
            pending.clear()

    for call in calls:
        call.members.extend(claimed.get(call.event, ()))
    return calls


def _merge_calls(calls, rollouts):
    """Match replayed responses independent of file discovery order."""
    origins = defaultdict(set)
    origin_cwds = {}
    for rollout in rollouts:
        origins[rollout.sid].update(event.sid for event in rollout.usage if event.sid != rollout.sid)
        if rollout.forked_from and rollout.forked_from != rollout.sid:
            origins[rollout.sid].add(rollout.forked_from)
        if rollout.initial_cwd:
            origin_cwds.setdefault(rollout.sid, rollout.initial_cwd)
    local_sid = {rollout.path: rollout.sid for rollout in rollouts}
    snapshots = {(call.event.sid, call.snapshot_key): call for call in calls if call.snapshot_key}

    def identity(call):
        event = call.event
        if event.response_key:
            return ('response', *event.response_key)
        if call.snapshot_key:
            matches = [sid for sid in origins[event.sid] if (sid, call.snapshot_key) in snapshots]
            sid = matches[0] if len(matches) == 1 else event.sid
            return ('snapshot', sid, call.snapshot_key)
        return ('event', event)

    def rank(candidate, key):
        event = candidate.event
        owner = event.sid if key[0] == 'event' else key[1]
        return local_sid[event.path] != owner, not event.native, event.order

    canonical = {}
    for call in calls:
        key = identity(call)
        original = canonical.get(key)
        if original is None:
            canonical[key] = call
            continue
        if rank(call, key) < rank(original, key):
            canonical[key] = call
            call, original = original, call
        original.members.extend([call.event, *call.members])

    for call in canonical.values():
        event = call.event
        if event.sid != local_sid[event.path]:
            event.cwd = origin_cwds.get(event.sid, '')
    return sorted(canonical.values(), key=lambda c: c.event.order)


def _attach_tools(rollouts, calls, in_window, epochs):
    by_response, by_turn = defaultdict(set), defaultdict(set)
    by_segment = defaultdict(list)
    local_sid = {rollout.path: rollout.sid for rollout in rollouts}
    for index, call in enumerate(calls):
        completions = {}
        for event in (call.event, *call.members):
            for sid in {event.sid, local_sid[event.path]}:
                if event.response:
                    by_response[sid, event.response].add(index)
                if event.turn:
                    by_turn[sid, event.turn].add(index)
            rank = not event.native, event.order
            if event.segment not in completions or rank < completions[event.segment]:
                completions[event.segment] = rank
        for segment, (_, order) in completions.items():
            by_segment[segment].append((order, index))
    for segment in by_segment.values():
        segment.sort()

    invocations, outputs = {}, {}
    for rollout in rollouts:
        for sid, call_id, invocation, output in rollout.tools:
            key = sid, call_id
            if invocation:
                invocations.setdefault(key, invocation)
            if output:
                outputs.setdefault(key, output)

    emitted = set()
    for (sid, call_id), (response, turn, segment, order, tool) in sorted(
            invocations.items(), key=lambda item: item[1][3]):
        key = sid, call_id
        if key not in outputs:
            continue
        output_day, output_order, output = outputs[key]
        local_events = by_segment[segment]
        if response:
            candidates = by_response[sid, response]
        elif turn:
            candidates = by_turn[sid, turn]
        else:
            candidates = {index for _, index in local_events}
        index = next(iter(candidates)) if len(candidates) == 1 else None
        if index is None and not response and local_events:
            # Model-produced tool items precede response completion. If a
            # turn spans several responses, use the next completion in the
            # same rollout segment. Output position does not identify origin.
            next_event = bisect_right(local_events, (order, len(calls)))
            for _, candidate in local_events[next_event:]:
                if candidate in candidates:
                    index = candidate
                    break
        call = calls[index] if index is not None else None
        identity = (call.event.sid if call else sid, call_id)
        if identity in emitted or not in_window(call.event.day if call else output_day):
            continue
        emitted.add(identity)
        tool.update({k: output[k] for k in ('size', 'sizeBasis', 'explicitTruncationMarker')})
        tool['epoch'] = bisect_right(epochs[local_sid[segment[0]]], order)
        tool['outputEpoch'] = bisect_right(epochs[local_sid[segment[0]]], output_order)
        yield call, identity[0], tool


def decode(streams, start, end, day_for, diagnostics, *, root=None, missing=None, safe_tool=None):
    """Stream valid rows and retain only accounting events and sanitized tools."""
    decoded = Decoded()
    rollouts = []
    by_session = defaultdict(list)

    def in_window(day):
        return day is not None and start <= day <= end

    for path, stream in streams:
        decoded.files_scanned += 1
        if root is not None:
            relative = path.relative_to(root).parts
            if relative[0] == 'sessions' and len(relative) >= 5:
                try:
                    decoded.disk_days.add(dt.date(*(int(part) for part in relative[1:4])))
                except ValueError:
                    pass
        try:
            rollout = _read_rollout(path, stream, diagnostics, day_for, in_window, decoded, safe_tool)
        except OSError:
            if missing is not None:
                missing.append(str(path))
            continue
        rollouts.append(rollout)
        by_session[rollout.sid].append(rollout)

    calls = []
    epochs = {}
    for sid, group in by_session.items():
        events = sorted(chain.from_iterable(r.usage for r in group), key=lambda e: e.order)
        compactions = sorted(chain.from_iterable(r.compactions for r in group))
        decoded.compactions[sid] = sum(in_window(day) for _, day in compactions)
        epochs[sid] = [order for order, _ in compactions]
        calls.extend(_account(events, epochs[sid], in_window, diagnostics))
    calls = _merge_calls(calls, rollouts)
    decoded.session_ids.update(call.event.sid for call in calls)
    if safe_tool:
        decoded.tools = list(_attach_tools(rollouts, calls, in_window, epochs))
    decoded.calls = [call for call in calls if in_window(call.event.day)]
    return decoded


def read_codex(root, start, end, day_for, missing, diagnostics=None):
    diagnostics = diagnostics if diagnostics is not None else ReadDiagnostics()
    streams = chain(transcript_streams(root, 'sessions', missing=missing),
                    transcript_streams(root, 'archived_sessions', recursive=False, missing=missing))
    decoded = decode(streams, start, end, day_for, diagnostics, root=root, missing=missing)
    rows = []
    for call in decoded.calls:
        event = call.event
        response_ids = {member.response for member in (event, *call.members) if member.response}
        model = call.model
        primary = str(event.path), event.sid, event.timestamp, model
        aliases = dict.fromkeys(
            (str(member.path), member.sid, member.timestamp, member.model)
            for member in (event, *call.members)
            if member.last and partition(member.last) == call.tokens
            and type(member.timestamp) in (str, int, float)
        )
        if type(event.timestamp) in (str, int, float):
            aliases.pop(primary, None)
        rows.append(dict(provider='codex', sid=event.sid, source=str(event.path), cwd=event.cwd,
                         model=model, day=event.day, ts=event.timestamp, tok=call.tokens,
                         response_id=next(iter(response_ids)) if len(response_ids) == 1 else None,
                         cache_aliases=tuple(aliases)))
    return rows, dict(filesScanned=decoded.files_scanned, diskDays=decoded.disk_days,
                      sessionIds=decoded.session_ids, weeklyQuota=decoded.quota[1] if decoded.quota else None)


def cache_response_id(raw):
    """Extract an explicitly labeled response ID from a scan-cache row."""
    # Paseo's Codex dedupKey is a timestamp/model/counter fingerprint.
    camel = text(raw.get('responseId'))
    snake = text(raw.get('response_id'))
    return None if camel and snake and camel != snake else camel or snake


def _cache_locations(source, sid):
    if source:
        yield 'source', source
    if sid:
        yield 'session', sid


def _cache_signatures(timestamp, model):
    seconds = timestamp_order(timestamp)
    if seconds is not None and model and model != 'unknown':
        milliseconds = seconds * 1000
        if math.isfinite(milliseconds):
            return (seconds, model), (math.floor(milliseconds), model)
    return None, None


_AMBIGUOUS = -1


def _unique_cache_match(index, keys):
    match = None
    for key in keys:
        candidates = index.get(key)
        if not candidates:
            continue
        if len(candidates) != 1:
            return _AMBIGUOUS
        candidate = next(iter(candidates))
        if match is not None and match != candidate:
            return _AMBIGUOUS
        match = candidate
    return match


def reconcile_cache(native_rows, cache_rows):
    """Return decoded Codex rows followed by unmatched normalized Codex cache rows.

    Both inputs use the report's source, sid, ts, model, and tok fields. Cache
    callers may supply response_id from cache_response_id. Native rows may
    carry cache_aliases from read_codex. Other providers are handled by callers.
    """
    native_rows = list(native_rows)
    cache_rows = list(cache_rows)
    by_response, by_signature, anonymous = defaultdict(set), defaultdict(set), defaultdict(set)
    for index, row in enumerate(native_rows):
        response = row.get('response_id')
        primary = row['source'], row['sid'], row['ts'], row['model']
        for source, sid, timestamp, model in (primary, *row.get('cache_aliases', ())):
            signatures = _cache_signatures(timestamp, model)
            locations = list(_cache_locations(source, sid))
            # The filename UUID survives a move into the archive even when
            # the decoded event has a different thread ID.
            suffix = session_uuid(Path(source).stem) if source else None
            if suffix and suffix != sid:
                locations.append(('session', suffix))
            for location in locations:
                if response:
                    by_response[location, response].add(index)
                for precision, signature in enumerate(signatures):
                    if signature is None:
                        continue
                    key = location, precision, signature, row['tok']
                    by_signature[key].add(index)
                    if not response:
                        anonymous[key].add(index)

    confirmed = set()
    claimed = set()
    fallback = {}
    for index, row in enumerate(cache_rows):
        response = row.get('response_id')
        locations = tuple(_cache_locations(row['source'], row['sid']))
        if response:
            match = _unique_cache_match(by_response, ((loc, response) for loc in locations))
            if match == _AMBIGUOUS:
                continue
            if match is not None:
                confirmed.add(index)
                claimed.add(match)
                continue
        timestamp = row['ts']
        precision = int(type(timestamp) in (int, float) and timestamp > 10**11)
        # Numeric millisecond stamps are all the scanner normally provides.
        # Keep finer precision for cache rows that preserve their ISO timestamp.
        signature = _cache_signatures(timestamp, row['model'])[precision]
        if not signature:
            continue
        # Older scanners labeled inclusive input as uncached. Use the
        # alternative partition for matching only, preserving cached rows as read.
        counts = row['tok']
        legacy = partition(counts)
        partitions = {counts, legacy} if legacy is not None else {counts}
        # An explicit ID can fall back to an anonymous native call only.
        match = _unique_cache_match(anonymous if response else by_signature,
                                    ((loc, precision, signature, tok)
                                     for loc in locations for tok in partitions))
        if match is not None and match != _AMBIGUOUS:
            fallback[index] = match

    # Counter evidence must identify a single pair. Explicit matches take
    # precedence even when a competing anonymous cache row appears first.
    attempts = Counter(fallback.values())
    for index, match in fallback.items():
        if match not in claimed and attempts[match] == 1:
            confirmed.add(index)
    return native_rows + [row for index, row in enumerate(cache_rows) if index not in confirmed]
