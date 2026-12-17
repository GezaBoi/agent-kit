"""Exercise the published Board contract through the public runner."""
import json
import shutil
import subprocess
import sys

from board_schema_validation import InvalidValue, Validator
import test_board


class BoardSchemaTest(test_board.BoardTest):
    # Reuse the isolated runner fixture without rerunning its other scenarios.
    def test_schema_entry_points(self):
        path = test_board.ROOT / 'schemas' / 'work-board.schema.json'
        schema = json.loads(path.read_text())
        self.assertEqual(schema['$schema'], 'https://json-schema.org/draft/2020-12/schema')
        for name in ('StoredBoard', 'BoardItem', 'BoardGoal', 'BoardQuestion', 'BoardAnswer',
                     'BoardClaim', 'IdentityRef', 'ListResult', 'ShowResult', 'GoalListResult'):
            self.assertIn(name, schema['$defs'])


    def checked(self, definition, *args, **kwargs):
        result = self.board(*args, **kwargs)
        self.validator.validate(result, definition)
        return result

    def test_real_cli_payloads(self):
        path = test_board.ROOT / 'schemas' / 'work-board.schema.json'
        self.validator = Validator(json.loads(path.read_text()))
        check = self.checked
        check('IdentityResult', 'identity')
        goal = check('GoalResult', 'goal', 'create', 'Example objective', '--id', 'example',
                     '--step', 'First step')['goal']
        step = goal['steps'][0]['id']
        check('ItemResult', 'add', 'Example task', '--deliverable', 'work')
        check('GoalResult', 'goal', 'attach', 'example', 'work')
        check('GoalResult', 'goal', 'about', 'example', '--about', 'Example scope')
        check('GoalResult', 'goal', 'park', 'example', '--reason', 'Dependencies')
        check('GoalResult', 'goal', 'reopen', 'example')
        check('GoalResult', 'goal', 'step', 'link', 'example', step, 'work')
        check('GoalResult', 'goal', 'step', 'unlink', 'example', step)
        check('GoalResult', 'goal', 'step', 'complete', 'example', step)
        added = check('GoalResult', 'goal', 'step', 'add', 'example', 'Temporary step')
        check('GoalResult', 'goal', 'step', 'remove', 'example', added['goal']['steps'][-1]['id'])
        check('ItemResult', 'about', 'work', '--about', 'What this work covers')
        check('ItemResult', 'start', 'work', '--next', 'Begin')
        check('ItemResult', 'log', 'work', 'In progress')
        check('ItemResult', 'block', 'work', '--text', 'Example blocker')
        check('ItemResult', 'next', 'work', '--next', 'Continue')
        check('ItemResult', 'check', 'add', 'work', 'Verify result', '--kind', 'finding', '--id', 'finding')
        check('ItemResult', 'check', 'flag', 'work', 'finding', '--note', 'Needs confirming')
        check('ItemResult', 'check', 'done', 'work', 'finding')
        check('ItemResult', 'link', 'work', '--design', 'example-design')
        check('ItemResult', 'ask', 'work', 'Approve?', '--choice', 'Yes')
        check('ItemResult', 'waiting', 'work', '--reason', 'Review', '--question', 'q-1')
        check('AllListResult', 'list', '--all', '--queue')
        check('AttentionResult', 'list', '--all', '--attention-counts')
        check('ItemResult', 'seen', 'work', 'q-1')
        routed = check('ItemResult', 'with-owner', 'work', 'q-1')['item']
        routed_guard = ('--repository-key', routed['repository_key'])
        payload = json.dumps({'by': 'Alex', 'delivery_plan': [
            {'kind': 'primary', 'agentId': 'project-orchestrator', 'workspaceId': 'example',
             'title': 'Orchestrator', 'message': 'Discuss the approach.'},
        ]})
        discussion = check('ItemResult', 'discuss', 'work', 'q-1', '--payload-stdin',
                           *routed_guard, '--if-updated-at', routed['updated_at'], input=payload)
        check('ItemResult', 'delivery', 'work', discussion['receipt_id'], 'project-orchestrator',
              'accepted', *routed_guard)
        check('ItemResult', 'question-note', 'work', 'q-1', '--note', 'Context')
        check('ItemResult', 'answer', 'work', 'q-1', '--text', 'Yes', '--by', 'Example owner')
        check('ItemResult', 'resolve', 'work', 'q-1', '--note', 'Applied')
        check('ItemResult', 'ask', 'work', 'Future approval?', '--id', 'future')
        check('ItemResult', 'defer', 'work', '--question', 'future', '--not-before', '2099-12-01')
        check('ItemResult', 'withdraw', 'work', 'future', '--reason', 'Superseded')
        check('ItemResult', 'waiting', 'work', '--reason', 'Confirm result', '--waiting-on',
              'Example contact', '--check-in', '1d')
        check('ItemResult', 'outside-answer', 'work', '--text', 'Confirmed')
        outside = check('ItemResult', 'ask', 'work', 'Can you verify the proof?', '--id', 'outside',
                        '--waiting-on', 'Example contact', '--check-in', '1d')
        self.assertEqual(outside['question']['recipient_identity'],
                         {'kind': 'outside', 'name': 'Example contact'})
        waiting = check('ItemResult', 'waiting', 'work', '--reason', 'Start the setup together')['item']
        wait_since = waiting['owner_wait']['since']
        started = check('ItemResult', 'discuss', 'work', '--if-owner-wait-since', wait_since,
                        '--payload-stdin', *routed_guard, '--if-updated-at', waiting['updated_at'], input=payload)
        receipt = started['item']['delivery_receipts'][-1]
        self.assertEqual(receipt['wait_since'], wait_since)
        self.assertIsNone(receipt['question_id'])
        check('ItemResult', 'delivery', 'work', receipt['id'], 'project-orchestrator', 'accepted', *routed_guard)
        check('ShowResult', 'show', 'work')
        check('AllListResult', 'list', '--all', '--queue')
        self.validator.validate(json.loads(self.state_file().read_text()), 'StoredBoard')
        check('ItemResult', 'outside-answer', 'work', 'outside', '--text', 'Verified')
        check('ItemResult', 'claim', 'work')
        check('ItemResult', 'resume', 'work', '--note', 'Continue')
        check('ShowResult', 'show', 'work')
        check('ListResult', 'list', '--deliverable', 'work')
        check('AllListResult', 'list', '--all')
        check('GoalListResult', 'goal', 'list')
        check('AllGoalListResult', 'goal', 'list', '--all')
        check('LintResult', 'lint')
        check('AllLintResult', 'lint', '--all')
        check('StaleResult', 'check', 'stale', '--polling')
        check('AllStaleResult', 'check', 'stale', '--all')
        check('ItemResult', 'done', 'work')
        check('GoalResult', 'goal', 'done', 'example', '--as-owner')
        check('ReminderResult', 'reminders')
        check('ReminderWakeResult', 'reminders', '--wake')
        saved = json.loads(self.state_file().read_text())
        self.validator.validate(saved, 'StoredBoard')
        saved['items']['work']['questions'][0]['answer']['by'] = 1
        with self.assertRaises(InvalidValue):
            self.validator.validate(saved, 'StoredBoard')


    def legacy_fixture(self):
        path = self.state_file()
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        fixture = test_board.ROOT / 'tests' / 'fixtures' / 'work-board-v0.9.15.json'
        saved = json.loads(fixture.read_text())
        saved['repository'].update(repository_key=path.stem, cwd=str(self.repo.resolve()), project='Shared title',
                                   project_owner='Alex')
        saved['items']['work']['worktree'] = str(self.repo)
        path.touch(mode=0o600)
        path.write_text(json.dumps(saved))
        return path, saved

    def test_existing_board_round_trip(self):
        path, saved = self.legacy_fixture()
        original = path.read_bytes()
        projected = self.board('show', 'work')['item']
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(projected['owner'], 'main-orchestrator')
        self.assertEqual(projected['owner_identity'], {'kind': 'role', 'role': 'main-orchestrator'})
        answer = projected['questions'][0]['answer']
        self.assertEqual(answer['by'], 'Example owner')
        self.assertEqual(answer['by_identity'], {'kind': 'legacy', 'raw': 'Example owner'})
        self.board('log', 'work', 'Example progress')
        rewritten = json.loads(path.read_text())
        item = rewritten['items']['work']
        self.assertEqual(item['activity'].pop(0)['text'], 'Example progress')
        item['updated_at'] = saved['items']['work']['updated_at']
        rewritten['goals']['example']['updated_at'] = saved['goals']['example']['updated_at']
        self.assertEqual(rewritten, saved)

    def test_forward_fields_survive_rewrite(self):
        path, saved = self.legacy_fixture()
        schema_path = test_board.ROOT / 'schemas' / 'work-board.schema.json'
        validator = Validator(json.loads(schema_path.read_text()))
        item = saved['items']['work']
        question = item['questions'][0]
        agent = '00000000-0000-4000-8000-000000000003'
        item['owner'] = agent
        owner = {'kind': 'agent', 'id': agent}
        path.write_text(json.dumps(saved))
        self.assertEqual(self.board('show', 'work')['item']['owner_identity'], owner)
        item['owner_identity'] = {**owner, 'host': 'example-host',
                                  'on_behalf_of': {'kind': 'person', 'id': 'example-person'}}
        item['global_id'] = '01ARZ3NDEKTSV4RRFFQ69G5FAV'
        item['origin'] = {'host': 'example-host', 'repository': 'example-repository'}
        item['project_ref'] = {'id': 'example-project'}
        item['claim']['lease'] = {'holder': item['owner_identity'], 'acquired_at': item['claim']['since'],
                                  'expires_at': '2099-12-01T00:00:00Z'}
        design = self.repo / 'design'
        design.mkdir()
        (design / 'canvas.json').write_text('{"slug":"example","artboards":["Current"]}')
        item['design'] = {'slug': 'example', 'artboards': ['Previous'], 'source': 'detected',
                          'version': '2'}
        locations = [saved, saved['repository'], saved['goals']['example'],
                     saved['goals']['example']['steps'][0], item, question,
                     question['answer'], item['claim'], item['activity'][0], item['design']]
        for index, row in enumerate(locations):
            row['future_extension'] = {'index': index}
        validator.validate(saved, 'StoredBoard')
        path.write_text(json.dumps(saved))
        projected = self.board('log', 'work', 'Progress')['item']
        self.assertEqual(projected['owner_identity'], item['owner_identity'])
        rewritten = json.loads(path.read_text())
        got = rewritten['items']['work']
        goal = rewritten['goals']['example']
        for index, row in enumerate([rewritten, rewritten['repository'], goal, goal['steps'][0],
                                     got, got['questions'][0], got['questions'][0]['answer'],
                                     got['claim'], got['activity'][1], got['design']]):
            self.assertEqual(row['future_extension'], {'index': index})
        self.assertEqual(got['design']['version'], '2')
        self.assertEqual(got['design']['artboards'], ['Current'])
        for field in ('global_id', 'origin', 'project_ref', 'owner_identity'):
            self.assertEqual(got[field], item[field])
        self.assertEqual(got['claim']['lease'], item['claim']['lease'])
        validator.validate(rewritten, 'StoredBoard')
        got['origin']['api_key'] = 'example-placeholder'
        with self.assertRaisesRegex(InvalidValue, 'forbidden'):
            validator.validate(rewritten, 'StoredBoard')

    def test_disk_version_one_migration_preserves_fields(self):
        path, saved = self.legacy_fixture()
        saved['version'] = 1
        del saved['goals']
        del saved['items']['work']['_goal_id']
        saved['future_extension'] = ['preserve']
        path.write_text(json.dumps(saved))
        self.board('goal', 'list')
        rewritten = json.loads(path.read_text())
        self.assertEqual(rewritten['version'], 2)
        self.assertEqual(rewritten['future_extension'], ['preserve'])
        item = rewritten['items']['work']
        self.assertIn(item.pop('_goal_id'), rewritten['goals'])
        self.assertEqual(item, saved['items']['work'])

    def test_generated_plugin_artifact_is_current(self):
        subprocess.run([sys.executable, 'tools/generate_board_schema.py', '--check'],
                       cwd=test_board.ROOT, check=True)

    def test_schema_edit_requires_regeneration(self):
        paths = ('tools/generate_board_schema.py', 'schemas/work-board.schema.json',
                 'plugins/work-board/shared/board.generated.ts')
        for relative in paths:
            target = self.base / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(test_board.ROOT / relative, target)
        script, schema, _ = (self.base / name for name in paths)
        schema.write_text(schema.read_text() + '\n')
        check = [sys.executable, script, '--check']
        stale = subprocess.run(check, capture_output=True, text=True)
        self.assertEqual(stale.returncode, 1)
        self.assertIn('schema output is stale', stale.stderr)
        subprocess.run([sys.executable, script], check=True)
        subprocess.run(check, check=True)

    def test_legacy_and_polling_variants(self):
        path = test_board.ROOT / 'schemas' / 'work-board.schema.json'
        self.validator = Validator(json.loads(path.read_text()))
        self.checked('ItemResult', 'add', 'Example task')
        result = self.checked('ItemResult', 'check', 'add', 'work', 'S١ Verify the result',
                              '--kind', 'acceptance')
        self.assertEqual(result['item']['checklist'][0]['id'], 's١')
        self.validator.validate(json.loads(self.state_file().read_text()), 'StoredBoard')

        self.agent_record('worker', lastStatus='running',
                          labels={'paseo.parent-agent-id': 'lead-full', 'deliverable': 'work'})
        (self.bin / 'paseo').write_text('#!' + sys.executable + """
import json, sys
verb, identifier = sys.argv[1:3]
if verb == 'inspect':
    print(json.dumps({'Id': identifier, 'Status': 'running', 'ParentAgentId': 'lead-full'}))
elif verb == 'logs':
    items = [{'type': 'tool_call', 'callId': str(index), 'detail': {
        'type': 'shell', 'command': 'paseo inspect example-agent --json',
    }} for index in range(8)]
    print(json.dumps({'agentId': identifier, 'items': items}))
""")
        result = self.checked('StaleResult', 'check', 'stale', '--polling')
        finding, = result['findings']
        self.assertEqual(finding['kind'], 'agent')
        self.assertIsNone(finding['suggested_command'])

    def test_question_identity_fallback_rejects_malformed_agent(self):
        path = test_board.ROOT / 'schemas' / 'work-board.schema.json'
        validator = Validator(json.loads(path.read_text()))
        validator.validate({'kind': 'agent', 'id': None}, 'QuestionIdentity')
        with self.assertRaises(InvalidValue):
            validator.validate({'kind': 'agent', 'id': 'example-agent', 'on_behalf_of': 42},
                               'QuestionIdentity')

    def test_confirm_question_payload(self):
        path = test_board.ROOT / 'schemas' / 'work-board.schema.json'
        self.validator = Validator(json.loads(path.read_text()))
        self.checked('ItemResult', 'add', 'Example task')
        self.checked('ItemResult', 'ask', 'work', 'First?', '--id', 'first')
        self.checked('ItemResult', 'ask', 'work', 'Second?', '--id', 'second')
        self.checked('ItemResult', 'waiting', 'work', '--question', 'second', '--reason', 'Decision')
        self.checked('ItemResult', 'with-owner', 'work', 'first')
        self.wait_for_sends(1)
        self.checked('ItemResult', 'confirm', 'work', 'first')


def load_tests(loader, tests, pattern):
    return loader.suiteClass(BoardSchemaTest(name) for name in vars(BoardSchemaTest) if name.startswith('test_'))
