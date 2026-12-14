"""Decode Codex rollouts for the usage report and context audit."""
import datetime as dt
import json
import math
import pickle
import re
from bisect import bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from itertools import chain, islice
from pathlib import Path
from tempfile import TemporaryFile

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
            return (value / 1000 if value > 10**11 else value) if math.isfinite(value) else None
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
    sequence: int | None = None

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
    spool_start: int = 0
    spool_end: int = 0
    usage_sids: set = field(default_factory=set)
    tool_sids: set = field(default_factory=set)
    relevant: bool = False
    has_native_or_response: bool = False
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
    cache_history: list = field(default_factory=list)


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


def _read_rollout(path, stream, diagnostics, day_for, in_window, decoded, safe_tool, spool):
    suffix = session_uuid(path.stem)
    rollout = Rollout(path, suffix or path.stem, spool_start=spool.tell())
    if suffix:
        decoded.session_ids.add(suffix)
    model, turn, turn_number = 'unknown', None, 0
    when = float('-inf')
    historical_diagnostics = ReadDiagnostics()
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
            pickle.dump(('compactions', (order, day)), spool, protocol=pickle.HIGHEST_PROTOCOL)
            rollout.relevant |= in_window(day)

        sid = text(payload.get('thread_id'), rollout.sid)
        response = text(payload.get('response_id'))
        turn_id = text(payload.get('turn_id'), turn)
        segment = path, turn_number
        native = kind == 'token_usage_record'
        if native or (kind == 'event_msg' and subtype == 'token_count'):
            counter_diagnostics = diagnostics if day is None or in_window(day) else historical_diagnostics
            if not native and in_window(day) and current_time is not None:
                quota = weekly_quota(payload, timestamp)
                if quota and (decoded.quota is None or current_time > decoded.quota[0]):
                    decoded.quota = current_time, quota
            info = as_object(payload.get('info'))
            raw_total = info.get('total_token_usage') if not native else None
            if raw_total == {}:
                raw_total = None
            total = counters(raw_total, counter_diagnostics, snapshot=True)
            if raw_total is not None and total is None:
                continue
            usage = payload.get('usage')
            if usage is None or usage == {}:
                usage = payload.get('turn_token_usage')
            if usage is None or usage == {}:
                usage = info.get('last_token_usage')
            last = counters(usage, counter_diagnostics)
            if total is None and not (last and any(last)):
                continue
            copy_key = None
            if not native and total is not None and current_time is not None:
                copy_key = current_time, response, turn_id, total, last
            usage_event = UsageEvent(
                path, sid, order, timestamp, day, rollout.cwd, turn_id, segment, response, model,
                text(payload.get('model')), native, last, total, copy_key,
                counters(payload.get('thread_token_usage'), counter_diagnostics) if native else None,
            )
            pickle.dump(('usage', usage_event), spool, protocol=pickle.HIGHEST_PROTOCOL)
            rollout.usage_sids.add(sid)
            rollout.relevant |= in_window(day)
            rollout.has_native_or_response |= native or bool(response)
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
                entry = sid, call_id, (response, turn_id, segment, order, current_time, tool), None
                pickle.dump(('tools', entry), spool, protocol=pickle.HIGHEST_PROTOCOL)
            elif subtype in ('custom_tool_call_output', 'function_call_output'):
                output = safe_tool('', '', payload.get('output', payload.get('content', '')))
                entry = sid, call_id, None, (day, order, current_time, output)
                pickle.dump(('tools', entry), spool, protocol=pickle.HIGHEST_PROTOCOL)
                rollout.relevant |= in_window(day)
            rollout.tool_sids.add(sid)
    rollout.spool_end = spool.tell()
    return rollout


