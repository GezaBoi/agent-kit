"""Interactive fixture driver for the public agent-kit board server CLI."""
import errno
import hashlib
import json
import os
from pathlib import Path
import pty
import select
import subprocess
import sys
import tempfile
import time

CLI = Path(__file__).resolve().parents[2] / 'agent-kit'


def command(repo, env, *args, succeeds=True, payload=None):
    result = subprocess.run([CLI, 'board', *args], env=env, cwd=repo, capture_output=True, timeout=15, text=True,
                            input=payload)
    if (result.returncode == 0) != succeeds:
        # Keep command failures free of fixture credentials.
        raise AssertionError(f'Unexpected exit from board {args[0]} {args[1]} ' +
                             ('(accepted a pending-receipt cursor advance)' if args[:3] == ('server', 'internal', 'ack') else ''))
    return result.stdout if succeeds else result.stdout + result.stderr


def link(repo, env, origin, project, secret, disclosures, person=None, org='org-alpha'):
    pid, fd = pty.fork()
    if pid == 0:
        os.chdir(repo)
        args = [str(CLI), 'board', 'server', 'link', origin, '--org', org,
                '--project', project, '--machine', 'machine-alpha', '--credential-file', '--test-loopback']
        if person:
            args.extend(('--server-person', person))
        os.execve(CLI, args, env)
    pending = b''
    expected = [(b'[y/N] ', b'y\n'), (b'Server token: ', secret.encode('ascii') + b'\n')]
    try:
        until = time.monotonic() + 15
        while time.monotonic() < until:
            if not select.select([fd], [], [], until - time.monotonic())[0]:
                break
            try:
                segment = os.read(fd, 4096)
            except OSError as exc:
                if exc.errno != errno.EIO:
                    raise
                break
            if not segment:
                break
            pending += segment
            if expected and expected[0][0] in pending:
                _, answer = expected.pop(0)
                os.write(fd, answer)
        else:
            raise TimeoutError('fixture link did not complete')
        if expected or b'Linked.' not in pending:
            raise AssertionError('fixture link did not complete')
        for label in disclosures:
            assert label.encode('utf-8') in pending, f'link did not disclose {label}'
    finally:
        os.close(fd)
        _, status = os.waitpid(pid, 0)
    if status:
        raise AssertionError('fixture link exited unsuccessfully')


def repo_at(base, name):
    repo = base / name
    repo.mkdir()
    subprocess.run(['git', 'init', '-q', '-b', 'main'], cwd=repo, check=True)
    (repo / 'agent-kit.toml').write_text('[orchestrator]\nowner = "Fixture owner"\n')
    return repo


def outside_request(repo, env, name):
    caller = {**env, 'PASEO_AGENT_ID': 'fixture-agent', 'PASEO_HOME': str(repo / '.paseo-test')}
    result = command(repo, caller, 'person-request', 'work', '--name', name, '--json')
    return json.loads(result)['question']['id']


def register_outside_person(repo, env, question):
    command(repo, env, 'with-owner', 'work', question)
    command(repo, env, 'answer', 'work', question, '--text', 'Create', '--by', 'Fixture owner')
    command(repo, env, 'person-confirm', 'work', question)


def answer_race(repo, env, binding, repository_key):
    source = binding['source']
    legacy = ('server', 'internal')
    generation = hashlib.sha256(json.dumps([binding.get('generation'), binding['account']],
                                             separators=(',', ':')).encode()).hexdigest()
    base = (*legacy, 'events', '--source', source, '--json')
    options = ('--generation', generation) if binding.get('receipt_version') else ()
    event, = json.loads(command(repo, env, *base, *options))['events']
    assert event['intent'] == 'decision' and event['question'] == 'race'
    assert 'feedback' not in event
    sequence = str(event['sequence'])
    # Seed the shape saved by old clients. A pending receipt must never authorize cursor advance.
    state = Path(env['XDG_STATE_HOME']) / 'agent-kit' / 'board' / (repository_key + '.json')
    saved = json.loads(state.read_text())
    old = hashlib.sha256(json.dumps(['work-board-answer', binding['origin'], repository_key, source, event['sequence']],
                                     separators=(',', ':')).encode()).hexdigest()
    item = saved['items']['work']
    item.setdefault('delivery_receipts', []).append({
        'id': old, 'kind': 'answer', 'question_id': 'race',
        'recipients': [{'kind': 'primary', 'agentId': 'fixture-agent', 'workspaceId': 'fixture',
                        'title': 'Asker', 'message': 'Pending fixture delivery', 'status': 'pending'}],
    })
    state.write_text(json.dumps(saved))
    blind = (*legacy, 'ack', '--source', source, '--sequence', sequence, '--json')
    refused = command(repo, env, *blind, succeeds=False)
    assert 'invalid relay event reference' in refused, 'old cursor advance requires a terminal receipt'
    if not options:
        raise AssertionError('expected bound relay support after rejecting the old operation')
    bound = ('--source', source, *options, '--reference', event['reference'], '--sequence', sequence)
    assert 'terminal receipt' in command(repo, env, *legacy, 'ack', *bound, '--json', succeeds=False)
    # Clear the fixture-only old receipt, then record a real local answer and reconcile via the bound session.
    item['delivery_receipts'].pop()
    state.write_text(json.dumps(saved))
    command(repo, env, 'answer', 'work', 'race', '--text', 'Local choice', '--by', 'Fixture owner')
    frame = {'event': event, 'durable': True, 'daemon': 'fixture', 'plan': None, 'revision': None}
    assert json.loads(command(repo, env, *legacy, 'delivery-session', *bound, payload=json.dumps(frame) + '\n')) == {
        'reserved': False,
    }
    assert json.loads(command(repo, env, *legacy, 'ack', *bound, '--json'))['cursor'] == event['sequence']
    command(repo, env, 'server', 'push')


