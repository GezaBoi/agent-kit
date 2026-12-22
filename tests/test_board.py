"""Work-board contract tests through the public runner with isolated local state."""
from concurrent.futures import ThreadPoolExecutor
from base64 import b64decode
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT/'agent-kit'


class BoardTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='board-tests-')
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.state = self.base/'state'
        self.bin = self.base/'bin'
        self.bin.mkdir()
        self.env = {**os.environ, 'XDG_STATE_HOME': str(self.state),
                    'AGENT_KIT_CONFIG_HOME': str(self.base/'config'),
                    'AGENT_KIT_BOARD_REMINDER_AUTOSTART': '0',
                    'PASEO_HOME': str(self.base/'paseo'), 'PASEO_AGENT_ID': 'lead',
                    'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1',
                    'PATH': str(self.bin)+os.pathsep+os.environ['PATH']}
        paseo = self.bin/'paseo'
        paseo.write_text("""#!/bin/sh
if [ "$1" = send ]; then
  if [ "${BOARD_TEST_HEAVY:-}" = 1 ]; then
    [ "$4" = --no-wait ] && [ "$#" = 4 ] || exit 99
  else
    [ "$4" = --behavior ] && [ "$5" = queue ] && [ "$6" = --no-wait ] || exit 99
  fi
  printf '%s\n' "${PASEO_AGENT_ID-unattributed}" >> "$BOARD_TEST_SENDERS"
  printf '%s\t%s\n' "$2" "$3" >> "$BOARD_TEST_SENDS"
  exit 0
fi
[ "$1" = inspect ] && [ "$3" = --json ] || exit 99
case "$2" in
  lead|lead-full)
    [ -z "${BOARD_TEST_PROBE_FAILURE:-}" ] && [ -z "${PASEO_HOST:-}" ] || exit 99
    printf '{"Id":"lead-full","Provider":"codex","Status":"idle","Cwd":"%s","ParentAgentId":"project-orchestrator","Labels":{"role":"Lead","deliverable":"work","project":"wrong"}}' "$BOARD_TEST_AGENT_CWD" ;;
  project-orchestrator) printf '{"Id":"project-orchestrator","Provider":"claude","Cwd":"%s"}' "${BOARD_TEST_ORCHESTRATOR_CWD:-$BOARD_TEST_AGENT_CWD}" ;;
  reviewer|reviewer-full) printf '{"Id":"reviewer-full","Cwd":"%s","Labels":{"role":"Reviewer","deliverable":"work"}}' "${BOARD_TEST_WATCHER_CWD:-}" ;;
  slow) sleep 5 ;;
  malformed) printf 'not json' ;;
  large) head -c 100000 /dev/zero ;;
  *) exit 99 ;;
esac
""")
        self.sends = self.base/'sends'
        self.env['BOARD_TEST_SENDS'] = str(self.sends)
        self.senders = self.base/'senders'
        self.env['BOARD_TEST_SENDERS'] = str(self.senders)
        paseo.chmod(0o700)
        self.repo = self.make_repo('repo')
        self.env['BOARD_TEST_AGENT_CWD'] = str(self.repo)

    def make_repo(self, name):
        repo = self.base/name
        repo.mkdir()
        self.run_cmd('git', 'init', '-q', '-b', 'main', cwd=repo)
        (repo/'agent-kit.toml').write_text('project = "Shared title"\n[orchestrator]\nowner = "Alex"\n')
        self.run_cmd('git', 'add', '--', 'agent-kit.toml', cwd=repo)
        self.run_cmd('git', '-c', 'user.name=Test', '-c', 'user.email=test@example.test',
                     'commit', '-qm', 'Fixture', '--', 'agent-kit.toml', cwd=repo)
        return repo

    def linked(self):
        path = self.base/'linked tree'
        self.run_cmd('git', 'worktree', 'add', '-q', '-b', 'feature', path, cwd=self.repo)
        return path

    def run_cmd(self, *args, cwd=None, env=None, ok=True, input=None, timeout=12):
        proc = subprocess.run(args, cwd=cwd or self.repo, env=env or self.env, input=input,
                              capture_output=True, text=True, timeout=timeout)
        self.assertEqual(proc.returncode == 0, ok, proc.stderr)
        return proc

    def board(self, *args, **kwargs):
        return json.loads(self.run_cmd(CLI, 'board', *args, '--json', **kwargs).stdout)

    def rejected(self, *args, **kwargs):
        proc = self.run_cmd(CLI, 'board', *args, '--json', ok=False, **kwargs)
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(proc.stdout, '')
        return proc.stderr

    def state_file(self):
        key = self.board('list')['repository_key']
        return self.state/'agent-kit'/'board'/(key+'.json')

    def test_export_preserves_persisted_versions_in_linked_worktrees(self):
        missing = self.run_cmd(CLI, 'board', 'export', ok=False)
        self.assertIn('no persisted Work Board', missing.stderr)
        self.board('add', 'Work', '--deliverable', 'work')
        path = self.state_file()
        v2 = json.loads(path.read_text())
        v2['ext'] = {'x-fixture': {'value': ['kept', 2, None]}}
        v1 = {**v2, 'version': 1}
        del v1['goals']
        linked = self.linked()
        for state in (v1, v2):
            with self.subTest(version=state['version']):
                encoded = json.dumps(state)
                path.write_text(encoded)
                response = self.run_cmd(CLI, 'board', 'export', cwd=linked)
                self.assertEqual(json.loads(response.stdout), state)
                self.assertEqual(path.read_text(), encoded)

    def set_legacy_wait_recipient(self, deliverable, name):
        path = self.state_file()
        data = json.loads(path.read_text())
        wait = data['items'][deliverable]['owner_wait']
        wait['for'] = name
        wait.pop('for_identity', None)
        path.write_text(json.dumps(data))

    def test_start_prerequisites_reject_cycles_across_items_and_goal_steps(self):
        self.board('goal', 'create', 'Delivery', '--id', 'delivery')
        self.board('goal', 'create', 'Preparation', '--id', 'preparation')
        self.board('add', 'Ship the guide', '--deliverable', 'work', '--goal-id', 'delivery')
        self.board('add', 'Review the guide', '--deliverable', 'review', '--goal-id', 'preparation')
        step = self.board('goal', 'step', 'add', 'preparation', 'Collect feedback')['step']['id']
        self.board('start-after', 'work', '--step', f'preparation/{step}', '--date', '2000-01-01')
        self.assertIn('Collect feedback', self.rejected('start', 'work', '--next', 'Ship'))
        self.assertIn('cannot form a cycle', self.rejected(
            'goal', 'step', 'start-after', 'preparation', step, '--item', 'work'))
        self.assertIn('start prerequisite', self.rejected('goal', 'step', 'remove', 'preparation', step))
        self.assertIn('start prerequisite', self.rejected('goal', 'step', 'link', 'preparation', step, 'review'))
        self.board('start-after', 'review', '--item', 'work')
        self.assertIn('cannot form a cycle', self.rejected(
            'block', 'work', '--wait-kind', 'dependency', '--depends-on', 'review', '--reason', 'Review is required'))
        self.board('goal', 'step', 'waiting', 'preparation', step, '--waiting-on', 'Vendor',
                   '--check-in', '1d', '--reason', 'Collect notes')
        self.assertIn('unresolved wait', self.rejected('goal', 'step', 'complete', 'preparation', step))
        self.board('goal', 'step', 'clear-wait', 'preparation', step, '--outside')
        self.board('goal', 'step', 'complete', 'preparation', step)
        started = self.board('start', 'work', '--next', 'Ship')['item']
        self.assertEqual(started['status'], 'in_progress')
        self.assertEqual(started['starts_after'][0], {'kind': 'step', 'goal_id': 'preparation', 'step_id': step})

    def test_unqualified_wait_does_not_create_an_owner_task(self):
        self.board('add', 'Verify the guide')
        before = self.state_file().read_bytes()
        self.assertIn('Use board block --wait-kind', self.rejected('waiting', 'work', '--reason', 'Wait for CI'))
        self.assertEqual(self.state_file().read_bytes(), before)
        item = self.board('block', 'work', '--wait-kind', 'ci', '--reason', 'Wait for CI')['item']
        self.assertIsNone(item['owner_wait'])
        self.assertEqual(item['blockers'][0]['kind'], 'ci')
        owner = self.board('waiting', 'work', '--for', 'owner', '--reason', 'Read the report')['item']
        self.assertEqual(owner['owner_wait']['for_identity'], {'kind': 'owner', 'name': 'Alex'})
        self.assertEqual(owner['owner_wait']['for'], 'Alex')
        self.assertTrue(owner['derived']['waiting_on_you'])

    def test_heavy_attaches_failed_job_to_the_item_before_notification(self):
        self.board('add', 'Verify the guide', '--deliverable', 'work')
        env = {**self.env, 'HEAVY_SCHEDULER': '', 'HEAVY_LOG_DIR': str(self.base/'heavy-logs'),
               'HEAVY_STATE_DIR': str(self.base/'heavy-state'), 'BOARD_TEST_HEAVY': '1',
               'AGENT_KIT_NOTIFY_PROBE_WINDOW': '0', 'AGENT_KIT_NOTIFY_RESUME_WAIT': '0'}
        release = self.base/'finish-job'
        command = '''from pathlib import Path
import sys
import time

release = Path(sys.argv[1])
for _ in range(600):
    if release.exists():
        break
    time.sleep(.025)
raise SystemExit(4)
'''
        process = self.run_cmd(CLI, 'heavy', 'unit-test', '--background', '--notify', 'lead-full',
                               '--deliverable', 'work', '--label', 'Documentation tests',
                               '--', sys.executable, '-c', command, release, env=env)
        identifier = json.loads(process.stdout)['notification']
        try:
            for status in ('queued', 'running'):
                self.board('link', 'work', '--job', json.dumps({'label': 'Documentation tests',
                                                                'kind': 'unit-test', 'status': status}))
            jobs = self.board('show', 'work')['item']['jobs']
            tracked, legacy = jobs
            self.assertEqual(tracked['notification_id'], identifier)
            self.assertNotIn('notification_id', legacy)
            self.assertEqual(legacy['status'], 'running')
        finally:
            release.touch()
        self.wait_for_sends(1)
        stored = next(job for job in self.board('show', 'work')['item']['jobs'] if job.get('notification_id') == identifier)
        self.assertEqual(stored['notification_id'], identifier)
        self.assertEqual(stored['label'], 'Documentation tests')
        self.assertEqual(stored['status'], 'failed')
        self.assertEqual(stored['exit_code'], 4)
        self.assertNotIn('log', stored)
        blocked = self.board('block', 'work', '--wait-kind', 'job', '--job', identifier, '--reason', 'Tests must pass')
        self.assertEqual(blocked['item']['blockers'][0]['job_id'], identifier)

    def test_next_check_uses_material_update_time_and_explicit_references(self):
        self.board('add', 'Work', '--deliverable', 'work', '--next', 'Update the guide')
        path = self.state_file()
        stored = json.loads(path.read_text())
        old = '2000-01-01T00:00:00Z'
        stored['items']['work']['_next_at'] = old
        path.write_text(json.dumps(stored))
        self.board('log', 'work', 'Recorded test output')
        unchanged = self.board('next', 'work', 'Update the guide')['item']
        self.assertEqual(datetime.fromisoformat(unchanged['next_updated_at']), datetime.fromisoformat(old))
        findings = self.board('check', '--stale')['findings']
        self.assertIn('next_stale', [row['code'] for row in findings])
        self.assertEqual(self.board('show', 'work', '--next-finding')['next_finding']['code'], 'next_stale')

        question = self.board('ask', 'work', 'Which guide?')['question']
        self.board('next', 'work', 'Use the guide selection', '--next-question', question['id'])
        self.board('answer', 'work', question['id'], '--text', 'Setup guide')
        findings = self.board('check', '--stale')['findings']
        self.assertIn(('next_question_answered', question['id']),
                      [(row['code'], row.get('question_id')) for row in findings])
        self.assertEqual(self.board('show', 'work', '--next-finding')['next_finding']['question_id'], question['id'])

        self.run_cmd('git', 'tag', 'v1.2.3')
        changed = self.board('next', 'work', 'Check the release', '--next-release', '1.2.3')['item']
        self.assertEqual(changed['next_ref'], {'kind': 'release', 'tag': 'v1.2.3'})
        findings = self.board('check', '--stale')['findings']
        self.assertIn(('next_already_released', 'v1.2.3'), [(row['code'], row.get('tag')) for row in findings])
        self.assertEqual(self.board('show', 'work', '--next-finding')['next_finding']['tag'], 'v1.2.3')
        fresh = self.board('next', 'work', 'Write the new example')['item']
        self.assertNotIn('next_ref', fresh)
        self.assertIsNone(self.board('show', 'work', '--next-finding')['next_finding'])
        self.assertFalse(any(row['code'].startswith('next_') for row in self.board('check', '--stale').get('findings', [])))

    def test_checkpoint_next_replaces_saved_evidence_in_reads_and_reminders(self):
        agent = '22222222-2222-4222-8222-222222222222'
        self.agent_record(agent, status='idle', labels={'role': 'Lead'}, cwd=str(self.repo))
        self.agent_record('project-orchestrator', status='idle', labels={'role': 'Orchestrator'}, cwd=str(self.repo))
        self.board('add', 'Open work', '--deliverable', 'work', '--owner', agent)
        self.board('claim', 'work', '--by', agent)
        question = self.board('ask', 'work', 'Which guide?')['question']
        self.board('next', 'work', 'Use the guide selection', '--next-question', question['id'])
        self.board('answer', 'work', question['id'], '--text', 'Setup guide')
        shown = self.board('show', 'work', '--next-finding')
        self.assertEqual(shown['next_finding']['code'], 'next_question_answered')

        path = self.state_file()
        stored = json.loads(path.read_text())
        stored['items']['work']['_next_at'] = '2000-01-01T00:00:00Z'
        path.write_text(json.dumps(stored))
        checkpoint_path = self.state/'agent-kit'/'checkpoints'/(agent+'.json')
        checkpoint = json.loads(self.run_cmd(ROOT/'tools'/'checkpoint', 'schema').stdout)
        description = 'Write the new example'
        checkpoint.update(safety_prelude='Fixture', objective='Update the guide', repository=str(self.repo),
                          branch=shown['item']['branch'], head='abcdef', authority='Fixture',
                          remaining=['Blocker: Await feedback', description])
        self.run_cmd(ROOT/'tools'/'checkpoint', 'write', checkpoint_path, input=json.dumps(checkpoint))
        shown = self.board('show', 'work', '--next-finding')
        self.assertEqual(shown['item']['next'], description)
        self.assertNotIn('next_ref', shown['item'])
        self.assertIsNone(shown['next_finding'])
        self.assertFalse(any(row['code'].startswith('next_') for row in self.board('check', '--stale').get('findings', [])))
        self.assertEqual(self.board('reminders')['check_ins_queued'], 0)

        old = (datetime.now(timezone.utc) - timedelta(days=14)).timestamp()
        os.utime(checkpoint_path, (old, old))
        shown = self.board('show', 'work', '--next-finding')
        finding = shown['next_finding']
        self.assertEqual(finding['code'], 'next_stale')
        self.assertEqual(finding['next'], description)
        self.assertEqual(finding['next_updated_at'], shown['item']['next_updated_at'])
        self.assertIn(finding, [{key: value for key, value in row.items() if key not in ('deliverable', 'goal_id')}
                                for row in self.board('check', '--stale')['findings']])
        self.assertEqual(self.board('reminders')['check_ins_queued'], 1)
        self.assertIn('Confirm the current action', self.wait_for_sends(1)[0])
        self.assertEqual(self.board('reminders')['check_ins_queued'], 0)

    def test_first_material_next_wakes_the_reminder_worker(self):
        self.agent_record('lead-full', status='idle', labels={'role': 'Lead'}, cwd=str(self.repo))
        self.board('add', 'Open work', '--deliverable', 'work')
        self.board('claim', 'work')
        self.assertEqual(self.board('reminders')['check_ins_queued'], 0)
        self.run_cmd('git', 'tag', 'v1.2.3')
        env = {**self.env, 'AGENT_KIT_BOARD_REMINDER_AUTOSTART': '1'}
        self.addCleanup(self.board, 'reminders', '--stop-for', self.env['PASEO_HOME'], env=env)
        self.board('next', 'work', 'Ship the guide', '--next-release', '1.2.3', env=env)
        self.assertIn('lead-full\tWork Board work needs a Next update.', self.wait_for_sends(1)[0])
        self.assertEqual(self.board('reminders')['check_ins_queued'], 0)

    def test_explicit_question_routes_and_follow_up_inheritance(self):
        self.board('add', 'Work', '--deliverable', 'work')
        path = self.state_file()
        binding = path.parent.parent/'board-server'
        binding.mkdir(mode=0o700)
        config = binding/path.name
        config.write_text(json.dumps({
            'origin': 'https://board.example.test', 'org': 'org-alpha', 'project': 'project-beta',
            'machine': 'machine-alpha', 'source': '11111111-1111-4111-8111-111111111111',
            'server_person': 'person-holder', 'account': 'a' * 64, 'storage': 'file', 'revision': 1,
        }))
        config.chmod(0o600)
        legacy = self.board('ask', 'work', 'Legacy decision?', '--with-owner')['question']
        self.assertNotIn('intent', legacy)
        self.assertEqual(legacy['state'], 'with_owner')
        question = self.board('ask', 'work', 'Choose scope', '--intent', 'decision', '--requester',
                              'person-requester', '--to', 'person-holder')['question']
        policy = {
            'intent': 'decision',
            'requester_identity': {'kind': 'person', 'id': 'person-requester'},
            'decision_recipient_identity': {'kind': 'person', 'id': 'person-holder'},
            'decision_authority': 'source_holder',
        }
        self.assertEqual({key: question[key] for key in policy}, policy)
        self.assertEqual(question['state'], 'open')
        self.assertIn('submit the routed Decision on the linked Work Board server card', self.rejected(
            'answer', 'work', question['id'], '--text', 'Agreed'))
        saved = json.loads(path.read_text())
        saved['items']['work']['questions'][-1]['answer'] = {
            'text': 'Agreed', 'by': 'Remote owner', 'at': question['asked_at'], 'intent': 'decision',
        }
        path.write_text(json.dumps(saved))
        follow_up = self.board('ask', 'work', 'Choose timing', '--follow-up', question['id'])['question']
        self.assertEqual({key: follow_up[key] for key in policy}, policy)
        request = self.board('ask', 'work', 'Any suggestions?', '--intent', 'input',
                             '--requester', 'person-requester')['question']
        self.assertEqual(request['intent'], 'input')
        self.assertEqual(request['requester_identity'], policy['requester_identity'])
        self.assertNotIn('decision_recipient_identity', request)
        self.assertNotIn('decision_authority', request)
        self.assertIn('server card', self.rejected('with-owner', 'work', request['id']))
        self.assertIn('server card', self.rejected('answer', 'work', request['id'], '--text', 'Good'))
        vendor = self.board('person-request', 'work', '--name', 'Vendor')['question']
        self.board('with-owner', 'work', vendor['id'])
        self.board('answer', 'work', vendor['id'], '--text', 'Create', '--by', 'Alex')
        self.board('person-confirm', 'work', vendor['id'])
        legacy_wait = self.board('ask', 'work', 'Confirm timing?', '--waiting-on', 'Vendor',
                                 '--check-in', '1d')['question']
        before = path.read_bytes()
        for routed in (follow_up, request):
            for recipient in ('--waiting-on', '--for'):
                with self.subTest(intent=routed['intent'], recipient=recipient):
                    self.assertIn('cannot have an outside wait', self.rejected(
                        'waiting', 'work', '--question', routed['id'], recipient, 'Vendor',
                        '--reason', 'Check timing', '--check-in', '1d'))
                    self.assertEqual(path.read_bytes(), before)
        saved = json.loads(before)
        questions = {row['id']: row for row in saved['items']['work']['questions']}
        questions[request['id']]['outside_wait'] = questions[legacy_wait['id']]['outside_wait']
        path.write_text(json.dumps(saved))
        self.assertIn('no active outside wait', self.rejected(
            'outside-answer', 'work', request['id'], '--text', 'Confirmed'))
        self.board('outside-answer', 'work', legacy_wait['id'], '--text', 'Confirmed')
        self.assertIn('requires --with-owner or --to', self.rejected(
            'ask', 'work', 'New decision?', '--intent', 'decision', '--requester', 'person-requester'))
        self.assertIn('server person ID', self.rejected(
            'ask', 'work', 'Invalid ID?', '--intent', 'input', '--requester', 'person-requester\n'))

    def test_server_answer_records_provenance_and_preserves_a_winning_local_answer(self):
        source = '11111111-1111-4111-8111-111111111111'
        actor = 'person-alpha'
        for deliverable in ('remote', 'local'):
            self.board('add', 'Work', '--deliverable', deliverable)
            self.board('ask', deliverable, 'Proceed?', '--id', 'decision', '--choice', 'Yes', '--choice', 'No')
            self.board('with-owner', deliverable, 'decision')
        path = self.state_file()
        stored = json.loads(path.read_text())
        binding = path.parent.parent/'board-server'
        binding.mkdir(mode=0o700)
        config = binding/path.name
        config.write_text(json.dumps({
            'origin': 'https://board.example.test', 'org': 'org-alpha', 'project': 'project-beta',
            'machine': 'machine-alpha', 'source': source, 'server_person': actor,
            'account': 'a' * 64, 'storage': 'file', 'revision': 1,
        }))
        config.chmod(0o600)

        def submission(deliverable, event):
            stored_item = stored['items'][deliverable]
            question = stored_item['questions'][0]
            identity = ('id', 'global_id', 'asked_by', 'asked_at', 'text', 'choices', 'free_text_allowed')
            parts = [question.get(key) for key in identity]
            parts.append([choice.get('requires_note') is True for choice in question.get('choice_details', [])])
            version = hashlib.sha256(json.dumps(parts, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
            payload = json.dumps({
                'by': 'Alex', 'text': 'Yes',
                'remote': {'source': source, 'actor': actor, 'version': version, 'event': event},
                'delivery_plan': [{'kind': 'primary', 'agentId': 'project-orchestrator', 'workspaceId': 'main',
                                   'title': 'Orchestrator', 'message': 'Proceed.'}],
            })
            command = ('answer', deliverable, 'decision', '--payload-stdin', '--repository-key', path.stem,
                       '--if-updated-at', stored_item['updated_at'])
            return command, payload

        command, payload = submission('remote', 'b' * 64)
        private_payload = json.loads(payload)
        private_payload['text'] = 'Contact partner@example.test'
        self.assertIn('contact details', self.rejected(*command, input=json.dumps(private_payload)))
        accepted = self.board(*command, input=payload)
        answer = accepted['question']['answer']
        self.assertEqual(answer['answered_by'], {'kind': 'person', 'id': actor})
        self.assertEqual(answer['recorded_by'], {'kind': 'agent', 'id': source})
        self.assertEqual(answer['source'], {'channel': 'work-board-server', 'message_ref': 'b' * 64})
        replay = self.board(*command, input=payload)
        self.assertEqual(replay['receipt_id'], accepted['receipt_id'])
        self.assertEqual(len(replay['item']['delivery_receipts']), 1)
        other = self.board('ask', 'remote', 'Proceed next?', '--follow-up', 'decision',
                           '--with-owner')['question']['id']
        before = path.read_bytes()
        redirected = (*command[:2], other, *command[3:])
        self.assertIn('different question', self.rejected(*redirected, input=payload))
        fresh_event = json.loads(payload)
        fresh_event['remote']['event'] = 'd' * 64
        current = self.board('show', 'remote')['item']['updated_at']
        self.assertIn('older question', self.rejected(*redirected[:-1], current,
                      input=json.dumps(fresh_event)))
        self.assertIn('bundled answers require CLI answer text', self.rejected(
            *redirected, '--also', 'decision', input=payload))
        self.assertIn('unrecognized arguments', self.rejected(
            'resolve', 'remote', other, '--note', 'Apply decision', '--payload-stdin', input=payload))
        self.assertEqual(path.read_bytes(), before)

        command, payload = submission('local', 'c' * 64)
        local = self.board('answer', 'local', 'decision', '--text', 'No')['question']['answer']
        self.assertIn('deliverable changed', self.rejected(*command, input=payload))
        retained = self.board('show', 'local')['item']['questions'][0]['answer']
        self.assertEqual(retained, local)
        self.assertNotIn('source', retained)

    def test_server_mockup_feedback_is_idempotent_and_preserves_a_local_answer(self):
        source = '11111111-1111-4111-8111-111111111111'
        actor = 'person-alpha'
        hash_on_server = 'b' * 64
        self.board('add', 'Work', '--deliverable', 'work')
        self.board('ask', 'work', 'Proceed?', '--id', 'decision', '--choice', 'Yes', '--choice', 'No')
        self.board('with-owner', 'work', 'decision')
        self.board('link', 'work', '--design', 'layout')
        design = self.repo / 'design' / 'layout'
        design.mkdir(parents=True)
        raster = design / 'layout.png'
        raster.write_bytes(b64decode(
            'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jR1sAAAAASUVORK5CYII='))
        (design / 'design.json').write_text(json.dumps({'mockups': {'decision': ['layout.png']}}))
        path = self.state_file()
        stored = json.loads(path.read_text())['items']['work']
        question = stored['questions'][0]
        fields = ('id', 'global_id', 'asked_by', 'asked_at', 'text', 'choices', 'free_text_allowed')
        parts = [question.get(key) for key in fields]
        parts.append([choice.get('requires_note') is True for choice in question.get('choice_details', [])])
        version = hashlib.sha256(json.dumps(parts, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
        binding = path.parent.parent / 'board-server'
        binding.mkdir(mode=0o700)
        config = binding / path.name
        config.write_text(json.dumps({
            'origin': 'https://board.example.test', 'org': 'org-alpha', 'project': 'project-beta',
            'machine': 'machine-alpha', 'source': source, 'server_person': actor,
            'account': 'a' * 64, 'storage': 'file', 'revision': 1, 'mockups': 'static',
            'mockup_refs': [{'deliverable': 'work', 'question': 'decision', 'hash': hash_on_server,
                             'input_hash': hashlib.sha256(raster.read_bytes()).hexdigest()}],
        }))
        config.chmod(0o600)
        pins = [{'kind': 'raster', 'attachment_hash': hash_on_server, 'x': 0.25, 'y': 0.75}]
        event = 'c' * 64
        payload = {
            'by': 'Alex',
            'remote': {'source': source, 'actor': actor, 'version': version, 'event': event},
            'feedback': {'comment': 'Increase the spacing', 'pins': pins},
            'delivery_plan': [{'kind': 'primary', 'agentId': 'project-orchestrator', 'workspaceId': 'main',
                               'title': 'Orchestrator', 'message': 'Increase the spacing.'}],
        }
        command = ('answer', 'work', 'decision', '--payload-stdin', '--repository-key', path.stem,
                   '--if-updated-at', stored['updated_at'])
        applied = self.board(*command, input=json.dumps(payload))
        self.assertIsNone(applied['question']['answer'])
        note, = applied['question']['feedback_notes']
        self.assertEqual(note['pins'], pins)
        self.assertEqual(note['source'], {'channel': 'work-board-server', 'message_ref': event})
        replay = self.board(*command, input=json.dumps(payload))
        self.assertEqual(replay['receipt_id'], applied['receipt_id'])
        self.assertEqual(len(replay['item']['delivery_receipts']), 1)
        self.assertEqual(replay['item']['questions'][0]['feedback_notes'], [note])
        reserve = ('server', 'internal', 'reserve', '--source', source, '--event', event)
        self.assertTrue(self.board(*reserve)['reserved'])
        self.assertFalse(self.board(*reserve, '--durable')['reserved'])
        self.board('delivery', 'work', event, 'project-orchestrator', 'unconfirmed', '--repository-key', path.stem)
        retry = 'd' * 64
        resend = ('server', 'internal', 'resend', '--source', source, '--deliverable', 'work',
                  '--event', retry, '--previous', event)
        self.assertTrue(self.board(*resend)['recorded'])
        self.assertTrue(self.board(*resend)['recorded'])
        reserve_retry = ('server', 'internal', 'reserve', '--source', source, '--event', retry)
        self.assertTrue(self.board(*reserve_retry, '--durable')['reserved'])
        self.assertTrue(self.board(*reserve_retry, '--durable')['reserved'])
        self.assertFalse(self.board(*reserve_retry)['reserved'])
        receipts = self.board('show', 'work')['item']['delivery_receipts']
        self.assertEqual([receipt['id'] for receipt in receipts], [event, retry])
        self.assertEqual(receipts[1]['retry_of'], event)
        self.board('delivery', 'work', retry, 'project-orchestrator', 'not_sent', '--repository-key', path.stem)
        local = self.board('answer', 'work', 'decision', '--text', 'No')['question']['answer']
        revision = self.board('show', 'work')['item']['updated_at']
        next_command = (*command[:-1], revision)
        payload['text'] = 'Yes'
        payload['remote']['event'] = 'e' * 64
        self.assertEqual(self.board(*next_command, input=json.dumps(payload))['question']['answer'], local)
        raster.unlink()
        payload['remote']['event'] = 'f' * 64
        withdrawal = self.run_cmd(CLI, 'board', *next_command, '--json', input=json.dumps(payload), ok=False)
        self.assertEqual(withdrawal.returncode, 3)
        self.assertIn('mock-up', withdrawal.stderr)

    def set_legacy_outside_person(self, deliverable, name=None):
        path = self.state_file()
        data = json.loads(path.read_text())
        wait = data['items'][deliverable]['outside_wait']
        wait.pop('person_id', None)
        if name is not None:
            wait['person'] = name
        path.write_text(json.dumps(data))

    def test_main_text_accepts_both_positions_and_named_forms(self):
        self.board('add', 'Work', '--deliverable', 'work')
        choices = ('--headline', 'Decision', '--choice', 'Yes', '--choice', 'No')
        for expected, arguments in (('First?', ('First?', *choices)),
                                    ('Second?', (*choices, 'Second?')),
                                    ('Third?', (*choices, '--text', 'Third?'))):
            with self.subTest(arguments=arguments):
                result = self.board('ask', 'work', *arguments)['question']
                self.assertEqual(result['choices'], ['Yes', 'No'])
                self.assertEqual(result['text'], expected)
        for arguments in (('First action', '--repository-key', self.board('list')['repository_key']),
                          ('--repository-key', self.board('list')['repository_key'], 'Second action'),
                          ('--next', 'Third action')):
            with self.subTest(arguments=arguments):
                result = self.board('next', 'work', *arguments)['item']
                self.assertIn(result['next'], ('First action', 'Second action', 'Third action'))
        for flag in ('--text', '--reason'):
            result = self.board('block', 'work', flag, 'Waiting')['item']
            self.assertEqual(result['blockers'][-1]['text'], 'Waiting')

    def test_confirmations_report_changed_record(self):
        self.board('add', 'Work', '--deliverable', 'work', '--next', 'Old action')
        self.board('block', 'work', '--text', 'External dependency')
        output = self.run_cmd(CLI, 'board', 'next', 'work', '--next', 'New action').stdout
        self.assertIn('New action', output)
        self.assertNotIn('Old action', output)
        output = self.run_cmd(CLI, 'board', 'waiting', 'work', '--for', 'owner', '--reason', 'Review the draft').stdout
        self.assertIn('Review the draft', output)
        self.assertNotIn('New action', output)
        self.board('goal', 'create', 'Example', '--id', 'example', '--step', 'Unrelated step')
        result = self.board('goal', 'step', 'add', 'example', 'Target step')
        target = result['goal']['steps'][-1]
        self.assertEqual(result['step'], target)
        completed = self.board('goal', 'step', 'complete', 'example', target['id'])['step']
        self.assertEqual(completed['id'], target['id'])
        self.assertIsNotNone(completed['completed_at'])
        output = self.run_cmd(CLI, 'board', 'goal', 'step', 'complete', 'example', target['id']).stdout
        self.assertIn('Target step', output)
        self.assertNotIn('Unrelated step', output)

    def test_brief_output_summarizes_board_content(self):
        self.board('add', 'Work', '--deliverable', 'work', '--next', 'Next action')
        self.board('ask', 'work', 'Earlier question?')
        output = self.run_cmd(CLI, 'board', 'ask', 'work', 'New question?', '--brief').stdout
        self.assertIn('New question?', output)
        self.assertNotIn('Next action', output)
        listing = self.run_cmd(CLI, 'board', 'list', '--brief').stdout
        self.assertEqual(len(listing.splitlines()), 1)
        self.assertIn('work', listing)
        stale = self.run_cmd(CLI, 'board', 'check', '--stale', '--brief').stdout
        self.assertIn('No stale findings', stale)

    def test_ask_missing_deliverable_shows_create_command(self):
        error = self.rejected('ask', 'missing', 'Approve?')
        self.assertIn('agent-kit board add "TITLE" --deliverable missing', error)

    def test_reads_share_the_same_deliverable_and_goal_records(self):
        created = self.board('goal', 'create', 'Example', '--id', 'example', '--step', 'Verify the draft')
        only_goal, = self.board('goal', 'list')['goals']
        self.assertEqual(only_goal, created['goal'])
        self.board('add', 'Work', '--deliverable', 'work', '--goal-id', 'example')
        shown = self.board('show', 'work')['item']
        self.assertEqual(self.board('list')['items'], [shown])
        self.assertEqual(self.board('goal', 'list')['goals'][0]['deliverables'], [shown])

    def agent_record(self, identifier, provider='example-provider', **fields):
        directory = Path(self.env['PASEO_HOME'])/'agents'/provider
        directory.mkdir(parents=True, exist_ok=True)
        path = directory/(identifier+'.json')
        path.write_text(json.dumps({'id': identifier, **fields}))
        return path

    def test_goal_worker_and_live_wait_use_claim_before_administrative_owner(self):
        worker_id = '22222222-2222-4222-8222-222222222222'
        activity_at = '2026-01-03T11:00:00+00:00'
        self.board('goal', 'create', 'Delivery', '--id', 'delivery')
        self.board('add', 'Ship the guide', '--deliverable', 'work', '--goal-id', 'delivery')
        other_repo = self.make_repo('unrelated')

        def goal():
            return self.board('goal', 'list')['goals'][0]

        self.board('claim', 'work', '--by', worker_id)
        for owner_provider, worker_provider in (('claude', 'claude'), ('codex', 'codex'), ('claude', 'codex')):
            with self.subTest(owner_provider=owner_provider, worker_provider=worker_provider):
                admin = self.agent_record('lead-full', owner_provider, status='running',
                                          cwd=str(self.repo), labels={'role': 'Orchestrator'})
                missing = goal()
                self.assertEqual(missing['status'], 'idle')
                self.assertEqual(missing['deliverables'][0]['derived']['worker']['status'], 'unknown')
                worker = self.agent_record(worker_id, worker_provider, status='running', cwd=str(self.repo),
                                           title='Release worker', lastActivityAt=activity_at)
                working = goal()
                self.assertEqual(working['status'], 'active')
                self.assertEqual(working['deliverables'][0]['derived']['worker'], {
                    'agent': {'kind': 'agent', 'id': worker_id, 'name': 'Release worker'},
                    'status': 'running', 'last_activity_at': activity_at,
                })
                self.agent_record(worker_id, worker_provider, status='running', cwd=str(other_repo))
                self.assertEqual(goal()['deliverables'][0]['derived']['worker']['status'], 'unknown')
                self.agent_record(worker_id, worker_provider, status='running', cwd=str(self.repo), archived=True)
                self.assertEqual(goal()['deliverables'][0]['derived']['worker']['status'], 'inactive')
                admin.unlink()
                worker.unlink()

        step = self.board('goal', 'step', 'add', 'delivery', 'Confirm timing')['step']['id']
        self.board('goal', 'step', 'start-after', 'delivery', step, '--date', '2099-12-17')
        self.assertEqual(goal()['status'], 'blocked')
        self.board('goal', 'step', 'start-after', 'delivery', step, '--clear')
        self.board('waiting', 'work', '--waiting-on', 'Vendor', '--check-in', '1d', '--reason', 'Check timing')
        self.assertEqual(goal()['status'], 'blocked')

    def test_legacy_pr_review_survives_start_history_and_ci_refresh(self):
        self.board('add', 'Work', '--deliverable', 'work')
        self.board('start', 'work', '--next', 'Update the guide')
        pr = dict(number=17, url='https://example.test/pull/17', review='approved', ci=None)
        self.board('link', 'work', '--pr', json.dumps(pr))
        path = self.state_file()
        data = json.loads(path.read_text())
        del data['items']['work']['_lifecycle']
        path.write_text(json.dumps(data))
        saved = self.board('show', 'work')['item']
        self.assertEqual(saved['pr']['review'], 'approved')
        self.assertNotIn('lifecycle', saved['derived'])
        self.board('log', 'work', 'Changes requested: revise the examples')
        pr['ci'] = 'passed'
        self.assertEqual(self.board('link', 'work', '--pr', json.dumps(pr))['item']
                         ['derived']['lifecycle']['stage'], 'building')

    def test_owner_discussion_and_choice_explanation_preserve_the_decision(self):
        self.board('add', 'Work', '--deliverable', 'work')
        question = self.board('ask', 'work', 'Which approach works?', '--choice', 'Accept', '--choice', 'Revise',
                              '--choice-requires-note', '2')['question']
        identifier = question['id']
        self.assertIn('not waiting for the owner', self.rejected('discuss', 'work', identifier))
        item = self.board('with-owner', 'work', identifier)['item']
        repository = ('--repository-key', item['repository_key'])
        payload = json.dumps({'by': 'Alex', 'delivery_plan': [
            {'kind': 'primary', 'agentId': 'project-orchestrator', 'workspaceId': 'main',
             'title': 'Orchestrator', 'message': 'Discuss the approach.'},
        ]})
        command = ('discuss', 'work', identifier, '--payload-stdin', *repository, '--if-updated-at')
        discussing = self.board(*command, item['updated_at'], input=payload)
        self.assertIsNone(discussing['question']['answer'])
        self.assertEqual(discussing['question']['state'], 'with_owner')
        self.assertNotIn('discussion_started_at', discussing['question'])
        self.assertIn('has already been submitted',
                      self.rejected(*command, discussing['item']['updated_at'], input=payload))
        accepted = self.board('delivery', 'work', discussing['receipt_id'], 'project-orchestrator', 'accepted',
                              *repository)
        self.assertTrue(accepted['item']['questions'][0]['discussion_started_at'])
        self.assertIn('requires an explanation', self.rejected('answer', 'work', identifier, '--text', 'Revise'))
        self.assertIn('requires an explanation',
                      self.rejected('answer', 'work', identifier, '--text', 'Revise', '--note', '\uFEFF'))
        answered = self.board('answer', 'work', identifier, '--text', 'Revise', '--note', 'Show one example.')
        self.assertEqual(answered['question']['answer']['text'], 'Revise')
        self.assertEqual(answered['question']['answer']['note'], 'Show one example.')
        self.assertIn('already answered', self.rejected('discuss', 'work', identifier))

    def test_standalone_discussion_rejects_duplicate_delivery_under_a_fresh_revision(self):
        self.board('add', 'Work', '--deliverable', 'work')
        item = self.board('waiting', 'work', '--for', 'owner', '--reason', 'Start the setup together')['item']
        wait_since = item['owner_wait']['since']
        payload = json.dumps({'by': 'Alex', 'delivery_plan': [
            {'kind': 'primary', 'agentId': 'project-orchestrator', 'workspaceId': 'main',
             'title': 'Orchestrator', 'message': 'Start the setup together.'},
        ]})
        command = ('discuss', 'work', '--if-owner-wait-since', wait_since, '--payload-stdin',
                   '--repository-key', item['repository_key'], '--if-updated-at')
        started = self.board(*command, item['updated_at'], input=payload)
        self.assertIn('has already been submitted',
                      self.rejected(*command, started['item']['updated_at'], input=payload))
        renewed = self.board('waiting', 'work', '--for', 'owner', '--reason', 'Start the setup with the revised plan')['item']
        self.assertIn('has already been submitted',
                      self.rejected(*command, renewed['updated_at'], input=payload))
        self.board('start', 'work', '--next', 'Set up the first workspace')
        replacement = self.board('waiting', 'work', '--for', 'owner', '--reason', 'Start the next setup')['item']
        self.assertIn('owner wait changed',
                      self.rejected(*command, replacement['updated_at'], input=payload))

    def test_legacy_restart_takes_precedence_over_the_previous_pr_approval(self):
        self.board('add', 'Work', '--deliverable', 'work')
        pr = dict(number=17, url='https://example.test/pull/17', review='approved', ci=None)
        self.board('link', 'work', '--pr', json.dumps(pr))
        self.board('done', 'work')
        self.board('start', 'work', '--next', 'Update the guide')
        path = self.state_file()
        data = json.loads(path.read_text())
        del data['items']['work']['_lifecycle']
        path.write_text(json.dumps(data))
        item = self.board('show', 'work')['item']
        self.assertEqual(item['derived']['lifecycle']['stage'], 'building')

        self.board('add', 'New approval', '--deliverable', 'new-approval')
        self.board('log', 'new-approval', 'Release integration started')
        self.board('done', 'new-approval')
        self.board('start', 'new-approval', '--next', 'Update the examples')
        self.board('link', 'new-approval', '--pr', json.dumps(pr))
        data = json.loads(path.read_text())
        del data['items']['new-approval']['_lifecycle']
        path.write_text(json.dumps(data))
        item = self.board('show', 'new-approval')['item']
        self.assertNotIn('lifecycle', item['derived'])
        self.assertEqual(item['pr']['review'], 'approved')
        noted = self.board('log', 'new-approval', 'Review confirmed')['item']
        self.assertNotIn('lifecycle', noted['derived'])

    def test_answered_linked_wait_does_not_count_as_a_scheduled_standalone(self):
        self.board('add', 'Work', '--deliverable', 'work')
        question = self.board('ask', 'work', 'Which approach works?', '--choice', 'Accept')['question']['id']
        self.board('waiting', 'work', '--question', question, '--reason', 'Review the approach',
                   '--not-before', '2099-12-16')
        item = self.board('answer', 'work', question, '--text', 'Accept')['item']
        self.assertEqual(item['owner_wait']['question_id'], question)
        self.assertEqual(item['derived']['scheduled_count'], 0)
        self.assertFalse(item['derived']['waiting_on_you'])
        self.assertNotIn('derived', item['owner_wait'])
        self.assertEqual(item['derived']['answered_wait'], question)
        self.assertEqual(item['status'], 'planned')
        self.assertEqual(self.board('goal', 'list')['goals'][0]['answered_wait_count'], 1)

    def test_answered_wait_clears_after_linked_pr_merges(self):
        self.run_cmd('git', 'remote', 'add', 'origin', 'git@github.com:Owner/project.git')
        self.board('add', 'Work', '--deliverable', 'work')
        question = self.board('ask', 'work', 'Which approach works?')['question']['id']
        self.board('waiting', 'work', '--question', question, '--reason', 'Review PR #42')
        self.board('answer', 'work', question, '--text', 'Proceed')
        gh = self.bin/'gh'
        gh.write_text("""#!/bin/sh
[ "$2:$3:$5" = "view:42:github.com/owner/project" ] || exit 99
printf '{"state":"%s"}' "$BOARD_TEST_PR_STATE"
""")
        gh.chmod(0o700)
        closed = self.board('show', 'work', env={**self.env, 'BOARD_TEST_PR_STATE': 'CLOSED'})['item']
        self.assertEqual(closed['derived']['answered_wait'], question)
        merged_env = {**self.env, 'BOARD_TEST_PR_STATE': 'MERGED'}
        merged = self.board('show', 'work', env=merged_env)['item']
        self.assertIsNone(merged['owner_wait'])
        self.assertNotIn('answered_wait', merged['derived'])
        self.assertNotIn('answered_wait_count', self.board('goal', 'list', env=merged_env)['goals'][0])

        self.board('start', 'work', '--next', 'Review the next change')
        self.board('link', 'work', '--pr', json.dumps(
            {'number': 42, 'url': 'https://github.com/owner/project/pull/42', 'ci': None, 'review': None}))
        later = self.board('ask', 'work', 'When should the new work begin?')['question']['id']
        self.board('waiting', 'work', '--question', later, '--reason', 'Choose the start date')
        self.board('answer', 'work', later, '--text', 'Friday')
        unrelated = self.board('show', 'work', env=merged_env)['item']
        self.assertEqual(unrelated['derived']['answered_wait'], later)

    def test_answered_wait_repository_probe_respects_read_budget(self):
        import shutil

        self.board('add', 'Work', '--deliverable', 'work')
        question = self.board('ask', 'work', 'Which approach works?')['question']['id']
        self.board('waiting', 'work', '--question', question, '--reason', 'Review PR #42')
        self.board('answer', 'work', question, '--text', 'Proceed')
        real_git = shutil.which('git', path=self.env['PATH'])
        shim = self.bin/'git'
        shim.write_text('''#!/bin/sh
case "$*" in
    *--show-toplevel*) exec sleep 4 ;;
esac
exec "$BOARD_TEST_REAL_GIT" "$@"
''')
        shim.chmod(0o700)
        started = time.monotonic()
        item = self.board('list', '--all', cwd=self.base, env={**self.env, 'BOARD_TEST_REAL_GIT': real_git}
                          )['repositories'][0]['items'][0]
        self.assertLess(time.monotonic() - started, 2.8)
        self.assertEqual(item['derived']['answered_wait'], question)

    def test_superseded_deliverable_leaves_blocked_rollup_and_can_reopen(self):
        self.board('goal', 'create', 'Delivery', '--id', 'delivery')
        self.board('add', 'Old work', '--deliverable', 'older', '--goal-id', 'delivery')
        self.board('add', 'Replacement', '--deliverable', 'newer', '--goal-id', 'delivery')
        self.board('block', 'older', '--text', 'Lane parked')
        self.assertIn('supersession_recorded_as_blocker', {row['code'] for row in self.board('lint')['findings']})
        item = self.board('block', 'older', '--text', 'Replacement selected', '--superseded-by', 'newer')['item']
        self.assertEqual(item['status'], 'done')
        self.assertEqual(item['superseded']['target'], 'newer')
        self.assertEqual(item['superseded']['by'], {'kind': 'agent', 'id': 'lead-full'})
        self.assertEqual(item['blockers'], [])
        self.assertEqual(self.board('goal', 'list')['goals'][0]['status'], 'idle')
        self.assertIn('cycle', self.rejected('block', 'newer', '--text', 'Reverse', '--superseded-by', 'older'))
        reopened = self.board('start', 'older', '--next', 'Revisit')['item']
        self.assertNotIn('superseded', reopened)

    def test_lint_is_read_only_for_empty_and_legacy_boards(self):
        self.assertEqual(self.board('lint')['findings'], [])
        self.assertFalse(self.state.exists())
        self.board('add', 'Legacy work')
        path = self.state_file()
        data = json.loads(path.read_text())
        data['version'] = 1
        del data['goals'], data['items']['work']['_goal_id']
        path.write_text(json.dumps(data))
        path.with_suffix('.lock').unlink()
        original = path.read_bytes(), path.stat().st_ino
        local = self.board('lint')
        self.assertEqual(local['repository_key'], data['repository']['repository_key'])
        self.assertEqual(local['findings'][0]['code'], 'goal_without_work')
        self.assertEqual(self.board('lint', '--all', cwd=self.base)['repositories'][0], local)
        self.assertEqual((path.read_bytes(), path.stat().st_ino), original)
        self.assertEqual(list(path.parent.iterdir()), [path])
        human = self.run_cmd(CLI, 'board', 'lint').stdout
        self.assertIn(local['repository_key'], human)
        self.assertIn('agent-kit board goal step add', human)

    def test_lint_goal_and_question_findings_use_actionable_commands(self):
        self.board('goal', 'create', 'Owner gate', '--id', 'approval', '--step', 'Alex to approve the plan')
        self.board('goal', 'park', 'approval', '--reason', 'Waiting for Alex to approve')
        self.board('goal', 'create', 'Deliberate hold', '--id', 'hold')
        self.board('goal', 'park', 'hold', '--reason', 'Waiting for the owner-approved release train')
        self.board('goal', 'create', 'Empty', '--id', 'empty')
        self.board('add', 'Review plan', '--goal-id', 'approval')
        self.board('add', 'Running', '--deliverable', 'running')
        self.board('start', 'running', '--next', 'Keep working')
        self.board('ask', 'work', 'Can you approve?')
        self.board('ask', 'work', 'Can we start?')
        self.board('with-owner', 'work', 'q-2')
        path = self.state_file()
        data = json.loads(path.read_text())
        older = datetime.now(timezone.utc) - timedelta(days=3, hours=1)
        data['items']['work']['questions'][0]['asked_at'] = older.isoformat()
        path.write_text(json.dumps(data))
        findings = {row['code']: row for row in self.board('lint')['findings']}
        self.assertEqual(set(findings), {'old_unanswered_question', 'parked_for_owner',
                                        'owner_todo_without_wait', 'goal_without_work', 'unlinked_goal_step'})
        self.assertEqual(findings['goal_without_work']['goal_id'], 'empty')
        self.assertEqual(findings['owner_todo_without_wait']['confidence'], 'low')
        self.assertIn('agent-kit board waiting work', findings['owner_todo_without_wait']['fixes'][0])
        self.assertIn('agent-kit board goal reopen approval', findings['parked_for_owner']['fixes'])
        self.assertEqual(findings['old_unanswered_question']['question_id'], 'q-1')
        self.assertEqual(findings['old_unanswered_question']['fixes'][0], 'agent-kit board show work --json')
        matching = self.board('ask', 'work', 'Could you approve the plan?')['question']
        self.board('with-owner', 'work', matching['id'])
        self.assertNotIn('owner_todo_without_wait', {row['code'] for row in self.board('lint')['findings']})
        self.board('withdraw', 'work', matching['id'], '--reason', 'Covered by the explicit wait')
        self.board('waiting', 'work', '--reason', 'Approve the plan', '--question', 'q-1')
        self.assertNotIn('owner_todo_without_wait', {row['code'] for row in self.board('lint')['findings']})

    def test_lint_and_attach_recover_missing_and_dangling_v2_links(self):
        self.board('goal', 'create', 'Destination', '--id', 'destination', '--step', 'Repair links')
        for deliverable in ('work', 'dangling', 'linked'):
            self.board('add', deliverable, '--deliverable', deliverable)
        self.board('start', 'work', '--next', 'Keep working')
        path = self.state_file()
        data = json.loads(path.read_text())
        del data['items']['work']['_goal_id']
        data['items']['dangling']['_goal_id'] = 'missing-source'
        path.write_text(json.dumps(data))
        before = path.read_bytes()
        findings = {row.get('deliverable'): row for row in self.board('lint')['findings']}
        self.assertEqual(findings['work']['code'], 'unlinked_deliverable')
        self.assertEqual(findings['dangling']['code'], 'dangling_deliverable')
        self.assertEqual(findings['dangling']['goal_id'], 'missing-source')
        self.assertNotIn('linked', findings)
        listed = self.board('goal', 'list')['goals']
        self.assertEqual({item['deliverable'] for goal in listed for item in goal['deliverables']},
                         {'work', 'dangling', 'linked'})
        self.assertEqual(self.board('check', 'stale')['lint_command'], 'agent-kit board lint')
        self.assertEqual(self.board('check', 'stale', '--all')['lint_command'], 'agent-kit board lint --all')
        self.assertEqual(path.read_bytes(), before)
        for deliverable in ('work', 'dangling'):
            self.board('goal', 'attach', 'destination', deliverable)
        self.assertFalse(any(row.get('deliverable') in ('work', 'dangling')
                             for row in self.board('lint')['findings']))
        saved = json.loads(path.read_text())
        self.assertEqual(saved['items']['work']['status'], 'in_progress')
        self.assertEqual(saved['items']['work']['_goal_id'], 'destination')

    def test_wait_question_is_item_scoped_and_lint_reconciles_exactly(self):
        self.board('add', 'Work')
        self.board('add', 'Other', '--deliverable', 'other')
        self.board('ask', 'other', 'Owner decision?')
        self.assertIn('unknown question', self.rejected('waiting', 'work', '--reason', 'Check', '--question', 'q-1'))
        self.assertIn('positive', self.rejected('waiting', 'work', '--reason', 'Check', '--pr', '0'))
        first = self.board('ask', 'work', 'First decision?')['question']['id']
        second = self.board('ask', 'work', 'Second decision?')['question']['id']
        wait = self.board('waiting', 'work', '--reason', 'Ignore PR #123 in this reason',
                          '--question', second)['item']['owner_wait']
        self.assertEqual(wait['question_id'], second)
        self.board('with-owner', 'work', first)
        self.board('with-owner', 'work', second)
        goals = self.board('goal', 'list')['goals']
        waits = next(goal['owner_waits'] for goal in goals if goal['title'] == 'Work')
        self.assertEqual([wait['question_id'] for wait in waits], [second])
        self.wait_for_sends(1)
        self.board('confirm', 'work', first)
        goals = self.board('goal', 'list')['goals']
        waits = next(goal['owner_waits'] for goal in goals if goal['title'] == 'Work')
        self.assertEqual([wait['question_id'] for wait in waits], [first, second])
        self.board('answer', 'work', first, '--text', 'Yes')
        self.assertFalse(any(row['code'] == 'stale_question_wait' for row in self.board('lint')['findings']))
        self.board('answer', 'work', second, '--text', 'Yes')
        self.assertIn('unanswered question',
                      self.rejected('waiting', 'work', '--reason', 'Check', '--question', second))
        def verify_stale_wait():
            lint = self.board('lint')
            self.assertEqual(lint['unavailable_pr_checks'], 0)
            self.assertEqual(next(row['question_id'] for row in lint['findings']
                                  if row['code'] == 'stale_question_wait'), second)
        verify_stale_wait()
        self.board('resolve', 'work', second, '--note', 'Handled')
        verify_stale_wait()
        self.board('start', 'work', '--next', 'Act on the answer')
        self.assertFalse(any(row['code'] == 'stale_question_wait' for row in self.board('lint')['findings']))

    def test_pr_wait_uses_explicit_repository_and_local_board_cwd(self):
        other = self.make_repo('other')
        self.run_cmd('git', 'remote', 'add', 'origin', 'git@github.com:Owner/first.git')
        self.run_cmd('git', 'remote', 'add', 'origin', 'https://github.com/owner/second.git', cwd=other)
        self.board('add', 'Work')
        self.board('waiting', 'work', '--reason', 'Ignore PR #72', '--pr', '7')
        self.board('add', 'Legacy', '--deliverable', 'legacy')
        self.board('waiting', 'legacy', '--for', 'owner', '--reason', 'Wait for https://github.com/Upstream/Project/pull/42/files')
        self.board('add', 'Other work', cwd=other)
        self.board('waiting', 'work', '--for', 'owner', '--reason', 'Wait for PR #7, pull request 8 and #10997. See other/repo#11.',
                   cwd=other)
        gh = self.bin/'gh'
        gh.write_text("""#!/bin/sh
[ "$1 $2 $6 $7" = 'pr view --json state' ] && [ "$4" = --repo ] || exit 99
case "${PWD##*/}:$5:$3" in
    repo:github.com/owner/first:7) printf '%s' '{"state":"MERGED"}' ;;
    repo:github.com/upstream/project:42) printf '%s' '{"state":"CLOSED"}' ;;
    other:github.com/owner/second:7) printf '%s' '{"state":"OPEN"}' ;;
    other:github.com/owner/second:8) printf '%s' 'private gh failure' >&2; exit 1 ;;
    other:github.com/owner/second:10997) printf '%s' '{"state":"MERGED"}' ;;
    :github.com/upstream/project:42) [ "$PWD" = / ] || exit 99; printf '%s' '{"state":"CLOSED"}' ;;
    *) exit 99 ;;
esac
""")
        gh.chmod(0o700)
        result = self.run_cmd(CLI, 'board', 'lint', '--all', '--json', cwd=self.base)
        self.assertEqual(result.stderr, '')
        self.assertNotIn('private gh failure', result.stdout)
        repos = {Path(row['cwd']).name: row for row in json.loads(result.stdout)['repositories']}
        terminal = [row for row in repos['repo']['findings'] if row['code'] == 'terminal_pr_wait']
        self.assertEqual({(row['pr_repository'], row['pr_number'], row['pr_state']) for row in terminal},
                         {('github.com/owner/first', 7, 'MERGED'), ('github.com/upstream/project', 42, 'CLOSED')})
        self.assertEqual(repos['repo']['unavailable_pr_checks'], 0)
        self.assertEqual(repos['other']['unavailable_pr_checks'], 1)
        terminal = [row for row in repos['other']['findings'] if row['code'] == 'terminal_pr_wait']
        self.assertEqual([row['pr_number'] for row in terminal], [10997])
        path = self.state_file()
        data = json.loads(path.read_text())
        for saved_cwd in (other, self.base/'missing'):
            with self.subTest(saved_cwd=saved_cwd):
                data['repository']['cwd'] = str(saved_cwd)
                path.write_text(json.dumps(data))
                repos = self.board('lint', '--all', cwd=self.base)['repositories']
                report = next(row for row in repos if row['repository_key'] == data['repository']['repository_key'])
                self.assertEqual(report['unavailable_pr_checks'], 1)
                self.assertEqual([row['pr_number'] for row in report['findings'] if row['code'] == 'terminal_pr_wait'], [42])

    def test_pr_lookup_timeout_preserves_local_findings(self):
        self.run_cmd('git', 'remote', 'add', 'origin', 'https://github.com/owner/project.git')
        self.board('add', 'Work')
        self.board('waiting', 'work', '--reason', 'Check the PR', '--pr', '4', '--check-in', '1d')
        gh = self.bin/'gh'
        gh.write_text("#!/bin/sh\nprintf '%s' 'private gh failure' >&2\nexec sleep 30\n")
        gh.chmod(0o700)
        result = self.run_cmd(CLI, 'board', 'lint', '--json', timeout=10)
        self.assertEqual(result.stderr, '')
        lint = json.loads(result.stdout)
        self.assertEqual(lint['unavailable_pr_checks'], 1)
        self.assertEqual([row['code'] for row in lint['findings']], ['goal_without_work'])

    def test_goal_migration_preserves_legacy_history_and_projects_globally(self):
        self.assertEqual(self.board('goal', 'list')['goals'], [])
        self.assertNotIn('goals', self.board('check', 'stale'))
        self.assertFalse(self.state.exists())
        self.board('add', 'Project', 'Completed work', '--goal', 'Shared outcome')
        self.board('done', 'work')
        self.board('add', 'Pending work', '--deliverable', 'pending', '--goal', 'Shared outcome')
        self.board('waiting', 'pending', '--for', 'owner', '--reason', 'Choose scope')
        path = self.state_file()
        old = json.loads(path.read_text())
        old['version'] = 1
        del old['goals']
        for item in old['items'].values():
            del item['_goal_id']
            item['updated_at'] = '2024-01-02T00:00:00Z'
            item['created_at'] = '2024-01-01T00:00:00Z'
            item['legacy_field'] = {'preserved': True}
        old['items']['work']['done_at'] = '2024-01-02T00:00:00Z'
        path.write_text(json.dumps(old))
        before = path.read_bytes()
        inode = path.stat().st_ino
        projected = self.board('goal', 'list', '--all', cwd=self.base)['repositories'][0]
        self.assertEqual(projected['repository_key'], old['repository']['repository_key'])
        self.assertEqual(len(projected['goals']), 1)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(path.stat().st_ino, inode)
        self.assertEqual(len(self.board('check', 'stale', '--all', cwd=self.base)['repositories'][0]['goals']), 1)
        self.assertEqual(path.read_bytes(), before)
        goal, = projected['goals']
        self.assertEqual(goal['status'], 'waiting_on_owner')
        self.assertIsNone(goal['done_at'])
        self.assertEqual(goal['deliverables'][1]['done_at'], '2024-01-02T00:00:00Z')
        self.assertTrue(goal['implicit'])
        self.assertEqual(goal['title'], 'Shared outcome')
        self.assertEqual(goal['updated_at'], '2024-01-02T00:00:00Z')
        self.assertEqual(goal['created_at'], '2024-01-01T00:00:00Z')
        self.assertEqual(self.board('show', 'work')['item']['goal'], 'Shared outcome')
        self.assertEqual(path.read_bytes(), before)
        self.assertIn('unknown goal', self.rejected('goal', 'step', 'add', 'missing', 'Never saved'))
        self.assertEqual(path.read_bytes(), before)
        local = self.board('goal', 'list', cwd=self.linked())
        self.assertEqual([goal['id'] for goal in local['goals']], [goal['id'] for goal in projected['goals']])
        persisted = json.loads(path.read_text())
        self.assertEqual(persisted['version'], 2)
        self.assertNotEqual(path.stat().st_ino, inode)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        for slug, saved in old['items'].items():
            self.assertEqual({key: value for key, value in persisted['items'][slug].items() if key != '_goal_id'}, saved)
        self.assertEqual({item['_goal_id'] for item in persisted['items'].values()}, {goal['id'], *goal['aliases']})
        migrated_inode = path.stat().st_ino
        self.board('goal', 'list')
        self.assertEqual(path.stat().st_ino, migrated_inode)
        self.board('start', 'work', '--next', 'Reopen legacy work')
        self.agent_record('lead-full', lastStatus='running')
        reopened, = self.board('goal', 'list')['goals']
        self.assertEqual(reopened['id'], goal['id'])
        self.assertEqual(reopened['status'], 'active')

    def test_optional_about_can_be_set_replaced_and_cleared(self):
        points = ('Explain the change', 'Define finished work')
        self.board('goal', 'create', 'Improve setup', '--id', 'setup',
                   '--about', points[0], '--about', points[1])
        self.board('add', 'Install kit', '--deliverable', 'install', '--goal-id', 'setup')
        goal = next(g for g in self.board('goal', 'list')['goals'] if g['id'] == 'setup')
        self.assertEqual(goal['about'], list(points))
        self.assertNotIn('about', goal['deliverables'][0])
        self.board('goal', 'about', 'setup', '--about', 'Verify a fresh install')
        self.board('about', 'install', '--about', 'Make setup repeatable')
        goal = next(g for g in self.board('goal', 'list')['goals'] if g['id'] == 'setup')
        self.assertEqual(goal['about'], ['Verify a fresh install'])
        self.assertEqual(goal['deliverables'][0]['about'], ['Make setup repeatable'])
        self.assertIn('up to four', self.rejected('about', 'install', *('--about', 'Point') * 5))
        self.board('goal', 'about', 'setup', '--clear')
        self.board('about', 'install', '--clear')
        goal = next(g for g in self.board('goal', 'list')['goals'] if g['id'] == 'setup')
        self.assertNotIn('about', goal)
        self.assertNotIn('about', goal['deliverables'][0])

    def test_goal_steps_waits_and_explicit_closure_across_writes(self):
        def onboarding():
            return next(goal for goal in self.board('goal', 'list')['goals'] if goal['id'] == 'onboarding')

        created = self.board('goal', 'create', 'Improve onboarding', '--id', 'onboarding',
                             '--step', 'Draft a checklist', '--step', 'Get a final read')['goal']
        first, second = created['remaining_steps']
        self.assertEqual(created['status'], 'idle')
        self.board('add', 'Draft', '--goal-id', 'onboarding', '--goal', 'Legacy words')
        self.board('add', 'Review', '--deliverable', 'review', '--owner', 'reviewer')
        self.board('goal', 'attach', 'onboarding', 'review')
        self.board('waiting', 'review', '--for', 'owner', '--reason', 'Choose reviewers')
        self.board('check', 'flag', 'work', 'review-findings', '--note', 'Review in progress')
        self.agent_record('lead-full', status='running')
        active = onboarding()
        self.assertEqual(active['status'], 'active')
        wait, = active['owner_waits']
        self.assertEqual(wait, {'deliverable': 'review', 'for': 'Alex',
                                'for_identity': {'kind': 'owner', 'name': 'Alex'},
                                'reason': 'Choose reviewers', 'since': active['wait_since'],
                                'default_check_in': True, 'interval_seconds': 86400,
                                'next_check_in_at': (datetime.fromisoformat(wait['since']) + timedelta(days=1)).isoformat()})
        self.assertIn('running', self.rejected('goal', 'done', 'onboarding', '--as-owner'))
        self.board('done', 'work')
        self.assertEqual(onboarding()['status'], 'waiting_on_owner')
        self.board('start', 'review', '--next', 'Read the draft')
        self.board('done', 'review')
        idle = onboarding()
        self.assertEqual(idle['status'], 'idle')
        self.assertEqual(idle['remaining_steps'], [first, second])
        self.assertIsNone(idle['done_at'])
        self.assertEqual(self.board('show', 'work')['item']['goal'], 'Legacy words')
        completed = self.board('goal', 'step', 'complete', 'onboarding', first['id'])['goal']
        self.assertEqual(completed['remaining_steps'], [second])
        self.assertIsNotNone(completed['steps'][0]['completed_at'])
        self.assertEqual(self.board('goal', 'step', 'complete', 'onboarding', first['id'])['goal'], completed)
        self.board('goal', 'step', 'remove', 'onboarding', second['id'])
        updated = self.board('goal', 'step', 'add', 'onboarding', 'Get a final read')['goal']
        self.assertNotEqual(updated['remaining_steps'][0]['id'], second['id'])
        self.assertIn('unknown step', self.rejected('goal', 'step', 'complete', 'onboarding', second['id']))
        self.assertIn('required', self.rejected('goal', 'done', 'onboarding'))
        self.assertIn('requires --by', self.rejected('goal', 'done', 'onboarding', '--owner-approval',
                                                     'Chat message 10', env={**self.env, 'PASEO_AGENT_ID': ''}))
        closed = self.board('goal', 'done', 'onboarding', '--owner-approval', 'Chat message 10',
                            '--by', 'orchestrator-id')['goal']
        self.assertEqual(closed['closure'], {'at': closed['done_at'], 'by': 'orchestrator-id',
                                             'role': 'orchestrator', 'approved_by': 'Alex',
                                             'by_identity': {'kind': 'legacy', 'raw': 'orchestrator-id'},
                                             'approved_by_identity': {'kind': 'owner', 'name': 'Alex'},
                                             'approval': 'Chat message 10'})
        self.assertEqual(closed['status'], 'done')
        self.assertEqual(closed['remaining_steps'], updated['remaining_steps'])
        self.board('goal', 'create', 'Future work', '--id', 'future')
        self.board('add', 'Spare item', '--deliverable', 'spare')
        for command in (('start', 'work', '--next', 'Reopen'), ('goal', 'attach', 'future', 'work'),
                        ('goal', 'attach', 'onboarding', 'spare'),
                        ('add', 'Extra', '--deliverable', 'extra', '--goal-id', 'onboarding'),
                        ('goal', 'step', 'add', 'onboarding', 'More')):
            self.assertIn('goal is done', self.rejected(*command))
        reopened = self.board('goal', 'reopen', 'onboarding')['goal']
        self.assertEqual(reopened['status'], 'idle')
        self.assertEqual(reopened['prior_closures'], [closed['closure']])
        self.board('start', 'work', '--next', 'Reopen')
        self.board('done', 'work')
        self.assertEqual(self.board('goal', 'done', 'onboarding', '--as-owner')['goal']['closure']['by'], 'Alex')

    def test_goal_owner_review_checks_eligibility_and_records_reopening(self):
        created = self.board('goal', 'create', 'Delivery', '--id', 'delivery', '--step', 'Confirm result')['goal']
        self.assertNotIn('ready_to_close_at', created)
        step, = created['steps']
        key = self.board('identity')['repository_key']
        ready = self.board('goal', 'step', 'complete', 'delivery', step['id'])['goal']

        def action(kind, goal, state_at):
            return ('goal', 'review-action', goal['id'], '--review-action', kind, '--repository-key', key,
                    '--if-revision', goal['updated_at'], '--if-state-at', state_at)

        close = action('close', ready, ready['ready_to_close_at'])
        self.board('add', 'Extra verification', '--deliverable', 'extra', '--goal-id', ready['id'])
        pending, = self.board('goal', 'list')['goals']
        before = self.state_file().read_bytes()
        self.assertIn('goal changed', self.rejected(*close))
        self.assertIn('no longer ready', self.rejected(*action('close', pending, ready['ready_to_close_at'])))
        self.assertEqual(self.state_file().read_bytes(), before)
        self.board('done', 'extra')
        ready, = self.board('goal', 'list')['goals']
        close = action('close', ready, ready['ready_to_close_at'])
        closed = self.board(*close)['goal']
        self.assertEqual(self.board(*close)['goal'], closed)
        self.assertNotIn('_owner_review', closed)
        self.assertNotIn('ready_to_close_at', closed)
        self.assertEqual(closed['closure']['by_identity'], {'kind': 'owner', 'name': 'Alex'})
        self.assertEqual(closed['closure']['role'], 'owner')
        reopen = action('reopen', closed, closed['closure']['at'])
        self.assertIn('requires a reason', self.rejected(*reopen))
        before = self.state_file().read_bytes()
        self.assertIn('at most 500', self.rejected(*reopen, '--payload-stdin',
                                                  input=json.dumps({'reason': 'x' * 501})))
        self.assertIn('invalid', self.rejected(*reopen, '--payload-stdin',
                                               input=json.dumps({'reason': 'first\nsecond'})))
        self.assertEqual(self.state_file().read_bytes(), before)
        reason = ('The second team will verify the outcome before closure. ' * 2).strip()
        opened = self.board(*reopen, '--payload-stdin', input=json.dumps({'reason': reason}))['goal']
        self.assertIsNone(opened['closure'])
        history, = opened['prior_closures']
        self.assertEqual(history['reopened']['by'], closed['closure']['by_identity'])
        self.assertEqual(history['reopened']['reason'], reason)
        self.assertEqual(opened['ready_to_close_at'], history['reopened']['at'])
        self.assertIn('goal changed', self.rejected(*close))

    def test_empty_goals_become_eligible_after_configured_interval(self):
        self.board('goal', 'create', 'Empty', '--id', 'empty')
        path = self.state_file()
        stored = json.loads(path.read_text())
        stored['goals']['empty']['created_at'] = '2000-01-01T00:00:00.000000Z'
        path.write_text(json.dumps(stored))
        (self.repo/'agent-kit.toml').write_text('[work_board]\ngoal_close_days = 4\n')
        goal, = self.board('goal', 'list')['goals']
        self.assertEqual(goal['ready_to_close_at'], '2000-01-05T00:00:00.000000Z')

    def test_linked_steps_follow_deliverable_completion_and_keep_manual_state(self):
        created = self.board('goal', 'create', 'Delivery', '--id', 'delivery', '--step', 'Check docs')['goal']
        manual, = created['steps']
        self.board('goal', 'create', 'Other', '--id', 'other')
        self.board('add', 'Ship', '--goal-id', 'delivery')
        self.board('add', 'Separate', '--goal-id', 'other', '--deliverable', 'separate')
        self.assertIn('belong to this goal', self.rejected('goal', 'step', 'add', 'delivery', 'Separate',
                                                          '--deliverable', 'separate'))
        added = self.board('goal', 'step', 'add', 'delivery', 'Ship', '--deliverable', 'work')['goal']
        linked = added['steps'][1]
        self.assertIn('belong to this goal', self.rejected('goal', 'step', 'link', 'delivery', manual['id'], 'separate'))
        self.assertIn('unlink it first', self.rejected('goal', 'attach', 'other', 'work'))
        self.assertIn('completion follows', self.rejected('goal', 'step', 'complete', 'delivery', linked['id']))
        self.board('goal', 'step', 'complete', 'delivery', manual['id'])
        self.board('goal', 'step', 'link', 'delivery', manual['id'], 'work')
        done = self.board('done', 'work')['item']['done_at']
        goal = self.board('goal', 'list')['goals'][0]
        self.assertEqual((goal['status'], goal['done_at'], goal['closure']), ('done', done, None))
        self.assertEqual([step['completed_at'] for step in goal['steps']], [done, done])
        self.assertFalse(any(row.get('goal_id') == 'delivery' for row in self.board('lint')['findings']))
        self.board('start', 'work', '--next', 'Revise')
        goal = self.board('goal', 'list')['goals'][0]
        self.assertEqual(goal['status'], 'idle')
        self.assertEqual([step['id'] for step in goal['remaining_steps']], [manual['id'], linked['id']])
        unlinked = self.board('goal', 'step', 'unlink', 'delivery', manual['id'])['goal']
        self.assertIsNotNone(unlinked['steps'][0]['completed_at'])
        self.assertNotIn('deliverable', unlinked['steps'][0])
        self.board('goal', 'step', 'unlink', 'delivery', linked['id'])
        self.board('goal', 'attach', 'other', 'work')
        manual_only = self.board('goal', 'create', 'Manual only', '--id', 'manual', '--step', 'Proofread')['goal']
        self.assertEqual(manual_only['status'], 'idle')
        finished = self.board('goal', 'step', 'complete', 'manual', manual_only['steps'][0]['id'])['goal']
        self.assertEqual((finished['status'], finished['done_at']), ('done', finished['steps'][0]['completed_at']))

    def test_implicit_group_preserves_closed_sibling_and_stable_navigation(self):
        self.board('add', 'Original', '--goal', 'Shared goal')
        original, = self.board('goal', 'list')['goals']
        identifier = original['id']
        first = self.board('goal', 'done', identifier, '--as-owner')['goal']['closure']
        self.board('add', 'New child', '--goal', 'Shared goal', '--deliverable', 'new')
        self.board('add', 'Case variation', '--goal', 'Shared Goal', '--deliverable', 'case')
        self.board('goal', 'create', 'Shared goal', '--id', 'explicit')
        self.assertIn('goal is done', self.rejected('start', 'work', '--next', 'Reopen original'))
        self.board('start', 'new', '--next', 'Continue independently')
        self.board('add', 'Extra', '--goal-id', identifier, '--deliverable', 'extra')
        goals = {goal['id']: goal for goal in self.board('goal', 'list')['goals']}
        self.assertEqual(len(goals), 3)
        group = goals[identifier]
        alias, = group['aliases']
        self.assertEqual(group['status'], 'idle')
        self.assertIsNone(group['closure'])
        self.assertEqual(group['prior_closures'], [first])
        self.assertEqual([row['deliverable'] for row in group['deliverables']], ['extra', 'new', 'work'])
        added = self.board('goal', 'step', 'add', alias, 'Finish review')['goal']
        self.assertEqual(added['id'], identifier)
        step, = added['steps']
        self.board('goal', 'step', 'complete', identifier, step['id'])
        self.board('done', 'new')
        group = self.board('goal', 'done', identifier, '--as-owner')['goal']
        self.assertEqual(group['status'], 'done')
        self.assertEqual(group['prior_closures'], [first])
        persisted = json.loads(self.state_file().read_text())
        self.assertEqual(persisted['items']['extra']['_goal_id'], alias)
        self.assertEqual(persisted['goals'][identifier]['closure'], first)
        self.assertEqual(persisted['goals'][alias]['closure'], group['closure'])
        self.board('add', 'Future sibling', '--goal', 'Shared goal', '--deliverable', 'future')
        group = next(row for row in self.board('goal', 'list')['goals'] if row['id'] == identifier)
        self.assertEqual(group['status'], 'idle')
        self.assertIsNone(group['closure'])

    def test_implicit_empty_alias_does_not_veto_closed_group(self):
        self.board('add', 'Original', '--goal', 'Shared goal', '--deliverable', 'old')
        group = self.board('goal', 'list')['goals'][0]
        identifier = group['id']
        self.board('goal', 'done', identifier, '--as-owner')
        self.board('goal', 'create', 'Other goal', '--id', 'other')
        self.board('add', 'Fresh', '--goal', 'Shared goal', '--deliverable', 'fresh')
        self.board('goal', 'attach', 'other', 'fresh')
        group, = [row for row in self.board('goal', 'list')['goals'] if row['id'] == identifier]
        self.assertEqual(group['status'], 'done')
        alias, = group['aliases']
        self.assertIn('goal is done', self.rejected('goal', 'step', 'add', identifier, 'Closed work'))
        self.assertIn('goal is done', self.rejected('goal', 'step', 'add', alias, 'Closed alias work'))
        self.assertIn('goal is done', self.rejected('add', 'Another child', '--goal-id', alias,
                                                    '--deliverable', 'another'))
        self.board('goal', 'reopen', identifier)
        self.board('goal', 'step', 'add', alias, 'Reopened work')
        self.board('add', 'Another child', '--goal-id', alias, '--deliverable', 'another')

    def test_attach_cannot_move_work_out_of_closed_member(self):
        self.board('add', 'Original', '--goal', 'Shared goal', '--deliverable', 'old')
        original, = self.board('goal', 'list')['goals']
        self.board('goal', 'done', original['id'], '--as-owner')
        self.board('goal', 'create', 'Other goal', '--id', 'other')
        self.board('add', 'Fresh sibling', '--goal', 'Shared goal', '--deliverable', 'fresh')
        self.assertIn('goal is done', self.rejected('goal', 'attach', 'other', 'old'))

    def test_goal_status_precedence_uses_exact_persisted_activity_and_schedule(self):
        self.board('goal', 'create', 'Work together', '--id', 'team')
        self.board('add', 'First', '--goal-id', 'team')
        self.board('add', 'Second', '--goal-id', 'team', '--deliverable', 'second', '--owner', 'reviewer')
        self.board('goal', 'step', 'add', 'team', 'First delivery', '--deliverable', 'work')
        self.board('waiting', 'work', '--for', 'owner', '--reason', 'First decision', '--not-before', '2099-12-17')
        self.board('waiting', 'second', '--for', 'owner', '--reason', 'Second decision', '--not-before', '2099-12-16')

        def team():
            return self.board('goal', 'list')['goals'][0]

        scheduled = team()
        self.assertEqual((scheduled['status'], scheduled['activation_at']), ('scheduled', '2099-12-15T23:00:00.000000Z'))
        self.assertIn('scheduled (2099-12-15T23:00:00.000000Z)', self.run_cmd(CLI, 'board', 'goal', 'list').stdout)
        self.board('block', 'work', '--text', 'Need access')
        self.board('waiting', 'second', '--for', 'owner', '--reason', 'Review now', '--not-before', '2000-01-01')
        self.assertEqual(team()['status'], 'waiting_on_owner')
        record = self.agent_record('lead-full', lastStatus='running')
        self.assertEqual(team()['status'], 'active')
        duplicate = self.agent_record('lead-full', provider='another-provider', status='idle')
        self.assertEqual(team()['status'], 'waiting_on_owner')
        duplicate.unlink()
        self.agent_record('lead-full', status='running', archivedAt='2020-01-01')
        self.board('done', 'second')
        self.assertEqual(team()['status'], 'blocked')
        self.board('start', 'work', '--next', 'Try again')
        self.board('goal', 'park', 'team', '--reason', 'Next cycle')
        path = self.state_file()
        saved = json.loads(path.read_text())
        stamp = datetime.now(timezone.utc)
        for row in [saved['goals']['team'], *saved['items'].values()]:
            row['updated_at'] = (stamp - timedelta(hours=10, minutes=5)).isoformat()
        path.write_text(json.dumps(saved))
        record.write_text('{malformed')
        self.agent_record('lead', status='running')
        self.agent_record('reviewer-full', status='running', lastActivityAt=stamp.isoformat())
        self.assertEqual(team()['idle_hours'], 10)
        self.agent_record('lead-full', status='idle',
                          lastActivityAt=(stamp - timedelta(hours=3, minutes=5)).isoformat(), updatedAt=stamp.isoformat())
        idle = team()
        self.assertEqual((idle['status'], idle['idle_hours'], idle['parked']['reason']), ('idle', 3, 'Next cycle'))
        self.assertIn('idle (3h) · Next cycle', self.run_cmd(CLI, 'board', 'goal', 'list').stdout)
        self.board('done', 'work')
        self.assertEqual(team()['status'], 'done')

    def test_step_phase_is_optional_and_persisted_without_a_schema_upgrade(self):
        created = self.board('goal', 'create', 'Add phases', '--id', 'phases', '--step', 'Existing step')['goal']
        path = self.state_file()
        version = json.loads(path.read_text())['version']
        self.assertNotIn('phase', created['steps'][0])
        added = self.board('goal', 'step', 'add', 'phases', 'Try in staging', '--phase', '  Verify changes  ')['goal']
        staged = added['steps'][1]
        self.assertEqual(staged['phase'], 'Verify changes')
        self.assertEqual(json.loads(path.read_text())['version'], version)
        stored = self.board('goal', 'list', '--all', cwd=self.base)['repositories'][0]['goals'][0]
        self.assertEqual(stored['steps'], added['steps'])
        completed = self.board('goal', 'step', 'complete', 'phases', staged['id'])['goal']
        self.assertEqual(completed['steps'][1]['phase'], 'Verify changes')
        self.assertNotIn('phase', completed['steps'][0])
        for bad in ('   ', 'Build\nVerify'):
            self.rejected('goal', 'step', 'add', 'phases', 'Invalid phase', '--phase', bad)
        self.assertEqual(self.board('goal', 'list')['goals'][0]['steps'], completed['steps'])

    def test_attention_counts_include_only_routed_questions_and_viewer_waits(self):
        self.board('add', 'Open item', '--deliverable', 'open')
        self.board('ask', 'open', 'First question?')
        self.board('ask', 'open', 'Second question?')
        self.board('ask', 'open', 'Still in triage?')
        self.board('with-owner', 'open', 'q-1')
        self.board('seen', 'open', 'q-3')
        self.board('answer', 'open', 'q-2', '--text', 'Answered', '--by', 'Alex')
        self.board('waiting', 'open', '--for', 'Alex', '--reason', 'Verify result')
        self.board('add', 'Waiting on vendor', '--deliverable', 'vendor')
        self.board('waiting', 'vendor', '--waiting-on', 'Vendor', '--check-in', '1d', '--reason', 'Check availability')
        self.set_legacy_outside_person('vendor')
        self.board('waiting', 'vendor', '--for', 'Vendor', '--reason', 'Check availability', '--check-in', '1d')
        self.board('add', 'Done', '--deliverable', 'finished')
        self.board('ask', 'finished', 'Obsolete question')
        self.board('with-owner', 'finished', 'q-1')
        self.board('done', 'finished')
        key = self.board('identity')['repository_key']
        path = self.state_file()
        before = path.read_bytes()

        def counts(viewer):
            return self.board('list', '--all', '--attention-counts', '--viewer', viewer, cwd=self.base)

        self.assertEqual(counts('alex'), {'repositories': [{'repository_key': key, 'count': 2}]})
        self.assertEqual(counts('Casey'), {'repositories': [{'repository_key': key, 'count': 1}]})
        self.assertEqual(path.read_bytes(), before)
        self.board('waiting', 'open', '--reason', 'First question?', '--question', 'q-1')
        self.assertEqual(counts('Alex'), {'repositories': [{'repository_key': key, 'count': 1}]})

    def test_known_outside_recipient_is_named_in_confirmation_and_activity(self):
        self.board('add', 'Work', '--deliverable', 'work')
        self.board('waiting', 'work', '--waiting-on', 'Vendor', '--reason', 'Find contact', '--check-in', '1d')
        self.set_legacy_outside_person('work')
        result = self.run_cmd(CLI, 'board', 'waiting', 'work', '--for', 'vendor', '--reason', 'Check availability',
                              '--check-in', '1d')
        self.assertIn('Waiting on Vendor: Check availability', result.stdout)
        item = self.board('show', 'work')['item']
        self.assertEqual(item['activity'][0]['text'], 'Waiting on Vendor: Check availability')

    def test_owner_aliases_resolve_for_legacy_and_new_waits(self):
        overlay = self.repo/'agent-kit.toml'
        overlay.write_text(overlay.read_text()+'\n[work_board]\nowner_aliases = ["AlphaLogin"]\n')
        self.board('add', 'Work', '--deliverable', 'work')
        item = self.board('waiting', 'work', '--for', 'ALPHALOGIN', '--reason', 'Verify result')['item']
        self.assertEqual(item['owner_wait']['for_identity'], {'kind': 'owner', 'name': 'Alex'})
        self.assertEqual(item['owner_wait']['for'], 'Alex')
        self.assertTrue(item['derived']['waiting_on_you'])
        self.assertEqual(self.board('goal', 'list')['goals'][0]['status'], 'waiting_on_owner')
        self.assertTrue(self.board('show', 'work', '--viewer', 'alphalogin')['item']['derived']['waiting_on_you'])
        self.assertFalse(self.board('show', 'work', '--viewer', 'Other')['item']['derived']['waiting_on_you'])
        path = self.state_file()
        data = json.loads(path.read_text())
        wait = data['items']['work']['owner_wait']
        self.assertEqual(wait['for'], 'ALPHALOGIN')
        del wait['for_identity']
        data['items']['work']['activity'][0]['text'] = 'Waiting on AlphaLogin: Verify result'
        path.write_text(json.dumps(data))
        projected = self.board('show', 'work')['item']
        self.assertTrue(projected['derived']['waiting_on_you'])
        self.assertEqual(projected['owner_wait']['for'], 'Alex')
        self.assertEqual(projected['activity'][0]['text'], 'Waiting on Alex: Verify result')
        before = path.read_bytes()
        error = self.rejected('waiting', 'work', '--for', 'Other', '--reason', 'Verify result')
        self.assertIn('Valid names: Alex, AlphaLogin', error)
        self.assertIn('confirm creating an outside person', error)
        self.assertEqual(path.read_bytes(), before)
        wait['for'] = 'Other'
        path.write_text(json.dumps(data))
        self.assertIn('unknown_wait_recipient', {row['code'] for row in self.board('lint')['findings']})

    def test_owner_alias_linked_question_can_start_discussion(self):
        overlay = self.repo/'agent-kit.toml'
        overlay.write_text(overlay.read_text()+'\n[work_board]\nowner_aliases = ["AlphaLogin"]\n')
        self.board('add', 'Work', '--deliverable', 'work')
        question = self.board('ask', 'work', 'Review the approach?')['question']['id']
        item = self.board('waiting', 'work', '--question', question, '--for', 'AlphaLogin',
                          '--reason', 'Review the approach')['item']
        payload = json.dumps({'by': 'Alex', 'delivery_plan': [
            {'kind': 'primary', 'agentId': 'project-orchestrator', 'workspaceId': 'main',
             'title': 'Orchestrator', 'message': 'Discuss the approach.'},
        ]})
        discussion = self.board('discuss', 'work', question, '--payload-stdin',
                                '--repository-key', item['repository_key'],
                                '--if-updated-at', item['updated_at'], input=payload)['question']
        self.assertEqual(discussion['id'], question)
        self.assertIsNone(discussion['answer'])

    def test_outside_wait_rejects_contact_handles_without_writing(self):
        self.board('add', 'Work', '--deliverable', 'work')
        path = self.state_file()
        before = path.read_bytes()
        for handle in ('partner@example.test', '@partner', '+1 (555) 010-1234'):
            with self.subTest(handle=handle):
                error = self.rejected('waiting', 'work', '--waiting-on', handle, '--check-in', '1d',
                                      '--reason', 'Check availability')
                self.assertIn('display name', error)
                self.assertNotIn(handle, error)
                self.assertEqual(path.read_bytes(), before)

    def test_questions_and_answers_reject_contact_details_without_echo_or_writes(self):
        self.board('add', 'Work', '--deliverable', 'work')
        direct = self.board('ask', 'work', 'Confirm timing?', '--with-owner')['question']['id']
        outside = self.board('ask', 'work', 'Confirm delivery?', '--waiting-on', 'Outside partner',
                             '--check-in', '1d')['question']['id']
        path = self.state_file()
        before = path.read_bytes()
        for handle in ('partner@example.test', '@fixture-partner', '@AGENTS.md.extra', '+1 (202) 555-0142'):
            for command in (
                ('ask', 'work', 'Contact '+handle, '--waiting-on', 'Outside partner', '--check-in', '1d'),
                ('ask', 'work', 'Check timing?', '--waiting-on', 'Outside partner '+handle, '--check-in', '1d'),
                ('ask', 'work', 'Check timing?', '--choice', 'Contact '+handle),
                ('ask', 'work', 'Check timing?', '--intent', handle),
                ('answer', 'work', direct, '--text', 'Contact '+handle),
                ('answer', 'work', direct, '--text', 'Confirmed', '--by', handle),
                ('outside-answer', 'work', outside, '--text', 'Contact '+handle),
            ):
                with self.subTest(verb=command[0], handle=handle):
                    error = self.rejected(*command)
                    self.assertIn('contact details', error)
                    self.assertNotIn(handle, error)
                    self.assertEqual(path.read_bytes(), before)
        references = ('Use /opt/fixture/python@3.14/bin/python with @fixture/package@1.2.3.\n'
                      'The Claude adapter adds this line:\n+@AGENTS.md\n')
        self.board('ask', 'work', references)
        self.board('answer', 'work', direct, '--text', references)
        self.board('outside-answer', 'work', outside, '--text', 'Confirmed')

    def test_owner_waits_project_independent_open_questions(self):
        self.board('add', 'Two decisions')
        for description in ('Choose a time', 'Choose a location'):
            question = self.board('ask', 'work', description)['question']
            self.board('with-owner', 'work', question['id'])

        item = self.board('show', 'work')['item']
        self.assertIsNone(item['owner_wait'])
        self.assertEqual([wait['question_id'] for wait in item['owner_waits']], ['q-1', 'q-2'])
        self.board('answer', 'work', 'q-1', '--text', 'Morning', '--by', 'Alex')

        updated = self.board('list')['items'][0]
        self.assertEqual([wait['question_id'] for wait in updated['owner_waits']], ['q-2'])
        goal = self.board('goal', 'list')['goals'][0]
        self.assertEqual([wait['question_id'] for wait in goal['owner_waits']], ['q-2'])

    def test_question_identity_and_blocks_are_saved_and_stable_across_worktrees(self):
        self.board('add', 'First item')
        question = self.board('ask', 'work', 'Choose a time', '--blocks', 'Booking the room')['question']
        self.assertEqual(question['id'], 'q-1')
        self.assertRegex(question['global_id'], r'^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$')
        self.assertEqual(question['asker_identity'], {'kind': 'agent', 'id': question['asked_by']})
        self.assertEqual(question['recipient_identity'], {'kind': 'owner', 'name': 'Alex'})
        self.assertTrue(question['origin_host'])
        self.assertEqual(question['blocks'], 'Booking the room')

        persisted = json.loads(self.state_file().read_text())['items']['work']['questions'][0]
        for field in ('global_id', 'asker_identity', 'recipient_identity', 'origin_host', 'blocks'):
            self.assertEqual(persisted[field], question[field])
        linked = self.linked()
        self.assertEqual(self.board('show', 'work', cwd=linked)['item']['questions'], [question])
        display = self.run_cmd(CLI, 'board', 'show', 'work', cwd=linked).stdout
        self.assertIn(question['global_id'], display)
        self.assertIn('Blocks: Booking the room', display)
        self.assertIn(question['origin_host'], display)

        sibling = self.make_repo('sibling')
        self.board('add', 'Second item', cwd=sibling)
        other = self.board('ask', 'work', 'Choose a time', cwd=sibling)['question']
        self.assertEqual(other['id'], question['id'])
        self.assertNotEqual(other['global_id'], question['global_id'])
        self.assertEqual(other['origin_host'], question['origin_host'])
        self.assertNotIn('blocks', other)

    def test_notes_withdrawal_and_duplicate_warning_keep_local_question_history(self):
        self.board('add', 'Schedule a visit')
        first = self.board('ask', 'work', 'Can we reserve the larger room?')['question']
        self.board('with-owner', 'work', first['id'])
        duplicate = self.run_cmd(CLI, 'board', 'ask', 'work', 'Can we reserve the larger room!', '--json')
        self.assertIn('possible duplicate', duplicate.stderr.lower())
        self.assertIn(first['id'], duplicate.stderr)
        self.assertEqual(json.loads(duplicate.stdout)['question']['id'], 'q-2')

        with_note = self.board('question-note', 'work', first['id'], '--note', 'The smaller room is available.')
        entry = with_note['question']['notes'][0]
        self.assertEqual((entry['text'], entry['by']), ('The smaller room is available.', 'lead-full'))
        withdrawn = self.board('withdraw', 'work', first['id'], '--reason', 'The visit moved online')['question']
        self.assertEqual(withdrawn['state'], 'resolved')
        self.assertEqual(withdrawn['withdrawal']['reason'], 'The visit moved online')
        self.assertEqual(withdrawn['notes'], [entry])
        self.assertIn('closed', self.rejected('question-note', 'work', first['id'], '--note', 'More context'))
        self.assertIn('closed', self.rejected('answer', 'work', first['id'], '--text', 'Yes'))
        self.assertEqual(self.board('list', '--all', '--attention-counts')['repositories'][0]['count'], 0)

    def test_bundle_answer_commits_all_or_none_and_preserves_choice_validation(self):
        self.board('add', 'Two approvals')
        self.board('ask', 'work', 'Approve the first change?', '--choice', 'Yes')
        self.board('ask', 'work', 'Approve the second change?', '--choice', 'No')
        for identifier in ('q-1', 'q-2'):
            self.board('with-owner', 'work', identifier)
        path = self.state_file()
        before = path.read_bytes()
        self.assertIn('recorded choices', self.rejected('answer', 'work', 'q-1', '--also', 'q-2', '--text', 'Yes'))
        self.assertEqual(path.read_bytes(), before)
        result = self.board('answer', 'work', 'q-1', '--also', 'q-2', '--other', 'Use the pilot', '--by', 'Alex')
        self.assertEqual([q['id'] for q in result['questions']], ['q-1', 'q-2'])
        self.assertEqual(result['question'], result['questions'][0])
        self.assertEqual(result['questions'][0]['answer'], result['questions'][1]['answer'])
        self.assertTrue(result['questions'][1]['answer']['other'])
        self.assertEqual(result['questions'][1]['answer']['by'], 'Alex')

    def test_outside_question_wait_can_close_or_return_to_the_owner(self):
        self.board('add', 'Venue review')
        first = self.board('ask', 'work', 'Confirm entrance hours', '--waiting-on', 'Venue coordinator',
                           '--check-in', '3d')['question']
        self.assertEqual(first['outside_wait']['person'], 'Venue coordinator')
        delay = datetime.fromisoformat(first['outside_wait']['next_check_in_at']) - datetime.fromisoformat(first['asked_at'])
        self.assertEqual(delay, timedelta(days=3))
        second = self.board('ask', 'work', 'Select a signage layout')['question']
        self.board('with-owner', 'work', second['id'])
        self.board('waiting', 'work', '--question', second['id'], '--waiting-on', 'Print shop', '--check-in', '1d')
        item = self.board('list')['items'][0]
        self.assertEqual([wait['question_id'] for wait in item['waiting_on_others']], [first['id'], second['id']])
        self.assertEqual(item['owner_waits'], [])
        self.assertEqual(self.board('list', '--all', '--attention-counts')['repositories'][0]['count'], 0)
        self.assertIn('outside', self.rejected('answer', 'work', second['id'], '--text', 'Use layout A'))

        closed = self.board('outside-answer', 'work', first['id'], '--text', 'The entrance opens at eight')['question']
        self.assertEqual(closed['state'], 'resolved')
        self.assertIsNone(closed['answer'])
        self.assertEqual(closed['outside_answers'][0]['person'], 'Venue coordinator')
        handed_off = self.board('outside-answer', 'work', second['id'], '--text', 'Layout A is printable',
                                '--handoff')['question']
        self.assertEqual(handed_off['state'], 'with_owner')
        self.assertIsNone(handed_off['answer'])
        self.assertEqual(handed_off['outside_answers'][0]['text'], 'Layout A is printable')
        item = self.board('show', 'work')['item']
        self.assertEqual(item['waiting_on_others'], [])
        self.assertEqual([wait['question_id'] for wait in item['owner_waits']], [second['id']])

    def test_outside_standalone_handoff_preserves_an_independent_owner_wait(self):
        self.board('add', 'Venue review')
        self.board('waiting', 'work', '--waiting-on', 'Venue desk', '--check-in', '3d', '--reason', 'Confirm room access')
        first = self.board('waiting', 'work', '--for', 'owner', '--reason', 'Approve signage')['item']['owner_wait']
        handed_off = self.board('outside-answer', 'work', '--handoff', 'The venue can open the side door')
        self.assertEqual(handed_off['item']['owner_wait'], first)
        self.assertEqual(handed_off['item']['waiting_on_others'], [])
        self.assertEqual(len(handed_off['item']['owner_waits']), 2)
        self.assertEqual(handed_off['question']['text'], 'Confirm room access')
        self.assertEqual(handed_off['question']['outside_answers'][0]['person'], 'Venue desk')

    def test_outside_handoff_enters_queue_even_with_another_linked_owner_wait(self):
        self.board('add', 'Venue review')
        self.board('ask', 'work', 'Approve signage', '--id', 'signage')
        self.board('with-owner', 'work', 'signage')
        self.board('waiting', 'work', '--question', 'signage', '--reason', 'Approve signage')
        self.board('ask', 'work', 'Confirm room access', '--id', 'access',
                   '--waiting-on', 'Venue desk', '--check-in', '3d')
        handed_off = self.board('outside-answer', 'work', 'access', '--text', 'Use the side door', '--handoff')
        self.assertEqual(handed_off['question']['agent_check']['state'], 'confirmed')
        self.assertEqual([wait['question_id'] for wait in handed_off['item']['owner_waits']], ['signage', 'access'])
        first = self.board('waiting', 'work', '--waiting-on', 'Print shop', '--check-in', '3d',
                           '--reason', 'Confirm printing')['item']['owner_wait']
        additional = self.board('outside-answer', 'work', '--text', 'Printing is possible', '--handoff')
        self.assertEqual(additional['item']['owner_wait'], first)
        self.assertEqual(additional['question']['agent_check']['state'], 'confirmed')
        self.assertEqual(len(additional['item']['owner_waits']), 3)

    def test_standalone_outside_wait_excludes_stall_and_keeps_history(self):
        self.board('add', 'Book a room')
        self.board('waiting', 'work', '--for', 'owner', '--reason', 'Find a room')
        self.board('waiting', 'work', '--waiting-on', 'Booking desk', '--check-in', '3d')
        item = self.board('show', 'work')['item']
        self.assertIsNone(item['owner_wait'])
        self.assertEqual(item['waiting_on_others'][0]['person'], 'Booking desk')
        self.assertEqual(item['waiting_on_others'][0]['reason'], 'Find a room')
        self.assertFalse(any(finding['code'] == 'goal_without_work' for finding in self.board('lint')['findings']))
        path = self.state_file()
        stored = json.loads(path.read_text())
        oldest = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
        stored['items']['work']['updated_at'] = oldest
        for goal in stored['goals'].values():
            goal['updated_at'] = oldest
        path.write_text(json.dumps(stored))
        stale = self.board('check', '--stale')
        self.assertNotIn('goals', stale)
        self.assertFalse(any(finding.get('deliverable') == 'work' for finding in stale.get('findings', [])))
        result = self.board('outside-answer', 'work', '--text', 'Room two is reserved')['item']
        self.assertEqual(result['waiting_on_others'], [])
        self.assertEqual(result['outside_answers'][0]['text'], 'Room two is reserved')

    def test_outside_answer_requires_explicit_text_for_an_ambiguous_reply(self):
        self.board('add', 'Venue review')
        item = self.board('waiting', 'work', '--waiting-on', 'Booking desk', '--check-in', '3d',
                          '--reason', 'Find a room')['item']
        for value in ('q-1', 'access', ' q-1 ', '\taccess\n', ' Q-1 ', 'q_1'):
            with self.subTest(value=value):
                self.assertIn('--text', self.rejected('outside-answer', 'work', value))
                self.assertEqual(self.board('show', 'work')['item'], item)
        result = self.board('outside-answer', 'work', '--text', 'access')['item']
        self.assertEqual(result['waiting_on_others'], [])
        self.assertEqual(result['outside_answers'][-1]['text'], 'access')

    def test_question_references_normalize_whitespace_and_match_exact_ids(self):
        self.board('add', 'Venue review')
        self.board('waiting', 'work', '--waiting-on', 'Booking desk', '--check-in', '3d',
                   '--reason', 'Find a room')
        for identifier, question in (('q-1', 'Confirm entrance'), ('q_1', 'Confirm room')):
            self.board('ask', 'work', question, '--id', identifier,
                       '--waiting-on', 'Venue', '--check-in', '3d')
        self.board('ask', 'work', 'Approve signage', '--id', 'q-01')
        self.board('ask', 'work', 'Approve access', '--id', 'access')

        state = self.state_file()
        before = state.read_bytes()
        commands = (
            ('answer', '{id}', '--text', 'Approved'),
            ('answer', 'access', '--text', 'Approved', '--also', '{id}'),
            ('outside-answer', '{id}', '--text', 'Confirmed'),
            ('resolve', '{id}', '--note', 'Handled'),
            ('withdraw', '{id}', '--reason', 'Closed'),
            ('with-owner', '{id}'),
            ('seen', '{id}'),
            ('discuss', '{id}'),
            ('confirm', '{id}'),
            ('question-note', '{id}', '--note', 'Context'),
            ('waiting', '--question', '{id}', '--reason', 'Review'),
            ('defer', '--question', '{id}', '--not-before', '2099-01-01'),
            ('ask', 'Follow up', '--follow-up', '{id}'),
            ('ask', 'Replace', '--supersedes', '{id}'),
        )
        for identifier, error in ((' Q-1 ', 'lowercase slug'), ('q:1', 'lowercase slug'),
                                  ('q-001', 'unknown question ID')):
            for verb, *arguments in commands:
                with self.subTest(verb=verb, arguments=arguments, identifier=identifier):
                    result = self.rejected(verb, 'work', *(arg.format(id=identifier) for arg in arguments))
                    self.assertIn(error, result)
                    self.assertEqual(state.read_bytes(), before)

        outside = self.board('outside-answer', 'work', ' \tq_1 ', 'Room confirmed')
        self.assertEqual(outside['question']['id'], 'q_1')
        remaining_waits = [None, 'q-1']
        self.assertEqual([wait.get('question_id') for wait in outside['item']['waiting_on_others']], remaining_waits)
        steps = (
            ('with-owner', (' q-01 ',), 'q-01'),
            ('waiting', ('--question', ' q-01 ', '--reason', 'Review'), 'q-01'),
            ('answer', (' q-01 ', '--text', 'Approved', '--also', ' access '), 'q-01'),
            ('resolve', (' q-01 ', '--note', 'Handled'), 'q-01'),
            ('ask', ('Follow up', '--follow-up', ' access ', '--id', 'revision'), 'revision'),
            ('ask', ('Replace', '--supersedes', ' revision ', '--id', 'replacement'), 'replacement'),
            ('withdraw', (' replacement ', '--reason', 'Closed'), 'replacement'),
        )
        for verb, arguments, expected in steps:
            with self.subTest(verb=verb, arguments=arguments):
                result = self.board(verb, 'work', *arguments)
                if verb == 'waiting':
                    self.assertEqual(result['item']['owner_wait']['question_id'], expected)
                else:
                    self.assertEqual(result['question']['id'], expected)
                self.assertEqual([wait.get('question_id') for wait in result['item']['waiting_on_others']], remaining_waits)

    def test_guarded_done_cannot_hide_active_outside_wait_and_withdrawal_clears_projection(self):
        self.board('add', 'Venue review')
        self.board('waiting', 'work', '--for', 'owner', '--reason', 'Approve signage')
        question = self.board('ask', 'work', 'Confirm entrance hours', '--waiting-on', 'Venue desk',
                              '--check-in', '3d')['question']
        item = self.board('show', 'work')['item']
        self.assertIn('active outside waits', self.rejected('done', 'work',
                      '--if-owner-wait-since', item['owner_wait']['since'], '--if-updated-at', item['updated_at']))
        closed = self.board('withdraw', 'work', question['id'], '--reason', 'Unneeded')['question']
        self.assertNotIn('outside_wait', closed)
        self.assertEqual(closed['withdrawal']['reason'], 'Unneeded')
        self.assertEqual(self.board('show', 'work')['item']['waiting_on_others'], [])

    def test_owner_wait_renewal_keeps_start_and_reschedules_from_update(self):
        self.board('add', 'Review', '--deliverable', 'work')
        original = self.board('waiting', 'work', '--for', 'owner', '--reason', 'Review initial draft', '--check-in', '1d')['item']
        renewed = self.board('waiting', 'work', '--for', 'owner', '--reason', 'Review updated draft', '--check-in', '2h')['item']
        self.assertNotEqual(original['updated_at'], renewed['updated_at'])
        self.assertEqual(renewed['owner_wait']['since'], original['owner_wait']['since'])
        self.assertEqual(renewed['owner_wait']['reason'], 'Review updated draft')
        self.assertEqual(datetime.fromisoformat(renewed['owner_wait']['next_check_in_at'])
                         - datetime.fromisoformat(renewed['updated_at']), timedelta(hours=2))

        question = self.board('ask', 'work', 'Approve the draft?')['question']
        replacement = self.board('waiting', 'work', '--question', question['id'],
                                 '--reason', 'Approve the draft')['item']
        self.assertEqual(replacement['owner_wait']['since'], replacement['updated_at'])

    def test_deferred_wait_renewal_retains_schedule_and_rejects_stale_actions(self):
        self.board('add', 'Review', '--deliverable', 'work')
        original = self.board('waiting', 'work', '--for', 'owner', '--reason', 'Review initial draft',
                              '--not-before', '2099-01-02')['item']
        renewed = self.board('waiting', 'work', '--for', 'owner', '--reason', 'Review updated draft', '--check-in', '2h')['item']
        first, current = original['owner_wait'], renewed['owner_wait']
        for field in ('since', 'not_before', 'not_before_input'):
            self.assertEqual(current[field], first[field])
        self.assertTrue(renewed['derived']['scheduled'])
        self.assertFalse(renewed['derived']['waiting_on_you'])
        self.assertEqual(datetime.fromisoformat(current['next_check_in_at'])
                         - datetime.fromisoformat(current['not_before']), timedelta(hours=2))
        replacement = self.board('waiting', 'work', '--for', 'owner', '--reason', 'Review updated draft',
                                 '--not-before', '2099-01-03')['item']['owner_wait']
        self.assertEqual(replacement['not_before_input'], '2099-01-03')
        self.assertEqual(replacement['since'], first['since'])

        for verb, options in (('done', ()), ('defer', ('--not-before', '2099-01-04'))):
            with self.subTest(verb=verb):
                command = (verb, 'work', '--if-owner-wait-since', first['since'], *options)
                self.assertIn('requires --if-updated-at', self.rejected(*command))
                self.assertIn('deliverable changed',
                              self.rejected(*command, '--if-updated-at', original['updated_at']))

    def test_outside_wait_renewal_keeps_start_for_the_same_person(self):
        self.board('add', 'Review', '--deliverable', 'work')
        original = self.board('waiting', 'work', '--waiting-on', 'Venue coordinator',
                              '--check-in', '1d', '--reason', 'Get opening hours')['item']
        renewed = self.board('waiting', 'work', '--waiting-on', 'Venue coordinator',
                             '--check-in', '3h', '--reason', 'Get weekend hours')['item']
        wait, = renewed['waiting_on_others']
        self.assertEqual(wait['since'], original['waiting_on_others'][0]['since'])
        self.assertEqual(wait['reason'], 'Get weekend hours')
        self.assertEqual(datetime.fromisoformat(wait['next_check_in_at'])
                         - datetime.fromisoformat(renewed['updated_at']), timedelta(hours=3))

        replacement = self.board('waiting', 'work', '--waiting-on', 'Venue manager',
                                 '--check-in', '1d', '--reason', 'Confirm opening hours')['item']
        self.assertEqual(replacement['waiting_on_others'][0]['since'], replacement['updated_at'])

    def test_blocker_renewal_keeps_identity_and_other_blockers(self):
        self.board('add', 'Review', '--deliverable', 'work')
        self.board('add', 'Dependency', '--deliverable', 'setup')
        flags = ('block', 'work', '--wait-kind', 'dependency', '--depends-on', 'setup')
        original = self.board(*flags, '--reason', 'Wait for setup')['item']['blockers'][0]
        self.board('block', 'work', '--wait-kind', 'ci', '--reason', 'Wait for checks')
        renewed = self.board(*flags, '--reason', 'Wait for the setup result', '--check-in', '3h')['item']
        blocker, other = renewed['blockers']
        self.assertEqual(blocker['since'], original['since'])
        self.assertEqual(blocker['id'], original['id'])
        self.assertEqual(blocker['text'], 'Wait for the setup result')
        self.assertEqual(datetime.fromisoformat(blocker['next_check_in_at'])
                         - datetime.fromisoformat(renewed['updated_at']), timedelta(hours=3))
        self.assertEqual(other['text'], 'Wait for checks')
        again = self.board('block', 'work', '--wait-kind', 'ci', '--reason', 'Wait for checks',
                           '--check-in', '4h')['item']
        self.assertEqual(len(again['blockers']), 2)
        self.assertEqual(again['blockers'][1]['since'], other['since'])

    def test_due_outside_check_in_becomes_owner_todo_without_sending(self):
        self.board('add', 'Venue review')
        self.board('ask', 'work', 'Confirm entrance hours', '--waiting-on', 'Venue coordinator', '--check-in', '3d')
        path = self.state_file()
        data = json.loads(path.read_text())
        wait = data['items']['work']['questions'][0]['outside_wait']
        counts = ('list', '--all', '--attention-counts')
        extended = (*counts, '--include-outside-check-ins')
        empty_count = {'repository_key': data['repository']['repository_key'], 'count': 0}
        self.assertEqual(self.board(*counts, cwd=self.base)['repositories'], [empty_count])
        self.assertEqual(self.board(*extended, cwd=self.base)['repositories'],
                         [dict(empty_count, next_activation=wait['next_check_in_at'])])
        self.assertEqual(self.board(*extended, '--viewer', 'Other', cwd=self.base)['repositories'], [empty_count])
        wait['next_check_in_at'] = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
        path.write_text(json.dumps(data))

        self.assertEqual(self.board('reminders')['outside_check_ins_due'], 1)
        self.assertFalse(self.sends.exists())
        item = self.board('show', 'work')['item']
        pending = item['waiting_on_others'][0]
        self.assertEqual(pending['next_check_in_at'], wait['next_check_in_at'])
        self.assertNotIn('last_check_in', pending)
        self.assertEqual(self.board(*counts, cwd=self.base)['repositories'], [empty_count])
        self.assertEqual(self.board(*extended, cwd=self.base)['repositories'], [dict(empty_count, count=1)])
        flags = ('work', '--question', 'q-1', '--if-check-in-at', pending['next_check_in_at'],
                 '--if-updated-at', item['updated_at'])
        self.assertIn('deliverable changed', self.rejected('outside-check-in', *flags[:-1], 'stale'))
        self.assertIn('outside check-in changed', self.rejected('outside-check-in', 'work', '--question', 'q-1',
                      '--if-check-in-at', 'stale', '--if-updated-at', item['updated_at']))
        postponed = self.board('outside-check-in', *flags, '--later')['item']
        next_check = postponed['waiting_on_others'][0]
        self.assertNotIn('last_check_in', next_check)
        self.assertEqual(datetime.fromisoformat(next_check['next_check_in_at']) - datetime.fromisoformat(postponed['updated_at']),
                         timedelta(days=1))
        self.assertEqual(self.board(*extended, cwd=self.base)['repositories'],
                         [dict(empty_count, next_activation=next_check['next_check_in_at'])])
        data = json.loads(path.read_text())
        data['items']['work']['questions'][0]['outside_wait']['next_check_in_at'] = pending['next_check_in_at']
        path.write_text(json.dumps(data))
        item = self.board('outside-check-in', *flags[:-1], postponed['updated_at'])['item']
        wait = item['waiting_on_others'][0]
        self.assertEqual(wait['last_check_in']['by'], {'kind': 'agent', 'id': 'lead-full'})
        self.assertEqual(wait['last_check_in']['status'], 'followed_up')
        self.assertEqual(datetime.fromisoformat(wait['next_check_in_at']) - datetime.fromisoformat(item['updated_at']),
                         timedelta(days=3))
        self.assertFalse(self.sends.exists())
        answer = self.board('outside-answer', 'work', 'q-1', '--text', 'Confirmed')['question']
        self.assertEqual(answer['outside_answers'][0]['answered_by']['id'], pending['person_id'])
        self.assertEqual(answer['outside_answers'][0]['recorded_by']['id'], 'lead-full')
        self.assertNotIn('outside_check_ins_due', self.board('reminders'))

    def test_dependency_completes_and_queues_once(self):
        agents = Path(self.env['PASEO_HOME'])/'agents'/'codex'
        agents.mkdir(parents=True)
        (agents/'lead-full.json').write_text(json.dumps({'id': 'lead-full', 'status': 'idle',
                                                        'labels': {'role': 'Lead'}}))
        (agents/'project-orchestrator.json').write_text(json.dumps({'id': 'project-orchestrator', 'status': 'idle',
                                                                   'labels': {'role': 'Orchestrator'}}))
        self.board('add', 'Dependent', '--deliverable', 'dependent')
        self.board('add', 'Dependency', '--deliverable', 'dependency')
        self.board('block', 'dependent', '--wait-kind', 'dependency', '--depends-on', 'dependency',
                   '--reason', 'Wait for setup')
        self.assertIn('cycle', self.rejected('block', 'dependency', '--wait-kind', 'dependency',
                                             '--depends-on', 'dependent', '--reason', 'Wait for result'))
        self.assertEqual(self.board('reminders')['check_ins_queued'], 0)
        self.board('done', 'dependency')
        foreign = {**self.env, 'PASEO_AGENT_ID': 'foreign-orchestrator'}
        self.assertEqual(self.board('reminders', env=foreign)['check_ins_queued'], 1)
        sends = self.wait_for_sends(1)
        self.assertEqual(self.senders.read_text().splitlines(), ['unattributed'])
        self.assertIn('project-orchestrator\t', sends[0])
        self.assertIn('dependent is ready after dependency completed', sends[0])
        self.assertEqual(self.board('reminders')['check_ins_queued'], 0)
        self.assertEqual(len(self.sends.read_text().splitlines()), 1)
        updated = self.board('show', 'dependent')['item']
        self.assertEqual(updated['status'], 'planned')
        self.assertEqual(updated['blockers'], [])

    def test_outside_person_creation_requires_owner_confirmation(self):
        self.board('add', 'Review', '--deliverable', 'work')
        self.board('waiting', 'work', '--waiting-on', 'Partner', '--reason', 'Verify', '--check-in', '1d')
        self.assertIn('unknown wait recipient', self.rejected('waiting', 'work', '--for', 'Partner',
                                                              '--reason', 'Verify', '--check-in', '1d'))
        request = self.board('person-request', 'work', '--name', 'Partner')['question']
        self.assertIn('requires a recorded Create answer', self.rejected('person-confirm', 'work', request['id']))
        self.board('with-owner', 'work', request['id'])
        self.board('answer', 'work', request['id'], '--other', 'Create', '--by', 'Alex')
        self.assertIn('requires a recorded Create answer', self.rejected('person-confirm', 'work', request['id']))
        self.assertNotIn('outside_people', json.loads(self.state_file().read_text())['repository'])
        request = self.board('person-request', 'work', '--name', 'Partner')['question']
        self.board('with-owner', 'work', request['id'])
        self.board('answer', 'work', request['id'], '--text', 'Create', '--by', 'Alex')
        self.board('person-confirm', 'work', request['id'])
        self.board('person-confirm', 'work', request['id'])
        repository = json.loads(self.state_file().read_text())['repository']
        person, = repository['outside_people']
        self.assertEqual(person['name'], 'Partner')
        self.assertIn('requires --check-in', self.rejected('waiting', 'work', '--for', 'partner',
                                                          '--reason', 'Verify'))
        item = self.board('waiting', 'work', '--for', 'partner', '--reason', 'Verify', '--check-in', '1d')['item']
        self.assertEqual(item['waiting_on_others'][0]['person_id'], person['id'])

    def test_archived_owner_and_legacy_blocker_are_visible_in_goal_rollup(self):
        self.board('add', 'Work', '--deliverable', 'work')
        self.board('block', 'work', '--text', 'Wait for rollout')
        self.agent_record('lead-full', status='closed', archivedAt='2026-01-01T00:00:00Z')
        projected = self.board('show', 'work')['item']
        self.assertEqual(projected['derived']['needs_owner'], 'archived')
        self.assertEqual(projected['derived']['wait_reasons'][0]['kind'], 'legacy')
        goal = self.board('goal', 'list')['goals'][0]
        self.assertEqual(goal['needs_owner_count'], 1)
        self.assertEqual(goal['waiting_reasons'][0]['count'], 1)

    def test_reminders_keep_unclaimed_work_assigned_to_the_project_orchestrator(self):
        owner = 'project-orchestrator'
        self.board('add', 'Work', '--deliverable', 'work', '--owner', owner)
        for status in ('running', 'closed', 'stopped', 'unknown'):
            with self.subTest(status=status):
                self.agent_record(owner, status=status, labels={'role': 'Orchestrator'},
                                  cwd=str(self.repo), updatedAt='2020-01-01T00:00:00Z')
                item = self.board('show', 'work')['item']
                self.assertEqual(item['owner'], owner)
                self.assertIsNone(item['claim'])
                self.assertNotIn('needs_owner', item['derived'])
                self.assertNotIn('needs_owner_count', self.board('goal', 'list')['goals'][0])
                self.assertEqual(self.board('reminders')['check_ins_queued'], 0)
                self.assertFalse(self.sends.exists())

    def test_goal_review_and_stale_next_reminders_target_agents_and_dedupe(self):
        self.agent_record('project-orchestrator', status='idle', labels={'role': 'Orchestrator'}, cwd=str(self.repo))
        self.agent_record('lead-full', status='idle', labels={'role': 'Lead'}, cwd=str(self.repo))
        review = self.board('goal', 'create', 'Delivery', '--id', 'delivery', '--step', 'Confirm result')['goal']
        self.board('goal', 'step', 'complete', review['id'], review['steps'][0]['id'])
        self.board('add', 'Open work', '--deliverable', 'work', '--next', 'Update the guide')
        self.board('claim', 'work')
        path = self.state_file()
        stored = json.loads(path.read_text())
        old = '2000-01-01T00:00:00.000000Z'
        stored['goals']['delivery']['steps'][0]['completed_at'] = old
        stored['items']['work']['_next_at'] = old
        path.write_text(json.dumps(stored))
        self.assertEqual(self.board('reminders')['check_ins_queued'], 2)
        sends = self.wait_for_sends(2)
        self.assertIn('project-orchestrator\tWork Board goals ready for owner review: delivery.', sends[0])
        self.assertIn('lead-full\tWork Board work needs a Next update.', sends[1])
        self.assertEqual(self.board('reminders')['check_ins_queued'], 0)
        findings = self.board('check', '--stale')['findings']
        self.assertIn('goal_ready_to_close', [finding['code'] for finding in findings])

    def test_goal_reminders_skip_legacy_goals_without_migrating_saved_board(self):
        legacy_repo = self.make_repo('legacy')
        self.board('add', 'Legacy work', '--deliverable', 'legacy', cwd=legacy_repo)
        self.board('done', 'legacy', cwd=legacy_repo)
        key = self.board('identity', cwd=legacy_repo)['repository_key']
        legacy = self.state/'agent-kit'/'board'/(key+'.json')
        previous = json.loads(legacy.read_text())
        previous['version'] = 1
        del previous['goals']
        del previous['items']['legacy']['_goal_id']
        legacy.write_text(json.dumps(previous))
        before = legacy.read_bytes()

        self.agent_record('project-orchestrator', status='idle', labels={'role': 'Orchestrator'}, cwd=str(self.repo))
        self.board('goal', 'create', 'Delivery', '--id', 'delivery')
        path = self.state_file()
        saved = json.loads(path.read_text())
        saved['goals']['delivery']['created_at'] = '2000-01-01T00:00:00Z'
        path.write_text(json.dumps(saved))
        self.assertEqual(self.board('reminders')['check_ins_queued'], 1)
        self.assertIn('goals ready for owner review: delivery.', self.wait_for_sends(1)[0])
        self.assertEqual(self.board('reminders')['check_ins_queued'], 0)
        self.assertEqual(legacy.read_bytes(), before)

    def test_missing_owner_is_visible_only_after_a_complete_local_scan(self):
        self.board('add', 'Work', '--deliverable', 'work')
        agents = Path(self.env['PASEO_HOME'])/'agents'
        agents.parent.mkdir(exist_ok=True)
        agents.touch()  # The configured store cannot be scanned as a directory.
        item = self.board('show', 'work')['item']
        self.assertEqual(item['owner'], 'lead-full')
        self.assertNotIn('needs_owner', item['derived'])
        self.assertNotIn('needs_owner_count', self.board('goal', 'list')['goals'][0])
        self.assertEqual(self.board('reminders')['check_ins_queued'], 0)
        self.assertFalse(self.sends.exists())

        agents.unlink()
        self.agent_record('project-orchestrator', status='idle', labels={'role': 'Orchestrator'})
        item = self.board('show', 'work')['item']
        self.assertEqual(item['owner'], 'lead-full')
        self.assertEqual(item['derived']['needs_owner'], 'unknown')
        self.assertEqual(self.board('goal', 'list')['goals'][0]['needs_owner_count'], 1)
        repositories = self.board('goal', 'list', '--all')['repositories']
        self.assertEqual(repositories[0]['goals'][0]['needs_owner_count'], 1)
        self.assertEqual(self.board('reminders')['check_ins_queued'], 0)
        self.assertFalse(self.sends.exists())

    def test_reminders_notify_archived_owners_orchestrator_once_across_activity(self):
        self.board('add', 'Work', '--deliverable', 'work')
        archived = {'status': 'closed', 'archivedAt': '2026-01-01T00:00:00Z', 'labels': {'role': 'Lead'}}
        self.agent_record('lead-full', **archived, updatedAt='2026-01-01T00:00:01Z')
        self.agent_record('project-orchestrator', status='closed', labels={'role': 'Orchestrator'})
        self.assertEqual(self.board('reminders')['check_ins_queued'], 1)
        self.agent_record('lead-full', **archived, updatedAt='2026-01-01T00:00:02Z')
        self.assertEqual(self.board('reminders')['check_ins_queued'], 0)

        path = self.state_file()
        saved = json.loads(path.read_text())
        saved['items']['work']['_orphan_notice'] = 'lead-full/archived/2026-01-01 00:00:01+00:00'
        path.write_text(json.dumps(saved))
        self.assertEqual(self.board('reminders')['check_ins_queued'], 0)
        self.assertEqual(self.sends.read_text().splitlines(), [
            'project-orchestrator\tWork Board work needs an owner. Assign an active agent to resume it.',
        ])

    def test_reminders_route_only_to_the_same_repository(self):
        self.board('add', 'Work', '--deliverable', 'work')
        self.agent_record('lead-full', archived=True, labels={'role': 'Lead'})
        self.agent_record('project-orchestrator', labels={'role': 'Orchestrator'})
        self.env['BOARD_TEST_ORCHESTRATOR_CWD'] = str(self.make_repo('other'))
        self.assertEqual(self.board('reminders')['check_ins_queued'], 0)
        self.assertFalse(self.sends.exists())

        self.env['BOARD_TEST_WATCHER_CWD'] = str(self.linked())
        self.agent_record('reviewer-full', labels={'role': 'Orchestrator'})
        self.assertEqual(self.board('reminders')['check_ins_queued'], 1)
        self.assertEqual(self.sends.read_text().splitlines(), [
            'reviewer-full\tWork Board work needs an owner. Assign an active agent to resume it.',
        ])

    def test_reminders_honor_current_claim_by_assigned_owner(self):
        self.board('add', 'Work', '--deliverable', 'work')
        claimed = self.board('claim', 'work')['item']
        self.assertEqual(claimed['claim']['by_identity'], {'kind': 'agent', 'id': 'lead-full'})
        self.agent_record('lead-full', archived=True, labels={'role': 'Lead'})
        self.agent_record('project-orchestrator', labels={'role': 'Orchestrator'})
        self.assertNotIn('needs_owner', self.board('show', 'work')['item']['derived'])
        self.assertEqual(self.board('reminders')['check_ins_queued'], 0)
        self.assertFalse(self.sends.exists())

        self.board('resume', 'work')
        self.board('claim', 'work', env={**self.env, 'PASEO_AGENT_ID': 'reviewer'})
        self.assertEqual(self.board('show', 'work')['item']['derived']['needs_owner'], 'archived')
        self.assertEqual(self.board('reminders')['check_ins_queued'], 1)

    def test_reminders_exclude_owner_from_parent_and_fallback_routing(self):
        owner = 'project-orchestrator'
        self.board('add', 'Work', '--deliverable', 'work', '--owner', owner)
        # Simulate inspect still reporting the owner as unarchived after the local record changed.
        self.agent_record(owner, archivedAt='2026-01-01T00:00:00Z', labels={'role': 'Orchestrator'},
                          cwd=str(self.repo))
        self.assertEqual(self.board('reminders')['check_ins_queued'], 0)
        self.assertFalse(self.sends.exists())
        self.env['BOARD_TEST_WATCHER_CWD'] = str(self.repo)
        self.agent_record('reviewer-full', status='idle', labels={'role': 'Orchestrator'})
        self.assertEqual(self.board('reminders')['check_ins_queued'], 1)
        self.assertEqual(self.sends.read_text().splitlines(), [
            'reviewer-full\tWork Board work needs an owner. Assign an active agent to resume it.',
        ])

    def test_partial_dependency_does_not_send_a_ready_prompt(self):
        agents = Path(self.env['PASEO_HOME'])/'agents'/'codex'
        agents.mkdir(parents=True)
        (agents/'lead-full.json').write_text(json.dumps({'id': 'lead-full', 'status': 'idle'}))
        for slug in ('work', 'first', 'second'):
            self.board('add', slug, '--deliverable', slug)
        for target in ('first', 'second'):
            self.board('block', 'work', '--wait-kind', 'dependency', '--depends-on', target, '--reason', target)
        self.board('done', 'first')
        self.assertEqual(self.board('reminders')['check_ins_queued'], 0)
        self.assertEqual(self.board('show', 'work')['item']['status'], 'blocked')
        self.addCleanup(self.board, 'reminders', '--stop-for', self.env['PASEO_HOME'])
        self.board('done', 'second', env={**self.env, 'AGENT_KIT_BOARD_REMINDER_AUTOSTART': '1',
                                          'PASEO_AGENT_ID': 'foreign-orchestrator'})
        self.assertIn('work is ready after second completed', self.wait_for_sends(1)[0])
        self.assertEqual(self.senders.read_text().splitlines(), ['unattributed'])

    def test_completed_dependency_does_not_announce_readiness_during_owner_wait(self):
        self.agent_record('lead-full', status='idle')
        for slug in ('work', 'setup'):
            self.board('add', slug, '--deliverable', slug)
        self.board('block', 'work', '--wait-kind', 'dependency', '--depends-on', 'setup', '--reason', 'Needs setup')
        question = self.board('ask', 'work', 'Owner review?')['question']['id']
        self.board('with-owner', 'work', question)
        self.board('waiting', 'work', '--question', question, '--reason', 'Owner review')
        self.board('done', 'setup')
        self.assertEqual(self.board('reminders')['check_ins_queued'], 0)
        self.assertFalse(self.sends.exists())
        self.board('answer', 'work', question, '--text', 'Approved')
        path = self.state_file()
        data = json.loads(path.read_text())
        data['items']['work']['blockers'][0]['next_check_in_at'] = (
            datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
        path.write_text(json.dumps(data))
        self.assertEqual(self.board('reminders')['check_ins_queued'], 1)
        self.assertIn('work is ready after setup completed', self.wait_for_sends(1)[0])

    def test_prefixed_watcher_requires_verified_active_status(self):
        self.board('add', 'Work', '--deliverable', 'work', '--owner', 'offline')
        self.board('block', 'work', '--wait-kind', 'ci', '--watcher', 'paseo:reviewer-full', '--reason', 'CI')
        path = self.state_file()
        env = {**self.env, 'BOARD_TEST_WATCHER_CWD': str(self.repo)}
        for status, archived, queued in (('stopped', False, 0), ('idle', True, 0), (None, False, 0), ('idle', False, 1)):
            with self.subTest(status=status, archived=archived):
                self.agent_record('reviewer-full', status=status, archived=archived)
                state = json.loads(path.read_text())
                state['items']['work']['blockers'][0]['next_check_in_at'] = (
                    datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
                path.write_text(json.dumps(state))
                self.assertEqual(self.board('reminders', env=env)['check_ins_queued'], queued)
        self.assertEqual(len(self.wait_for_sends(1)), 1)

    def test_check_in_watcher_must_be_active_in_the_same_repository(self):
        other = self.make_repo('other')
        agents = Path(self.env['PASEO_HOME'])/'agents'/'codex'
        agents.mkdir(parents=True)
        agent = agents/'reviewer-full.json'
        self.board('add', 'Work', '--deliverable', 'work', '--owner', 'reviewer-full')
        self.board('block', 'work', '--wait-kind', 'ci', '--watcher', 'reviewer-full', '--reason', 'CI')
        path = self.state_file()
        for cwd, status, queued in ((other, 'idle', 0), (self.repo, 'stopped', 0), (self.repo, 'idle', 1)):
            with self.subTest(cwd=cwd, status=status):
                agent.write_text(json.dumps({'id': 'reviewer-full', 'status': status}))
                state = json.loads(path.read_text())
                state['items']['work']['blockers'][0]['next_check_in_at'] = (
                    datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
                path.write_text(json.dumps(state))
                env = {**self.env, 'BOARD_TEST_WATCHER_CWD': str(cwd)}
                self.assertEqual(self.board('reminders', env=env)['check_ins_queued'], queued)
                self.assertEqual(self.sends.exists(), bool(queued))

    def test_pr_dependency_polling_advances_after_unavailable_probe(self):
        self.run_cmd('git', 'remote', 'add', 'origin', 'https://github.com/example/project.git')
        gh = self.bin/'gh'
        gh.write_text("#!/bin/sh\n[ \"$3\" = 2 ] || exit 1\nprintf '%s' '{\"state\":\"MERGED\"}'\n")
        gh.chmod(0o700)
        for slug, number in (('first', 1), ('second', 2)):
            self.board('add', slug, '--deliverable', slug)
            self.board('block', slug, '--wait-kind', 'dependency', '--pr', str(number), '--reason', 'Wait for merge')
        self.board('reminders')
        self.assertEqual(self.board('show', 'second')['item']['status'], 'blocked')
        self.board('reminders')
        self.assertEqual(self.board('show', 'second')['item']['status'], 'planned')
        self.assertEqual(self.board('show', 'first')['item']['status'], 'blocked')

    def test_independent_goal_step_waits_poll_ci_and_pr_completion(self):
        self.run_cmd('git', 'remote', 'add', 'origin', 'https://github.com/example/project.git')
        gh = self.bin/'gh'
        gh.write_text("""#!/bin/sh
case "$1/$3" in
  run/12) printf '%s' '{"databaseId":12,"status":"completed","conclusion":"success"}' ;;
  run/13) printf '%s' '{"databaseId":13,"status":"completed","conclusion":"failure"}' ;;
  pr/14) printf '%s' '{"state":"MERGED"}' ;;
  *) exit 1 ;;
esac
""")
        gh.chmod(0o700)
        goal = self.board('goal', 'create', 'Delivery', '--id', 'delivery', '--step', 'Verify checks',
                          '--step', 'Merge changes', '--step', 'Verify compatibility')['goal']
        ci, pr, failed = (step['id'] for step in goal['steps'])
        for step, kind, option, reference in ((ci, 'ci', '--run-id', '12'),
                                              (pr, 'dependency', '--pr', '14'),
                                              (failed, 'ci', '--run-id', '13')):
            self.board('goal', 'step', 'block', 'delivery', step, '--wait-kind', kind,
                       option, reference, '--reason', 'Wait for verification')
            self.assertIn('unresolved wait', self.rejected('goal', 'step', 'complete', 'delivery', step))
        for _ in range(3):
            self.board('reminders')
        for step in (ci, pr):
            goal = self.board('goal', 'step', 'complete', 'delivery', step)['goal']
            saved_step = next(row for row in goal['steps'] if row['id'] == step)
            self.assertIsNotNone(saved_step['completed_at'])
            self.assertEqual(saved_step['blockers'], [])
        state = json.loads(self.state_file().read_text())
        cursor = state['_pr_dependency_cursor']
        self.assertEqual(set(cursor), {'deliverable', 'id'})
        self.assertEqual(cursor['deliverable'], 'delivery')
        self.assertIn(cursor['id'].partition(':')[0], (ci, pr, failed))
        saved = state['goals']['delivery']['steps']
        for step in (ci, pr):
            row = next(row for row in saved if row['id'] == step)
            self.assertIn('resolved_at', row['blockers'][0])
        self.assertIn('unresolved wait', self.rejected('goal', 'step', 'complete', 'delivery', failed))

    def test_legacy_outside_contact_does_not_enter_relayed_answer(self):
        self.board('add', 'Work', '--deliverable', 'work')
        self.board('waiting', 'work', '--waiting-on', 'Partner', '--reason', 'Verify', '--check-in', '1d')
        handle = 'partner' + '@example.test'
        self.set_legacy_outside_person('work', handle)
        item = self.board('show', 'work')['item']
        self.assertEqual(item['waiting_on_others'][0]['person'], 'Outside person')
        item = self.board('outside-answer', 'work', '--text', 'Verified')['item']
        answer = item['outside_answers'][0]
        self.assertEqual(answer['person'], 'Outside person')
        self.assertNotIn('answered_by', answer)
        self.assertNotIn(handle, self.state_file().read_text())

    def test_linked_owner_wait_retains_the_explicit_check_in_in_goal(self):
        self.board('add', 'Work', '--deliverable', 'work')
        question = self.board('ask', 'work', 'Confirm?')['question']['id']
        self.board('with-owner', 'work', question)
        wait = self.board('waiting', 'work', '--question', question, '--reason', 'Confirm',
                          '--check-in', '4h')['item']['owner_wait']
        goal = self.board('goal', 'list')['goals'][0]
        row, = goal['owner_waits']
        self.assertEqual(row['next_check_in_at'], wait['next_check_in_at'])
        self.assertEqual(row['interval_seconds'], 4 * 60 * 60)

    def test_deferred_linked_wait_rebases_goal_deadline_on_activation(self):
        from tools import board_store as store

        self.board('add', 'Work')
        question = self.board('ask', 'work', 'Confirm?')['question']['id']
        self.board('with-owner', 'work', question)
        self.board('waiting', 'work', '--question', question, '--reason', 'Confirm', '--check-in', '4h')
        self.board('defer', 'work', '--question', question, '--not-before', '2099-12-16T09:00')
        data = json.loads(self.state_file().read_text())
        repo, saved = data['repository'], data['items']['work']
        activation = datetime.fromisoformat(saved['questions'][0]['not_before'])
        projected = store.project_goal(data['goals'][saved['_goal_id']], [saved], repo, activation, repo['project_owner'])
        wait, = projected['owner_waits']
        self.assertEqual(datetime.fromisoformat(wait['next_check_in_at']), activation + timedelta(hours=4))

    def test_completed_deliverable_rejects_linked_outside_check_in(self):
        self.board('add', 'Work')
        question = self.board('ask', 'work', 'Confirm?', '--waiting-on', 'Vendor', '--check-in', '1d')['question']
        item = self.board('done', 'work')['item']
        path = self.state_file()
        data = json.loads(path.read_text())
        due = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        data['items']['work']['questions'][0]['outside_wait']['next_check_in_at'] = due
        path.write_text(json.dumps(data))
        before = path.read_bytes()
        self.assertIn('deliverable is done', self.rejected('outside-check-in', 'work', '--question', question['id'],
                      '--if-check-in-at', due, '--if-updated-at', item['updated_at']))
        self.assertEqual(path.read_bytes(), before)

    def test_question_digest_defaults_to_three_days(self):
        from unittest.mock import patch
        from tools import board_reminders

        with patch.object(board_reminders.store, 'work_board_settings', return_value={}):
            days, _, _ = board_reminders.settings()
        self.assertEqual(days, 3)
        with patch.object(board_reminders.store, 'work_board_settings',
                          return_value={'question_reminder_days': 4}):
            self.assertEqual(board_reminders.settings()[0], 4)

    def test_reminder_handover_restarts_previous_install_if_successor_spawn_fails(self):
        from unittest.mock import patch
        from tools import board_reminder_worker as worker

        self.board('add', 'Fixture reminders')
        directory = self.state_file().parent.resolve()
        home = Path(self.env['PASEO_HOME']).resolve()
        prior = Path(worker.ROOT)
        successor = self.base/'install'
        successor.mkdir()
        target = {'home': str(home), 'install': str(prior), 'selected': True, 'generation': 'prior'}
        worker.write_target(directory, target)
        with patch.dict(os.environ, {**self.env, 'AGENT_KIT_BOARD_REMINDER_AUTOSTART': '1'}):
            with patch.object(worker, 'spawn', side_effect=[OSError('fixture spawn failure'), None]) as spawn:
                with self.assertRaisesRegex(OSError, 'fixture spawn failure'):
                    worker.refresh(directory, successor, self.base)
        self.assertEqual(worker.target(directory, home), target)
        self.assertEqual(spawn.call_args_list[0].args[0], successor.resolve())
        self.assertEqual(spawn.call_args_list[1].args, (prior,))

    def test_reminder_handover_recovers_when_successor_readiness_times_out(self):
        from unittest.mock import patch
        from tools import board_reminder_worker as worker

        self.board('add', 'Fixture reminders')
        directory = self.state_file().parent.resolve()
        home = Path(self.env['PASEO_HOME']).resolve()
        target = {'home': str(home), 'install': str(worker.ROOT), 'selected': True, 'generation': 'prior'}
        worker.write_target(directory, target)
        successor = self.base/'install'
        (successor/'tools').mkdir(parents=True)
        (successor/'tools'/'board_reminder_worker.py').write_text('import time\ntime.sleep(30)\n')
        actual_spawn = worker.spawn

        def inherit_only(install, inherited=None, generation=None):
            if inherited is not None:
                actual_spawn(install, inherited, generation)

        with patch.dict(os.environ, {**self.env, 'AGENT_KIT_BOARD_REMINDER_AUTOSTART': '1'}):
            with patch.object(worker, 'STARTUP_TIMEOUT', .5), patch.object(worker, 'spawn', side_effect=inherit_only) as spawn:
                with self.assertRaisesRegex(ValueError, 'did not become ready in time'):
                    worker.refresh(directory, successor, self.base)
        self.assertEqual(worker.target(directory, home), target)
        self.assertEqual(spawn.call_args_list[1].args, (worker.ROOT,))
        with worker.reminders.lock(directory, worker.WORKER) as held:
            self.assertTrue(held)

    def test_reminder_handover_rejects_late_readiness_before_successor_can_deliver(self):
        import shutil
        from types import SimpleNamespace
        from unittest.mock import patch
        from tools import board_reminder_worker as worker

        self.agent_record('lead-full', status='idle')
        self.board('add', 'Fixture reminders')
        self.board('block', 'work', '--wait-kind', 'time', '--reason', 'Confirm entrance hours', '--check-in', '3d')
        path = self.state_file().resolve()
        home = self.env['PASEO_HOME']
        initializing = self.base/'successor-initializing'
        resume_startup = self.base/'resume-startup'
        env = {**self.env, 'AGENT_KIT_BOARD_REMINDER_AUTOSTART': '1',
               'FIXTURE_INITIALIZING': str(initializing), 'FIXTURE_RESUME_STARTUP': str(resume_startup)}
        processes = []

        def reap_workers():
            for process in processes:
                process.wait(timeout=5)

        self.addCleanup(reap_workers)
        self.addCleanup(self.board, 'reminders', '--stop-for', home, env=env)

        successor = self.base/'successor'
        shutil.copytree(ROOT/'tools', successor/'tools', ignore=shutil.ignore_patterns('__pycache__'))
        module = successor/'tools'/'board_reminder_worker.py'
        module.write_text(module.read_text().removesuffix('    main()\n') + '''
    original_settings = reminders.settings

    def pause_initialization():
        Path(os.environ['FIXTURE_INITIALIZING']).touch()
        while not Path(os.environ['FIXTURE_RESUME_STARTUP']).exists():
            time.sleep(.025)
        return original_settings()

    reminders.settings = pause_initialization
    main()
''')
        start_process = subprocess.Popen
        boundary = {}

        def expire_readiness(readers, _writers, _errors, timeout):
            deadline = time.monotonic() + timeout
            while not initializing.exists() and time.monotonic() < deadline:
                time.sleep(.025)
            self.assertTrue(initializing.exists())
            data = json.loads(path.read_text())
            wait = data['items']['work']['blockers'][0]
            wait['next_check_in_at'] = '2020-01-01T00:00:00Z'
            path.write_text(json.dumps(data))
            boundary.update(channel=readers[0], board=path.read_bytes())
            return [], [], []

        def intercept_successor(*args, **kwargs):
            process = start_process(*args, **kwargs)
            if kwargs.get('start_new_session'):
                processes.append(process)
            if kwargs.get('cwd') == successor.resolve():
                kill = process.kill

                def verify_before_kill():
                    # The deadline has passed. Let the real child finish and
                    # write readiness before a signal can stop it.
                    resume_startup.touch()
                    try:
                        self.assertEqual(process.wait(timeout=5), 0)
                        self.assertEqual(boundary['channel'].recv(1), worker.STARTUP_READY)
                        self.assertEqual(path.read_bytes(), boundary['board'])
                        self.assertFalse(self.sends.exists())
                    finally:
                        kill()

                process.kill = verify_before_kill
            return process

        with patch.dict(os.environ, env), patch.object(worker.subprocess, 'Popen', side_effect=intercept_successor):
            worker.refresh(path.parent, ROOT, self.base)
            selected = worker.target(path.parent, Path(home).resolve())
            with patch.object(worker, 'select', SimpleNamespace(select=expire_readiness)):
                with self.assertRaisesRegex(ValueError, 'did not become ready in time'):
                    worker.refresh(path.parent, successor, self.base)
            self.assertEqual(worker.target(path.parent, Path(home).resolve()), selected)

        self.assertIn('due for a check-in on time', self.wait_for_sends(1)[0])
        self.board('reminders')
        self.assertEqual(len(self.sends.read_text().splitlines()), 1)

    def test_aged_owner_waits_send_one_digest_after_quiet_hours(self):
        self.board('add', 'Two approvals')
        for index, description in enumerate(('Approve delivery timing?', 'Approve the printed guide?')):
            question = self.board('ask', 'work', description)['question']
            if not index:
                self.board('with-owner', 'work', question['id'])
        path = self.state_file()
        data = json.loads(path.read_text())
        now = datetime.now(timezone.utc)
        old = (now - timedelta(days=6)).isoformat()
        for question in data['items']['work']['questions']:
            question['asked_at'] = old
        data['items']['work']['questions'][0]['with_owner_at'] = old
        path.write_text(json.dumps(data))

        config = Path(self.env['AGENT_KIT_CONFIG_HOME']) / 'machine.toml'
        config.parent.mkdir(parents=True, exist_ok=True)
        start = (now - timedelta(minutes=20)).strftime('%H:%M')
        end = (now + timedelta(minutes=20)).strftime('%H:%M')
        settings = '[work_board]\nowner_timezone = "UTC"\nquestion_reminder_days = 4\n'
        config.write_text(settings + f'question_reminder_quiet_hours = ["{start}", "{end}"]\n')
        self.board('reminders')
        self.assertFalse(self.sends.exists())

        config.write_text(settings + 'question_reminder_quiet_hours = []\n')
        self.agent_record('project-orchestrator', 'orchestrator-workspace', labels={'role': 'Orchestrator'})
        self.agent_record('lead-full', 'lead-workspace', labels={'role': 'Lead', 'paseo.parent-server-id': 'nonlocal-server'})
        self.board('reminders')
        self.assertFalse(self.sends.exists())
        self.agent_record('lead-full', 'lead-workspace', labels={'role': 'Lead'})
        self.board('reminders', env={**self.env, 'PASEO_HOST': 'unreachable.example.test:1234'})
        sends = self.wait_for_sends(1)
        self.assertTrue(sends[0].startswith('project-orchestrator\t'))
        self.assertIn('q-1', sends[0])
        self.assertIn('q-2', sends[0])
        self.board('reminders')
        self.assertEqual(len(self.sends.read_text().splitlines()), 1)

    def test_question_triage_projects_state_and_preserves_first_timestamps(self):
        self.board('add', 'Question triage')
        question = self.board('ask', 'work', 'Choose scope', '--choice', 'A')['question']
        identifier = question['id']
        self.assertEqual(question['state'], 'open')
        self.assertEqual(question['asked_by'], 'lead-full')
        self.assertIsNone(question['answer'])
        self.assertNotIn('seen_at', question)
        self.assertNotIn('with_owner_at', question)
        path = self.state_file()
        saved = path.read_bytes()
        raw = json.loads(saved)['items']['work']['questions'][0]
        self.assertNotIn('state', raw)
        self.assertEqual(self.board('show', 'work')['item']['questions'], [question])
        self.assertEqual(self.board('list')['items'][0]['questions'], [question])
        self.assertEqual(self.board('goal', 'list')['goals'][0]['owner_waits'], [])
        self.assertEqual(path.read_bytes(), saved)

        seen = self.board('seen', 'work', identifier)['question']
        self.assertEqual(seen, {**question, 'state': 'seen', 'seen_at': seen['seen_at']})
        self.assertGreaterEqual(datetime.fromisoformat(seen['seen_at']), datetime.fromisoformat(question['asked_at']))
        self.assertEqual(self.board('goal', 'list')['goals'][0]['owner_waits'], [])
        saved = path.read_bytes()
        self.assertEqual(self.board('seen', 'work', identifier)['question'], seen)
        self.assertEqual(path.read_bytes(), saved)

        routed = self.board('with-owner', 'work', identifier)['question']
        self.assertEqual(routed, {**seen, 'state': 'with_owner', 'with_owner_at': routed['with_owner_at']})
        self.assertGreaterEqual(datetime.fromisoformat(routed['with_owner_at']), datetime.fromisoformat(seen['seen_at']))
        self.assertEqual(self.board('goal', 'list')['goals'][0]['owner_waits'], [
            {'deliverable': 'work', 'question_id': identifier, 'for': 'Alex',
             'reason': question['text'], 'since': routed['with_owner_at']},
        ])
        saved = path.read_bytes()
        self.assertEqual(self.board('with-owner', 'work', identifier)['question'], routed)
        self.assertEqual(self.board('seen', 'work', identifier)['question'], routed)
        self.assertEqual(path.read_bytes(), saved)
        item = self.board('list', '--all')['repositories'][0]['items'][0]
        self.assertEqual(item['questions'], [routed])
        self.assertIsNone(item['owner_wait'])
        for verb, args in [('show', ('work',)), ('list', ())]:
            self.assertIn(f'{identifier} · with_owner · Choose scope',
                          self.run_cmd(CLI, 'board', verb, *args).stdout)

        answered = self.board('answer', 'work', identifier, '--text', 'A', '--by', 'Alex')['question']
        self.assertEqual(answered, {**routed, 'state': 'answered', 'answer': answered['answer']})
        self.assertEqual(answered['answer']['by'], 'Alex')
        self.assertEqual(self.board('goal', 'list')['goals'][0]['owner_waits'], [])
        for state in ('answered', 'resolved'):
            if state == 'resolved':
                closed = self.board('resolve', 'work', identifier, '--note', 'Applied')['question']
                self.assertEqual(closed, {**answered, 'state': 'resolved', 'resolution': closed['resolution']})
            saved = path.read_bytes()
            for verb in ('seen', 'with-owner'):
                self.assertIn('already '+state, self.rejected(verb, 'work', identifier))
            self.assertEqual(path.read_bytes(), saved)

    def test_legacy_questions_default_open_and_can_be_answered_directly(self):
        self.board('add', 'Legacy triage')
        path = self.state_file()
        data = json.loads(path.read_text())
        stamp = data['items']['work']['created_at']
        legacy = {'id': 'q-legacy', 'text': 'Choose scope', 'choices': [], 'free_text_allowed': True,
                  'asked_by': 'reviewer', 'asked_at': stamp, 'answer': None}
        data['items']['work']['questions'] = [legacy, {**legacy, 'id': 'q-other'}]
        path.write_text(json.dumps(data))
        saved = path.read_bytes()
        projected = self.board('show', 'work')['item']['questions'][0]
        self.assertEqual({key: projected[key] for key in legacy}, legacy)
        self.assertEqual(projected['state'], 'open')
        self.assertIsNone(projected['origin_host'])
        self.assertEqual(self.board('list', '--all')['repositories'][0]['items'][0]['questions'][0], projected)
        self.assertEqual(path.read_bytes(), saved)
        self.assertEqual(self.board('goal', 'list')['goals'][0]['owner_waits'], [])
        answered = self.board('answer', 'work', 'q-legacy', '--text', 'A')['question']
        self.assertEqual(answered, {**projected, 'state': 'answered', 'answer': answered['answer']})
        self.assertEqual(answered['answer']['by'], 'lead-full')
        routed = self.board('with-owner', 'work', 'q-other')['question']
        self.assertEqual(routed['state'], 'with_owner')
        self.assertEqual(routed['with_owner_at'], routed['seen_at'])
        self.assertEqual(self.board('goal', 'list')['goals'][0]['owner_waits'][0]['question_id'], 'q-other')

    def test_goal_routed_questions_wait_until_answered_even_on_planned_and_blocked_items(self):
        self.board('goal', 'create', 'Coordinate release', '--id', 'release')
        self.board('add', 'Planned', '--goal-id', 'release')
        first = self.board('ask', 'work', 'Choose scope')['question']
        first = self.board('with-owner', 'work', first['id'])['question']
        self.board('add', 'Blocked', '--deliverable', 'blocked', '--goal-id', 'release')
        self.board('block', 'blocked', '--text', 'Need access')
        second = self.board('ask', 'blocked', 'Approve access')['question']
        second = self.board('with-owner', 'blocked', second['id'])['question']
        self.board('add', 'Done', '--deliverable', 'finished', '--goal-id', 'release')
        finished = self.board('ask', 'finished', 'Obsolete question')['question']
        self.board('with-owner', 'finished', finished['id'])
        self.board('done', 'finished')

        def release():
            return self.board('goal', 'list')['goals'][0]

        waiting = release()
        self.assertEqual(waiting['status'], 'waiting_on_owner')
        self.assertEqual(waiting['wait_since'], first['with_owner_at'])
        self.assertEqual(waiting['owner_waits'], [
            {'deliverable': slug, 'question_id': q['id'], 'reason': q['text'],
             'for': 'Alex', 'since': q['with_owner_at']}
            for slug, q in [('work', first), ('blocked', second)]
        ])
        self.board('add', 'Review', '--deliverable', 'review', '--goal-id', 'release', '--owner', 'reviewer')
        self.board('check', 'flag', 'review', 'fix', '--note', 'Needs review')
        self.agent_record('reviewer-full', status='running')
        self.assertEqual(release()['status'], 'active')
        self.assertEqual(release()['running_status'], 'in_review')
        self.assertEqual(release()['live_running_status'], 'in_review')
        self.agent_record('reviewer-full', status='idle')
        self.assertEqual(release()['running_status'], 'in_review')
        self.assertIsNone(release()['live_running_status'])
        self.board('done', 'review')
        self.board('answer', 'work', first['id'], '--text', 'Proceed')
        self.assertEqual(release()['wait_since'], second['with_owner_at'])
        self.board('answer', 'blocked', second['id'], '--text', 'Approved')
        self.assertEqual(release()['status'], 'blocked')
        self.assertEqual(release()['owner_waits'], [])
        repeated = self.board('waiting', 'work', '--for', 'owner', '--reason', 'Choose scope')['item']['owner_wait']
        standalone = self.board('show', 'work', '--viewer', 'Alex')['item']
        self.assertTrue(standalone['derived']['waiting_on_you'])
        self.assertFalse(standalone['derived']['owner_wait_suppressed'])
        self.assertEqual(release()['owner_waits'], [{'deliverable': 'work', **repeated}])
        self.assertEqual(release()['status'], 'waiting_on_owner')
        new_ask = self.board('ask', 'work', 'Choose scope')['question']
        self.assertEqual(release()['owner_waits'], [{'deliverable': 'work', **repeated}])
        new_ask = self.board('with-owner', 'work', new_ask['id'])['question']
        self.assertEqual(release()['owner_waits'], [
            {'deliverable': 'work', **repeated},
            {'deliverable': 'work', 'question_id': new_ask['id'], 'reason': new_ask['text'],
             'for': 'Alex', 'since': new_ask['with_owner_at']},
        ])
        self.assertEqual(self.board('show', 'work')['item']['status'], 'waiting_on_owner')
        self.board('waiting', 'work', '--waiting-on', 'Vendor', '--check-in', '1d', '--reason', 'Choose scope')
        self.set_legacy_outside_person('work')
        outside = self.board('waiting', 'work', '--for', 'Vendor', '--reason', 'Choose scope',
                             '--check-in', '1d')['item']['waiting_on_others']
        self.assertEqual(outside[0]['person'], 'Vendor')
        self.assertFalse(any('question_id' not in wait for wait in release()['owner_waits']))

    def test_stale_alias_and_legacy_checks_never_write(self):
        empty = json.loads(self.run_cmd(CLI, 'board', 'check', '--stale').stdout)
        self.assertNotIn('goals', empty)
        self.assertNotIn('findings', empty)
        self.assertFalse(self.state.exists())
        self.board('add', 'Legacy work')
        path = self.state_file()
        data = json.loads(path.read_text())
        data['version'] = 1
        del data['goals'], data['items']['work']['_goal_id']
        path.write_text(json.dumps(data))
        path.with_suffix('.lock').unlink()
        original = path.read_bytes(), path.stat().st_ino
        local = self.board('check', '--stale')
        self.assertEqual(local, self.board('check', 'stale'))
        global_report = self.board('check', '--stale', '--all', cwd=self.base)
        self.assertEqual(global_report['lint_command'], 'agent-kit board lint --all')
        self.assertEqual(global_report['repositories'][0].get('findings'), local.get('findings'))
        self.assertEqual((path.read_bytes(), path.stat().st_ino), original)
        self.assertEqual(list(path.parent.iterdir()), [path])
        self.assertIn('positive', self.rejected('check', '--stale', '--idle-hours', '0'))
        self.assertIn('required', self.rejected('check', '--stal'))

    def test_stale_owner_findings_use_exact_persisted_status_and_activity(self):
        self.board('add', 'Owner fixture')
        path = self.state_file()
        data = json.loads(path.read_text())
        fixture = data['items']['work']
        saved_at = datetime.now(timezone.utc)
        before = (saved_at - timedelta(hours=26)).isoformat()
        recent = saved_at.isoformat()
        rows = {
            'archived': ({'status': 'stopped', 'archivedAt': before}, 'planned'),
            'stopped': ({'lastStatus': 'stopped'}, 'in_progress'),
            'idle': ({'status': 'idle', 'lastActivityAt': before, 'updatedAt': recent}, 'planned'),
            'closed': ({'status': 'closed', 'lastActivityAt': before}, 'in_progress'),
            'active': ({'status': 'running', 'lastActivityAt': before}, 'planned'),
            'initializing': ({'status': 'initializing', 'lastActivityAt': before}, 'planned'),
            'error': ({'status': 'error', 'lastActivityAt': before}, 'planned'),
            'unknown': ({'status': 'unexpected', 'lastActivityAt': before}, 'planned'),
            'missing-time': ({'status': 'idle'}, 'planned'),
            'lookalike': ({'status': 'stopped'}, 'planned'),
            'done': ({'status': 'stopped'}, 'done'),
            'waiting': ({'status': 'stopped'}, 'waiting_on_owner'),
        }
        data['items'] = {slug: {**fixture, 'deliverable': slug, 'title': slug,
                               'owner': 'lookalike-exact' if slug == 'lookalike' else slug,
                               'status': status, 'done_at': recent if status == 'done' else None}
                         for slug, (_, status) in rows.items()}
        path.write_text(json.dumps(data))
        paseo = self.bin/'paseo'
        marker = self.base/'unexpected-paseo'
        paseo.write_text('#!/bin/sh\ntouch "$STALE_TEST_MARKER"\nexit 99\n')
        self.env['STALE_TEST_MARKER'] = str(marker)
        for providers in (('claude',), ('codex',), ('claude', 'codex')):
            with self.subTest(providers=providers):
                files = []
                for index, (slug, (evidence, _)) in enumerate(rows.items()):
                    provider = providers[index % len(providers)]
                    record = self.base/'paseo'/'agents'/provider/'fixture'/(slug+'.json')
                    record.parent.mkdir(parents=True, exist_ok=True)
                    record.write_text(json.dumps({'id': slug, 'provider': provider, **evidence}))
                    files.append(record)
                result = self.board('check', '--stale')
                findings = {row['deliverable']: row for row in result['findings']}
                self.assertEqual({slug: row['code'] for slug, row in findings.items()},
                                 {'archived': 'owner_archived', 'stopped': 'owner_stopped',
                                  'idle': 'owner_idle', 'closed': 'owner_idle'})
                self.assertEqual(findings['idle']['idle_hours'], 24)
                self.assertEqual(datetime.fromisoformat(findings['idle']['last_activity_at']),
                                 datetime.fromisoformat(before))
                custom = self.board('check', 'stale', '--all', '--idle-hours', '48', cwd=self.base)
                self.assertEqual({row['deliverable'] for row in custom['repositories'][0]['findings']},
                                 {'archived', 'stopped'})
                for record in files:
                    record.unlink()
        self.assertFalse(marker.exists())

    def test_polling_findings_are_bounded_and_routable_across_providers(self):
        self.board('add', 'Polling fixture', '--owner', 'lead-full')
        self.board('add', 'Separate deliverable', '--deliverable', 'extra', '--owner', 'lead-full')
        (self.bin/'paseo').write_text('#!' + sys.executable + '''
import json, sys
verb, identifier, *args = sys.argv[1:]
if verb == 'inspect':
    print(json.dumps({'Id': identifier, 'Status': 'idle' if identifier == 'stale-worker' else 'running',
                      'ParentAgentId': 'lead-full'}))
elif verb == 'logs':
    assert args[:5] == ['--tail', '16', '--filter', 'tools', '--since'] and args[-1] == '--json'
    if identifier == 'no-evidence':
        raise SystemExit(4)
    if identifier == 'oversized':
        print('x' * 1000000)
        raise SystemExit()
    waiting = 'gh pr checks 7 -R owner/repo'
    working = 'git diff && python3 -m unittest'
    commands = {
        'worker': [waiting] * 8 + [working] * 2,
        'stale-worker': [waiting] * 10,
        'isolated': [waiting] * 12,
        'busy': [working] * 7 + [waiting] * 3,
        'lead-full': ['sleep 1'] * 2,
        'duplicate': [waiting] * 12,
        'triage': [f'gh pr view {i} -R owner/repo --json number,body,files' for i in range(8)],
        'many-prs': [f'gh pr view {i} -R owner/repo --json number,reviewDecision' for i in range(8)],
    }[identifier]
    items = [{'type': 'tool_call', 'callId': 'same' if identifier == 'duplicate' else str(i),
              'detail': {'type': 'shell', 'command': command, 'output': 'private-result'}}
             for i, command in enumerate(commands)]
    print(json.dumps({'agentId': identifier, 'items': items}))
''')
        for mode, lead, worker in [('Claude-only', 'claude', 'claude'), ('Codex-only', 'codex', 'codex'),
                                   ('mixed', 'codex', 'claude')]:
            with self.subTest(mode=mode):
                paths = [self.agent_record('lead-full', lead, lastStatus='running',
                                           labels={'paseo.parent-agent-id': 'supervisor'})]
                for identifier in ('worker', 'stale-worker', 'no-evidence', 'oversized', 'busy', 'duplicate',
                                   'isolated', 'triage', 'many-prs'):
                    parent = 'another-project' if identifier == 'isolated' else 'lead-full'
                    paths.append(self.agent_record(identifier, worker, lastStatus='running',
                                                   labels={'paseo.parent-agent-id': parent, 'deliverable': 'work'}))
                result = self.board('check', '--stale', '--polling')
                finding, = result['findings']
                self.assertEqual((finding['code'], finding['agent'], finding['supervisor']),
                                 ('agent_polling', 'worker', 'lead-full'))
                self.assertEqual(finding['deliverable'], 'work')
                self.assertEqual((finding['polling_calls'], finding['sampled_calls']), (8, 10))
                self.assertIn('agent-kit pr-watch', finding['suggested_command'])
                self.assertNotIn('private-result', json.dumps(result))
                self.assertNotIn('gh pr checks', json.dumps(result))
                for path in paths:
                    path.unlink()

    def test_stale_next_checks_only_exact_integrated_or_released_evidence(self):
        original = self.run_cmd('git', 'rev-parse', 'HEAD').stdout.strip()
        self.run_cmd('git', 'remote', 'add', 'origin', 'https://github.com/example/example.git')
        linked = self.linked()
        self.run_cmd('git', '-c', 'user.name=Test', '-c', 'user.email=test@example.test',
                     'commit', '--allow-empty', '-qm', 'Integrate fixture (#42)')
        integrated = self.run_cmd('git', 'rev-parse', 'HEAD').stdout.strip()
        self.run_cmd('git', 'tag', 'v1.2.3', original)
        self.run_cmd('git', 'tag', 'refs/remotes/origin/main', integrated)
        actions = {'merge': f'Merge commit {integrated[:12]} into main.',
                   'untrusted': f'Merge {integrated} into feature',
                   'branch-only': 'Merge feature', 'release': 'Merged, release in next version',
                   'release-other': 'Release in the next version', 'version': 'Release v1.2.4',
                   'version-other': 'Release v1.2.40',
                   'commit-release': f'Ship commit {integrated}',
                   'merged-sha-release': f'Merged commit {integrated}, release in next version',
                   'ambiguous': f'Merge {integrated} or {original}',
                   'pr-subject-only': 'Merge PR #42'}
        for slug, action in actions.items():
            self.board('add', slug, '--deliverable', slug, '--next', action, cwd=linked)
        pr = json.dumps({'number': 42, 'url': 'https://github.com/example/example/pull/42',
                         'ci': None, 'review': None})
        self.board('link', 'pr-subject-only', '--pr', pr)
        self.assertNotIn('findings', self.board('check', '--stale', cwd=linked))
        self.run_cmd('git', 'update-ref', 'refs/remotes/origin/main', integrated)
        self.run_cmd('git', 'symbolic-ref', 'refs/remotes/origin/HEAD', 'refs/remotes/origin/main')
        before_release = {row['deliverable']: row for row in self.board('check', '--stale', cwd=linked)['findings']}
        self.assertEqual(set(before_release), {'merge'})
        self.assertEqual(before_release['merge']['commit'], integrated)
        self.assertEqual(before_release['merge']['integration_ref'], 'refs/remotes/origin/main')
        self.run_cmd('git', 'tag', 'v1.2.4', integrated)
        shipped = {row['deliverable']: row for row in self.board('check', '--stale', cwd=linked)['findings']}
        self.assertEqual(set(shipped), {'merge', 'version', 'commit-release', 'merged-sha-release'})
        self.assertEqual(shipped['merged-sha-release']['tag'], 'v1.2.4')
        self.assertEqual(shipped['version']['version'], '1.2.4')
        self.run_cmd('git', 'tag', '1.2.4', original)
        ambiguous_version = {row['deliverable'] for row in self.board('check', '--stale')['findings']}
        self.assertNotIn('version', ambiguous_version)

        other = self.make_repo('unrelated')
        self.run_cmd('git', 'tag', 'v1.2.4', cwd=other)
        path = self.state_file()
        saved = json.loads(path.read_text())
        saved['repository']['cwd'] = str(other)
        path.write_text(json.dumps(saved))
        self.assertNotIn('findings', self.board('check', '--stale', '--all', cwd=self.base)['repositories'][0])

    def test_stale_goal_mismatch_requires_both_steps_and_deliverables(self):
        for goal in ('open-steps', 'open-deliverables', 'no-deliverables'):
            self.board('goal', 'create', goal, '--id', goal, '--step', 'Verify outcome')
        self.board('goal', 'create', 'No steps', '--id', 'no-steps')
        self.board('add', 'Finished', '--deliverable', 'finished', '--goal-id', 'open-steps')
        self.board('done', 'finished')
        self.board('add', 'Unfinished', '--deliverable', 'unfinished', '--goal-id', 'open-deliverables')
        self.board('add', 'Step-free', '--deliverable', 'step-free', '--goal-id', 'no-steps')
        goals = {goal['id']: goal for goal in self.board('goal', 'list')['goals']}
        step = goals['open-deliverables']['steps'][0]['id']
        self.board('goal', 'step', 'complete', 'open-deliverables', step)
        findings = {row['goal_id']: row for row in self.board('check', '--stale')['findings']}
        self.assertEqual(set(findings), {'open-steps', 'open-deliverables'})
        self.assertEqual(findings['open-steps']['open_deliverables'], [])
        self.assertEqual(findings['open-steps']['remaining_step_ids'], [goals['open-steps']['steps'][0]['id']])
        self.assertEqual(findings['open-deliverables']['open_deliverables'], ['unfinished'])
        self.assertEqual(findings['open-deliverables']['remaining_step_ids'], [])

    def test_goal_stale_thresholds_and_movement(self):
        ages = {'day-one': 47, 'day-two': 48, 'day-five': 120, 'closed': 120}
        for identifier in ages:
            self.board('goal', 'create', identifier, '--id', identifier)
        self.board('goal', 'done', 'closed', '--as-owner')
        self.board('goal', 'create', 'Unassigned work', '--id', 'steps', '--step', 'Start review')
        self.board('add', 'First work', '--goal-id', 'day-two', '--next', 'Read')
        other = self.make_repo('other')
        self.board('goal', 'create', 'Unassigned work', '--id', 'steps', '--step', 'Start review', cwd=other)
        path = self.state_file()
        saved = json.loads(path.read_text())
        for identifier, age in ages.items():
            saved['goals'][identifier]['updated_at'] = (datetime.now(timezone.utc) - timedelta(hours=age)).isoformat()
        path.write_text(json.dumps(saved))
        rows = {g['id']: g['stale'] for g in self.board('check', 'stale')['goals']}
        self.assertEqual(set(rows), {'day-two', 'day-five', 'steps'})
        self.assertEqual(rows['day-two'], {'days_without_movement': 2, 'reasons': ['no_movement'],
                                           'escalation': 'orchestrator', 'action': 'restart_or_park'})
        self.assertEqual(rows['day-five']['escalation'], 'owner')
        self.assertEqual(rows['day-five']['action'], 'escalate_to_owner')
        self.assertEqual(rows['steps']['reasons'], ['paused_with_steps'])
        self.assertIsNone(rows['steps']['escalation'])
        self.assertEqual({g['id'] for g in self.board('check', 'stale', '--days', '3')['goals']},
                         {'day-five', 'steps'})
        self.assertIn('positive', self.rejected('check', 'stale', '--days', '0'))
        repositories = self.board('check', 'stale', '--all', cwd=self.base)['repositories']
        self.assertEqual(len({repo['repository_key'] for repo in repositories}), 2)
        self.assertEqual({repo['project'] for repo in repositories}, {'Shared title'})
        self.board('next', '--next', 'Read')
        self.assertIn('day-two', {g['id'] for g in self.board('check', 'stale')['goals']})
        self.board('next', '--next', 'Read revised draft')
        self.assertNotIn('day-two', {g['id'] for g in self.board('check', 'stale')['goals']})
        parked = self.board('goal', 'park', 'day-five', '--reason', 'Wait for next release')['goal']
        self.assertEqual(parked['updated_at'], saved['goals']['day-five']['updated_at'])
        self.assertEqual(parked['parked']['reason'], 'Wait for next release')
        self.assertNotIn('day-five', {g['id'] for g in self.board('check', 'stale')['goals']})

    def test_reopen_clears_parked_goal(self):
        self.board('goal', 'create', 'Waits on owner', '--id', 'owner-wait')
        self.assertEqual(self.board('goal', 'park', 'owner-wait', '--reason', 'Waiting on Casey')['goal']['parked']['reason'],
                         'Waiting on Casey')
        reopened = self.board('goal', 'reopen', 'owner-wait')['goal']
        self.assertIsNone(reopened['parked'])
        listed = {goal['id']: goal for goal in self.board('goal', 'list')['goals']}
        self.assertIsNone(listed['owner-wait']['parked'])

    def test_parked_implicit_goal_does_not_show_active(self):
        self.board('add', 'Parked work', '--deliverable', 'work', '--owner', 'lead-full')
        self.agent_record('lead-full', lastStatus='running')
        goal, = self.board('goal', 'list')['goals']
        self.assertEqual(goal['status'], 'active')
        self.board('goal', 'park', goal['id'], '--reason', 'Deliberate hold')
        parked, = self.board('goal', 'list')['goals']
        self.assertEqual(parked['status'], 'idle')
        self.assertEqual(parked['parked']['reason'], 'Deliberate hold')

    def test_stale_omits_empty_lists(self):
        result = self.board('check', '--stale')
        self.assertNotIn('goals', result)
        self.assertNotIn('findings', result)

    def test_parked_goals_are_not_stale_with_or_without_steps(self):
        for identifier, steps in (('with-steps', ('--step', 'Later work')), ('no-steps', ())):
            self.board('goal', 'create', identifier, '--id', identifier, *steps)
            self.board('goal', 'park', identifier, '--reason', 'Deliberate hold')
        path = self.state_file()
        saved = json.loads(path.read_text())
        for goal in saved['goals'].values():
            goal['updated_at'] = '2024-01-01T00:00:00Z'
        path.write_text(json.dumps(saved))
        stale = {goal['id'] for goal in self.board('check', '--stale').get('goals', [])}
        self.assertNotIn('with-steps', stale)
        self.assertNotIn('no-steps', stale)

    def test_attaching_the_last_deliverable_removes_empty_implicit_shell(self):
        self.board('add', 'First', '--deliverable', 'work', '--goal', 'Shared outcome')
        self.board('add', 'Second', '--deliverable', 'second', '--goal', 'Shared outcome')
        implicit, = self.board('goal', 'list')['goals']
        self.board('goal', 'create', 'Example', '--id', 'example')
        self.board('goal', 'attach', 'example', 'work')
        self.assertIn(implicit['id'], json.loads(self.state_file().read_text())['goals'])
        self.board('goal', 'attach', 'example', 'second')
        self.assertEqual(set(json.loads(self.state_file().read_text())['goals']), {'example'})
        self.assertEqual([goal['id'] for goal in self.board('goal', 'list')['goals']], ['example'])

    def test_parked_owner_lint_requires_recorded_owner_wait(self):
        self.board('goal', 'create', 'Example', '--id', 'example')
        self.board('add', 'Work', '--deliverable', 'work', '--goal-id', 'example')
        self.board('goal', 'park', 'example', '--reason', 'Waiting for owner approval')
        self.assertNotIn('parked_for_owner', {row['code'] for row in self.board('lint')['findings']})
        question = self.board('ask', 'work', 'Approve this?')['question']
        self.board('with-owner', 'work', question['id'])
        finding, = [row for row in self.board('lint')['findings'] if row['code'] == 'parked_for_owner']
        self.assertEqual(finding['goal_id'], 'example')
        self.assertFalse(any('board ask' in fix for fix in finding['fixes']))
        self.board('waiting', 'work', '--question', question['id'], '--reason', 'Approve this')
        self.board('answer', 'work', question['id'], '--text', 'Proceed')
        self.assertNotIn('parked_for_owner', {row['code'] for row in self.board('lint')['findings']})

    def test_lint_does_not_ask_for_existing_owner_question(self):
        self.board('goal', 'create', 'Example', '--id', 'example', '--step', 'Owner to approve the plan')
        self.board('add', 'Work', '--deliverable', 'work', '--goal-id', 'example')
        self.board('ask', 'work', 'Could you approve the plan?')
        self.assertNotIn('owner_todo_without_wait', {row['code'] for row in self.board('lint')['findings']})

    def test_stale_nudges_when_all_steps_are_done_but_deliverable_is_open(self):
        result = self.board('goal', 'create', 'Example', '--id', 'example', '--step', 'Review the draft')
        self.board('add', 'Work', '--deliverable', 'work', '--goal-id', 'example')
        self.board('start', 'work', '--next', 'Record outcome')
        self.board('goal', 'step', 'complete', 'example', result['goal']['steps'][0]['id'])
        finding, = [row for row in self.board('check', '--stale')['findings']
                    if row['code'] == 'goal_step_deliverable_mismatch']
        self.assertEqual(finding['goal_id'], 'example')
        output = self.run_cmd(CLI, 'board', 'check', '--stale', '--brief').stdout
        self.assertIn('All goal steps are complete. Review open deliverables work', output)

    def test_live_goal_with_planned_deliverable_is_not_paused(self):
        self.board('goal', 'create', 'Active work', '--id', 'active', '--step', 'Finish work')
        self.board('add', 'Planned item', '--deliverable', 'planned', '--goal-id', 'active', '--owner', 'lead-full')
        path = self.state_file()
        saved = json.loads(path.read_text())
        saved['goals']['active']['updated_at'] = '2024-01-01T00:00:00Z'
        path.write_text(json.dumps(saved))
        self.agent_record('lead-full', lastStatus='running')
        row, = [goal for goal in self.board('check', 'stale')['goals'] if goal['id'] == 'active']
        self.assertEqual(row['status'], 'active')
        self.assertEqual(row['stale']['reasons'], ['no_movement'])

    def test_stale_skips_empty_parked_implicit_goals(self):
        for deliverable in ('superseded', 'unparked', 'attached'):
            self.board('add', deliverable, '--deliverable', deliverable)
        implicit = {goal['deliverables'][0]['deliverable']: goal['id']
                    for goal in self.board('goal', 'list')['goals']}
        self.board('goal', 'create', 'Named', '--id', 'named')
        self.board('goal', 'create', 'Later', '--id', 'later')
        self.board('goal', 'step', 'add', implicit['superseded'], 'Old step')
        self.board('goal', 'attach', 'named', 'superseded')
        self.board('goal', 'attach', 'named', 'unparked')
        for identifier in (implicit['superseded'], implicit['attached'], 'later'):
            self.board('goal', 'park', identifier, '--reason', 'Deferred')
        path = self.state_file()
        saved = json.loads(path.read_text())
        for goal in saved['goals'].values():
            goal['updated_at'] = '2024-01-01T00:00:00Z'
        path.write_text(json.dumps(saved))

        leftovers = implicit['superseded']
        self.assertEqual({goal['id'] for goal in self.board('check', 'stale')['goals']},
                         {'named'})
        listed = {goal['id']: goal for goal in self.board('goal', 'list')['goals']}
        self.assertTrue(listed[leftovers]['implicit'])
        self.assertEqual(listed[leftovers]['deliverables'], [])
        self.assertEqual(listed[leftovers]['parked']['reason'], 'Deferred')
        self.assertEqual(json.loads(path.read_text()), saved)

    def test_owner_display_name_precedence_and_default(self):
        self.assertEqual(self.board('list')['project_owner'], 'Alex')
        config = Path(self.env['AGENT_KIT_CONFIG_HOME'])
        config.mkdir(parents=True, exist_ok=True)
        (config/'machine.toml').write_text('[work_board]\nowner_name = "Machine Owner"\n')
        self.assertEqual(self.board('list')['project_owner'], 'Alex')
        (self.repo/'agent-kit.toml').write_text('project = "Shared title"\n')
        self.assertEqual(self.board('list')['project_owner'], 'Machine Owner')
        (config/'machine.toml').write_text('[work_board]\nsend = true\n')
        self.assertEqual(self.board('list')['project_owner'], 'Owner')

    def test_default_viewer_uses_machine_owner_then_project_owner_then_generic_owner(self):
        config = Path(self.env['AGENT_KIT_CONFIG_HOME'])
        config.mkdir(parents=True, exist_ok=True)
        machine = config/'machine.toml'
        machine.write_text('[work_board]\nowner_name = "Machine Owner"\n')
        self.board('add', 'Review work')
        self.board('waiting', '--for', 'owner', '--reason', 'Check the result')
        self.set_legacy_wait_recipient('work', 'Machine Owner')
        waiting = self.board('show', 'work')['item']
        self.assertTrue(waiting['derived']['waiting_on_you'])
        local = self.board('list')
        key = local['repository_key']
        self.assertEqual(local['project_owner'], 'Alex')
        self.assertEqual(local['viewer'], 'Machine Owner')
        self.assertTrue(local['items'][0]['derived']['waiting_on_you'])
        self.assertTrue(self.board('show', 'work')['item']['derived']['waiting_on_you'])
        self.assertFalse(self.board('show', 'work', '--viewer', 'Alex')['item']['derived']['waiting_on_you'])
        goals = self.board('goal', 'list')['goals']
        self.assertTrue(goals[0]['deliverables'][0]['derived']['waiting_on_you'])
        counts = ['list', '--all', '--attention-counts']
        self.assertEqual(self.board(*counts, cwd=self.base)['repositories'], [{'repository_key': key, 'count': 1}])
        self.assertEqual(self.board(*counts, '--viewer', 'Alex', cwd=self.base)['repositories'],
                         [{'repository_key': key, 'count': 0}])

        machine.write_text('[work_board]\nowner_name = 42\n')
        self.assertIn('owner_name must be a string', self.rejected('list'))
        self.assertEqual(self.board('list', '--viewer', 'Alex')['viewer'], 'Alex')
        self.assertEqual(self.board(*counts, '--viewer', 'Machine Owner', cwd=self.base)['repositories'],
                         [{'repository_key': key, 'count': 1}])
        machine.unlink()
        self.assertFalse(self.board('show', 'work')['item']['derived']['waiting_on_you'])
        self.board('waiting', '--for', 'owner', '--reason', 'Overlay owner review')
        self.assertTrue(self.board('show', 'work')['item']['derived']['waiting_on_you'])
        self.assertEqual(self.board(*counts, cwd=self.base)['repositories'], [{'repository_key': key, 'count': 1}])
        (self.repo/'agent-kit.toml').write_text('project = "Shared title"\n')
        fallback = self.board('waiting', '--for', 'owner', '--reason', 'Generic owner review')['item']
        self.assertEqual(fallback['owner_wait']['for'], 'Owner')
        self.assertTrue(fallback['derived']['waiting_on_you'])
        self.assertEqual(self.board(*counts, cwd=self.base)['repositories'], [{'repository_key': key, 'count': 1}])

    def test_global_default_viewer_refreshes_overlay_owner_read_only(self):
        self.board('add', 'Review work')
        self.board('waiting', '--for', 'owner', '--reason', 'Check the result')
        self.set_legacy_wait_recipient('work', 'Release Owner')
        path = self.state_file()
        saved = path.read_bytes()
        key = self.board('identity')['repository_key']
        (self.repo/'agent-kit.toml').write_text('[orchestrator]\nowner = "Release Owner"\n')

        self.assertTrue(self.board('show', 'work')['item']['derived']['waiting_on_you'])
        items = self.board('list', '--all', cwd=self.base)['repositories'][0]['items']
        self.assertTrue(items[0]['derived']['waiting_on_you'])
        goals = self.board('goal', 'list', '--all', cwd=self.base)['repositories'][0]['goals']
        self.assertTrue(goals[0]['deliverables'][0]['derived']['waiting_on_you'])
        counts = ['list', '--all', '--attention-counts']
        self.assertEqual(self.board(*counts, cwd=self.base)['repositories'], [{'repository_key': key, 'count': 1}])
        self.assertEqual(path.read_bytes(), saved)

        self.repo.rename(self.base/'offline')
        self.assertEqual(self.board(*counts, cwd=self.base)['repositories'], [{'repository_key': key, 'count': 0}])

    def test_global_owner_refresh_bounds_git_probes_and_keeps_saved_owners(self):
        from unittest.mock import patch
        from tools import board_store as store

        self.board('add', 'First work')
        self.board('add', 'Second work', cwd=self.make_repo('second'))
        self.board('add', 'Third work', cwd=self.make_repo('third'))
        directory = self.state/'agent-kit'/'board'
        times = [0, 0, store.OWNER_REFRESH_SECONDS - 0.125, store.OWNER_REFRESH_SECONDS]
        with patch.object(store, 'monotonic', side_effect=times), patch.object(store, 'git', return_value=None) as git:
            boards = list(store.discovery(directory, configured_owner=store.configured_owner_name))
        self.assertEqual([board['repository']['project_owner'] for board in boards], ['Alex'] * 3)
        self.assertEqual([call.kwargs['timeout'] for call in git.call_args_list], [store.OWNER_PROBE_SECONDS, 0.125])

    def test_not_before_cli_uses_owner_timezone_and_preserves_input(self):
        self.board('add', 'Schedule')
        date = '2099-12-16'
        row = self.board('waiting', 'work', '--for', 'owner', '--reason', 'Review', '--not-before', date)['item']
        self.assertEqual(row['owner_wait']['not_before'], '2099-12-15T23:00:00.000000Z')
        self.assertEqual(row['owner_wait']['not_before_input'], date)
        self.assertTrue(row['derived']['scheduled'])
        self.assertFalse(row['derived']['waiting_on_you'])
        listing = self.run_cmd(CLI, 'board', 'list', '--viewer', row['owner_wait']['for']).stdout
        self.assertIn(f'later (from {date})', listing)
        self.assertNotIn('waiting_on_owner', listing)
        config = Path(self.env['AGENT_KIT_CONFIG_HOME'])
        config.mkdir(parents=True, exist_ok=True)
        (config/'machine.toml').write_text('[work_board]\nowner_timezone = "America/New_York"\n')
        local = date+'T08:30'
        question = self.board('ask', 'work', 'Decide?', '--not-before', local)['question']
        self.assertEqual(question['not_before'], '2099-12-16T13:30:00.000000Z')
        self.assertEqual(question['not_before_input'], local)
        self.assertTrue(question['derived']['scheduled'])
        with (self.repo/'agent-kit.toml').open('a') as overlay:
            overlay.write('\n[work_board]\nowner_timezone = "Europe/Berlin"\n')
        question = self.board('ask', 'work', 'Decide?', '--not-before', '2099-07-01T08:30')['question']
        self.assertEqual(question['not_before'], '2099-07-01T06:30:00.000000Z')
        path = self.state_file()
        saved = path.read_bytes()
        for value in ('2099-07-01 08:30', '2099-07-01T08:30Z', '2099-02-29', '2099-03-29T02:30'):
            with self.subTest(value=value):
                self.rejected('ask', 'work', 'Invalid date', '--not-before', value)
                self.assertEqual(path.read_bytes(), saved)
        repeated = self.board('ask', 'work', 'Repeated local time', '--not-before', '2099-10-25T02:30')['question']
        self.assertEqual(repeated['not_before'], '2099-10-25T00:30:00.000000Z')

    def test_scheduled_linked_question_activation_boundary_and_lint_age(self):
        from tools import board, board_lint, board_store as store

        self.board('add', 'Scheduled linked work')
        self.board('ask', 'work', 'Check decision', '--not-before', '2099-12-15', '--id', 'scheduled')
        self.board('with-owner', 'work', 'scheduled')
        self.board('waiting', 'work', '--reason', 'Same decision', '--question', 'scheduled',
                   '--not-before', '2099-12-16T09:00')
        self.board('ask', 'work', 'Independent decision', '--id', 'active')
        self.board('with-owner', 'work', 'active')
        data = json.loads(self.state_file().read_text())
        repo, saved = data['repository'], data['items']['work']
        viewer = repo['project_owner']
        goal = data['goals'][saved['_goal_id']]
        activation = datetime.fromisoformat('2099-12-16T08:00:00Z')
        before = activation - timedelta(microseconds=1)

        def project(at):
            return store.project_item(saved, repo, at, viewer)

        def agenda(at):
            return store.project_goal(goal, [saved], repo, at, viewer)['owner_waits']

        def count(at):
            return board.attention_count(data, viewer, at, store.same_repository)['count']

        later = project(before)
        self.assertEqual(later['derived']['scheduled_count'], 1)
        self.assertEqual(later['derived']['open_question_count'], 1)
        self.assertFalse(later['derived']['waiting_on_you'])
        self.assertTrue(later['owner_wait']['derived']['scheduled'])
        self.assertEqual(later['owner_wait']['derived']['linked_question_id'], 'scheduled')
        self.assertTrue(later['questions'][0]['derived']['scheduled'])
        self.assertEqual([row['question_id'] for row in agenda(before)], ['active'])
        self.assertEqual(count(before), 1)
        self.assertEqual(project(activation)['derived']['scheduled_count'], 0)
        self.assertEqual(project(activation)['derived']['open_question_count'], 2)
        self.assertEqual(count(activation), 2)
        self.assertEqual([row['question_id'] for row in agenda(activation)], ['active', 'scheduled'])
        self.assertEqual(agenda(activation)[1]['since'], store.iso(activation))

        def old_questions(at):
            findings = board_lint.lint_repository(data, repo, self.repo, at)['findings']
            return {row['question_id'] for row in findings if row['code'] == 'old_unanswered_question'}

        self.assertEqual(old_questions(before), {'active'})
        self.assertEqual(old_questions(activation + 3*store.DAY), {'active'})
        self.assertEqual(old_questions(activation + 3*store.DAY + timedelta(microseconds=1)), {'active', 'scheduled'})

    def test_scheduled_standalone_wait_becomes_actionable_at_activation(self):
        from tools import board, board_store as store

        self.board('add', 'Scheduled wait')
        self.board('waiting', 'work', '--for', 'owner', '--reason', 'Review', '--not-before', '2099-12-16')
        data = json.loads(self.state_file().read_text())
        repo, saved = data['repository'], data['items']['work']
        viewer = repo['project_owner']
        goal = data['goals'][saved['_goal_id']]
        activation = datetime.fromisoformat(saved['owner_wait']['not_before'])
        for delta, count, overdue in ((-timedelta(microseconds=1), 0, False),
                                      (timedelta(), 1, False), (store.DAY, 1, True)):
            with self.subTest(delta=delta):
                stamp = activation + delta
                item = store.project_item(saved, repo, stamp, viewer)
                self.assertEqual(item['derived']['waiting_on_you'], bool(count))
                self.assertEqual(item['derived']['overdue'], overdue)
                self.assertEqual(board.attention_count(data, viewer, stamp, store.same_repository)['count'], count)
                projected = store.project_goal(goal, [saved], repo, stamp, viewer)
                waits = projected['owner_waits']
                self.assertEqual([row['since'] for row in waits], [store.iso(activation)] if count else [])
                self.assertEqual(store.stale_goal(projected, stamp, 2) is not None, bool(count))

    def test_stale_check_defers_schedule_only_goal_but_not_independent_work(self):
        self.board('add', 'Deferred')
        self.board('waiting', 'work', '--for', 'owner', '--reason', 'Review', '--not-before', '2099-12-16')
        path = self.state_file()

        def age_goal():
            data = json.loads(path.read_text())
            goal = data['goals'][data['items']['work']['_goal_id']]
            goal['updated_at'] = '2000-01-01T00:00:00Z'
            path.write_text(json.dumps(data))
            return goal['id']

        identifier = age_goal()
        self.assertNotIn(identifier, {goal['id'] for goal in self.board('check', 'stale').get('goals', [])})
        self.assertTrue(self.board('goal', 'list')['goals'][0]['scheduled_only'])
        counts = self.board('list', '--all', '--attention-counts', cwd=self.base)['repositories']
        self.assertEqual(counts[0]['count'], 0)
        self.assertEqual(counts[0]['next_activation'], '2099-12-15T23:00:00.000000Z')
        self.board('start', 'work', '--next', 'Start work')
        self.board('waiting', 'work', '--for', 'owner', '--reason', 'Review', '--not-before', '2099-12-16')
        age_goal()
        stale = self.board('check', 'stale')['goals'][0]
        self.assertEqual(stale['id'], identifier)
        self.assertEqual(stale['stale']['escalation'], 'owner')
        self.assertFalse(stale['scheduled_only'])

    def test_not_before_lint_future_horizon_and_done(self):
        from tools import board_lint

        self.board('add', 'Schedule')
        self.board('waiting', 'work', '--for', 'owner', '--reason', 'Review', '--not-before', '2099-12-16T09:00')
        self.board('ask', 'work', 'Check decision', '--not-before', '2099-12-16T09:00', '--id', 'scheduled')
        codes = [row['code'] for row in self.board('lint')['findings']]
        self.assertEqual(codes.count('schedule_over_90_days'), 2)
        self.board('done', 'work')
        path = self.state_file()
        original = path.read_bytes()
        findings = [row for row in self.board('lint')['findings'] if row['code'] == 'schedule_on_done_deliverable']
        self.assertEqual([row['question_id'] for row in findings], ['scheduled'])
        self.assertEqual(path.read_bytes(), original)
        data = json.loads(original)
        repo = data['repository']
        activation = datetime.fromisoformat('2099-12-16T08:00:00Z')
        at = activation - timedelta(days=90)
        codes = {row['code'] for row in board_lint.lint_repository(data, repo, self.repo, at)['findings']}
        self.assertNotIn('schedule_over_90_days', codes)
        self.assertIn('schedule_on_done_deliverable', codes)

    def test_owner_from_stdin_payload_is_saved_for_answers_and_claims(self):
        self.board('add', 'Implement board')
        question = self.board('ask', 'work', 'Which one?', '--choice', 'A')['question']
        item = self.board('show', 'work')['item']
        plan = [{'kind': 'primary', 'agentId': 'reviewer', 'workspaceId': 'workspace',
                 'title': 'Reviewer', 'message': 'Private action text'}]
        answer_payload = json.dumps({'text': 'A', 'by': 'Configured Owner', 'delivery_plan': plan})
        answered = json.loads(self.run_cmd(
            CLI, 'board', 'answer', 'work', question['id'], '--payload-stdin',
            '--repository-key', item['repository_key'], '--if-updated-at', item['updated_at'],
            '--json', input=answer_payload).stdout)
        self.assertEqual(answered['question']['answer']['by'], 'Configured Owner')
        claim_payload = json.dumps({'by': 'Configured Owner', 'delivery_plan': plan})
        claimed = json.loads(self.run_cmd(
            CLI, 'board', 'claim', 'work', '--payload-stdin', '--repository-key', item['repository_key'],
            '--if-updated-at', answered['item']['updated_at'], '--json', input=claim_payload).stdout)
        self.assertEqual(claimed['item']['claim']['by'], 'Configured Owner')

    def test_isolation_read_only_discovery_and_label_attribution(self):
        self.assertEqual(self.board('list', '--all', cwd=self.base), {'repositories': []})
        empty = self.board('list')
        self.assertEqual(empty['items'], [])
        self.assertFalse(self.state.exists())
        linked = self.linked()
        other = self.make_repo('other')
        item = self.board('add', 'Untrusted project', 'Implement board', cwd=linked)['item']
        self.assertEqual((item['project'], item['owner'], item['role'], item['deliverable']),
                         ('Shared title', 'lead-full', 'Lead', 'work'))
        self.assertEqual(item['next'], 'Start work')
        self.assertEqual(self.board('show')['item'], item)
        self.assertEqual(self.board('list', cwd=linked)['workspace_root'], str(linked.resolve()))
        self.assertEqual(self.board('list', cwd=linked)['repository_key'], empty['repository_key'])
        self.assertEqual(self.board('list', '--deliverable', 'other')['items'], [])
        self.assertEqual(self.board('list', cwd=other)['items'], [])
        other_item = self.board('add', 'Other board', cwd=other)['item']
        self.assertNotEqual(item['repository_key'], other_item['repository_key'])
        self.assertIn('repository key', self.rejected('claim', 'work', '--repository-key',
                                                      item['repository_key'], cwd=other))
        before = self.state_file().stat().st_mtime_ns
        repos = self.board('list', '--all', cwd=self.base)['repositories']
        self.assertEqual({repo['repository_key'] for repo in repos},
                         {item['repository_key'], other_item['repository_key']})
        self.assertEqual(self.state_file().stat().st_mtime_ns, before)

    def test_checklist_block_wait_done_and_links(self):
        self.board('add', 'Implement board')
        self.assertEqual(self.board('start', '--next', 'Review')['item']['status'], 'in_progress')
        row = self.board('check', 'add', 'work', 'S1 — pass', '--kind', 'acceptance')['item']
        self.assertEqual(row['checklist'][0]['id'], 's1')
        row = self.board('check', 'flag', 's5-review', '--note', 'Fix concurrency')['item']
        self.assertEqual((row['status'], row['blockers'][0]['text']), ('in_review', 'Fix concurrency'))
        row = self.board('check', 'done', 's5-review', '--by', 'reviewer')['item']
        self.assertEqual(row['checklist'][1]['completed_by'], 'reviewer')
        self.assertEqual(row['blockers'], [])
        row = self.board('block', 'work', '--text', 'Need access', '--severity', 'high')['item']
        self.assertEqual((row['status'], row['blockers'][0]['severity']), ('blocked', 'high'))
        row = self.board('waiting', '--for', 'owner', '--reason', 'Approval')['item']
        self.assertEqual(row['owner_wait']['for'], 'Alex')
        self.assertTrue(row['derived']['waiting_on_you'])
        self.assertTrue(self.board('show', 'work', '--viewer', 'alex')['item']['derived']['waiting_on_you'])
        self.assertEqual(self.board('next', '--next', 'Push')['item']['next'], 'Push')
        row = self.board('link', 'work', '--design', 'wireframes',
                         '--pr', '{"number":4,"url":"https://example.test/4","ci":"green","review":null}',
                         '--job', '{"label":"unit","kind":"heavy","status":"passed"}')['item']
        self.assertEqual(row['design'], {'slug': 'wireframes', 'artboards': [], 'source': 'linked'})
        self.assertEqual(row['pr']['number'], 4)
        self.assertEqual(row['jobs'][0]['label'], 'unit')
        row = self.board('done')['item']
        self.assertIsNone(row['next'])
        self.assertIsNone(row['owner_wait'])
        self.assertEqual(row['blockers'], [])
        self.assertTrue(row['derived']['recently_done'])
        self.assertFalse(row['derived']['stale'])
        self.assertEqual(self.board('start', '--next', 'Reopen')['item']['status'], 'in_progress')

    def test_question_and_claim_routing_records(self):
        self.board('add', 'Implement board')
        reviewer = {**self.env, 'PASEO_AGENT_ID': 'reviewer'}
        response = self.board('ask', 'work', 'Which one?', '--choice', 'A', '--choice', 'B',
                              '--id', 'q-options', env=reviewer)
        self.assertEqual(response['question']['asked_by'], 'reviewer-full')
        self.assertEqual(response['item']['owner'], 'lead-full')
        self.assertEqual(response['item']['status'], 'planned')
        self.assertEqual(response['item']['derived']['open_question_count'], 1)
        self.assertIn('recorded choices', self.rejected('answer', 'work', 'q-options', '--text', 'C'))
        response = self.board('answer', 'work', 'q-options', '--by', 'Casey', '--text', 'A')
        self.assertEqual(response['question'], response['item']['questions'][0])
        self.assertEqual(response['question']['answer']['by'], 'Casey')
        self.assertEqual(response['item']['derived']['open_question_count'], 0)
        self.assertIn('already answered', self.rejected('answer', 'work', 'q-options', '--text', 'B'))
        free = self.board('ask', 'Which more?', '--choice', 'A', '--free-text', env=reviewer)['question']
        self.assertIn('recorded choices', self.rejected('answer', 'work', free['id'], '--text', 'C'))
        self.board('answer', 'work', free['id'], '--other', 'C')
        row = self.board('claim', 'work', '--by', 'Casey', '--note', 'Reading logs')['item']
        self.assertTrue(row['derived']['attention_suppressed'])
        self.assertIn('already claimed', self.rejected('claim', 'work', '--by', 'Casey'))
        response = self.board('resume', 'work', '--by', 'Casey')
        self.assertEqual(response['previous_claim'], row['claim'])
        self.assertIsNone(response['item']['claim'])
        self.assertFalse(response['item']['derived']['attention_suppressed'])
        self.assertIn('no claim', self.rejected('resume', 'work'))

    def test_other_answer_is_distinct_from_a_choice_and_allows_follow_up(self):
        self.board('add', 'Implement board')
        self.board('ask', 'work', 'Choose scope', '--choice', 'Approve', '--choice', 'Decline')
        self.assertIn('recorded choices', self.rejected('answer', 'work', 'q-1', '--text', 'Approve a subset'))
        self.assertIn('not allowed with', self.rejected('answer', 'work', 'q-1', '--text', 'Approve', '--other', 'Subset'))
        result = self.run_cmd(CLI, 'board', 'answer', 'work', 'q-1', '--other', 'Approve a subset', '--by', 'Project Owner')
        self.assertIn('Other: Approve a subset', result.stdout)
        answer = self.board('show', 'work')['item']['questions'][0]['answer']
        self.assertEqual((answer['text'], answer['by'], answer['other']), ('Approve a subset', 'Project Owner', True))
        self.board('ask', 'work', 'Which subset?', '--follow-up', 'q-1', '--choice', 'First only')
        self.assertIn('Other: Approve a subset', self.run_cmd(CLI, 'board', 'show', 'work').stdout)
        answer = self.board('answer', 'work', 'q-2', '--text', 'First only')['question']['answer']
        self.assertNotIn('other', answer)

    def test_question_thread_can_continue_and_resolve_across_worktrees(self):
        self.board('add', 'Implement board')
        linked = self.linked()
        self.board('ask', 'work', 'First?')
        first_answer = self.board('answer', 'work', 'q-1', '--text', 'First answer')['question']
        state = self.state_file()
        before = state.read_bytes()
        self.assertNotIn('resolution', first_answer)
        self.assertNotIn('follow_up_to', first_answer)
        self.assertEqual(self.board('show', 'work', cwd=linked)['item']['questions'], [first_answer])
        self.assertEqual(self.board('list', '--all')['repositories'][0]['items'][0]['questions'], [first_answer])
        self.assertEqual(state.read_bytes(), before)

        follow_up = self.board('ask', 'work', 'Second?', '--follow-up', 'q-1', cwd=linked)
        parent, child = follow_up['item']['questions']
        self.assertEqual(child, follow_up['question'])
        self.assertEqual(child['id'], 'q-2')
        self.assertEqual(child['follow_up_to'], 'q-1')
        self.assertIsNone(child['answer'])
        self.assertEqual(parent['answer'], first_answer['answer'])
        self.assertEqual(parent['resolution'], {'note': 'follow-up q-2', 'at': child['asked_at']})
        self.assertEqual(follow_up['item']['derived']['open_question_count'], 1)

        self.board('answer', 'work', 'q-2', '--text', 'Second answer')
        third = self.board('ask', 'work', 'Third?', '--follow-up', 'q-2')['question']
        self.assertEqual(third['follow_up_to'], 'q-2')
        self.board('answer', 'work', 'q-3', '--text', 'Third answer', cwd=linked)
        output = self.run_cmd(CLI, 'board', 'resolve', 'work', 'q-3', '--note', 'Applied the answer')
        self.assertIn('Resolution: Applied the answer', output.stdout.splitlines())
        item = self.board('show', 'work')['item']
        self.assertEqual([row['resolution']['note'] for row in item['questions']],
                         ['follow-up q-2', 'follow-up q-3', 'Applied the answer'])
        self.assertEqual(item['derived']['open_question_count'], 0)

    def test_question_closure_rejects_invalid_transitions_without_writing(self):
        self.board('add', 'Implement board')
        self.board('ask', 'work', 'First?')
        state = self.state_file()
        for target, diagnostic in [('missing', 'unknown question ID'), ('q-1', 'still open')]:
            before = state.read_bytes()
            self.assertIn(diagnostic, self.rejected('ask', 'work', 'Next?', '--follow-up', target))
            self.assertIn(diagnostic, self.rejected('resolve', 'work', target, '--note', 'Handled'))
            self.assertEqual(state.read_bytes(), before)

        self.board('answer', 'work', 'q-1', '--text', 'Answer')
        before = state.read_bytes()
        self.assertIn('already exists', self.rejected('ask', 'work', 'Next?', '--follow-up', 'q-1', '--id', 'q-1'))
        self.assertIn('--note', self.rejected('resolve', 'work', 'q-1'))
        self.assertEqual(state.read_bytes(), before)

        self.board('resolve', 'work', 'q-1', '--note', 'Handled')
        before = state.read_bytes()
        self.assertIn('already closed', self.rejected('resolve', 'work', 'q-1', '--note', 'Again'))
        self.assertIn('already closed', self.rejected('ask', 'work', 'Next?', '--follow-up', 'q-1'))
        self.assertEqual(state.read_bytes(), before)

    def test_concurrent_follow_ups_close_the_parent_only_once(self):
        self.board('add', 'Implement board')
        self.board('ask', 'work', 'First?')
        self.board('answer', 'work', 'q-1', '--text', 'Answer')
        linked = self.linked()

        def follow_up(cwd):
            return subprocess.run([CLI, 'board', 'ask', 'work', 'Next?', '--follow-up', 'q-1', '--json'],
                                  cwd=cwd, env=self.env, capture_output=True, text=True, timeout=12)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = sorted(pool.map(follow_up, [self.repo, linked]), key=lambda proc: proc.returncode)
        self.assertEqual([proc.returncode for proc in results], [0, 2])
        self.assertIn('already closed', results[1].stderr)
        parent, child = self.board('show', 'work')['item']['questions']
        self.assertEqual(parent['resolution']['note'], 'follow-up q-2')
        self.assertEqual(child['follow_up_to'], parent['id'])

    def test_choice_annotations_and_supersession_preserve_question_history(self):
        self.board('add', 'Implement board')
        old = self.board('ask', 'work', 'Original?', '--choice', 'Keep', '--choice', 'Change')['question']
        self.assertNotIn('choice_details', old)
        self.board('with-owner', 'work', old['id'])
        self.board('waiting', 'work', '--reason', 'Original?', '--question', old['id'])
        before = self.state_file().read_bytes()
        self.assertIn('nonexistent choice', self.rejected('ask', 'work', 'Bad?', '--choice', 'Keep',
                                                          '--recommend-choice', '2', '--supersedes', old['id']))
        self.assertEqual(self.state_file().read_bytes(), before)

        updated = self.board('ask', 'work', 'Full replacement question?', '--headline', 'Change now?',
                             '--choice', 'Keep', '--choice', 'Change', '--recommend-choice', '2',
                             '--choice-consequence', '1=Keep current settings.',
                             '--choice-consequence', '2=Apply new settings.', '--supersedes', old['id'])
        original, replacement = updated['item']['questions']
        self.assertEqual(replacement['headline'], 'Change now?')
        self.assertEqual(replacement['text'], 'Full replacement question?')
        self.assertEqual(replacement['choices'], ['Keep', 'Change'])
        self.assertEqual(replacement['choice_details'], [
            {'consequence': 'Keep current settings.'}, {'recommended': True, 'consequence': 'Apply new settings.'},
        ])
        self.assertEqual(replacement['supersedes'], original['id'])
        self.assertEqual(original['state'], 'resolved')
        self.assertEqual(original['resolution']['superseded_by'], replacement['id'])
        self.assertIsNone(updated['item']['owner_wait'])
        self.assertIn('already closed', self.rejected('answer', 'work', old['id'], '--text', 'Keep'))
        self.assertEqual(self.board('answer', 'work', replacement['id'], '--text', 'Change')['question']['answer']['text'],
                         'Change')

    def conflicting_questions(self):
        self.board('add', 'Implement board')
        for i in range(1, 4):
            self.board('ask', 'work', f'Decision {i}?')
            self.board('with-owner', 'work', f'q-{i}')
        self.board('waiting', 'work', '--reason', 'Current decision', '--question', 'q-3')

    def wait_for_sends(self, count):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if self.sends.exists() and len(self.sends.read_text().splitlines()) >= count:
                return self.sends.read_text().splitlines()
            time.sleep(.025)
        self.fail(f'expected {count} queued checks')

    def test_checks_are_queued_once_and_only_assigned_agent_can_finish(self):
        self.conflicting_questions()
        sends = self.wait_for_sends(2)
        self.assertTrue(all(row.startswith('lead-full\t') for row in sends))
        self.assertIn('q-1 is open but you are waiting on q-3', sends[0])
        self.assertIn('board resolve work q-1 --note', sends[0])
        self.assertIn('board confirm work q-1', sends[0])
        self.assertEqual(sends[0].count('--if-check'), 2)
        questions = self.board('show', 'work')['item']['questions']
        self.assertEqual([row.get('agent_check', {}).get('state') for row in questions],
                         ['checking', 'checking', None])
        self.assertEqual(self.board('list', '--all', '--attention-counts')['repositories'][0]['count'], 1)
        reviewer = {**self.env, 'PASEO_AGENT_ID': 'reviewer'}
        self.assertIn('owner agent', self.rejected('confirm', 'work', 'q-1', env=reviewer))
        self.assertIn('owner agent', self.rejected('ask', 'work', 'Replace it?', '--supersedes', 'q-1', env=reviewer))
        self.assertIn('being checked', self.rejected('answer', 'work', 'q-1', '--text', 'Yes'))
        self.assertIn('being checked', self.rejected('defer', 'work', '--question', 'q-1', '--not-before', '2099-01-01'))
        confirmed = self.board('confirm', 'work', 'q-1')['question']['agent_check']
        self.assertEqual((confirmed['state'], confirmed['note']), ('confirmed', 'Still needed'))
        self.board('defer', 'work', '--question', 'q-1', '--not-before', '2099-01-01')
        generation = sends[0].split('--if-check ')[1].split('`')[0]
        self.assertIn('check changed', self.rejected('resolve', 'work', 'q-1', '--note', 'Older discussion',
                                                    '--if-check', generation))
        self.assertTrue(self.board('show', 'work')['item']['questions'][0]['derived']['scheduled'])
        closed = self.board('resolve', 'work', 'q-2', '--note', 'Covered by the current decision')['question']
        self.assertEqual(closed['state'], 'resolved')
        self.board('answer', 'work', 'q-3', '--text', 'Proceed')
        self.board('check', '--stale')
        self.assertEqual(len(self.sends.read_text().splitlines()), 2)

    def test_concurrent_check_triggers_reserve_one_delivery_and_keep_internal_questions_private(self):
        self.board('add', 'Implement board')
        for i in range(1, 4):
            self.board('ask', 'work', f'Decision {i}?')
        self.board('with-owner', 'work', 'q-1')
        self.board('with-owner', 'work', 'q-3')
        linked = self.linked()

        def wait(cwd):
            return self.board('waiting', 'work', '--reason', 'Current decision', '--question', 'q-3', cwd=cwd)

        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(wait, (self.repo, linked)))
        self.wait_for_sends(1)
        internal = self.board('show', 'work')['item']['questions'][1]
        self.assertEqual(internal['state'], 'open')
        self.assertNotIn('agent_check', internal)
        self.board('ask', 'work', 'An independent follow-up?')
        self.board('answer', 'work', 'q-3', '--text', 'Proceed')
        self.board('check', '--stale')
        self.assertEqual(len(self.sends.read_text().splitlines()), 1)

    def test_check_reentry_retires_old_prompts_and_ignores_answered_wait_targets(self):
        self.conflicting_questions()
        sends = self.wait_for_sends(2)
        generation = sends[0].split('--if-check ')[1].split('`')[0]
        self.board('confirm', 'work', 'q-1', '--if-check', generation)
        self.board('start', 'work', '--next', 'Reassess')
        self.board('waiting', 'work', '--reason', 'New discussion', '--question', 'q-3')
        self.wait_for_sends(4)
        self.assertIn('check changed', self.rejected('confirm', 'work', 'q-1', '--if-check', generation))
        self.assertIn('check changed', self.rejected('resolve', 'work', 'q-1', '--note', 'Older discussion',
                                                    '--if-check', generation))
        self.board('answer', 'work', 'q-3', '--text', 'Proceed')
        self.board('ask', 'work', 'Additional decision?')
        self.board('with-owner', 'work', 'q-4')
        questions = self.board('show', 'work')['item']['questions']
        self.assertTrue(all('agent_check' not in row for row in questions))
        self.assertEqual(len(self.sends.read_text().splitlines()), 4)

    def test_owner_checks_survive_alternating_linked_questions(self):
        self.board('add', 'Two decisions')
        for index in (1, 2):
            self.board('ask', 'work', f'Decision {index}?')
            self.board('with-owner', 'work', f'q-{index}')

        def wait_on(index):
            self.board('waiting', 'work', '--reason', 'Review', '--question', f'q-{index}')
            return self.board('show', 'work')['item']['questions']

        rows = wait_on(1)
        self.assertNotIn('agent_check', rows[0])
        self.assertEqual(rows[1]['agent_check']['reference'], 'q-1')
        prompt = self.wait_for_sends(1)[0]
        second_generation = prompt.split('--if-check ')[1].split('`')[0]
        self.board('confirm', 'work', 'q-2', '--if-check', second_generation)

        rows = wait_on(2)
        self.assertEqual(rows[0]['agent_check']['reference'], 'q-2')
        self.assertNotIn('agent_check', rows[1])
        prompt = self.wait_for_sends(2)[1]
        first_generation = prompt.split('--if-check ')[1].split('`')[0]
        self.board('confirm', 'work', 'q-1', '--if-check', first_generation)

        for index in (1, 2, 1, 2):
            rows = wait_on(index)
            self.assertNotIn('agent_check', rows[index-1])
            self.assertEqual(rows[2-index]['agent_check']['state'], 'confirmed')
            self.assertEqual(rows[2-index]['agent_check']['reference'], f'q-{index}')
            self.board('check', '--stale')
        self.assertEqual(len(self.sends.read_text().splitlines()), 2)

        self.board('defer', 'work', '--question', 'q-2', '--not-before', '2099-01-01')
        wait_on(1)
        self.assertIn('check changed', self.rejected('confirm', 'work', 'q-2', '--if-check', second_generation))
        self.assertIn('check changed', self.rejected('resolve', 'work', 'q-2', '--note', 'Earlier review',
                                                    '--if-check', second_generation))
        self.assertEqual(len(self.sends.read_text().splitlines()), 2)

        self.board('start', 'work', '--next', 'Update the discussion')
        wait_on(2)
        self.wait_for_sends(3)
        self.assertIn('check changed', self.rejected('confirm', 'work', 'q-1', '--if-check', first_generation))

    def test_bad_optional_check_returns_visible_question_and_sweep_recovers(self):
        self.conflicting_questions()
        self.wait_for_sends(2)
        path = self.state_file()
        data = json.loads(path.read_text())
        first, second, _ = data['items']['work']['questions']
        del first['agent_check']['reference']
        second['agent_check']['deadline'] = '2099-01-01T10:00:00'
        path.write_text(json.dumps(data))
        for read in (lambda: self.board('show', 'work')['item']['questions'],
                     lambda: self.board('list', '--all')['repositories'][0]['items'][0]['questions']):
            self.assertEqual([row['agent_check']['state'] for row in read()[:2]], ['unconfirmed', 'unconfirmed'])
        self.board('check', '--stale', '--all')
        saved = json.loads(path.read_text())['items']['work']['questions']
        self.assertEqual([row['agent_check']['state'] for row in saved[:2]], ['unconfirmed', 'unconfirmed'])
        self.assertEqual(len(self.sends.read_text().splitlines()), 2)

    def test_queue_list_keeps_checking_and_later_with_recent_answers_and_omits_old_history(self):
        self.conflicting_questions()
        self.wait_for_sends(2)
        self.board('ask', 'work', 'Private working question?')
        self.board('ask', 'work', 'Read later?', '--not-before', '2099-01-01')
        self.board('ask', 'work', 'Recently answered?')
        self.board('answer', 'work', 'q-6', '--text', 'Yes')
        self.board('add', 'Earlier work', '--deliverable', 'earlier')
        self.board('ask', 'earlier', 'Past decision?')
        self.board('answer', 'earlier', 'q-1', '--text', 'Done')
        self.board('done', 'earlier')
        self.board('add', 'Delivered today', '--deliverable', 'today')
        self.board('done', 'today')
        path = self.state_file()
        data = json.loads(path.read_text())
        data['items']['earlier']['questions'][0]['answer']['at'] = '2000-01-01T10:00:00Z'
        data['items']['earlier']['done_at'] = '2000-01-01T10:00:00Z'
        path.write_text(json.dumps(data))
        compact = self.board('list', '--all', '--queue')['repositories'][0]['items']
        self.assertEqual([item['deliverable'] for item in compact], ['today', 'work'])
        self.assertEqual([row['id'] for row in compact[1]['questions']], ['q-1', 'q-2', 'q-3', 'q-5', 'q-6'])
        self.assertEqual(compact[1]['questions'][0]['agent_check']['state'], 'checking')
        self.assertEqual([item['deliverable'] for item in self.board('list', '--all')['repositories'][0]['items']],
                         ['earlier', 'today', 'work'])

    def test_stale_check_backfills_and_exposes_a_no_agent_or_timeout_outcome(self):
        path = self.base/'config'/'machine.toml'
        path.parent.mkdir()
        path.write_text('[board]\nquestion_check_minutes = 15\n')
        self.conflicting_questions()
        self.wait_for_sends(2)
        path = self.state_file()
        data = json.loads(path.read_text())
        first, second, _ = data['items']['work']['questions']
        check = first['agent_check']
        self.assertEqual(datetime.fromisoformat(check['deadline']) - datetime.fromisoformat(check['since']),
                         timedelta(minutes=15))
        check['deadline'] = '2000-01-01T00:00:00.000000Z'
        del second['agent_check']
        path.write_text(json.dumps(data))
        projected = self.board('show', 'work')['item']['questions']
        self.assertEqual(projected[0]['agent_check']['state'], 'unconfirmed')
        self.assertNotIn('agent_check', projected[1])
        self.board('check', '--stale')
        self.wait_for_sends(3)
        self.agent_record('lead-full', archived=True)
        self.board('check', '--stale', '--all')
        projected = self.board('show', 'work')['item']['questions']
        self.assertEqual([row.get('agent_check', {}).get('state') for row in projected],
                         ['unconfirmed', 'no_agent', None])
        self.assertEqual(len(self.sends.read_text().splitlines()), 3)

    def test_ask_binds_to_the_calling_agent_and_accepts_explicit_offline_identity(self):
        self.board('add', 'Implement board')
        reviewer = {**self.env, 'PASEO_AGENT_ID': 'reviewer'}
        self.assertIn('must match PASEO_AGENT_ID',
                      self.rejected('ask', 'work', 'Spoofed', '--by', 'lead-full', env=reviewer))
        self.assertEqual(self.board('show', 'work')['item']['questions'], [])
        same = self.board('ask', 'work', 'Real asker', '--by', 'paseo:reviewer', env=reviewer)
        self.assertEqual(same['question']['asked_by'], 'reviewer-full')
        offline = {**reviewer, 'PASEO_AGENT_ID': ''}
        explicit = self.board('ask', 'work', 'Offline asker', '--by', 'lead-full', env=offline)
        self.assertEqual(explicit['question']['asked_by'], 'lead-full')
        invalid = {**reviewer, 'PASEO_AGENT_ID': 'contains spaces'}
        self.assertIn('invalid PASEO_AGENT_ID',
                      self.rejected('ask', 'work', 'Invalid', '--by', 'lead-full', env=invalid))

    def test_plugin_action_stdin_requires_a_bounded_json_object_and_eof(self):
        original = self.board('add', 'Implement board')['item']
        self.board('ask', 'work', 'Choose one')
        item = self.board('show', 'work')['item']
        command = ('answer', 'work', item['questions'][0]['id'], '--payload-stdin',
                   '--repository-key', original['repository_key'], '--if-updated-at', item['updated_at'])
        payload = {'text': 'Private answer', 'by': 'Owner', 'delivery_plan': [
            {'kind': 'primary', 'agentId': 'lead-full', 'workspaceId': 'workspace', 'title': 'Lead',
             'message': 'Private rendered answer'},
        ]}
        valid = json.dumps(payload)
        for invalid in ('', valid[:-1], valid+' {}', 'x'*65537,
                        valid.replace('"text":', '"text": "duplicate", "text":'), json.dumps({**payload, 'extra': 'field'}),
                        json.dumps({**payload, 'text': 42}), json.dumps({**payload, 'delivery_plan': [{}]}),
                        json.dumps({**payload, 'text': '\ud800'}), json.dumps({**payload, 'other': 'true'}),
                        json.dumps({**payload, 'other': False}), json.dumps({**payload, 'note': 42})):
            self.assertIn('stdin payload', self.rejected(*command, input=invalid))
        self.assertIn('note requires a recorded choice',
                      self.rejected(*command, input=json.dumps({**payload, 'note': 'Unexpected explanation'})))
        invalid_bytes = subprocess.run([CLI, 'board', *command], cwd=self.repo, env=self.env,
                                       input=b'\xff', capture_output=True, timeout=8)
        self.assertEqual(invalid_bytes.returncode, 2)
        self.assertIn(b'stdin payload', invalid_bytes.stderr)
        self.assertIn('stdin payload', self.rejected(*command, '--text=direct', input=valid))
        self.assertIn('stdin payload', self.rejected(*command, '--other=direct', input=valid))
        with subprocess.Popen([CLI, 'board', *command], cwd=self.repo, env=self.env,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as held:
            held.stdin.write(valid.encode())
            held.stdin.flush()
            self.assertEqual(held.wait(timeout=8), 2)
            self.assertIn(b'stdin payload', held.stderr.read())
        self.assertEqual(self.board('show', 'work')['item'], item)
        result = self.board(*command, input=valid)
        self.assertEqual(result['question']['answer']['text'], payload['text'])
        self.assertEqual(result['item']['delivery_receipts'][0]['recipients'][0]['message'],
                         payload['delivery_plan'][0]['message'])

    def test_plugin_stores_explicit_and_legacy_other_answers_with_normal_receipts(self):
        self.board('add', 'Implement board')
        for options, flag in (((), {'other': True}), (('--free-text',), {})):
            ask = self.board('ask', 'work', 'Choose scope', '--choice', 'Approve', '--choice', 'Revise',
                             '--choice-requires-note', '2', *options)
            item, question = ask['item'], ask['question']
            command = ('answer', 'work', question['id'], '--payload-stdin', '--repository-key', item['repository_key'],
                       '--if-updated-at', item['updated_at'])
            payload = {'text': 'Small subset', 'by': 'Project Owner', 'delivery_plan': [
                {'kind': 'primary', 'agentId': 'lead-full', 'workspaceId': 'workspace', 'title': 'Lead',
                 'message': 'Other: Small subset'},
            ], **flag}
            duplicate = {**payload, 'text': 'revise'}
            self.assertIn('use the recorded choice', self.rejected(*command, input=json.dumps(duplicate)))
            result = self.board(*command, input=json.dumps(payload))
            self.assertIs(result['question']['answer']['other'], True)
            receipt = result['item']['delivery_receipts'][-1]
            self.assertEqual((receipt['question_id'], receipt['recipients'][0]['message']),
                             (question['id'], 'Other: Small subset'))

    def test_local_show_and_list_persist_detected_canvas_without_revising_item(self):
        linked = self.linked()
        (linked/'design').mkdir()
        canvas = linked/'design'/'canvas.json'
        expected = {}
        for verb in ('show', 'list'):
            original = self.board('add', verb, '--deliverable', verb, cwd=linked)['item']
            canvas.write_text(json.dumps({'slug': verb, 'artboards': [verb]}))
            if verb == 'show':
                row = self.board('show', verb)['item']
            else:
                row = self.board('list', '--deliverable', verb)['items'][0]
            canvas.unlink()
            expected[verb] = {'slug': verb, 'artboards': [verb], 'source': 'detected'}
            self.assertEqual(row['design'], expected[verb])
            for key in ('updated_at', 'status', 'activity', 'derived'):
                self.assertEqual(row[key], original[key])
        (linked/'design').rmdir()
        self.run_cmd('git', 'worktree', 'remove', linked)
        for row in self.board('list')['items']:
            self.assertEqual(row['design'], expected[row['deliverable']])

    def test_checkpoint_projection_and_canvas_survive_worktree_cleanup(self):
        linked = self.linked()
        self.board('add', 'Implement board', cwd=linked)
        original_goal = self.board('goal', 'list')['goals'][0]
        (linked/'design').mkdir()
        canvas = linked/'design'/'canvas.json'
        canvas.write_text('{"slug":"mockups","artboards":[{"title":"Project board"}]}')
        directory = self.state/'agent-kit'/'checkpoints'
        path = directory/'lead-full.json'
        cp = json.loads(self.run_cmd(ROOT/'tools'/'checkpoint', 'schema').stdout)
        cp.update(safety_prelude='Fixture', objective='Deliver the work board',
                  repository=str(linked/'design'), branch='feature', head='abcdef', authority='Fixture',
                  remaining=['Wire the CLI', 'Blocker: Await lock fix'], questions=['Which host?'])
        self.run_cmd(ROOT/'tools'/'checkpoint', 'write', path, input=json.dumps(cp))
        row = self.board('show', 'work')['item']
        self.assertEqual(row['goal'], cp['objective'])
        self.assertEqual(row['next'], 'Wire the CLI')
        self.assertEqual(row['blockers'][0]['text'], 'Await lock fix')
        self.assertEqual(row['status'], 'waiting_on_owner')
        self.assertEqual(row['owner_wait']['for'], 'Alex')
        counts = self.board('list', '--all', '--attention-counts', '--viewer', 'Alex', cwd=self.base)
        self.assertEqual(counts['repositories'], [{'repository_key': row['repository_key'], 'count': 1}])
        self.assertEqual(row['design'], {'slug': 'mockups', 'artboards': ['Project board'],
                                         'source': 'detected'})
        projected = self.board('goal', 'list')['goals'][0]
        self.assertEqual(projected['updated_at'], original_goal['updated_at'])
        self.assertEqual(projected['status'], 'waiting_on_owner')
        self.assertEqual(projected['wait_since'], row['owner_wait']['since'])
        asked = self.board('ask', 'work', 'Which host?')['question']
        self.assertEqual(self.board('goal', 'list')['goals'][0]['owner_waits'], [])
        mirrored = self.board('list', '--viewer', 'Alex')['items'][0]
        self.assertEqual(mirrored['owner_wait'], row['owner_wait'])
        self.assertTrue(mirrored['derived']['owner_wait_suppressed'])
        self.assertFalse(mirrored['derived']['waiting_on_you'])
        self.board('seen', 'work', asked['id'])
        self.assertEqual(self.board('goal', 'list')['goals'][0]['owner_waits'], [])
        self.assertFalse(self.board('show', 'work', '--viewer', 'Alex')['item']['derived']['waiting_on_you'])
        asked = self.board('with-owner', 'work', asked['id'])['question']
        waits = self.board('goal', 'list')['goals'][0]['owner_waits']
        self.assertEqual([(wait['question_id'], wait['since']) for wait in waits],
                         [(asked['id'], asked['with_owner_at'])])
        self.board('answer', 'work', asked['id'], '--text', 'Host A')
        self.assertEqual(self.board('goal', 'list')['goals'][0]['owner_waits'], [])
        self.run_cmd(ROOT/'tools'/'checkpoint', 'write', path, input=json.dumps(cp))
        latest_wait = self.board('show', 'work')['item']['owner_wait']
        self.assertEqual(self.board('goal', 'list')['goals'][0]['owner_waits'],
                         [{'deliverable': 'work', **latest_wait}])
        self.assertTrue(self.board('show', 'work', '--viewer', 'Alex')['item']['derived']['waiting_on_you'])
        again = self.board('ask', 'work', 'Which host?')['question']
        for state in ('open', 'seen'):
            if state == 'seen':
                self.board('seen', 'work', again['id'])
            item = self.board('show', 'work', '--viewer', 'Alex')['item']
            self.assertEqual(item['questions'][-1]['state'], state)
            self.assertEqual(item['owner_wait'], latest_wait)
            self.assertTrue(item['derived']['owner_wait_suppressed'])
            self.assertFalse(item['derived']['waiting_on_you'])
            self.assertEqual(self.board('goal', 'list')['goals'][0]['owner_waits'], [])
        again = self.board('with-owner', 'work', again['id'])['question']
        routed_waits = self.board('goal', 'list')['goals'][0]['owner_waits']
        self.assertEqual(routed_waits, [
            {'deliverable': 'work', 'question_id': again['id'], 'reason': again['text'],
             'for': 'Alex', 'since': again['with_owner_at']},
        ])
        self.board('start', 'work', '--next', 'Overrides old checkpoint', cwd=linked)
        self.assertEqual(self.board('show', 'work')['item']['status'], 'in_progress')
        cp.update(repository=str(self.make_repo('unrelated')), objective='Wrong repo')
        self.run_cmd(ROOT/'tools'/'checkpoint', 'write', path, input=json.dumps(cp))
        self.assertEqual(self.board('show', 'work')['item']['goal'], 'Implement board')
        self.board('link', 'work', '--design', 'other-mockups', cwd=linked)
        self.assertEqual(self.board('show', 'work')['item']['design']['slug'], 'other-mockups')
        self.board('link', 'work', '--design', 'mockups', cwd=linked)
        canvas.unlink()
        (linked/'design').rmdir()
        self.run_cmd('git', 'worktree', 'remove', linked)
        row = self.board('show', 'work')['item']
        self.assertEqual(row['design'], {'slug': 'mockups', 'artboards': ['Project board'],
                                         'source': 'linked'})
        self.assertEqual(row['next'], 'Overrides old checkpoint')
        self.make_repo(linked.name)
        (linked/'design').mkdir()
        canvas.write_text('{"slug":"mockups","artboards":["Different repository"]}')
        self.assertEqual(self.board('show', 'work')['item']['design'], row['design'])

    def test_stale_overdue_and_completion_windows(self):
        self.board('add', 'Implement board')
        path = self.state_file()
        def age(days):
            data = json.loads(path.read_text())
            item = data['items']['work']
            stamp = (datetime.now(timezone.utc)-timedelta(days=days)).isoformat()
            item['updated_at'] = stamp
            if item['owner_wait']:
                item['owner_wait']['since'] = stamp
            if item['done_at']:
                item['done_at'] = stamp
            path.write_text(json.dumps(data))
            return self.board('show', 'work')['item']['derived']
        self.assertFalse(age(2)['stale'])
        self.assertTrue(age(8)['stale'])
        self.board('start', '--next', 'Review')
        self.assertTrue(age(2)['stale'])
        self.board('waiting', '--for', 'owner', '--reason', 'Approve')
        self.assertTrue(age(2)['overdue'])
        self.assertFalse(age(2)['stale'])
        self.board('done')
        self.assertTrue(age(2)['recently_done'])
        self.assertFalse(age(2)['active'])
        self.assertFalse(age(8)['recently_done'])

    def test_concurrent_writers_preserve_checks_and_private_permissions(self):
        linked = self.linked()
        self.board('add', 'Implement board')
        def check(index):
            self.board('check', 'add', 'work', f'Check {index}', '--kind', 'slice',
                       cwd=linked if index % 2 else self.repo)
        with ThreadPoolExecutor(max_workers=10) as pool:
            list(pool.map(check, range(16)))
        row = self.board('show', 'work')['item']
        self.assertEqual(len(row['checklist']), 16)
        self.assertEqual(len({entry['id'] for entry in row['checklist']}), 16)
        self.assertEqual(len(row['activity']), 10)
        self.assertEqual(row['activity'], sorted(row['activity'], key=lambda x: x['at'], reverse=True))
        self.assertEqual(self.board('log', 'work', 'Manual note')['item']['activity'][0]['text'],
                         'Manual note')
        path = self.state_file()
        self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
        for private in (path, path.with_suffix('.lock')):
            self.assertEqual(stat.S_IMODE(private.stat().st_mode), 0o600)
        path.chmod(0o644)
        self.assertIn('0600', self.rejected('show', 'work'))
        inside = {**self.env, 'XDG_STATE_HOME': str(linked/'state')}
        self.assertIn('outside Git', self.rejected('add', 'No write', env=inside))
        self.assertFalse((linked/'state').exists())

    def test_inspect_failure_degrades_to_environment_and_explicit_slug(self):
        began = time.monotonic()
        for identifier in ('slow', 'malformed', 'large'):
            env = {**self.env, 'PASEO_AGENT_ID': identifier}
            row = self.board('add', f'Test {identifier}', '--deliverable', identifier, env=env)['item']
            self.assertEqual(row['owner'], identifier)
            self.assertIsNone(row['role'])
        self.assertLess(time.monotonic()-began, 5)
        env = {**self.env, 'PASEO_AGENT_ID': ''}
        self.assertIn('provide a deliverable', self.rejected('add', 'No label', env=env))
        self.assertEqual(self.board('add', 'Manual', '--deliverable', 'manual', env=env)['item']['owner'],
                         None)

    def test_design_review_wait_round_trips_only_on_its_unanswered_question(self):
        self.board('add', 'Design work')
        self.board('start', 'work', '--next', 'Keep implementing')
        question = self.board('ask', 'work', 'Does this layout work?', '--id', 'q-design')['question']['id']
        self.board('with-owner', 'work', question)
        result = self.board('waiting', 'work', '--reason', 'Review design', '--question', question,
                            '--design-url', 'http://127.0.0.1:8400/mockup/index.html?mode=review#board',
                            '--design-workspace', 'workspace-local')
        wait = result['item']['owner_wait']
        self.assertEqual(wait['question_id'], question)
        self.assertEqual(wait['design_url'], 'http://127.0.0.1:8400/mockup/index.html?mode=review#board')
        self.assertEqual(wait['design_workspace'], 'workspace-local')
        self.assertIsNone(wait.get('pr_number'))
        self.assertEqual(self.board('show', 'work')['item']['owner_wait'], wait)

    def test_design_review_wait_rejects_missing_link_pr_and_unsafe_urls(self):
        self.board('add', 'Design work')
        self.board('start', 'work', '--next', 'Keep implementing')
        question = self.board('ask', 'work', 'Review the layout?', '--id', 'q-design')['question']['id']
        common = ('waiting', 'work', '--reason', 'Review design', '--question', question)
        self.assertIn('owner-routed', self.rejected(*common, '--design-url', 'http://127.0.0.1:8400/mockup',
                                                     '--design-workspace', 'workspace-local'))
        self.board('with-owner', 'work', question)
        unsafe = (
            'HTTP://127.0.0.1:8400/mockup',
            'https://127.0.0.1:8400/mockup', 'http://localhost:8400/mockup',
            'http://127.0.0.1/mockup', 'http://127.0.0.1:8399/mockup',
            'http://127.0.0.1:65536/mockup', 'http://user@127.0.0.1:8400/mockup',
            'http://127.0.0.1:8400\\@example.test/mockup',
            'http://127.0.0.1:8400/mockup\nnext',
        )
        self.assertIn('--design-url and --design-workspace',
                      self.rejected(*common, '--design-url', 'http://127.0.0.1:8400/mockup'))
        self.assertIn('--design-url and --design-workspace',
                      self.rejected(*common, '--design-workspace', 'workspace-local'))
        self.assertIn('--question', self.rejected('waiting', 'work', '--for', 'owner', '--reason', 'Review design',
                                                  '--design-url', 'http://127.0.0.1:8400/mockup',
                                                  '--design-workspace', 'workspace-local'))
        self.assertIn('cannot be combined', self.rejected('waiting', 'work', '--reason', 'Review design',
                                                           '--pr', '4', '--design-url',
                                                           'http://127.0.0.1:8400/mockup',
                                                           '--design-workspace', 'workspace-local'))
        for url in unsafe:
            with self.subTest(url=url):
                self.assertIn('unsafe design URL', self.rejected(*common, '--design-url', url,
                                                                  '--design-workspace', 'workspace-local'))

    def test_legacy_and_pr_waits_keep_their_existing_fields(self):
        self.board('add', 'Legacy work')
        legacy = self.board('waiting', 'work', '--for', 'owner', '--reason', 'Review later')['item']['owner_wait']
        self.assertNotIn('design_url', legacy)
        self.assertNotIn('design_workspace', legacy)
        self.board('start', 'work', '--next', 'Continue')
        pr = self.board('waiting', 'work', '--reason', 'Wait for checks', '--pr', '8')['item']['owner_wait']
        self.assertEqual(pr['pr_number'], 8)
        self.assertNotIn('design_url', pr)