def _advance(current, previous, last, compacted):
    """Return the usable increment, gap/reset flags, and comparable delta."""
    baseline = previous or ZERO
    differences = tuple(None if new is None else new - (old or 0)
                        for new, old in zip(current, baseline))
    observed = [value for value in differences if value is not None]
    reset = False
    if not observed:
        return last, True, reset, None
    if min(observed) < 0:
        reset = max(observed) <= 0 or bool(compacted and last and all(
            new is None or new == recent for new, recent in zip(current, last)))
        if not reset:
            return last, True, reset, None
        differences = current
        baseline = ZERO
    elif max(observed) == 0:
        return ZERO, False, reset, ZERO

    if last and all(delta is None or delta == recent for delta, recent in zip(differences, last)):
        return last, False, reset, last
    if any(new is None and old for new, old in zip(current, baseline)):
        return last, True, reset, None
    delta = tuple(value or 0 for value in differences)
    if partition(delta) is None:
        return last, True, reset, None
    if last and previous is None:
        # A leading total larger than its last response may include earlier
        # history absent from the log. The last response is safely dateable.
        return last, True, reset, delta
    return delta, bool(last), reset, delta


def _same_turn(event, direct):
    if event.turn and direct.turn and event.turn != direct.turn:
        return False
    return event.segment == direct.segment or bool(event.turn and event.turn == direct.turn)


def _same_thread_total(event, direct):
    return (event.sid == direct.sid and direct.thread_total is not None
            and all(value is None or value == total for value, total in zip(event.total, direct.thread_total)))


def _direct_prefix(previous, matching):
    for event in matching:
        previous = tuple(old + increment for old, increment in zip(previous, event.last))
        if event.thread_total != previous:
            return False
    return True