def receipt_cutover():
    fixture = json.loads(sys.stdin.readline())
    with tempfile.TemporaryDirectory(prefix='board-receipt-cutover-') as temp:
        base = Path(temp)
        repo = repo_at(base, 'repo')
        env = {**os.environ, 'XDG_STATE_HOME': str(base / 'state'), 'AGENT_KIT_CONFIG_HOME': str(base / 'config'),
               'PASEO_HOME': str(base / 'paseo'), 'PASEO_AGENT_ID': '', 'AGENT_KIT_BOARD_REMINDER_AUTOSTART': '0'}
        command(repo, env, 'add', 'Migration fixture', '--deliverable', 'work')
        key = json.loads(command(repo, env, 'list', '--json'))['repository_key']
        link(repo, env, fixture['origin'], fixture['project'], fixture['token'], (), fixture['person'])
        sidecar = base / 'state' / 'agent-kit' / 'board-server' / (key + '.json')
        binding = json.loads(sidecar.read_text())
        # Exact pre-cutover local link shape, including an acknowledged legacy position.
        binding.pop('generation')
        binding.update(source=fixture['source'], revision=1, routing_version=2, answer_cursor=2)
        sidecar.write_text(json.dumps(binding))
        command(repo, env, 'server', 'push')
        binding = json.loads(sidecar.read_text())
        assert binding['receipt_version'] == 1 and binding['answer_cursor'] == 0
        generation = hashlib.sha256(json.dumps([binding['generation'], binding['account']], separators=(',', ':')).encode()).hexdigest()
        flags = ('--source', binding['source'], '--generation', generation, '--json')
        statuses = []
        for sequence in (1, 2, 4, 5, 6):
            batch = json.loads(command(repo, env, 'server', 'internal', 'events', *flags))
            event, = batch['events']
            assert event['sequence'] == sequence and event['reconcileOnly'] is True
            assert event.keys() == {'org', 'project', 'source', 'sequence', 'reference', 'status', 'reconcileOnly'}
            where = (*flags, '--reference', event['reference'], '--sequence', str(sequence))
            frame = {'event': event, 'durable': True, 'daemon': 'fixture', 'plan': None, 'revision': None}
            assert json.loads(command(repo, env, 'server', 'internal', 'delivery-session', *where,
                                      payload=json.dumps(frame) + '\n')) == {'reserved': False}
            assert json.loads(command(repo, env, 'server', 'internal', 'ack', *where))['cursor'] == sequence
            statuses.append([sequence, event['status']])
        assert json.loads(command(repo, env, 'server', 'internal', 'events', *flags))['events'] == []
        item = json.loads(command(repo, env, 'show', 'work', '--json'))['item']
        assert not item['questions'] and not item['delivery_receipts']
        print(json.dumps(statuses))


