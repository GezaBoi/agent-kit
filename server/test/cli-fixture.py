"""Interactive fixture driver for the public agent-kit board server CLI."""
import errno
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
        raise AssertionError(f'Unexpected exit from board {args[0]} {args[1]}')
    return result.stdout if succeeds else result.stdout + result.stderr


def link(repo, env, origin, project, secret, disclosures, person=None):
    pid, fd = pty.fork()
    if pid == 0:
        os.chdir(repo)
        args = [str(CLI), 'board', 'server', 'link', origin, '--org', 'org-alpha',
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
    events = json.loads(command(repo, env, 'server', 'internal', 'events', '--source', binding['source'], '--json'))
    event, = events['events']
    assert event['intent'] == 'decision' and event['question'] == 'race'
    assert 'feedback' not in event
    authorize = ('server', 'internal', 'authorize', '--source', binding['source'],
                 '--sequence', str(event['sequence']))
    assert json.loads(command(repo, env, *authorize, '--json')) == {
        'authorized': True, 'consentRevision': event['consentRevision'],
    }
    assert json.loads(command(repo, env, *authorize, '--deliverable', 'work', '--event', 'a' * 64, '--json')) == {
        'authorized': False,
    }
    revision = json.loads(command(repo, env, 'show', 'work', '--json'))['item']['updated_at']
    command(repo, env, 'answer', 'work', 'race', '--text', 'Local choice', '--by', 'Fixture owner')
    payload = json.dumps({
        'text': event['text'], 'by': 'Fixture owner',
        'remote': {'event': 'a' * 64, 'source': binding['source'], 'actor': event['actor'],
                   'version': event['questionVersion'], 'source_person': event['sourcePerson'],
                   'authority': event['authorityKind'], 'consent_revision': event['consentRevision']},
        'delivery_plan': [{'kind': 'primary', 'agentId': 'fixture-agent', 'workspaceId': 'fixture',
                           'title': 'Asker', 'message': event['text']}],
    })
    assert 'deliverable changed' in command(repo, env, 'answer', 'work', 'race', '--payload-stdin',
                                           '--repository-key', repository_key, '--if-updated-at', revision,
                                           succeeds=False, payload=payload)
    item = json.loads(command(repo, env, 'show', 'work', '--json'))['item']
    assert next(row for row in item['questions'] if row['id'] == 'race')['answer']['text'] == 'Local choice'
    assert not any(row['id'] == 'a' * 64 for row in item['delivery_receipts'])
    command(repo, env, 'server', 'internal', 'ack', '--source', binding['source'],
            '--sequence', str(event['sequence']), '--outcome', 'answered_locally', '--json')
    command(repo, env, 'server', 'push')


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
            elif line.strip() == 'contact-privacy':
                original = state_file.read_bytes()
                try:
                    for handle in ('partner@example.test', '@fixture-partner', '+1 (202) 555-0142'):
                        # Reproduce previously saved contact details without relying on ask to accept them.
                        legacy = json.loads(original)
                        legacy['items']['work']['questions'][0]['text'] += ' Contact ' + handle
                        state_file.write_text(json.dumps(legacy))
                        error = command(first, env, 'server', 'push', succeeds=False)
                        assert 'contact details' in error and handle not in error
                        status = json.loads(command(first, env, 'server', 'internal', 'push', '--json'))
                        assert status['reason'] == 'contact-details' and handle not in json.dumps(status)
                finally:
                    state_file.write_bytes(original)
                assert 'revision 2' in command(first, env, 'server', 'push')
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
    main()