def _account(events, compactions, in_window, diagnostics, *, keep_legacy=None):
    native = {}
    ending_totals = defaultdict(list)
    if keep_legacy is None:
        for event in events:
            if event.native and event.response_key and event.last and any(event.last):
                native.setdefault(event.response_key, event)
        masks = {tuple(value is not None for value in event.total)
                 for event in events if event.total is not None and not event.response}
        for event in native.values():
            if event.thread_total is not None:
                for mask in masks:
                    total = tuple(value if include else None for include, value in zip(mask, event.thread_total))
                    ending_totals[event.sid, total, event.last].append(event)

    previous, previous_epoch = None, 0
    pending, consumed, calls = [], set(), []
    claimed = {}
    copies = {}
    marks = iter(compactions)
    mark = next(marks, None)
    epoch = 0
    for event in events:
        if keep_legacy is not None:
            # Within one file each occurrence has its own copy key. There
            # are no response IDs, mirrors, or upstream snapshots to look up.
            event.copy_key = None
            epoch = event.epoch
        else:
            while mark is not None and mark < event.order:
                epoch += 1
                mark = next(marks, None)
            event.epoch = epoch
        if event.copy_key and event.copy_key in copies:
            members = copies[event.copy_key]
            if members is not None:
                members.append(event)
            continue

        counts, gap, reset = event.last, False, False
        mirrored = []
        residual = None
        if event.total is not None:
            counts, gap, reset, delta = _advance(event.total, previous, event.last, epoch != previous_epoch)
            # A cumulative observation can cover several direct responses.
            # Test that evidence before treating a last-response discrepancy as a gap.
            if delta and any(delta):
                matching = [
                    direct for direct in pending
                    if direct not in consumed and (not reset or direct.epoch == epoch)
                    and (not event.turn or not direct.turn or event.turn == direct.turn)
                    and (_same_turn(event, direct) or _same_thread_total(event, direct))
                ]
                if event.response:
                    # The explicit response is the end of the advance. Leave
                    # later pending responses for the next snapshot.
                    terminal = next((index for index, direct in enumerate(matching)
                                     if direct.response_key == event.response_key), None)
                    if terminal is not None:
                        matching = matching[:terminal + 1]
                    else:
                        anonymous = [direct for direct in matching if not direct.response]
                        matching = anonymous if len(anonymous) == 1 else []
                if matching:
                    direct_sum = tuple(map(sum, zip(*(direct.last for direct in matching))))
                    if delta == direct_sum and (not gap or matching[-1].last == event.last):
                        mirrored = matching
                    elif previous is not None and not reset and not event.response and event.last:
                        difference = tuple(total - direct for total, direct in zip(delta, direct_sum))
                        if difference == event.last and _direct_prefix(previous, matching):
                            # Thread totals prove the prefix, and last usage
                            # exactly validates the uncovered increment.
                            residual = difference
                if not matching and not event.response and not gap:
                    later = list(islice((
                        direct for direct in ending_totals.get((event.sid, event.total, counts), ())
                        if direct.order > event.order and direct not in consumed
                        and _same_turn(event, direct)
                        and (mark is None or direct.order < mark)
                    ), 2))
                    if len(later) == 1:
                        mirrored = later
            if mirrored or residual:
                counts, gap = delta, False
            if previous is None or reset:
                previous = ZERO
            # A partial snapshot can carry forward known counters. Add an
            # omitted component only when the last response validates it.
            increment = counts if counts and not gap else ZERO
            previous = tuple(new if new is not None else old if not delta else (old or 0) + delta
                             for new, old, delta in zip(event.total, previous, increment))
            if reset or gap or (counts and any(counts)):
                previous_epoch = epoch

        if mirrored:
            if not event.response and in_window(event.day):
                diagnostics.inferred_codex_mirrors += 1
            consumed.update(mirrored)
            # A rollup's last usage identifies only its terminal response.
            owner = mirrored[-1] if len(mirrored) == 1 or event.last == mirrored[-1].last else None
            members = claimed.setdefault(owner, []) if owner else None
            if members is not None:
                members.append(event)
            if event.copy_key:
                copies[event.copy_key] = members
            if not event.response or reset:
                pending.clear()
            else:
                pending = [direct for direct in pending if direct not in consumed]
            continue
        if residual:
            counts = residual

        matching_native = native.get(event.response_key) if not event.native else None
        if matching_native and (counts is None or any(counts) or event.total is None):
            if (gap or (counts and counts != matching_native.last)) and in_window(event.day):
                diagnostics.incomplete_codex += 1
            consumed.add(matching_native)
            if reset or gap:
                pending.clear()
            members = claimed.setdefault(matching_native, [])
            members.append(event)
            if event.copy_key:
                copies[event.copy_key] = members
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
                pending.append(event)
            continue

        if keep_legacy is None or keep_legacy(event, counts):
            snapshot_key = (event.copy_key, counts) if event.copy_key else None
            call = Call(event, partition(counts), snapshot_key=snapshot_key)
            calls.append(call)
            if event.copy_key:
                copies[event.copy_key] = call.members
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
        origins[rollout.sid].update(rollout.usage_sids - {rollout.sid})
        if rollout.forked_from and rollout.forked_from != rollout.sid:
            origins[rollout.sid].add(rollout.forked_from)
        if rollout.initial_cwd:
            origin_cwds.setdefault(rollout.sid, rollout.initial_cwd)
    local_sid = {rollout.path: rollout.sid for rollout in rollouts}
    snapshots = {(call.event.sid, call.snapshot_key): call for call in calls if call.snapshot_key}

    def ancestors(sid):
        reached, pending = set(), list(origins[sid])
        while pending:
            origin = pending.pop()
            if origin not in reached:
                reached.add(origin)
                pending.extend(origins[origin] - reached)
        return reached

    provenance = {}

    def identity(call):
        event = call.event
        if event.response_key:
            return ('response', *event.response_key)
        if call.snapshot_key:
            upstream = provenance.get(event.sid)
            if upstream is None:
                upstream = provenance[event.sid] = ancestors(event.sid)
            matches = {sid for sid in upstream if (sid, call.snapshot_key) in snapshots}
            # Prefer the earliest proven origin. Unrelated or cyclic candidates
            # do not establish an owner.
            if len(matches) > 1:
                matches = {sid for sid in matches if not matches.intersection(ancestors(sid))}
            sid = next(iter(matches)) if len(matches) == 1 and event.sid not in upstream else event.sid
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
            if invocation and (key not in invocations or invocation[3] < invocations[key][3]):
                invocations[key] = invocation
            if output and (key not in outputs or output[1] < outputs[key][1]):
                outputs[key] = output

    emitted = set()
    for (sid, call_id), (response, turn, segment, order, when, tool) in sorted(
            invocations.items(), key=lambda item: item[1][3]):
        key = sid, call_id
        if key not in outputs:
            continue
        output_day, output_order, output_when, output = outputs[key]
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
        tool.update(invocationTs=when, outputTs=output_when)
        yield call, identity[0], tool, order, output_order