def erasure_resync():
    fixture = json.loads(sys.stdin.readline())
    with tempfile.TemporaryDirectory(prefix='board-erasure-resync-') as temp:
        base = Path(temp)
        repo = repo_at(base, 'repo')
        env = {**os.environ, 'XDG_STATE_HOME': str(base / 'state'), 'AGENT_KIT_CONFIG_HOME': str(base / 'config'),
               'PASEO_HOME': str(base / 'paseo'), 'PASEO_AGENT_ID': '', 'AGENT_KIT_BOARD_REMINDER_AUTOSTART': '0'}
        command(repo, env, 'add', 'Initial title', '--deliverable', 'work')
        command(repo, env, 'ask', 'work', 'Contact (sample.person).', '--id', 'historic', '--by', 'fixture-asker')
        command(repo, env, 'ask', 'work', 'Keep the clean question?', '--id', 'clean', '--by', 'fixture-asker')
        key = json.loads(command(repo, env, 'list', '--json'))['repository_key']
        link(repo, env, fixture['origin'], fixture['project'], fixture['token'], (), fixture['person'], fixture['org'])
        sidecar = base / 'state' / 'agent-kit' / 'board-server' / (key + '.json')
        binding = json.loads(sidecar.read_text())
        binding.update(source=fixture['source'], machine='Machine of sample.person.')
        sidecar.write_text(json.dumps(binding))
        def push():
            return json.loads(command(repo, env, 'server', 'internal', 'push', '--json'))
        assert push()['reason'] is None
        print('uploaded', flush=True)
        assert sys.stdin.readline().strip() == 'continue'
        unchanged = push()
        assert unchanged['reason'] is None and unchanged['erasure_pending'] is True
        # A failed local write of the indication must recover from the same
        # authenticated status read with the saved snapshot fingerprint intact.
        binding = json.loads(sidecar.read_text())
        binding.pop('erasure_revision')
        sidecar.write_text(json.dumps(binding))
        assert json.loads(command(repo, env, 'server', 'status', '--json'))['erasure_pending'] is True
        print('unchanged', flush=True)
        assert sys.stdin.readline().strip() == 'continue'
        state = sidecar.parent.parent / 'board' / sidecar.name
        board = json.loads(state.read_text())
        board['items']['work']['title'] = 'Changed title'
        state.write_text(json.dumps(board))
        assert push()['reason'] is None
        print('changed', flush=True)
        assert sys.stdin.readline().strip() == 'continue'
        board['items']['work']['title'] = 'Changed again'
        state.write_text(json.dumps(board))
        assert push()['reason'] is None
        print('changed again', flush=True)
        assert sys.stdin.readline().strip() == 'continue'
        binding = json.loads(sidecar.read_text())
        binding['machine'] = 'Clean changed machine'
        sidecar.write_text(json.dumps(binding))
        result = push()
        assert result['reason'] is None and result['erasure_pending'] is True
        print('machine changed', flush=True)
        assert sys.stdin.readline().strip() == 'continue'
        before = json.loads(state.read_text())
        assert 'sample.person' in json.dumps(before)
        binding = json.loads(sidecar.read_text())
        binding['machine'] = 'Local machine (sample.person).'
        sidecar.write_text(json.dumps(binding))
        clean_text = before['items']['work']['questions'][1]['text']
        before['items']['work']['questions'][1]['text'] = ' '.join(f'clean{i}' for i in range(110))
        state.write_text(json.dumps(before))
        exact_board, exact_link = state.read_bytes(), sidecar.read_bytes()
        failure = command(repo, env, 'server', 'cleanup', '--json', succeeds=False)
        assert 'cleanup check' in failure and 'sample.person' not in failure
        assert state.read_bytes() == exact_board and sidecar.read_bytes() == exact_link
        before['items']['work']['questions'][1]['text'] = clean_text
        state.write_text(json.dumps(before))
        result = json.loads(command(repo, env, 'server', 'cleanup', '--json'))
        assert result == {'redacted': 3, 'pending': False}, result
        after = json.loads(state.read_text())
        assert 'sample.person' not in json.dumps(after)
        for field in ('id', 'global_id', 'asked_by', 'asked_at'):
            assert after['items']['work']['questions'][0][field] == before['items']['work']['questions'][0][field]
        assert after['items']['work']['questions'][1] == before['items']['work']['questions'][1]
        assert json.loads(sidecar.read_text())['machine'] == 'Name withheld'
        assert json.loads(command(repo, env, 'server', 'status', '--json'))['erasure_pending'] is False
        assert json.loads(command(repo, env, 'server', 'cleanup', '--json'))['redacted'] == 0
        assert json.loads(state.read_text()) == after
        print('owner cleaned', flush=True)


