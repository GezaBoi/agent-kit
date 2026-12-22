"""Approval queue tests through the proposal and board CLIs."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

SOURCE = Path(__file__).resolve().parents[1]
BEGIN = '<!-- agent-kit:begin -->'
END = '<!-- agent-kit:end -->'


class InstructionsProposalsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='instruction-proposals-')
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.root = self.base/'repo'
        self.root.mkdir()
        self.state = self.base/'state'
        self.env = {**os.environ, 'PYTHONPATH': str(SOURCE),
                    'XDG_STATE_HOME': str(self.state), 'AGENT_KIT_CONFIG_HOME': str(self.base/'config'),
                    'PASEO_HOME': str(self.base/'paseo'), 'PASEO_AGENT_ID': '',
                    'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1'}
        self.git('init', '-qb', 'main')
        (self.root/'agent-kit.toml').write_text('[orchestrator]\nowner = "Project Owner"\n')
        (self.root/'AGENTS.md').write_text('Original\n')
        (self.root/'.agent-kit-instructions.toml').write_text('rules_path = "docs/rules"\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'Fixture')
        self.board('add', 'Instruction review', '--deliverable', 'review')

    def command(self, *args, cwd=None, input=None, ok=True):
        result = subprocess.run(args, cwd=cwd or self.root, env=self.env, input=input,
                                text=True, capture_output=True, timeout=15)
        if ok is None:
            return result
        self.assertEqual(result.returncode, 0 if ok else 2, result.stderr)
        return result.stdout if ok else result.stderr

    def git(self, *args):
        return self.command('git', '-c', 'user.name=Fixture', '-c', 'user.email=fixture', *args)

    def board(self, *args):
        return json.loads(self.command(SOURCE/'agent-kit', 'board', *args, '--json'))

    def proposal(self, *args, **kwargs):
        return self.command(sys.executable, '-m', 'tools.instructions_proposals', *args, **kwargs)

    def capture(self, *edits, source='board', ref='q-source', ok=True, cwd=None, reissue=False, **plan):
        data = {'edits': [{'path': path, 'before': before, 'after': after}
                          for path, before, after in edits], **plan}
        result = self.proposal('propose', 'review', '--source', source, '--source-ref', ref, '--plan', '-',
                               *(['--reissue'] if reissue else []), input=json.dumps(data), ok=ok, cwd=cwd)
        return json.loads(result)['id'] if ok else result

    def next(self, **kwargs):
        return self.proposal('proposal-next', '--by', 'orchestrator', **kwargs)

    def reply(self, identifier, choice='Yes', author='Project Owner'):
        return self.board('answer', 'review', identifier, '--text', choice, '--by', author)

    def board_file(self):
        return next((self.state/'agent-kit'/'board').glob('*.json'))

    def change_state(self, change):
        path = self.board_file()
        state = json.loads(path.read_text())
        change(state)
        path.write_text(json.dumps(state))

    @staticmethod
    def journal_application(data, identifier):
        proposal = data['instruction_proposals'][identifier]
        item = data['items'][proposal['payload']['deliverable']]
        question, = (row for row in item['questions'] if row['id'] == identifier)
        # Recovery compares the original stored answer, including attribution.
        proposal.update(status='applying', journal_answer=deepcopy(question['answer']))
        return question

    def test_capture_then_ask_then_apply_exact_edits(self):
        first = self.capture(('AGENTS.md', 'Original\n', 'Updated\n'), source='friction', ref='event-7')
        self.assertEqual(self.board('list')['items'][0]['questions'], [])
        self.assertIn(first, self.proposal('proposal-list'))
        self.assertEqual(json.loads(self.next())['id'], first)
        question, = self.board('list')['items'][0]['questions']
        self.assertEqual(question['choices'], ['Yes', 'No'])
        for fragment in ('friction', 'event-7', 'proposal-show', '-Original', '+Updated'):
            self.assertIn(fragment, question['text'])
        self.assertIn('+Updated', self.proposal('proposal-show', first))
        self.assertIn('owner', self.proposal('proposal-apply', first, ok=False))
        projected = self.reply(first)['question']['answer']
        self.assertIn('by_identity', projected)
        self.assertEqual((self.root/'AGENTS.md').read_text(), 'Original\n')
        self.proposal('proposal-apply', first)
        saved = json.loads(self.board_file().read_text())
        journal = saved['instruction_proposals'][first]['journal_answer']
        stored = saved['items']['review']['questions'][0]['answer']
        self.assertEqual(journal, stored)
        self.assertNotIn('by_identity', journal)
        self.assertNotEqual(journal, projected)
        self.assertEqual((self.root/'AGENTS.md').read_text(), 'Updated\n')
        self.assertEqual(self.git('diff', '--cached', '--name-only'), '')

    def test_instruction_proposals_reconcile_atomically_and_keep_their_approval_gate(self):
        bin_path = self.base/'bin'
        bin_path.mkdir()
        paseo = bin_path/'paseo'
        paseo.write_text('''#!/bin/sh
case "$1" in
  inspect) printf '%s' '{"Id":"review-agent"}' ;;
  send) [ "$4" = --behavior ] && [ "$5" = queue ] && printf '%s' "$3" > "$PROPOSAL_TEST_SEND" ;;
  *) exit 99 ;;
esac
''')
        paseo.chmod(0o700)
        sent = self.base/'sent'
        self.env.update(PATH=str(bin_path)+os.pathsep+self.env['PATH'], PROPOSAL_TEST_SEND=str(sent),
                        PASEO_AGENT_ID='review-agent')
        self.change_state(lambda state: state['items']['review'].update(owner='review-agent'))
        self.board('ask', 'review', 'Choose the active scope?')
        self.board('with-owner', 'review', 'q-1')
        self.board('waiting', 'review', '--reason', 'Current scope decision', '--question', 'q-1')
        first = self.capture(('AGENTS.md', 'Original\n', 'Updated\n'), source='friction', ref='event-7')
        self.proposal('proposal-next', '--by', 'review-agent')
        item = self.board('show', 'review')['item']
        question = next(row for row in item['questions'] if row['id'] == first)
        self.assertEqual(question['agent_check']['state'], 'checking')
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and (not sent.exists() or not sent.stat().st_size):
            time.sleep(.025)
        self.assertIn('owner can decide the instruction proposal', sent.read_text())
        for action in (('ask', 'review', 'Replace it?', '--supersedes', first),
                       ('resolve', 'review', first, '--note', 'Replaced')):
            self.assertIn('requires a decision through its workflow',
                          self.command(SOURCE/'agent-kit', 'board', *action, ok=False))
        self.board('confirm', 'review', first)
        self.reply(first)
        self.proposal('proposal-apply', first)
        self.assertEqual((self.root/'AGENTS.md').read_text(), 'Updated\n')

    def test_other_text_matching_yes_does_not_approve_an_instruction_proposal(self):
        first = self.capture(('AGENTS.md', 'Original\n', 'Updated\n'))
        self.next()
        self.board('answer', 'review', first, '--other', 'Yes', '--by', 'Project Owner')
        self.assertIn('requires Yes', self.proposal('proposal-apply', first, ok=False))
        self.assertEqual((self.root/'AGENTS.md').read_text(), 'Original\n')
        self.proposal('proposal-discard', first)

    def test_regular_agent_and_unconfigured_display_name_cannot_approve(self):
        identifier = self.capture(('AGENTS.md', 'Original\n', 'Updated\n'))
        self.next()
        self.reply(identifier, author='worker')
        self.assertIn('owner', self.proposal('proposal-apply', identifier, ok=False))
        self.proposal('proposal-discard', identifier)
        (self.root/'agent-kit.toml').write_text('project = "Fixture"\n')
        identifier = self.capture(('AGENTS.md', 'Original\n', 'Second\n'))
        self.next()
        self.reply(identifier, author='Owner')
        self.assertIn('configured', self.proposal('proposal-apply', identifier, ok=False))
        self.proposal('proposal-discard', identifier)
        identifier = self.capture(('AGENTS.md', 'Original\n', 'Explicit\n'))
        self.next()
        self.reply(identifier, author='PROJECT OWNER')
        self.proposal('proposal-apply', identifier)
        self.assertEqual((self.root/'AGENTS.md').read_text(), 'Explicit\n')

    def test_owner_rotation_cannot_promote_an_existing_worker_answer(self):
        identifier = self.capture(('AGENTS.md', 'Original\n', 'Updated\n'))
        self.next()
        self.reply(identifier, author='worker')
        (self.root/'agent-kit.toml').write_text('[orchestrator]\nowner = "worker"\n')
        error = self.proposal('proposal-apply', identifier, ok=False)
        self.assertIn('owner', error)
        self.assertEqual((self.root/'AGENTS.md').read_text(), 'Original\n')

    def test_owner_rotation_requires_reissue_for_an_old_owner_answer(self):
        edits = (('AGENTS.md', 'Original\n', 'Updated\n'),)
        first = self.capture(*edits)
        self.next()
        self.reply(first)
        (self.root/'agent-kit.toml').write_text('[orchestrator]\nowner = "Replacement Owner"\n')
        self.assertIn('owner', self.proposal('proposal-apply', first, ok=False))
        self.proposal('proposal-discard', first)
        second = self.capture(*edits, reissue=True)
        self.next()
        self.reply(second, author='Replacement Owner')
        self.proposal('proposal-apply', second)
        self.assertEqual((self.root/'AGENTS.md').read_text(), 'Updated\n')

    def test_explicit_owner_relay_survives_owner_rotation(self):
        identifier = self.capture(('AGENTS.md', 'Original\n', 'Updated\n'))
        self.next()
        self.reply(identifier, author='PROJECT OWNER')
        (self.root/'agent-kit.toml').write_text('[orchestrator]\nowner = "Replacement Owner"\n')
        self.proposal('proposal-apply', identifier)
        self.assertEqual((self.root/'AGENTS.md').read_text(), 'Updated\n')

    def test_reissue_keeps_digest_and_discards_inherited_answer(self):
        edits = (('AGENTS.md', 'Original\n', 'Updated\n'),)
        first = self.capture(*edits)
        self.assertEqual(self.capture(*edits, reissue=True), first)
        self.next()
        self.reply(first, author='worker')
        self.proposal('proposal-discard', first)
        self.assertEqual(self.capture(*edits), first)
        second = self.capture(*edits, reissue=True)
        self.assertNotEqual(second, first)
        self.assertEqual(self.capture(*edits, reissue=True), second)
        original, replacement = json.loads(self.proposal('proposal-list'))
        self.assertEqual(original['digest'], replacement['digest'])
        self.next()
        old_question, new_question = self.board('list')['items'][0]['questions']
        self.assertEqual(old_question['answer']['text'], 'Yes')
        self.assertIsNone(new_question['answer'])
        self.assertIn('owner', self.proposal('proposal-apply', second, ok=False))

    def test_tampering_with_board_question_invalidates_approval(self):
        identifier = self.capture(('AGENTS.md', 'Original\n', 'Updated\n'))
        self.next()
        self.reply(identifier)
        self.change_state(lambda data: data['items']['review']['questions'][0].update(text='Approve another change?'))
        self.assertIn('reviewed', self.proposal('proposal-apply', identifier, ok=False))
        self.assertEqual((self.root/'AGENTS.md').read_text(), 'Original\n')

    def test_tampering_with_exact_edit_invalidates_approval(self):
        identifier = self.capture(('AGENTS.md', 'Original\n', 'Updated\n'))
        self.next()
        self.reply(identifier)
        path = self.board_file()
        path.write_text(path.read_text().replace('"after": "Updated\\n"', '"after": "Tampered\\n"'))
        self.assertIn('digest', self.proposal('proposal-apply', identifier, ok=False))

    def test_parallel_next_and_answered_pending_apply_hold_the_project_slot(self):
        first = self.capture(('AGENTS.md', 'Original\n', 'First\n'))
        second = self.capture(('docs/rules/second.md', None, 'Second\n'), source='correction', ref='correction-1')
        with ThreadPoolExecutor(max_workers=2) as pool:
            calls = [pool.submit(self.next, ok=None) for _ in range(2)]
        results = [call.result() for call in calls]
        self.assertEqual(sorted(result.returncode for result in results), [0, 2])
        self.assertIn('active', next(result.stderr for result in results if result.returncode))
        self.assertEqual(len(self.board('list')['items'][0]['questions']), 1)
        self.assertEqual(self.board('list')['items'][0]['questions'][0]['id'], first)
        self.reply(first)
        self.assertIn('active', self.next(ok=False))
        self.proposal('proposal-apply', first)
        self.assertEqual(json.loads(self.next())['id'], second)

    def test_declined_proposal_is_retained_and_releases_slot(self):
        first = self.capture(('AGENTS.md', 'Original\n', 'First\n'))
        second = self.capture(('AGENTS.md', 'Original\n', 'Second\n'))
        self.next()
        self.reply(first, 'No')
        self.assertEqual(json.loads(self.next())['id'], second)
        self.assertIn('declined', self.proposal('proposal-list'))
        self.assertIn('declined', self.proposal('proposal-apply', first, ok=False))

    def test_stale_batch_is_atomic_before_writes_and_can_retry(self):
        identifier = self.capture(('AGENTS.md', 'Original\n', 'Updated\n'),
                                  ('docs/rules/checks.md', None, 'Checks\n'))
        self.next()
        self.reply(identifier)
        (self.root/'AGENTS.md').write_text('Changed\n')
        self.assertIn('changed', self.proposal('proposal-apply', identifier, ok=False))
        sheet = self.root/'docs/rules/checks.md'
        self.assertFalse(sheet.exists())
        (self.root/'AGENTS.md').write_text('Original\n')
        self.proposal('proposal-apply', identifier)
        self.assertEqual(sheet.read_text(), 'Checks\n')

    def test_interrupted_apply_can_resume_without_rewriting_completed_files(self):
        identifier = self.capture(('AGENTS.md', 'Original\n', 'Updated\n'),
                                  ('docs/rules/new.md', None, 'Routed\n'))
        self.next()
        self.reply(identifier)
        # Reproduce the durable state after the first atomic write and a process exit.
        self.change_state(lambda data: self.journal_application(data, identifier))
        (self.root/'agent-kit.toml').write_text('[orchestrator]\nowner = "Replacement Owner"\n')
        root_file = self.root/'AGENTS.md'
        root_file.write_text('Updated\n')
        inode = root_file.stat().st_ino
        self.proposal('proposal-apply', identifier)
        self.assertEqual(root_file.stat().st_ino, inode)
        self.assertEqual((self.root/'docs/rules/new.md').read_text(), 'Routed\n')

    def test_recovery_rejects_a_replaced_board_answer(self):
        identifier = self.capture(('AGENTS.md', 'Original\n', 'Updated\n'))
        self.next()
        self.reply(identifier)

        def replace_answer(data):
            question = self.journal_application(data, identifier)
            question['answer']['by'] = 'PROJECT OWNER'

        self.change_state(replace_answer)
        error = self.proposal('proposal-apply', identifier, ok=False)
        self.assertIn('answer changed', error)
        self.assertEqual((self.root/'AGENTS.md').read_text(), 'Original\n')

    def test_scope_is_checkout_and_branch_and_allows_unrelated_commits(self):
        identifier = self.capture(('AGENTS.md', 'Original\n', 'Updated\n'))
        linked = self.base/'linked tree'
        self.git('worktree', 'add', '-qb', 'other', str(linked))
        self.next()
        self.reply(identifier)
        self.assertIn('checkout', self.proposal('proposal-apply', identifier, cwd=linked, ok=False))
        self.git('checkout', '-qb', 'wrong-branch')
        self.assertIn('branch', self.proposal('proposal-apply', identifier, ok=False))
        self.git('checkout', '-q', 'main')
        self.git('commit', '--allow-empty', '-qm', 'Unrelated')
        self.proposal('proposal-apply', identifier)

    def test_project_slot_and_listing_span_linked_worktrees(self):
        first = self.capture(('AGENTS.md', 'Original\n', 'Main update\n'))
        linked = self.base/'linked tree'
        self.git('worktree', 'add', '-qb', 'other', str(linked))
        second = self.capture(('AGENTS.md', 'Original\n', 'Linked update\n'), cwd=linked)
        rows = json.loads(self.proposal('proposal-list'))
        self.assertEqual([row['id'] for row in rows], [first, second])
        self.assertEqual(rows[1]['scope']['worktree'], str(linked))
        self.assertEqual(rows[1]['scope']['branch'], 'refs/heads/other')
        self.next()
        self.assertIn('active', self.next(cwd=linked, ok=False))
        self.reply(first, 'No')
        self.assertEqual(json.loads(self.next(cwd=linked))['id'], second)

    def test_abandoned_checkout_can_release_an_answered_slot(self):
        linked = self.base/'linked tree'
        self.git('worktree', 'add', '-qb', 'other', str(linked))
        first = self.capture(('AGENTS.md', 'Original\n', 'Linked update\n'), cwd=linked)
        second = self.capture(('AGENTS.md', 'Original\n', 'Main update\n'))
        self.next(cwd=linked)
        self.reply(first)
        discard = ('proposal-discard', first, '--abandoned', '--reason', 'Checkout removed', '--by', 'lead')
        self.assertIn('exists', self.proposal(*discard, ok=False))
        self.git('worktree', 'remove', str(linked))
        self.assertIn('active', self.next(ok=False))
        self.proposal(*discard)
        self.assertEqual(json.loads(self.next())['id'], second)
        old_question = self.board('list')['items'][0]['questions'][0]
        self.assertIn('Checkout removed', old_question['resolution']['note'])
        self.assertEqual((self.root/'AGENTS.md').read_text(), 'Original\n')

    def test_abandoned_checkout_can_be_replaced_at_the_same_path(self):
        linked = self.base/'linked tree'
        self.git('worktree', 'add', '-qb', 'other', str(linked))
        first = self.capture(('AGENTS.md', 'Original\n', 'Linked update\n'), cwd=linked)
        second = self.capture(('AGENTS.md', 'Original\n', 'Main update\n'))
        self.next(cwd=linked)
        self.reply(first)
        discard = ('proposal-discard', first, '--abandoned', '--reason', 'Checkout replaced', '--by', 'lead')
        self.command('git', 'checkout', '-qb', 'switched', cwd=linked)
        self.assertIn('exists', self.proposal(*discard, ok=False))
        self.command('git', 'checkout', '-q', 'other', cwd=linked)
        metadata = self.command('git', 'rev-parse', '--absolute-git-dir', cwd=linked).strip()
        # Pin the removed inode so this fixture also works without birthtime support.
        fd = os.open(metadata, os.O_RDONLY | os.O_DIRECTORY)
        try:
            self.git('worktree', 'remove', str(linked))
            self.git('worktree', 'add', '-q', str(linked), 'other')
        finally:
            os.close(fd)
        self.assertIn('checkout', self.proposal('proposal-apply', first, cwd=linked, ok=False))
        self.assertIn('active', self.next(ok=False))
        self.proposal(*discard)
        self.assertEqual(json.loads(self.next())['id'], second)
        self.assertEqual((linked/'AGENTS.md').read_text(), 'Original\n')

    def test_abandoned_discard_preserves_applying_journal(self):
        linked = self.base/'linked tree'
        self.git('worktree', 'add', '-qb', 'other', str(linked))
        queued = self.capture(('AGENTS.md', 'Original\n', 'Linked update\n'), cwd=linked)
        self.next(cwd=linked)
        self.reply(queued)
        self.change_state(lambda data: self.journal_application(data, queued))
        self.git('worktree', 'remove', str(linked))
        error = self.proposal('proposal-discard', queued, '--abandoned',
                              '--reason', 'Checkout removed', '--by', 'lead', ok=False)
        self.assertIn('application journal', error)
        self.assertIn('applying', self.proposal('proposal-list'))

    def test_diff_and_application_preserve_crlf_and_missing_final_newline(self):
        (self.root/'AGENTS.md').write_bytes(b'Original\r\nLast')
        identifier = self.capture(('AGENTS.md', 'Original\r\nLast', 'Revised\r\nEnding'))
        diff = self.proposal('proposal-show', identifier)
        self.assertEqual(diff.count('\\ No newline at end of file'), 2)
        self.next()
        self.reply(identifier)
        self.proposal('proposal-apply', identifier)
        self.assertEqual((self.root/'AGENTS.md').read_bytes(), b'Revised\r\nEnding')

    def test_register_route_and_checker_are_reviewed_as_one_batch(self):
        register = json.dumps([{'id': 'decision-1', 'rationale': 'Scope', 'measurement': 'Bytes'}])
        register_edit = ('docs/decisions/instructions.json', None, register)
        self.assertIn('one-line link', self.capture(register_edit, ok=False))
        checker = 'scripts/check-instructions.py'
        identifier = self.capture(
            register_edit,
            ('AGENTS.md', 'Original\n', 'See [decision-1](docs/decisions/instructions.json).\n'),
            ('docs/rules/testing.md', None, 'Read before testing.\n'),
            (checker, None, 'raise SystemExit(25)\n'),
            checker=checker)
        self.next()
        self.reply(identifier)
        self.proposal('proposal-apply', identifier)
        self.assertEqual((self.root/checker).read_text(), 'raise SystemExit(25)\n')

    def test_rejects_symlink_traversal_and_kit_owned_targets(self):

        outside = self.base/'outside'
        outside.mkdir()
        (self.root/'docs').symlink_to(outside, target_is_directory=True)
        for path in ('../AGENTS.md', '.git/config', '.agent-kit-guide.md',
                     'docs/rules/check.md', 'CLAUDE.local.md',
                     '.claude/skills/agent-kit-lead/SKILL.md'):
            with self.subTest(path=path):
                self.capture((path, None, 'Change\n'), ok=False)
        self.assertEqual(list(outside.iterdir()), [])

    def test_changed_parent_symlink_blocks_application(self):
        identifier = self.capture(('docs/rules/check.md', None, 'Change\n'))
        self.next()
        self.reply(identifier)
        outside = self.base/'outside'
        outside.mkdir()
        (self.root/'docs').symlink_to(outside, target_is_directory=True)
        self.proposal('proposal-apply', identifier, ok=False)
        self.assertEqual(list(outside.iterdir()), [])

    def test_protects_managed_blocks_and_config(self):
        content = f'Original\n\n{BEGIN}\nManaged\n{END}\n'
        (self.root/'AGENTS.md').write_text(content)
        self.assertIn('managed', self.capture(('AGENTS.md', content, content.replace('Managed', 'Modified')), ok=False))
        self.capture(('.agent-kit-instructions.toml', None, 'root_budget_bytes = 9000\n'), ok=False)
        self.capture(('AGENTS.md', content, content.replace('Original', 'Reviewed')))

    def test_archive_uses_configured_path_source_and_stable_id(self):
        config = self.root/'.agent-kit-instructions.toml'
        config.write_text('archive_path = "docs/history"\n')
        identifier = self.capture(('AGENTS.md', 'Original\n', 'Replacement\n'), source='correction',
                                  ref='review-note', archive=[{'path': 'AGENTS.md', 'text': 'Original\n'}])
        self.assertIn('docs/history/', self.proposal('proposal-show', identifier))
        self.next()
        self.reply(identifier)
        self.proposal('proposal-apply', identifier)
        archive, = list((self.root/'docs/history').glob('*.md'))
        self.assertRegex(archive.name, r'^\d{4}-\d{2}-\d{2}-[a-f0-9]{12}\.md$')
        for fragment in ('Original\n', 'review-note', 'correction', archive.stem[11:]):
            self.assertIn(fragment, archive.read_text())

    def test_regular_proposals_require_opt_in(self):
        (self.root/'.agent-kit-instructions.toml').unlink()
        error = self.capture(('AGENTS.md', 'Original\n', 'Updated\n'), ok=False)
        self.assertIn('opt in', error)

    def test_migration_can_create_config_and_canonical_adapter(self):
        (self.root/'.agent-kit-instructions.toml').unlink()
        identifier = self.capture(('.agent-kit-instructions.toml', None, 'rules_path = "handbook"\n'),
                                  ('CLAUDE.md', None, f'{BEGIN}\n@AGENTS.md\n{END}\n'),
                                  ('handbook/start.md', None, 'Start here\n'), source='migration')
        self.next()
        question, = self.board('list')['items'][0]['questions']
        self.assertIn('\n+@AGENTS.md\n', question['text'])
        self.reply(identifier)
        self.proposal('proposal-apply', identifier)
        self.assertTrue((self.root/'handbook/start.md').is_file())

    def test_migration_relocation_moves_tracked_sheets_only_after_owner_yes(self):
        (self.root/'AGENTS.md').write_text('## Task guides\n\n| Task | Guide |\n| --- | --- |\n'
                                         '| Build | [Build](docs/topics/nested/build.md) |\n')
        (self.root/'CLAUDE.md').write_text('@AGENTS.md\n\n## Setup\n\nRead the hook settings.\n')
        sheet = self.root/'docs/topics/nested/build.md'
        sheet.parent.mkdir(parents=True)
        sheet.write_text('# Build\n')
        config = self.root/'.agent-kit-instructions.toml'
        config.write_text('rules_path = "docs/rules"\n\n[legacy_ceiling_bytes]\n"docs/topics/nested/build.md" = 15000\n')
        (self.root/'README.md').write_text('[Build](docs/topics/nested/build.md#build) and [Setup](CLAUDE.md#setup).\n'
                                          '[Topics](docs/topics/) and [Nested](docs/topics/nested/).\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'Topic guides')
        plan = json.loads(self.command(SOURCE/'agent-kit', 'instructions', 'plan', '--json', '--submit',
                                       '--deliverable', 'review', '--rename', 'nested/build.md=compile.md',
                                       '--migrate-claude'))
        self.assertIn('proposal', plan, plan['notes'])
        identifier = plan['proposal']['id']
        self.assertTrue(sheet.is_file())
        self.assertEqual(self.git('diff', '--cached', '--name-only'), '')
        self.next()
        self.assertIn('docs/topics/nested/build.md', self.proposal('proposal-show', identifier))
        self.proposal('proposal-apply', identifier, ok=False)
        self.assertTrue(sheet.is_file())
        self.reply(identifier)
        self.proposal('proposal-apply', identifier)
        self.assertFalse((self.root/'docs/topics').exists())
        self.assertEqual((self.root/'docs/rules/nested/compile.md').read_text(), '# Build\n')
        self.assertIn('docs/rules/nested/compile.md#build', (self.root/'README.md').read_text())
        self.assertIn('[Setup](AGENTS.md#setup)', (self.root/'README.md').read_text())
        self.assertIn('[Topics](docs/rules/) and [Nested](docs/rules/nested/)', (self.root/'README.md').read_text())
        self.assertIn('"docs/rules/nested/compile.md" = 15000', config.read_text())
        self.assertEqual(self.git('diff', '--cached', '--name-only'), '')
        self.proposal('proposal-apply', identifier)

    def test_interrupted_relocation_resumes_from_the_original_destination_text(self):
        (self.root/'AGENTS.md').write_text('## Task guides\n\n| Task | Guide |\n| --- | --- |\n'
                                         '| Build | [Build](docs/topics/build.md) |\n')
        sheet = self.root/'docs/topics/build.md'
        sheet.parent.mkdir(parents=True)
        sheet.write_text('# Build\n\n[Setup](../setup.md#setup).\n')
        (self.root/'docs/setup.md').write_text('# Setup\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'Topic guides')
        plan = json.loads(self.command(SOURCE/'agent-kit', 'instructions', 'plan', '--json', '--submit',
                                       '--deliverable', 'review', '--rename', 'build.md=advanced/build.md'))
        identifier = plan['proposal']['id']
        self.next()
        self.reply(identifier)
        self.change_state(lambda data: self.journal_application(data, identifier))
        target = self.root/'docs/rules/advanced/build.md'
        target.parent.mkdir(parents=True)
        os.link(sheet, target)
        self.proposal('proposal-apply', identifier)
        self.assertFalse(sheet.exists())
        self.assertEqual(target.read_text(), '# Build\n\n[Setup](../../setup.md#setup).\n')
        self.assertEqual(self.git('diff', '--cached', '--name-only'), '')

    def test_historical_relay_cannot_apply_or_resume_a_tracked_file_removal(self):
        self.assert_historical_relay_cannot_remove_tracked_file(journaled=False)

    def test_historical_relay_cannot_resume_a_tracked_file_removal(self):
        self.assert_historical_relay_cannot_remove_tracked_file(journaled=True)

    def assert_historical_relay_cannot_remove_tracked_file(self, *, journaled):
        identifier = self.approved_relocation()
        source = self.root/'docs/topics/build.md'
        target = self.root/'docs/rules/build.md'
        index = self.git('ls-files', '--stage')
        local = self.board_file().read_bytes()

        def historical_answer(data):
            question, = data['items']['review']['questions']
            question['answer'].update(
                answered_by={'kind': 'person', 'id': 'fixture-owner'},
                recorded_by={'kind': 'agent', 'id': 'fixture-relay'},
                source={'channel': 'work-board-server', 'message_ref': 'a' * 64},
            )
            if journaled:
                self.journal_application(data, identifier)

        self.change_state(historical_answer)
        before = self.board_file().read_bytes()
        error = self.proposal('proposal-apply', identifier, ok=False)
        self.assertIn('owner answer' if journaled else 'configured owner', error)
        self.assertEqual(self.board_file().read_bytes(), before)
        self.assertEqual(source.read_text(), '# Build\n')
        self.assertFalse(target.exists())
        self.assertEqual(self.git('ls-files', '--stage'), index)

        self.board_file().write_bytes(local)
        self.proposal('proposal-apply', identifier)
        self.assertFalse(source.exists())
        self.assertEqual(target.read_text(), '# Build\n')

    def test_relocation_preserves_index_changes_made_after_approval(self):
        source = self.root/'docs/topics/build.md'
        source.parent.mkdir(parents=True)
        source.write_text('# Build\n')
        (self.root/'AGENTS.md').write_text('## Task guides\n\n| Task | Guide |\n| --- | --- |\n'
                                         '| Build | [Build](docs/topics/build.md) |\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'Topic guides')
        plan = json.loads(self.command(SOURCE/'agent-kit', 'instructions', 'plan', '--json', '--submit',
                                       '--deliverable', 'review'))
        identifier = plan['proposal']['id']
        self.next()
        self.reply(identifier)
        staged = self.command('git', 'hash-object', '-w', '--stdin', input='# Newer staged revision\n').strip()
        self.git('update-index', '--add', '--cacheinfo', f'100644,{staged},docs/rules/build.md')
        before = self.git('ls-files', '--stage')
        self.proposal('proposal-apply', identifier)
        self.assertEqual(self.git('ls-files', '--stage'), before)
        self.assertEqual(self.git('show', ':docs/rules/build.md'), '# Newer staged revision\n')
        self.assertEqual((self.root/'docs/rules/build.md').read_text(), '# Build\n')

    def approved_relocation(self, *, journaled=False):
        source = self.root/'docs/topics/build.md'
        source.parent.mkdir(parents=True)
        source.write_text('# Build\n')
        (self.root/'AGENTS.md').write_text('## Task guides\n\n| Task | Guide |\n| --- | --- |\n'
                                         '| Build | [Build](docs/topics/build.md) |\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'Topic guides')
        plan = json.loads(self.command(SOURCE/'agent-kit', 'instructions', 'plan', '--json', '--submit',
                                       '--deliverable', 'review'))
        identifier = plan['proposal']['id']
        self.next()
        self.reply(identifier)
        if journaled:
            self.change_state(lambda data: self.journal_application(data, identifier))
        return identifier

    def assert_relocation_invalidated_without_writes(self, identifier, message):
        def working_files():
            return {path.relative_to(self.root): path.read_bytes() for path in self.root.rglob('*')
                    if path.is_file() and ('.git' not in path.relative_to(self.root).parts
                                           or path == self.root/'.git/index')}

        before = working_files()
        error = self.proposal('proposal-apply', identifier, ok=False)
        self.assertRegex(error, message)
        self.assertIn('new preview', error)
        self.assertEqual(working_files(), before)
        self.assertFalse((self.root/'docs/rules').exists())
        self.assertEqual(json.loads(self.board_file().read_text())['instruction_proposals'][identifier]['status'],
                         'invalidated')

    def test_relocation_rechecks_ignored_destinations_after_approval(self):
        identifier = self.approved_relocation()
        (self.root/'.gitignore').write_text('/docs/rules/\n')
        self.assert_relocation_invalidated_without_writes(identifier, r'ignored.*docs/rules/build\.md')

    def test_relocation_rejects_inbound_paths_added_after_approval(self):
        identifier = self.approved_relocation()
        (self.root/'README.md').write_text('[Build](docs/topics/build.md)\n')
        self.git('add', 'README.md')
        self.assert_relocation_invalidated_without_writes(identifier, r'README\.md:1')

    def test_relocation_revalidates_inbound_paths_before_the_first_journaled_write(self):
        identifier = self.approved_relocation(journaled=True)
        (self.root/'README.md').write_text('[Open [build guide]](docs/topics/build.md)\n')
        self.assert_relocation_invalidated_without_writes(identifier, r'README\.md:1')


if __name__ == '__main__':
    unittest.main()