def _rollout_ids(rollout):
    ids = rollout.usage_sids | rollout.tool_sids | {rollout.sid}
    ids.update(sid for sid in (rollout.forked_from, session_uuid(rollout.path.stem)) if sid)
    return ids


def _relevant_rollouts(rollouts, cache_candidates):
    """Keep complete connected sessions, including earlier baselines and fork origins."""
    by_id = defaultdict(list)
    identities = []
    pending = []
    for index, rollout in enumerate(rollouts):
        ids = _rollout_ids(rollout)
        identities.append(ids)
        for sid in ids:
            by_id[sid].append(index)
        if (rollout.relevant or ('source', str(rollout.path)) in cache_candidates
                or any(('session', sid) in cache_candidates for sid in ids)):
            pending.append(index)
    retained = set()
    while pending:
        index = pending.pop()
        if index not in retained:
            retained.add(index)
            for sid in identities[index]:
                pending.extend(by_id.pop(sid, ()))
    return (rollout for index, rollout in enumerate(rollouts) if index in retained)


def _spooled(rollout, spool):
    spool.seek(rollout.spool_start)
    while spool.tell() < rollout.spool_end:
        yield pickle.load(spool)


def _load_usage(rollout, spool, in_window, cache_responses, cache_times):
    occurrences = Counter()
    has_history = False
    for kind, record in _spooled(rollout, spool):
        if kind == 'compactions':
            rollout.compactions.append(record)
            continue
        if kind != 'usage':
            continue
        if (record.native and not in_window(record.day) and record.response not in cache_responses
                and not (cache_times and _matches_cache_time(record, record.last, cache_times))):
            has_history = True
            continue
        if record.copy_key:
            # Preserve a second identical snapshot at the same instant, for
            # example after a reset, while still identifying cross-file copies.
            occurrences[record.copy_key] += 1
            record.copy_key = (*record.copy_key, occurrences[record.copy_key])
        rollout.usage.append(record)
    return has_history


def _matches_cache_time(event, counts, cache_times):
    # The canonical model can come from another member of the call.
    tokens = partition(counts)
    times = _cache_times(event.timestamp)
    return any((location, precision, when, tokens) in cache_times
               for location in _native_cache_locations(str(event.path), event.sid)
               for precision, when in enumerate(times))


def _stream_legacy(rollout, spool, in_window, decoded):
    epoch = 0
    decoded.compactions[rollout.sid] = 0
    for kind, record in _spooled(rollout, spool):
        if kind == 'compactions':
            epoch += 1
            decoded.compactions[rollout.sid] += in_window(record[1])
        elif kind == 'usage':
            record.epoch = epoch
            yield record


def _native_history(rollouts, history, spool, matches):
    """Hydrate matching direct events, including any earlier canonical copies."""
    responses = {event.response_key for rollout in rollouts for event in rollout.usage if event.response}
    new_responses = set()
    for rollout in history:
        loaded = {event.order for event in rollout.usage}
        for kind, event in _spooled(rollout, spool):
            if kind == 'usage' and event.native and event.order not in loaded:
                if event.response_key in responses or matches(rollout, event):
                    rollout.usage.append(event)
                    if event.response and event.response_key not in responses:
                        new_responses.add(event.response_key)

    if new_responses:
        for rollout in history:
            loaded = {event.order for event in rollout.usage}
            rollout.usage.extend(event for kind, event in _spooled(rollout, spool)
                                 if kind == 'usage' and event.native and event.order not in loaded
                                 and event.response_key in new_responses)