def owner_projection():
    fixture = json.loads(sys.stdin.readline())
    with tempfile.TemporaryDirectory(prefix='board-owner-projection-') as temp:
        base = Path(temp)
        repo = repo_at(base, 'repo')
        env = {**os.environ, 'XDG_STATE_HOME': str(base / 'state'), 'AGENT_KIT_CONFIG_HOME': str(base / 'config'),
               'PASEO_HOME': str(base / 'paseo'), 'PASEO_AGENT_ID': '', 'AGENT_KIT_BOARD_REMINDER_AUTOSTART': '0'}
        label = fixture['label']
        command(repo, env, 'add', 'Initial title', '--deliverable', 'work')
        key = json.loads(command(repo, env, 'list', '--json'))['repository_key']
        link(repo, env, fixture['origin'], fixture['project'], fixture['token'], (), fixture['person'], fixture['org'])
        sidecar = base / 'state' / 'agent-kit' / 'board-server' / (key + '.json')
        binding = json.loads(sidecar.read_text())
        binding['source'] = fixture['source']
        sidecar.write_text(json.dumps(binding))
        command(repo, env, 'server', 'push')
        command(repo, env, 'ask', 'work', 'Ask (' + label + ') before proceeding?',
                '--id', 'historic', '--by', 'fixture-asker')
        command(repo, env, 'ask', 'work', 'Keep Fixture Juno. and prefix-fixture-asker?',
                '--id', 'clean', '--by', 'clean-asker', '--choice', 'Proceed',
                '--to', fixture['person'], '--requester', fixture['person'])
        state = base / 'state' / 'agent-kit' / 'board' / (key + '.json')
        board = json.loads(state.read_text())
        question = board['items']['work']['questions'][0]
        question['asker_identity'] = {'kind': 'agent', 'id': 'fixture-asker', 'name': label,
                                      'on_behalf_of': {'kind': 'person', 'id': fixture['person']}}
        board['items']['work']['checklist'].extend([
            {'id': 'structural', 'kind': 'finding', 'text': 'Leave the audit intact', 'status': 'done', 'assignee': None,
             'completed_by': 'fixture-asker', 'flagged_by': 'fixture-asker',
             'completed_by_identity': {'kind': 'agent', 'id': 'fixture-asker',
                                       'on_behalf_of': {'kind': 'person', 'id': fixture['person']}}},
            {'id': 'display', 'kind': 'finding', 'text': 'Redact the historical display', 'status': 'done', 'assignee': None,
             'completed_by': label, 'completed_by_identity': {'kind': 'owner', 'name': label}},
        ])
        state.write_text(json.dumps(board))
        command(repo, env, 'server', 'push')
        print('published', flush=True)
        assert sys.stdin.readline().strip() == 'continue'
        board['items']['work']['title'] = 'Changed title'
        state.write_text(json.dumps(board))
        command(repo, env, 'server', 'push')
        print('re-uploaded', flush=True)
        assert sys.stdin.readline().strip() == 'continue'
        result = json.loads(command(repo, env, 'server', 'cleanup', '--json'))
        assert result['pending'] is False
        after = json.loads(state.read_text())
        edited, clean = after['items']['work']['questions']
        assert edited['text'] == 'deleted person'
        assert edited['asked_by'] == question['asked_by'], 'owner cleanup changed the stored asker route'
        assert edited['asker_identity'] == {**question['asker_identity'], 'name': 'deleted person'}
        assert clean == board['items']['work']['questions'][1]
        assert after['items']['work']['checklist'][0] == board['items']['work']['checklist'][0]
        assert after['items']['work']['checklist'][1]['completed_by'] == 'deleted person'

        def actor_coordinates(value, path=()):
            if isinstance(value, dict):
                for field, child in value.items():
                    if (field == 'id' and value.get('kind') in ('agent', 'person')
                            or field in ('asked_by', 'flagged_by')
                            or field == 'completed_by' and path[-1] == 0):
                        yield path + (field,), child
                    if field != 'ext':
                        yield from actor_coordinates(child, path + (field,))
            elif isinstance(value, list):
                for index, child in enumerate(value):
                    yield from actor_coordinates(child, path + (index,))
        assert list(actor_coordinates(board)) == list(actor_coordinates(after))
        print('owner cleaned', flush=True)
        assert sys.stdin.readline().strip() == 'continue'
        binding = json.loads(sidecar.read_text())
        where, reserved = mirror_session(repo, env, binding, 1, 'accepted', 'clean-asker')
        assert reserved['reserved']
        assert json.loads(command(repo, env, 'server', 'internal', 'ack', *where, '--json'))['cursor'] == 1
        print('clean routed', flush=True)


def changed_paths(before, after, path=()):
    if isinstance(before, dict) and isinstance(after, dict):
        for key in before.keys() | after.keys():
            if key not in before or key not in after:
                yield path + (key,)
            else:
                yield from changed_paths(before[key], after[key], path + (key,))
    elif isinstance(before, list) and isinstance(after, list) and len(before) == len(after):
        for index, (old, new) in enumerate(zip(before, after)):
            yield from changed_paths(old, new, path + (index,))
    elif before != after:
        yield path


