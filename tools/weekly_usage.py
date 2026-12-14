"""Run three local efficiency reports and send their summary to a verified recipient."""
import argparse
import datetime as dt
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from tools.orchestrator import bounded_paseo

ROOT = Path(__file__).resolve().parents[1]
AGENT_ID = re.compile(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', re.I)
MAIN_ROLE = 'Main Orchestrator'
RECIPIENT_ARGS = ('agent', 'ls', '--global', '--background', '--label', f'role={MAIN_ROLE}')
# A closed, unarchived Paseo agent is persisted and resumes on send.
REACHABLE = {'running', 'idle', 'waiting', 'waiting-for-input', 'closed'}


def local_env():
    return {key: value for key, value in os.environ.items() if key not in ('PASEO_HOST', 'PASEO_AGENT_ID')}


def recipient(rows):
    if not isinstance(rows, list) or len(rows) > 500:
        raise ValueError('Could not verify the local Main Orchestrator.')
    candidates = []
    for row in rows:
        labels = row.get('labels') if isinstance(row, dict) else None
        if not isinstance(labels, dict) or labels.get('role') != MAIN_ROLE:
            raise ValueError('Could not verify the filtered Main Orchestrator list.')
        if any(row.get(key) for key in ('archived', 'archivedAt', 'archived_at', 'internal')):
            continue
        if row.get('status') in REACHABLE:
            if labels.get('parent') or labels.get('paseo.parent-agent-id'):
                raise ValueError('The selected Main Orchestrator has a parent label.')
            candidates.append(row.get('id'))
    if len(candidates) != 1 or not isinstance(candidates[0], str) or not AGENT_ID.fullmatch(candidates[0]):
        raise ValueError('The local daemon must have exactly one reachable, unarchived agent labeled role=Main Orchestrator.')
    return candidates[0]


def verified_recipient(rows, inspect):
    candidate = recipient(rows)
    details = inspect(candidate)
    if not isinstance(details, dict):
        raise ValueError('Could not inspect the selected Main Orchestrator.')
    details = {key.lower().replace('_', ''): value for key, value in details.items()}
    identifier = details.get('id')
    status = details.get('status')
    if (identifier != candidate or not isinstance(status, str) or status.casefold() not in REACHABLE
            or details.get('parentagentid', '') is not None
            or any(details.get(key) for key in ('parent', 'archivedat', 'archived', 'internal'))):
        raise ValueError('The selected Main Orchestrator is not the verified unarchived top-level agent.')
    return candidate


def zone(value=None):
    if value is not None:
        candidates = [value]
    else:
        configured = os.environ.get('TZ', '').lstrip(':')
        resolved = str(Path('/etc/localtime').resolve())
        linked = resolved.partition('/zoneinfo/')[2]
        try:
            system = Path('/etc/timezone').read_text(encoding='utf-8').strip()
        except OSError:
            system = ''
        candidates = [configured] if configured else [linked, system]
    for name in candidates:
        try:
            if name:
                return ZoneInfo(name)
        except (ValueError, ZoneInfoNotFoundError):
            continue
    raise ValueError('Could not identify the system timezone. Set an IANA timezone in the efficiency setup options.')


def data_command(argv, label, env, timeout=120):
    raw = bounded_paseo(argv, label, env=env, timeout=timeout, limit=32 * 1024 * 1024)
    return json.loads(raw)


def count(value):
    if type(value) is not int or value < 0:
        raise ValueError('A report returned an invalid count.')
    return value


def nonnegative_number(value):
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise ValueError('A report returned an invalid numeric value.')
    return value


def dollars(value):
    return f'${nonnegative_number(value):,.2f}'


def summary(start, end, usage, friction, audit):
    snapshot = usage['snapshot']
    lines = [
        f'Weekly efficiency summary for {start} through {end}',
        f'Usage: {count(usage["calls"]):,} calls and {dollars(snapshot["totalCost"])} at list-price equivalents.',
    ]
    unpriced = count(snapshot.get('unpricedModelCalls', 0))
    if unpriced:
        lines.append(f'{unpriced:,} calls had no available model rate.')
    lines.append(f'Cross-project friction: {count(friction["actionable_items"])} actionable items in the weekly digest.')
    for rank, item in enumerate(friction['top'][:3], 1):
        repeat = count(item['count'])
        interruptions = count(item['human_interruptions'])
        minutes = item.get('lost_minutes')
        duration = f'{nonnegative_number(minutes):g} minutes lost' if minutes is not None else 'time lost unavailable'
        key = item.get('id')
        reference = f' ({key})' if isinstance(key, str) and re.fullmatch(r'[0-9a-f]{12}', key) else ''
        lines.append(f'  Ranked item {rank}{reference}: {repeat} occurrences, {interruptions} human interruptions, {duration}.')
    sampled = count(audit['invariant']['sessionsChecked'])
    lines.append(f'Context audit covered {sampled} eligible Claude Code and Codex sessions.')
    for key, label in (('top10', 'highest-cost sample'), ('random20', 'random sample')):
        carry = audit['groups'][key]['carryCost']
        lines.append(f'Context audit, {label}: {dollars(carry)} estimated tool-output carry.')
    return '\n'.join(lines) + '\n'


def run(home, expected, timezone, paseo, *, clock=dt.datetime.now):
    env = local_env()
    tz = zone(timezone)
    env['TZ'] = tz.key
    today = clock(tz).date()
    end = today - dt.timedelta(days=today.weekday() + 1)
    start = end - dt.timedelta(days=6)
    week = start.strftime('%G-W%V')
    cli = [str(paseo)]
    target = ['--home', str(home), '--json']
    runner = [sys.executable, '-B', str(ROOT / 'sync.py')]
    dates = ['--since', start.isoformat(), '--until', end.isoformat(), '--paseo-home', str(home)]

    def verify_destination():
        rows = data_command([*cli, *RECIPIENT_ARGS, *target], 'Paseo Main Orchestrator lookup', env, timeout=10)
        def inspect(candidate):
            return data_command([*cli, 'agent', 'inspect', candidate, *target],
                                'Paseo Main Orchestrator inspection', env, timeout=10)
        if verified_recipient(rows, inspect) != expected:
            raise ValueError('The approved Main Orchestrator changed. Review and recreate the weekly schedule.')

    verify_destination()
    # The audit writer rejects symlink parents, including macOS's /var alias.
    scratch_root = Path(tempfile.gettempdir()).resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix='agent-kit-weekly-', dir=scratch_root) as name:
        work = Path(name)
        usage = data_command([*runner, 'usage', 'report', *dates, '--format', 'json'], 'usage report', env)
        friction = data_command([*runner, 'friction', 'digest', '--all-projects', '--week', week,
                                 '--timezone', tz.key, '--format', 'json'], 'friction digest', env)
        audit_file = work / 'audit.json'
        bounded_paseo([*runner, 'usage', 'context-audit', *dates, '--out-md', str(work / 'audit.md'),
                       '--out-json', str(audit_file)], 'context audit', timeout=120, env=env)
        with audit_file.open(encoding='utf-8') as stream:
            audit = json.load(stream)
        message = work / 'summary.txt'
        message.write_text(summary(start, end, usage, friction, audit), encoding='utf-8')
        verify_destination()
        result = data_command([*cli, 'agent', 'send', expected, '--behavior', 'queue', '--no-wait',
                               '--prompt-file', str(message), *target], 'weekly summary delivery', env, timeout=15)
        if not isinstance(result, dict) or result.get('error') or result.get('ok') is False or result.get('success') is False:
            raise ValueError('Paseo did not confirm weekly summary delivery.')


def main(argv=None, *, clock=dt.datetime.now):
    parser = argparse.ArgumentParser(prog='agent-kit usage weekly', description=__doc__, allow_abbrev=False)
    parser.add_argument('--paseo-home', type=Path, required=True)
    parser.add_argument('--recipient', required=True)
    parser.add_argument('--timezone', required=True)
    parser.add_argument('--paseo-cli', type=Path, required=True)
    args = parser.parse_args(argv)
    if not args.paseo_home.is_absolute() or not args.paseo_cli.is_absolute() or not AGENT_ID.fullmatch(args.recipient):
        parser.error('use absolute local Paseo paths and the approved full agent ID')
    try:
        run(args.paseo_home, args.recipient, args.timezone, args.paseo_cli, clock=clock)
    except (ValueError, OSError, KeyError, TypeError, subprocess.SubprocessError) as error:
        print(f'Weekly efficiency summary failed ({type(error).__name__}). Check the local schedule and approved destination.',
              file=sys.stderr)
        return 2
    print('Weekly efficiency summary delivered.')
    return 0