def _snapshot_candidates(rollouts):
    """Identify native events that could enter a cumulative snapshot's reconciliation."""
    last_snapshot = {}
    totals = defaultdict(lambda: defaultdict(set))
    for rollout in rollouts:
        for snapshot in rollout.usage:
            if snapshot.total is None:
                continue
            for scope in (snapshot.segment, snapshot.turn):
                if scope is not None:
                    key = rollout.sid, scope
                    last_snapshot[key] = max(last_snapshot.get(key, snapshot.order), snapshot.order)
            mask = tuple(counter is not None for counter in snapshot.total)
            totals[rollout.sid, snapshot.sid][mask].add(snapshot.total)

    def matches(rollout, direct):
        # A pending response may contribute to a later snapshot in the same
        # segment/turn. Keep all candidates when a precise turn is unavailable.
        if any(last_snapshot.get((rollout.sid, scope), direct.order) > direct.order
               for scope in (direct.segment, direct.turn)):
            return True
        # A thread total can link a direct response from a different segment
        # or one written after the snapshot. Partial totals compare by mask.
        if direct.thread_total is not None:
            return any(tuple(value if include else None
                             for include, value in zip(mask, direct.thread_total)) in candidates
                       for mask, candidates in totals.get((rollout.sid, direct.sid), {}).items())
        return False

    return matches


def _invocation_scope(invocation):
    response, turn, segment, *_ = invocation
    if response:
        return 'response', response
    if turn:
        return 'turn', turn
    return 'segment', segment


def _usage_scopes(event):
    if event.response:
        yield 'response', event.response
    if event.turn:
        yield 'turn', event.turn
    yield 'segment', event.segment


def _load_tools(rollouts, history, spool, in_window):
    # Keep receipts that could attach to a retained response, or be emitted
    # on their own date. Pull in both legs and all candidate completions so
    # ambiguous and pre-window origins still resolve against the full turn.
    tool_rollouts = [rollout for rollout in rollouts if rollout.tool_sids]
    if not tool_rollouts:
        return
    scopes = {scope for rollout in rollouts for event in rollout.usage for scope in _usage_scopes(event)}
    selected = set()
    for rollout in tool_rollouts:
        for kind, record in _spooled(rollout, spool):
            if kind == 'tools':
                sid, call_id, invocation, output = record
                if (invocation and _invocation_scope(invocation) in scopes) or (output and in_window(output[0])):
                    selected.add((sid, call_id))
    if not selected:
        return

    invoked = set()
    for rollout in tool_rollouts:
        for kind, record in _spooled(rollout, spool):
            if kind == 'tools':
                sid, call_id, invocation, _ = record
                if (sid, call_id) in selected:
                    rollout.tools.append(record)
                    if invocation:
                        invoked.add(_invocation_scope(invocation))
    if history and invoked:
        _native_history(rollouts, history, spool,
                        lambda _, event: any(scope in invoked for scope in _usage_scopes(event)))