def schema_cleanup():
    fixture = json.loads(sys.stdin.readline())
    with tempfile.TemporaryDirectory(prefix='board-schema-cleanup-') as temp:
        base = Path(temp)
        repo = repo_at(base, 'repo')
        env = {**os.environ, 'XDG_STATE_HOME': str(base / 'state'), 'AGENT_KIT_CONFIG_HOME': str(base / 'config'),
               'PASEO_HOME': str(base / 'paseo'), 'PASEO_AGENT_ID': '', 'AGENT_KIT_BOARD_REMINDER_AUTOSTART': '0'}
        label = fixture['label']
        command(repo, env, 'add', 'Initial title', '--deliverable', 'work')
        if fixture['scenario'] == 'symbols':
            command(repo, env, 'ask', 'work', 'Consult ' + fixture['spelling'] + '. before filing.',
                    '--id', 'historic', '--by', 'fixture-asker')
            command(repo, env, 'ask', 'work', 'Keep the clean question?', '--id', 'clean', '--by', 'fixture-asker')
        else:
            for slug in ('origin', 'project_ref'):
                command(repo, env, 'goal', 'create', 'Coordinate goal', '--id', slug)
                command(repo, env, 'add', 'Coordinate work', '--deliverable', slug, '--goal-id', slug)
                command(repo, env, 'ask', slug, 'Ask (' + label + ') before going on?',
                        '--id', 'historic', '--by', 'fixture-asker')
        key = json.loads(command(repo, env, 'list', '--json'))['repository_key']
        sidecar = base / 'state' / 'agent-kit' / 'board-server' / (key + '.json')
        state = sidecar.parent.parent / 'board' / sidecar.name
        board = json.loads(state.read_text())
        if fixture['scenario'] == 'slugs':
            board['ext'] = {'x-fixture': {'adapter_lines': fixture['safeLines']}}
            for slug in ('origin', 'project_ref'):
                item, goal = board['items'][slug], board['goals'][slug]
                goal['title'] = 'Goal with ' + label
                item['title'] = 'Work with ' + label
                item['questions'][0]['asker_identity'] = {
                    'kind': 'agent', 'id': 'fixture-asker' if slug == 'origin' else None, 'name': label,
                    'on_behalf_of': {'kind': 'person', 'id': fixture['person']},
                }
                for record in (item, goal):
                    record['origin'] = {'host': 'fixture.test', 'repository': 'fixture/work'}
                    record['project_ref'] = {'id': 'fixture-project', 'repository': 'fixture/work'}
            state.write_text(json.dumps(board))
        link(repo, env, fixture['origin'], fixture['project'], fixture['token'], (), fixture['person'], fixture['org'])
        binding = json.loads(sidecar.read_text())
        binding['source'] = fixture['source']
        sidecar.write_text(json.dumps(binding))
        command(repo, env, 'server', 'push')
        print('published', flush=True)
        assert sys.stdin.readline().strip() == 'continue'
        if fixture['scenario'] == 'symbols':
            board = json.loads(state.read_text())
            board['items']['work']['title'] = 'Changed title'
            state.write_text(json.dumps(board))
            command(repo, env, 'server', 'push')
            print('re-uploaded', flush=True)
            assert sys.stdin.readline().strip() == 'continue'
        board = json.loads(state.read_text())
        result = json.loads(command(repo, env, 'server', 'cleanup', '--json'))
        after = json.loads(state.read_text())
        deliverables = ('work',) if fixture['scenario'] == 'symbols' else ('origin', 'project_ref')
        for deliverable in deliverables:
            activity, = (row for row in board['items'][deliverable]['activity']
                         if row['text'].startswith('Asked historic:'))
            activity['text'] = 'deleted person'
        if fixture['scenario'] == 'symbols':
            board['items']['work']['questions'][0]['text'] = 'deleted person'
            assert after == board, ('real owner cleanup left the erased symbol span', result,
                                    list(changed_paths(board, after)))
            assert result == {'redacted': 2, 'pending': False}
        else:
            for slug in ('origin', 'project_ref'):
                board['items'][slug]['title'] = board['goals'][slug]['title'] = 'deleted person'
                question = board['items'][slug]['questions'][0]
                question['text'] = question['asker_identity']['name'] = 'deleted person'
            assert after == board, ('real owner cleanup left matched display fields under valid map slugs', result,
                                    list(changed_paths(board, after)))
            assert result == {'redacted': 10, 'pending': False}
        print('owner cleaned', flush=True)
        if fixture['scenario'] == 'slugs':
            assert sys.stdin.readline().strip() == 'continue'
            for reason in ('undeclared', 'ambiguous', 'stored-version'):
                candidate = json.loads(json.dumps(after))
                target = candidate['items']['origin']
                if reason == 'undeclared':
                    target['historic_record'] = {'message': 'Archive for ' + label}
                elif reason == 'ambiguous':
                    target['owner_identity'] = {'kind': 'legacy', 'raw': label}
                else:
                    candidate['version'] = 1
                    candidate['goals']['origin']['title'] = 'Historical extra goal for ' + label
                candidate['items']['project_ref']['title'] = 'Another edit for ' + label
                state.write_text(json.dumps(candidate))
                before = state.read_bytes()
                for _ in range(2):
                    result = json.loads(command(repo, env, 'server', 'cleanup', '--json'))
                    assert result == {'redacted': 0, 'pending': True}
                    assert state.read_bytes() == before
                    assert 'erasure_cleaned_snapshot' not in json.loads(sidecar.read_text())
                    status = json.loads(command(repo, env, 'server', 'status', '--json'))
                    assert status['erasure_pending'] is True
            print('unsupported pending', flush=True)


