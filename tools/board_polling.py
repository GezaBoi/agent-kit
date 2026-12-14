"""Conservative, read-only detection of model turns spent polling."""
from collections import Counter, defaultdict
from datetime import timedelta
from pathlib import PurePath
import shlex
from time import monotonic

from . import agent_liveness as liveness
from . import board_store as store
from .board_stale import OPEN_STATUSES

WINDOW_MINUTES = 20
CALL_LIMIT = 16
MINIMUM_CALLS = 8
REPORT_SECONDS = 4
SCAN_SECONDS = 1
AGENT_LIMIT = 16


def shell_steps(command):
    if not isinstance(command, str) or not command or len(command) > 1024:
        return []
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=';&|')
        lexer.whitespace_split = True
        lexer.commenters = ''
        steps = [[]]
        for word in lexer:
            if word in (';', '&&', '||'):
                steps.append([])
            else:
                steps[-1].append(word)
        return steps
    except ValueError:
        return []


def command_kind(argv):
    if not argv:
        return None
    tool, args = PurePath(argv[0]).name, argv[1:]
    if (tool == 'sleep' and len(args) == 1) or (tool == 'wait' and len(args) <= 1):
        return 'wait'
    if tool == 'gh' and args[:2] in (
        ['pr', 'checks'], ['pr', 'view'], ['run', 'list'], ['run', 'view'], ['run', 'watch'],
    ) and not any(arg.startswith('--log') for arg in args):
        return 'pr'
    if tool == 'agent-kit' and args[:2] == ['heavy', 'status']:
        return 'heavy'
    if tool == 'paseo' and args[:1] in (['inspect'], ['ls']):
        return 'agent'
    return None


def polling_kind(item):
    detail = item.get('detail')
    if isinstance(detail, dict) and detail.get('type') == 'shell':
        kinds = [command_kind(step) for step in shell_steps(detail.get('command'))]
        meaningful = set(kinds) - {'wait'}
        if kinds and None not in kinds and len(meaningful) <= 1:
            return next(iter(meaningful), 'wait')
    if item.get('name') in ('wait_agent', 'mcp__paseo__get_agent_status', 'get_agent_status'):
        return 'agent'
    return None


def detect(identifier, since, deadline):
    seconds = min(1.0, deadline - monotonic())
    if seconds <= 0:
        return None
    row = liveness.paseo_json(['logs', identifier, '--tail', str(CALL_LIMIT), '--filter', 'tools',
                               '--since', since, '--json'], seconds=seconds, limit=256 * 1024)
    if row.get('agentId') != identifier or not isinstance(row.get('items'), list):
        return None
    calls = {}
    for item in row['items'][-CALL_LIMIT:]:
        if (isinstance(item, dict) and item.get('type') == 'tool_call'
                and isinstance(item.get('callId'), str) and item['callId']):
            calls[item['callId']] = item
    kinds = Counter(kind for item in calls.values() if (kind := polling_kind(item)))
    total, polling = len(calls), sum(kinds.values())
    if total < MINIMUM_CALLS or polling * 4 < total * 3 or max(kinds.values(), default=0) < 3:
        return None
    return polling, total, next((kind for kind, _ in kinds.most_common() if kind != 'wait'), 'wait')


def candidates(owners, deadline):
    records = {}
    ambiguous = set()
    for path in liveness.agent_directory().rglob('*.json'):
        if monotonic() >= deadline:
            break
        identifier = path.stem
        if not store.AGENT_ID.fullmatch(identifier):
            continue
        row = liveness.raw_record(path, identifier)
        if not row:
            continue
        if identifier in records:
            ambiguous.add(identifier)
        records[identifier] = row
    for identifier, row in sorted(records.items()):
        if identifier in ambiguous or row.get('archivedAt') or row.get('archived'):
            continue
        status = row.get('status') or row.get('lastStatus')
        if not isinstance(status, str) or status not in liveness.LIVE_STATUSES:
            continue
        labels = row.get('labels')
        parent = row.get('parentAgentId')
        if not parent and isinstance(labels, dict):
            parent = labels.get('paseo.parent-agent-id') or labels.get('parent')
        if not isinstance(parent, str) or not store.AGENT_ID.fullmatch(parent) or parent == identifier:
            continue
        lanes = owners.get(identifier) or owners.get(parent, [])
        label = labels.get('deliverable') if isinstance(labels, dict) else None
        if isinstance(label, str):
            lanes = [lane for lane in lanes if lane[1] == label]
        if len(lanes) == 1:
            yield identifier, parent, lanes[0]


def findings(boards, timestamp):
    owners = defaultdict(list)
    for board in boards:
        for deliverable, item in board['items'].items():
            owner = item.get('owner')
            if item['status'] in OPEN_STATUSES and isinstance(owner, str):
                owners[owner.removeprefix('paseo:')].append((board['repository']['repository_key'], deliverable))
    result = defaultdict(list)
    if not owners:
        return result

    since = (timestamp - timedelta(minutes=WINDOW_MINUTES)).isoformat()
    started = monotonic()
    deadline = started + REPORT_SECONDS
    for index, (identifier, parent, lane) in enumerate(candidates(owners, started + SCAN_SECONDS)):
        if index >= AGENT_LIMIT or monotonic() >= deadline:
            break
        detected = detect(identifier, since, deadline)
        if detected is None or monotonic() >= deadline:
            continue
        live = liveness.paseo_json(['inspect', identifier, '--json'],
                                   seconds=min(1., deadline - monotonic()))
        status = {str(key).lower(): value for key, value in live.items()}
        if (status.get('id') != identifier or status.get('status') != 'running'
                or status.get('archived') or status.get('archivedat')):
            continue
        supervisor = status.get('parentagentid') or parent
        if not isinstance(supervisor, str) or not store.AGENT_ID.fullmatch(supervisor) or supervisor == identifier:
            continue
        if identifier not in owners and supervisor != parent:
            continue
        polling, total, kind = detected
        command = {
            'pr': 'agent-kit pr-watch --repo OWNER/REPO --pr NUMBER',
            'heavy': 'agent-kit heavy CLASS --background --notify "$PASEO_AGENT_ID" -- COMMAND',
            'wait': 'agent-kit heavy CLASS --background --notify "$PASEO_AGENT_ID" -- COMMAND',
        }.get(kind)
        repository, deliverable = lane
        result[repository].append(dict(code='agent_polling', deliverable=deliverable, agent=identifier,
                                       supervisor=supervisor, window_minutes=WINDOW_MINUTES, kind=kind,
                                       polling_calls=polling, sampled_calls=total, suggested_command=command,
                                       suggested_action=('Use the delegated agent completion callback.'
                                                         if kind == 'agent' else 'Register the notifier and end the turn.')))
    return result