def decode(streams, start, end, day_for, diagnostics, *, root=None, missing=None, safe_tool=None, cache_rows=()):
    """Spool normalized history and evaluate the sessions relevant to this window."""
    decoded = Decoded()
    rollouts = []
    by_session = defaultdict(list)

    def in_window(day):
        return day is not None and start <= day <= end

    cache_candidates = {location for row in cache_rows if in_window(row['day'])
                        for location in _cache_row_locations(row)}
    cache_responses = {row['response_id'] for row in cache_rows if row.get('response_id')}
    cache_times = {(location, precision, when, tokens) for row in cache_rows
                   for location, precision, (when, _), tokens in _cache_signature_keys(row)}

    def keep_legacy(event, counts):
        return in_window(event.day) or (cache_times and _matches_cache_time(event, counts, cache_times))

    calls = []
    epochs = {}
    # Only this decoder writes to this temporary stream. The records contain
    # validated usage data or sanitized tools, and are discarded on close.
    with TemporaryFile() as spool:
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
                rollout = _read_rollout(path, stream, diagnostics, day_for, in_window, decoded, safe_tool, spool)
            except OSError:
                if missing is not None:
                    missing.append(str(path))
                continue
            decoded.session_ids.update(rollout.usage_sids)
            rollouts.append(rollout)
        rollouts = list(_relevant_rollouts(rollouts, cache_candidates))
        connections = Counter(sid for rollout in rollouts for sid in _rollout_ids(rollout))
        isolated = set()
        history = []
        for rollout in rollouts:
            by_session[rollout.sid].append(rollout)
            # An isolated anonymous legacy file has no exact replay or tool
            # candidates to compare. Stream its baseline through every row.
            # Otherwise keep cumulative observations for replay detection,
            # mixed-counter reconciliation, and tool attribution.
            if (not rollout.has_native_or_response and not rollout.tool_sids
                    and all(connections[sid] == 1 for sid in _rollout_ids(rollout))):
                isolated.add(rollout.sid)
                continue
            if _load_usage(rollout, spool, in_window, cache_responses, cache_times):
                history.append(rollout)
        if history:
            _native_history(rollouts, history, spool, _snapshot_candidates(rollouts))
        if safe_tool:
            _load_tools(rollouts, history, spool, in_window)

        for sid, group in by_session.items():
            if sid in isolated:
                events = _stream_legacy(group[0], spool, in_window, decoded)
                calls.extend(_account(events, (), in_window, diagnostics, keep_legacy=keep_legacy))
                continue
            events = sorted(chain.from_iterable(r.usage for r in group), key=lambda e: e.order)
            compactions = sorted(chain.from_iterable(r.compactions for r in group))
            decoded.compactions[sid] = sum(in_window(day) for _, day in compactions)
            epochs[sid] = [order for order, _ in compactions]
            calls.extend(_account(events, epochs[sid], in_window, diagnostics))
    calls = _merge_calls(calls, rollouts)
    decoded.session_ids.update(call.event.sid for call in calls)
    decoded.calls = [call for call in calls if in_window(call.event.day)]
    if cache_rows:
        decoded.cache_history = [call for call in calls if not in_window(call.event.day)]
    if safe_tool:
        attached = list(_attach_tools(rollouts, calls, in_window, epochs))
        # Compare events across files without exporting their paths. Equal
        # timestamps follow the same deterministic order as the ledger.
        orders = {call.event.order for call in decoded.calls}
        orders.update(order for _, _, _, invocation, output in attached for order in (invocation, output))
        sequence = {order: index for index, order in enumerate(sorted(orders))}
        for call in decoded.calls:
            call.event.sequence = sequence[call.event.order]
        for call, sid, tool, invocation, output in attached:
            tool.update(invocationOrder=sequence[invocation], outputOrder=sequence[output])
            decoded.tools.append((call, sid, tool))
    return decoded