def mirror_session(repo, env, binding, sequence, outcome, asker='fixture-asker'):
    generation = hashlib.sha256(json.dumps([binding['generation'], binding['account']],
                                         separators=(',', ':')).encode()).hexdigest()
    flags = ('--source', binding['source'], '--generation', generation)
    cli = ('server', 'internal')
    event, = json.loads(command(repo, env, *cli, 'events', *flags, '--json'))['events']
    assert event['sequence'] == sequence and event['actor'] == binding['server_person']
    where = (*flags, '--reference', event['reference'], '--sequence', str(sequence))
    item = json.loads(command(repo, env, 'show', 'work', '--json'))['item']
    frame = {'event': event, 'durable': True, 'daemon': 'fixture', 'revision': item['updated_at'],
             'plan': None if outcome is None else {
                 'kind': 'primary', 'agentId': asker, 'workspaceId': 'fixture-workspace',
                 'title': 'Asker', 'message': 'Proceed with the fixture Decision.',
             }}
    proc = subprocess.Popen([CLI, 'board', *cli, 'delivery-session', *where], env=env, cwd=repo,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        proc.stdin.write(json.dumps(frame) + '\n')
        proc.stdin.flush()
        reserved = json.loads(proc.stdout.readline())
        if outcome is None:
            assert reserved == {'reserved': False}
        else:
            assert reserved['reserved']
            proc.stdin.write(json.dumps({'attempt': reserved['attempt'], 'outcome': outcome}) + '\n')
            proc.stdin.flush()
            assert json.loads(proc.stdout.readline()) == {'terminal': True}
        proc.stdin.close()
        assert proc.wait(timeout=15) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        proc.stdout.close()
    return where, reserved


def receipt_liveness():
    fixture = json.loads(sys.stdin.readline())
    with tempfile.TemporaryDirectory(prefix='board-receipt-liveness-') as temp:
        base = Path(temp)
        repo = repo_at(base, 'repo')
        env = {**os.environ, 'XDG_STATE_HOME': str(base / 'state'), 'AGENT_KIT_CONFIG_HOME': str(base / 'config'),
               'PASEO_HOME': str(base / 'paseo'), 'PASEO_AGENT_ID': '', 'AGENT_KIT_BOARD_REMINDER_AUTOSTART': '0'}
        command(repo, env, 'add', 'Relay fixture', '--deliverable', 'work')
        key = json.loads(command(repo, env, 'list', '--json'))['repository_key']
        link(repo, env, fixture['origin'], fixture['project'], fixture['token'], (), fixture['person'], fixture['org'])
        sidecar = base / 'state' / 'agent-kit' / 'board-server' / (key + '.json')
        binding = json.loads(sidecar.read_text())
        binding['source'] = fixture['source']
        sidecar.write_text(json.dumps(binding))
        command(repo, env, 'server', 'push')
        for question in ('first', 'next'):
            command(repo, env, 'ask', 'work', 'Proceed with ' + question + '?', '--id', question, '--by', 'fixture-asker',
                    '--to', fixture['person'], '--requester', fixture['owner'], '--choice', 'Proceed', '--choice', 'Revise')
        command(repo, env, 'server', 'push')
        binding = json.loads(sidecar.read_text())
        cli = ('server', 'internal')
        print('published', flush=True)
        sent = []
        prior = None
        for sequence in (1, 2, 3):
            assert sys.stdin.readline().strip() == 'continue'
            outcome = {1: 'not_sent', 2: None, 3: 'accepted'}[sequence]
            where, reserved = mirror_session(repo, env, binding, sequence, outcome)
            if outcome == 'accepted':
                sent.append(reserved['messageId'])
            assert json.loads(command(repo, env, *cli, 'ack', *where, '--json'))['cursor'] == sequence
            if sequence == 2:
                # Restart acknowledgement from the persisted block and cursor.
                assert json.loads(command(repo, env, *cli, 'ack', *where, '--json'))['cursor'] == sequence
            saved = json.loads(command(repo, env, 'show', 'work', '--json'))['item']
            first = (saved['questions'][0]['answer'], saved['delivery_receipts'][0])
            if sequence == 1:
                prior = first
                if fixture.get('cleanupLabel'):
                    state = sidecar.parent.parent / 'board' / sidecar.name
                    board = json.loads(state.read_text())
                    ledger = board['_relay_receipts']
                    board['ext'] = {'x-fixture': {'description': fixture['cleanupLabel']}}
                    state.write_text(json.dumps(board))
                    print('ready for erasure', flush=True)
                    assert sys.stdin.readline().strip() == 'continue'
                    cleaned = json.loads(command(repo, env, 'server', 'cleanup', '--json'))
                    assert cleaned == {'redacted': 1, 'pending': False}
                    result = json.loads(state.read_text())
                    assert result['ext']['x-fixture']['description'] == 'deleted person'
                    assert result['_relay_receipts'] == ledger, 'owner cleanup changed unrelated proof lineage'
                    assert result['items']['work']['delivery_receipts'] == board['items']['work']['delivery_receipts']
            else:
                assert first == prior
                assert sum('second Work Board Decision was blocked' in row['text'] for row in saved['activity']) == 1
            print(sequence, flush=True)
        assert len(sent) == 1


def main():
    a, b = json.loads(sys.stdin.readline())
    with tempfile.TemporaryDirectory(prefix='board-mirror-fixture-') as temp:
        base = Path(temp)
        env = {**os.environ, 'XDG_STATE_HOME': str(base / 'state'), 'AGENT_KIT_CONFIG_HOME': str(base / 'config'),
               'AGENT_KIT_BOARD_REMINDER_AUTOSTART': '0'}
        for name in ('PASEO_HOME', 'PASEO_AGENT_ID', 'PASEO_WORKSPACE_ID'):
            env.pop(name, None)
        first = repo_at(base, 'first')
        second = repo_at(base, 'second')
        command(first, env, 'add', 'First fixture', '--deliverable', 'work')
        command(second, env, 'add', 'Second fixture', '--deliverable', 'work')
        register_outside_person(first, env, outside_request(first, env, 'Shipping coordinator'))
        outside_request(first, env, 'Design liaison')
        command(first, env, 'ask', 'work', 'Review the layout?', '--id', 'layout', '--free-text', '--by', 'fixture-agent')
        command(first, env, 'ask', 'work', 'Which approach?', '--id', 'race', '--by', 'fixture-agent',
                '--choice', 'Local choice', '--choice', 'Server choice')
        repository_key = json.loads(command(first, env, 'list', '--json'))['repository_key']
        state_file = base / 'state' / 'agent-kit' / 'board' / (repository_key + '.json')
        board = json.loads(state_file.read_text())
        question = next(row for row in board['items']['work']['questions'] if row['id'] == 'race')
        # A legacy question with a known requester can still be answered locally.
        question['requester_identity'] = {'kind': 'person', 'id': a['person']}
        state_file.write_text(json.dumps(board))
        command(first, env, 'link', 'work', '--design', 'layout')
        design = first / 'design' / 'layout'
        design.mkdir(parents=True)
        (design / 'index.html').write_text('<main>Layout draft</main>')
        (design / 'design.json').write_text(json.dumps({
            'mockups': {'layout': [{'files': ['index.html'], 'screens': {'main': 'index.html'}}]},
        }))
        assert 'not linked' in command(first, env, 'server', 'push', succeeds=False)
        for repo, config in ((first, a), (second, b)):
            disclosures = ('Shipping coordinator (outside person registry)', 'Design liaison (outside person request)')
            link(repo, env, config['origin'], config['project'], config['token'],
                 disclosures if repo == first else (), config.get('person'))
            assert 'No push recorded' in command(repo, env, 'server', 'status')
            if repo == first:
                paused = json.loads(command(repo, env, 'server', 'internal', 'push', '--json'))
                assert paused['reason'] == 'disclosure' and paused['disclosure_includes_mockups']
                assert paused['disclosure_entries'] == ['Mock-up for work / layout']
                assert not paused['disclosure_interactive']
                approved = json.loads(command(repo, env, 'server', 'internal', 'approve', '--json',
                                              '--disclosure', paused['disclosure']))
                assert not approved['reason']
            else:
                assert 'revision 1' in command(repo, env, 'server', 'push')
            assert 'revision 1' in command(repo, env, 'server', 'push')

        command(first, env, 'next', 'work', '--next', 'Changed in first project')
        assert 'revision 2' in command(first, env, 'server', 'push')
        state = base / 'state' / 'agent-kit' / 'board-server'
        bindings = [json.loads(path.read_text()) for path in state.glob('*.json')]
        local = next(binding for binding in bindings if binding['project'] == a['project'])
        assert local['mockup_mode'] == 'static'
        published = local['mockup_refs']
        assert len(published) == 1 and published[0]['question'] == 'layout'
        sources = {binding['project']: binding['source'] for binding in bindings}
        scanned = json.loads(command(first, env, 'server', 'internal', 'scan', '--json'))['links']
        assert {row['checkout']: row['source'] for row in scanned} == {
            str(first.resolve()): sources[a['project']], str(second.resolve()): sources[b['project']],
        }
        for path in state.glob('*.secret'):
            assert path.stat().st_mode & 0o777 == 0o600
        print(json.dumps({'sources': sources, 'attachment': published[0]['hash']}), flush=True)
        for line in sys.stdin:
            if line.strip() == 'conflict':
                assert 'revision conflict' in command(second, env, 'server', 'push', succeeds=False)
            elif line.strip() == 'answer-race':
                answer_race(first, env, local, repository_key)
            elif line.strip() == 'revoked':
                command(first, env, 'waiting', 'work', '--waiting-on', 'Vendor', '--check-in', '1d',
                        '--reason', 'Confirm availability')
                paused = json.loads(command(first, env, 'server', 'internal', 'push', '--json'))
                assert paused['reason'] == 'disclosure' and paused['origin'] == a['origin']
                assert paused['disclosure_entries'] == ['Vendor (outside wait)']
                assert json.loads(command(first, env, 'server', 'status', '--json')) == paused
                request = outside_request(first, env, 'Review partner')
                requested = json.loads(command(first, env, 'server', 'internal', 'push', '--json'))
                assert requested['reason'] == 'disclosure'
                assert set(requested['disclosure_entries']) == {
                    'Vendor (outside wait)', 'Review partner (outside person request)',
                }
                register_outside_person(first, env, request)
                obsolete = json.loads(command(first, env, 'server', 'status', '--json'))
                assert obsolete['disclosure'] is None
                assert 'disclosure changed' in command(first, env, 'server', 'internal', 'approve',
                                                       '--disclosure', requested['disclosure'], succeeds=False)
                command(first, env, 'waiting', 'work', '--waiting-on', 'Partner', '--check-in', '1d',
                        '--reason', 'Confirm availability')
                obsolete = json.loads(command(first, env, 'server', 'status', '--json'))
                assert obsolete['disclosure'] is None and not obsolete['disclosure_entries']
                assert 'disclosure changed' in command(first, env, 'server', 'internal', 'approve',
                                                       '--disclosure', paused['disclosure'], succeeds=False)
                latest = json.loads(command(first, env, 'server', 'internal', 'push', '--json'))
                assert set(latest['disclosure_entries']) == {
                    'Partner (outside wait)', 'Review partner (outside person request)',
                    'Review partner (outside person registry)',
                }
                approved = json.loads(command(first, env, 'server', 'internal', 'approve', '--json',
                                              '--disclosure', latest['disclosure']))
                assert approved['reason'] == 'credential'
                assert 'rejected the credential' in command(first, env, 'server', 'push', succeeds=False)
                command(first, env, 'server', 'unlink', '--keep-remote')
                assert 'not linked' in command(first, env, 'server', 'status')
                assert 'revision conflict' in command(second, env, 'server', 'push', succeeds=False)
            print('ok', flush=True)


if __name__ == '__main__':
    if sys.argv[1:] == ['--receipt-cutover']:
        receipt_cutover()
    elif sys.argv[1:] == ['--erasure-resync']:
        erasure_resync()
    elif sys.argv[1:] == ['--owner-projection']:
        owner_projection()
    elif sys.argv[1:] == ['--schema-cleanup']:
        schema_cleanup()
    elif sys.argv[1:] == ['--receipt-liveness']:
        receipt_liveness()
    else:
        main()
