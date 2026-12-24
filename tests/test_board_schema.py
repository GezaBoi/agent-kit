"""Exercise the published Board contract through the public runner."""
import json
from pathlib import Path
import re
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

    def test_relayed_answer_provenance_is_optional_and_validated(self):
        path = test_board.ROOT / 'schemas' / 'work-board.schema.json'
        validator = Validator(json.loads(path.read_text()))
        answer = {'text': 'Yes', 'by': 'Owner', 'at': '2026-01-02T03:04:05Z'}
        validator.validate(answer, 'BoardAnswer')
        relayed = {
            **answer,
            'answered_by': {'kind': 'person', 'id': 'person-alpha'},
            'recorded_by': {'kind': 'agent', 'id': 'machine-alpha'},
            'source': {'channel': 'work-board-server', 'message_ref': 'a' * 64},
        }
        validator.validate(relayed, 'BoardAnswer')
        with self.assertRaises(InvalidValue):
            validator.validate({**relayed, 'source': {'channel': 'work-board-server'}}, 'BoardAnswer')

    def test_decision_receipt_routing_fields_are_optional_and_bounded(self):
        path = test_board.ROOT / 'schemas' / 'work-board.schema.json'
        validator = Validator(json.loads(path.read_text()))
        receipt = {'id': 'decision', 'kind': 'answer', 'question_id': 'q-1', 'recipients': []}
        validator.validate(receipt, 'DeliveryReceipt')
        route = {
            'routing_version': 2, 'intent': 'decision', 'authority_person': 'person-owner',
            'authority_kind': 'project_owner', 'source_person': 'person-source',
            'consent_revision': 0, 'question_version': 'a' * 64,
        }
        validator.validate({**receipt, **route}, 'DeliveryReceipt')
        invalid = {
            'routing_version': 1, 'intent': 'input', 'authority_person': '',
            'authority_kind': 'member', 'source_person': 'x' * 129,
            'consent_revision': -1, 'question_version': 'A' * 64,
        }
        for field, value in invalid.items():
            with self.subTest(field=field), self.assertRaises(InvalidValue):
                validator.validate({**receipt, **route, field: value}, 'DeliveryReceipt')

    def test_question_context_publication_is_revision_bound_and_atomic(self):
        validator = Validator(json.loads((test_board.ROOT/'schemas'/'work-board.schema.json').read_text()))
        self.board('add', 'Work', '--deliverable', 'work')
        choices = ('One', 'Two', 'Three', 'Four', 'Five', 'Six')
        options = [part for choice in choices for part in ('--choice', choice)]
        context = {
            'summary': 'Choose the roll-out scope.',
            'optionNotes': [{'optionId': 'Two', 'note': 'Broader'}, {'optionId': 'One', 'note': 'Narrower'}],
            'sources': [{'kind': 'goal', 'ref': 'global-example', 'label': 'Release plan'}],
        }
        asked = self.board('ask', 'work', 'Which scope?', *options, '--recommend-choice', '1',
                           '--choice-consequence', '1=Limit the roll-out.', '--choice-requires-note', '1',
                           '--context-stdin', input=json.dumps(context))
        validator.validate(asked, 'ItemResult')
        question = asked['question']
        published = question['context']
        self.assertEqual(published['contextRevision'], 1)
        self.assertEqual(published['publishedBy'], question['asked_by_identity'])
        self.assertEqual([row['optionId'] for row in published['optionNotes']], ['One', 'Two'])
        revision = published['questionRevision']
        command = ('question-context', 'work', question['id'])
        self.rejected(*command, input=json.dumps(context), env={**self.env, 'PASEO_AGENT_ID': 'reviewer'})
        path = self.state_file()
        before = path.read_bytes()
        over_limit = {'summary': '🍀' * 1000, 'optionNotes': [
            {'optionId': choice, 'note': '🍀' * 500} for choice in choices
        ]}
        for invalid in (
            {**context, 'contextRevision': 9},
            {**context, 'optionNotes': [{'optionId': 'Other', 'note': 'Invalid choice'}]},
            over_limit,
        ):
            with self.subTest(fields=sorted(invalid)):
                self.rejected(*command, input=json.dumps(invalid, ensure_ascii=False))
                self.assertEqual(path.read_bytes(), before)
        updated = self.board(*command, input=json.dumps({**context, 'summary': 'New evidence.'}))
        validator.validate(updated, 'ItemResult')
        self.assertEqual(updated['question']['context']['contextRevision'], 2)
        self.assertEqual(updated['question']['context']['questionRevision'], revision)
        saved = json.loads(path.read_text())
        saved['items']['work']['questions'][0]['text'] = 'Which scope and timing?'
        path.write_text(json.dumps(saved))
        self.assertNotIn('context', self.board('show', 'work')['item']['questions'][0])
        exported = json.loads(self.run_cmd(test_board.CLI, 'board', 'export').stdout)
        self.assertEqual(exported['items']['work']['questions'][0]['context']['questionRevision'], revision)

    def test_project_orchestrator_publishes_context_without_changing_the_question(self):
        self.env.pop('PASEO_HOST', None)
        context = {'summary': 'Scope and timing for the pilot.',
                   'optionNotes': [{'optionId': 'Pilot  only', 'note': 'Start Monday with six accounts.'}]}
        for asker, publisher in (('claude', 'claude'), ('codex', 'codex'), ('claude', 'codex'), ('codex', 'claude')):
            with self.subTest(asker=asker, publisher=publisher):
                deliverable = f'{asker}-{publisher}'
                env = {**self.env, 'PASEO_HOME': str(self.base/deliverable),
                       'BOARD_TEST_ASKER_PROVIDER': asker, 'BOARD_TEST_ORCHESTRATOR_PROVIDER': publisher}
                agents = Path(env['PASEO_HOME'])/'agents'/publisher
                agents.mkdir(parents=True)
                (agents/'project-orchestrator.json').write_text(json.dumps({
                    'id': 'project-orchestrator', 'provider': publisher, 'cwd': str(self.repo),
                    'labels': {'role': 'Orchestrator'},
                }))
                self.board('add', 'Pilot rollout', '--deliverable', deliverable, env=env)
                asked = self.board('ask', deliverable, 'How should we open the pilot?',
                                   '--choice', 'Pilot  only', '--choice', 'Wait for checks', '--with-owner',
                                   '--choice-requires-note', '2', env=env)
                question = asked['question']
                publisher_env = {**env, 'PASEO_AGENT_ID': 'project-orchestrator'}
                updated = self.board('question-context', deliverable, question['id'],
                                     '--if-updated-at', asked['item']['updated_at'],
                                     input=json.dumps(context), env=publisher_env)
                enriched = updated['question']
                published = enriched['context']
                self.assertEqual({key: value for key, value in enriched.items() if key != 'context'}, question)
                self.assertEqual(published['optionNotes'], context['optionNotes'])
                self.assertEqual(published['publishedBy'], {'kind': 'agent', 'id': 'project-orchestrator'})
                self.assertEqual(published['contextRevision'], 1)

    def test_delegated_question_context_rejects_foreign_remote_and_stale_publication(self):
        self.env.pop('PASEO_HOST', None)
        agents = Path(self.env['PASEO_HOME'])/'agents'/'claude'
        agents.mkdir(parents=True)
        actor = agents/'project-orchestrator.json'
        actor.write_text(json.dumps({'id': 'project-orchestrator', 'labels': {'role': 'Orchestrator'}}))
        env = {**self.env, 'PASEO_AGENT_ID': 'project-orchestrator'}
        self.board('add', 'Pilot rollout', '--deliverable', 'work')
        asked = self.board('ask', 'work', 'Open the pilot?', '--choice', 'Yes', '--choice', 'Wait', '--with-owner')
        command = ('question-context', 'work', asked['question']['id'])
        guarded = (*command, '--if-updated-at', asked['item']['updated_at'])
        payload = json.dumps({'summary': 'Scope and timing for the pilot.'})
        path = self.state_file()
        before = path.read_bytes()
        for blocked in (
            {**env, 'PASEO_HOST': 'another-host.invalid:6767'},
            {**env, 'BOARD_TEST_ORCHESTRATOR_CWD': str(self.make_repo('other'))},
            {**env, 'PASEO_HOME': str(self.base/'missing-local-record')},
        ):
            error = self.rejected(*guarded, input=payload, env=blocked)
            self.assertIn('verified local project Orchestrator', error)
            self.assertEqual(path.read_bytes(), before)
        self.assertIn('--if-updated-at', self.rejected(*command, input=payload, env=env))
        self.assertEqual(path.read_bytes(), before)
        actor.write_text(json.dumps({'id': 'project-orchestrator', 'labels': {'role': 'Lead'}}))
        self.assertIn('verified local project Orchestrator', self.rejected(*guarded, input=payload, env=env))
        self.assertEqual(path.read_bytes(), before)
        actor.write_text(json.dumps({'id': 'project-orchestrator', 'labels': {'role': 'Orchestrator'}}))
        self.board('next', 'work', '--next', 'Verify the pilot date')
        self.assertIn('deliverable changed', self.rejected(*guarded, input=payload, env=env))
        current = self.board('show', 'work')['item']
        self.board(*command, '--if-updated-at', current['updated_at'], input=payload, env=env)
        saved = json.loads(path.read_text())
        saved['items']['work']['questions'][0]['text'] = 'Open the pilot on Monday?'
        path.write_text(json.dumps(saved))
        self.assertNotIn('context', self.board('show', 'work')['item']['questions'][0])
        answered = self.board('answer', 'work', asked['question']['id'], '--text', 'Yes', '--by', 'Alex')['item']
        error = self.rejected(*command, '--if-updated-at', answered['updated_at'], input=payload, env=env)
        self.assertIn('active owner question', error)

    def test_feedback_pins_retain_normalized_positions_and_html_screen_context(self):
        path = test_board.ROOT / 'schemas' / 'work-board.schema.json'
        validator = Validator(json.loads(path.read_text()))
        raster = {'kind': 'raster', 'attachment_hash': 'a' * 64, 'x': 0.125, 'y': 1}
        html = {**raster, 'kind': 'html', 'screen': 'home', 'viewport_width': 390, 'viewport_height': 844}
        validator.validate(raster, 'FeedbackPin')
        validator.validate({**html, 'element_path': 'main > h1'}, 'FeedbackPin')
        for invalid in ({**raster, 'x': -0.01}, {**raster, 'y': True}, {**html, 'screen': ''}, {**html, 'clip_hash': 'b' * 64}):
            with self.assertRaises(InvalidValue):
                validator.validate(invalid, 'FeedbackPin')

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
        completed = check('ItemResult', 'check', 'done', 'work', 'finding')['item']['checklist'][0]
        self.assertEqual(completed['completed_by_identity'], {'kind': 'agent', 'id': 'lead-full'})
        check('ItemResult', 'link', 'work', '--design', 'example-design')
        asked = check('ItemResult', 'ask', 'work', 'Approve?', '--choice', 'Yes')['question']
        self.assertEqual(asked['asked_by_identity'], {'kind': 'agent', 'id': 'lead-full'})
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
        noted = check('ItemResult', 'question-note', 'work', 'q-1', '--note', 'Context')['question']
        self.assertEqual(noted['notes'][0]['by_identity'], asked['asked_by_identity'])
        check('ItemResult', 'answer', 'work', 'q-1', '--text', 'Yes', '--by', 'Example owner')
        check('ItemResult', 'resolve', 'work', 'q-1', '--note', 'Applied')
        check('ItemResult', 'ask', 'work', 'Future approval?', '--id', 'future')
        check('ItemResult', 'defer', 'work', '--question', 'future', '--not-before', '2099-12-01')
        withdrawn = check('ItemResult', 'withdraw', 'work', 'future', '--reason', 'Superseded')['question']
        self.assertEqual(withdrawn['withdrawal']['by_identity'], asked['asked_by_identity'])
        check('ItemResult', 'waiting', 'work', '--reason', 'Confirm result', '--waiting-on',
              'Example contact', '--check-in', '1d')
        check('ItemResult', 'outside-answer', 'work', '--text', 'Confirmed')
        outside = check('ItemResult', 'ask', 'work', 'Can you verify the proof?', '--id', 'outside',
                        '--waiting-on', 'Example contact', '--check-in', '1d')
        self.assertEqual(outside['question']['recipient_identity'],
                         {'kind': 'outside', 'name': 'Example contact'})
        waiting = check('ItemResult', 'waiting', 'work', '--for', 'owner', '--reason', 'Start the setup together')['item']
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
        claim = check('ItemResult', 'claim', 'work')['item']['claim']
        self.assertEqual(claim['by_identity'], asked['asked_by_identity'])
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
        closure = check('GoalResult', 'goal', 'done', 'example', '--as-owner')['goal']['closure']
        self.assertEqual(closure['by_identity'], {'kind': 'owner', 'name': 'Alex'})
        self.assertEqual(closure['approved_by_identity'], closure['by_identity'])
        check('ReminderResult', 'reminders')
        check('ReminderWakeResult', 'reminders', '--wake')
        saved = json.loads(self.state_file().read_text())
        self.validator.validate(saved, 'StoredBoard')
        self.assertEqual(saved['repository']['project_owner_identity'], closure['by_identity'])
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
        saved['items']['work']['owner'] = 'legacy-orchestrator'
        path.write_text(json.dumps(saved))
        original = path.read_bytes()
        schema = test_board.ROOT / 'schemas' / 'work-board.schema.json'
        self.validator = Validator(json.loads(schema.read_text()))
        self.validator.validate(saved, 'StoredBoard')
        projected = self.checked('ShowResult', 'show', 'work')['item']
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(projected['owner'], 'legacy-orchestrator')
        self.assertEqual(projected['owner_identity'], {'kind': 'legacy', 'raw': 'legacy-orchestrator'})
        answer = projected['questions'][0]['answer']
        self.assertEqual(answer['by'], 'Example owner')
        self.assertEqual(answer['by_identity'], {'kind': 'legacy', 'raw': 'Example owner'})
        self.board('log', 'work', 'Example progress')
        rewritten = json.loads(path.read_text())
        item = rewritten['items']['work']
        self.assertEqual(item['activity'].pop(0)['text'], 'Example progress')
        item['updated_at'] = saved['items']['work']['updated_at']
        rewritten['goals']['example']['updated_at'] = saved['goals']['example']['updated_at']
        owner_ref = rewritten['repository'].pop('project_owner_identity')
        self.assertEqual(owner_ref, {'kind': 'owner', 'name': 'Alex'})
        self.validator.validate(rewritten, 'StoredBoard')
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

    def test_v2_reserves_survive_cli_rewrite(self):
        path, saved = self.legacy_fixture()
        schema = json.loads((test_board.ROOT / 'schemas' / 'work-board.schema.json').read_text())
        self.validator = Validator(schema)
        item = saved['items']['work']
        claim = item['claim']
        question = item['questions'][0]
        goal = saved['goals']['example']
        stamp = question['asked_at']
        agent = question['asker_identity']
        owner = {'kind': 'owner', 'name': 'Alex', 'host': 'example-host'}
        saved['repository']['project_owner_identity'] = owner
        origin = {'host': 'example-host', 'repository': 'example-repo',
                  'instance': 'example-instance', 'remote_id': 'remote-1'}
        content_hash = 'sha256:' + '89abcdef' * 8
        item['design'] = {'slug': 'alpha', 'source': 'linked', 'artboards': [],
                          'preview_id': 'preview-1', 'content_hash': content_hash}
        claim.update(by_identity=agent, lease={'holder': agent, 'acquired_at': stamp, 'expires_at': stamp,
                                               'scope': 'alpha', 'reason': 'Review',
                                               'released_at': stamp, 'outcome': 'fixed'})
        item['checklist'] = [{'id': 's1', 'kind': 'acceptance', 'text': 'Review', 'status': 'done', 'assignee': None,
                              'completed_by': 'example-agent', 'completed_by_identity': agent}]
        question.update(asked_by_identity=agent, answer=None,
                        notes=[{'text': 'Example note', 'by': 'example-agent', 'by_identity': agent, 'at': stamp}],
                        withdrawal={'reason': 'Superseded', 'by': 'example-agent', 'by_identity': agent,
                                    'at': stamp, 'global_id': 'withdrawal-1', 'origin': origin},
                        resolution={'note': 'Superseded', 'at': stamp, 'global_id': 'resolution-1',
                                    'origin': {**origin, 'remote_id': 'remote-2'}})
        goal['parked'] = {'reason': 'Review', 'at': stamp, 'global_id': 'parking-1',
                          'origin': {**origin, 'remote_id': 'remote-3'}}
        goal['prior_closures'] = [{'at': stamp, 'by': 'example-agent', 'by_identity': agent,
                                   'role': 'orchestrator', 'approved_by': 'Alex', 'approved_by_identity': owner,
                                   'approval': 'Example approval'}]
        timings = dict.fromkeys(('queued_at', 'delivered_at', 'read_at', 'acted_at'), stamp)
        item['delivery_receipts'] = [{'id': 'delivery-1', 'kind': 'answer', 'question_id': 'q-1',
                                      'recipients': [{'kind': 'primary', 'status': 'accepted',
                                                      'agentId': 'example-agent', 'workspaceId': 'example',
                                                      'title': 'Lead', **timings}]}]
        for index, row in enumerate((saved, item, question, goal)):
            row['ext'] = {'v2.example': [index, {'note': 'Preserve this'}], 'x-alpha': None}
        self.validator.validate(saved, 'StoredBoard')
        path.write_text(json.dumps(saved))
        first = self.checked('ShowResult', 'show', 'work')['item']
        self.assertEqual(first['ext'], item['ext'])
        self.assertEqual(first['questions'][0]['ext'], question['ext'])
        self.checked('ItemResult', 'log', 'work', 'Example progress')
        rewritten = json.loads(path.read_text())
        self.validator.validate(rewritten, 'StoredBoard')
        got = rewritten['items']['work']
        self.assertEqual(got['activity'].pop(0)['text'], 'Example progress')
        got['updated_at'] = item['updated_at']
        rewritten['goals']['example']['updated_at'] = goal['updated_at']
        self.assertEqual(rewritten, saved)

        refs = {'deliverable': 'work', 'pr': 1, 'commit': 'abcdef'}
        self.validator.validate({'kind': 'review_request', 'urgency': 'steer', 'reply_to': 'message-1',
                                 'refs': refs, 'idempotency_key': 'once'}, 'MessageEnvelope')
        self.validator.validate({'kind': 'notice'}, 'MessageEnvelope')
        self.validator.validate({'status': 'converted', 'link': refs}, 'RequestDisposition')
        version = {'number': 1, 'content_hash': content_hash, 'size': 0, 'created_by': agent,
                   'created_at': stamp, 'feedback_question_id': 'question-1'}
        self.validator.validate(version, 'PreviewVersion')
        for name, value in (('MessageUrgency', 'urgent'), ('MessageKind', 'unknown'),
                            ('RequestStatus', 'closed'), ('ContentHash', 'sha256:0123')):
            with self.subTest(definition=name), self.assertRaises(InvalidValue):
                self.validator.validate(value, name)
        self.assertEqual(schema['$defs']['MessageUrgency']['default'], 'queue')

    def test_credential_property_names_and_extension_writes(self):
        schema = json.loads((test_board.ROOT / 'schemas' / 'work-board.schema.json').read_text())
        forbidden = re.compile(r'token|secret|password|credential|api[_-]?key', re.I)

        def property_names(node):
            if isinstance(node, dict):
                yield from node.get('properties', {})
                for child in node.values():
                    yield from property_names(child)
            elif isinstance(node, list):
                for child in node:
                    yield from property_names(child)

        self.assertEqual([name for name in property_names(schema) if forbidden.search(name)], [])
        validator = Validator(schema)
        path, saved = self.legacy_fixture()
        item = saved['items']['work']
        for row, ext in ((saved, {'v2.AccessToken': 'placeholder'}),
                         (item, {'v2.example': {'Password': 'placeholder'}}),
                         (item['questions'][0], {'x-alpha': [{'api_key': 'placeholder'}]}),
                         (saved['goals']['example'], {'v2.clientSecret': 'placeholder'}),
                         (saved, {'untagged': 'example'}), (item, ['example'])):
            with self.subTest(ext=ext):
                row['ext'] = ext
                original = json.dumps(saved)
                path.write_text(original)
                with self.assertRaises(InvalidValue):
                    validator.validate(ext, 'Extensions')
                self.assertIn('Board ext', self.rejected('log', 'work', 'Example progress'))
                self.assertEqual(path.read_text(), original)
                del row['ext']

    def test_generated_plugin_artifact_is_current(self):
        subprocess.run([sys.executable, 'tools/generate_board_schema.py', '--check'],
                       cwd=test_board.ROOT, check=True)

    def test_schema_edit_requires_regeneration(self):
        paths = ('tools/generate_board_schema.py', 'schemas/work-board.schema.json',
                 'plugins/work-board/shared/board.generated.ts', 'tools/board_types.py')
        for relative in paths:
            target = self.base / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(test_board.ROOT / relative, target)
        script, schema = (self.base / name for name in paths[:2])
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