def read_codex(root, start, end, day_for, missing, diagnostics=None, *, cache_rows=None):
    diagnostics = diagnostics if diagnostics is not None else ReadDiagnostics()
    streams = chain(transcript_streams(root, 'sessions', missing=missing),
                    transcript_streams(root, 'archived_sessions', recursive=False, missing=missing))
    cache_rows = list(cache_rows or ())
    decoded = decode(streams, start, end, day_for, diagnostics, root=root, missing=missing, cache_rows=cache_rows)
    rows = []
    for call in sorted(chain(decoded.calls, decoded.cache_history), key=lambda call: call.event.order):
        event = call.event
        response_ids = {member.response for member in (event, *call.members) if member.response}
        model = call.model
        primary = str(event.path), event.sid, event.timestamp, model
        aliases = dict.fromkeys(
            (str(member.path), member.sid, member.timestamp, member.explicit_model or member.model)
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
    if cache_rows:
        rows = [row for row in reconcile_cache(rows, cache_rows)
                if row['day'] is not None and start <= row['day'] <= end]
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


def _cache_row_locations(row):
    return _cache_locations(row['source'], row.get('cache_session_id', row['sid']))


def _native_cache_locations(source, sid):
    yield from _cache_locations(source, sid)
    # The filename UUID survives a move into the archive even when the
    # decoded event has a different thread ID.
    suffix = session_uuid(Path(source).stem) if source else None
    if suffix and suffix != sid:
        yield 'session', suffix


def _cache_times(timestamp):
    seconds = timestamp_order(timestamp)
    if seconds is not None:
        milliseconds = seconds * 1000
        if math.isfinite(milliseconds):
            return seconds, math.floor(milliseconds)
    return None, None


def _cache_signatures(timestamp, model):
    if not model or model == 'unknown':
        return None, None
    return tuple((value, model) if value is not None else None for value in _cache_times(timestamp))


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


def _cache_identity(row, index):
    response = row.get('response_id')
    sid = row.get('cache_session_id', row['sid'])
    if response and sid:
        return 'session', sid, response
    if response and row['source']:
        return 'source', row['source'], response
    return index,


def _cache_rank(row):
    when = timestamp_order(row['ts'])
    return when if when is not None else float('inf'), str(row.get('day') or ''), row['source']


def reconcile_cache(native_rows, cache_rows):
    """Return decoded Codex rows followed by unmatched normalized Codex cache rows.

    Both inputs use the report's source, sid, ts, model, and tok fields. Cache
    callers may supply response_id from cache_response_id. Native rows may
    carry cache_aliases from read_codex. Other providers are handled by callers.
    """
    native_rows = list(native_rows)
    copies = defaultdict(list)
    locations_needed = set()
    for index, row in enumerate(cache_rows):
        copies[_cache_identity(row, index)].append(row)
        locations_needed.update(_cache_row_locations(row))
    by_response, by_signature, anonymous = defaultdict(set), defaultdict(set), defaultdict(set)
    for index, row in enumerate(native_rows):
        response = row.get('response_id')
        primary = row['source'], row['sid'], row['ts'], row['model']
        for source, sid, timestamp, model in (primary, *row.get('cache_aliases', ())):
            signatures = _cache_signatures(timestamp, model)
            for location in _native_cache_locations(source, sid):
                if location not in locations_needed:
                    continue
                if response:
                    by_response[location, response].add(index)
                for precision, signature in enumerate(signatures):
                    if signature is None:
                        continue
                    key = location, precision, signature, row['tok']
                    by_signature[key].add(index)
                    if not response:
                        anonymous[key].add(index)

    confirmed, claimed = set(), set()
    fallback = {}
    for identity, rows in copies.items():
        response = rows[0].get('response_id')
        if response:
            match = _unique_cache_match(by_response, ((location, response) for row in rows
                                        for location in _cache_row_locations(row)))
            if match == _AMBIGUOUS:
                continue
            if match is not None:
                confirmed.add(identity)
                claimed.add(match)
                continue
        # An explicit ID can fall back to an anonymous native call only.
        match = _unique_cache_match(anonymous if response else by_signature,
                                    (key for row in rows for key in _cache_signature_keys(row)))
        if match is not None and match != _AMBIGUOUS:
            fallback[identity] = match

    # Counter evidence must identify a single pair. Explicit matches take
    # precedence even when a competing anonymous cache row appears first.
    attempts = Counter(fallback.values())
    for identity, match in fallback.items():
        if match not in claimed and attempts[match] == 1:
            confirmed.add(identity)
    return native_rows + [min(rows, key=_cache_rank) for identity, rows in copies.items()
                          if identity not in confirmed]


def _cache_signature_keys(row):
    timestamp = row['ts']
    # Keep finer precision when a cache row preserves an ISO timestamp.
    precision = int(type(timestamp) in (int, float) and timestamp > 10**11)
    signature = _cache_signatures(timestamp, row['model'])[precision]
    if not signature:
        return
    # Some scanner versions labeled inclusive input as uncached. Try both
    # partitions for matching. Cache-only counts lack corroboration.
    counts = row['tok']
    legacy = partition(counts)
    partitions = {counts, legacy} if legacy is not None else {counts}
    for location in _cache_row_locations(row):
        for tokens in partitions:
            yield location, precision, signature, tokens
