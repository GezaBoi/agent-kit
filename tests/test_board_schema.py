"""Exercise the published Board contract through the public runner."""
import json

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
        check('GoalResult', 'goal', 'create', 'Example objective', '--id', 'example', '--step', 'First step')
        check('ItemResult', 'add', 'Example task', '--deliverable', 'work', '--goal-id', 'example')
        check('ItemResult', 'ask', 'work', 'Approve?', '--choice', 'Yes')
        check('ItemResult', 'waiting', 'work', '--reason', 'Review', '--question', 'q-1')
        check('AllListResult', 'list', '--all', '--queue')
        check('AttentionResult', 'list', '--all', '--attention-counts')
        check('ItemResult', 'answer', 'work', 'q-1', '--text', 'Yes', '--by', 'Example owner')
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
        check('ReminderResult', 'reminders')
        saved = json.loads(self.state_file().read_text())
        self.validator.validate(saved, 'StoredBoard')
        saved['items']['work']['questions'][0]['answer']['by'] = 1
        with self.assertRaises(InvalidValue):
            self.validator.validate(saved, 'StoredBoard')


def load_tests(loader, tests, pattern):
    return loader.suiteClass(BoardSchemaTest(name) for name in vars(BoardSchemaTest) if name.startswith('test_'))
