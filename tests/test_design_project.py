import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import tomllib
from test_isolation import IsolatedTestCase

from generate import validate_overlay
from tools.machine import impeccable_policy

ROOT = Path(__file__).resolve().parents[1]
ITEM, QUESTION = 'design-enrollment', 'q-design'
PROMPT = 'Enable Impeccable design review for this project?'
OWNER = 'Project decision maker'


class DesignProjectTests(IsolatedTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.repo = self.base/'repo'
        self.repo.mkdir()
        self.git('init', '-qb', 'main')
        self.git('config', 'user.name', 'Test Author')
        self.git('config', 'user.email', 'test@example.invalid')
        self.git('commit', '-qm', 'Initialize', '--allow-empty')
        self.config = self.base/'config'
        self.config.mkdir()
        self.env = {**os.environ, 'AGENT_KIT_CONFIG_HOME': str(self.config),
                    'XDG_STATE_HOME': str(self.base/'state'), 'AGENT_KIT_PYTHON': sys.executable}
        self.env.pop('PASEO_AGENT_ID', None)
        self.env.pop('PASEO_HOST', None)

    def git(self, *args, cwd=None):
        return subprocess.check_output(['git', *args], cwd=cwd or self.repo, text=True).strip()

    def cli(self, *args, cwd=None, ok=True, payload=None):
        result = subprocess.run([ROOT/'agent-kit', *args], cwd=cwd or self.repo, env=self.env,
                                capture_output=True, text=True, input=payload)
        self.assertEqual(result.returncode == 0, ok, result.stderr)
        return result

    def enroll(self, mode, extra=''):
        common = self.repo/'.git'
        (self.config/'repos.toml').write_text(f'[repos."{common}"]\nmode = "{mode}"\nrepo = "{self.repo}"\n')
        overlay = self.repo/'agent-kit.toml'
        if mode == 'private':
            key = hashlib.sha256(os.fsencode(common)).hexdigest()[:24]
            overlay = self.config/'overlays'/f'{key}.toml'
            overlay.parent.mkdir()
        overlay.write_text(f'{extra}\n# Preserve this comment\n[orchestrator]\n'
                           f'owner = "{OWNER}"\naudience = "non-technical"\n')
        return overlay

    def ask(self, *, route=True):
        self.cli('board', 'add', 'Project design enrollment', '--deliverable', ITEM)
        self.cli('board', 'ask', ITEM, PROMPT, '--id', QUESTION, '--by', 'orchestrator',
                 '--choice', 'Yes', '--choice', 'No')
        if route:
            self.cli('board', 'with-owner', ITEM, QUESTION)

    def answer(self, text, by=OWNER, *, ok=True, recipient='orchestrator', other=False):
        item = json.loads(self.cli('board', 'show', ITEM, '--json').stdout)['item']
        payload = {'text': text, 'by': by,
                   'delivery_plan': [{'kind': 'primary', 'agentId': recipient, 'workspaceId': 'workspace',
                                      'title': 'Orchestrator', 'message': 'Design enrollment answer recorded.'}]}
        if other:
            payload['other'] = True
        return self.cli('board', 'answer', ITEM, QUESTION, '--repository-key', item['repository_key'],
                        '--if-updated-at', item['updated_at'], '--payload-stdin', '--json',
                        ok=ok, payload=json.dumps(payload))

    def context(self, *args, cwd=None):
        return json.loads(self.cli('design', 'context', '--json', *args, cwd=cwd).stdout)

    def linked(self):
        linked = self.base/'linked'
        self.git('worktree', 'add', '-qb', 'review', str(linked))
        return linked

    def test_strict_optional_boolean(self):
        self.assertIsNone(impeccable_policy({}))
        for value in (True, False):
            with self.subTest(value=value):
                overlay = {'orchestrator': {'audience': 'non-technical', 'owner': OWNER},
                           'design': {'impeccable': value}}
                validate_overlay(overlay)
                self.assertIs(impeccable_policy(overlay), value)
        for value in ({'impeccable': 'true'}, {'impeccable': 1}, {'other': True}, [True], True):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, 'design'):
                validate_overlay({'orchestrator': {'audience': 'non-technical', 'owner': OWNER}, 'design': value})

    def test_shared_decline_uses_effective_fallback_and_survives_succession(self):
        overlay = self.enroll('shared', '"design" = {} # preserve inline')
        linked = self.linked()
        self.assertIsNone(self.context(cwd=linked)['impeccable'])
        self.ask()
        self.answer('No')
        self.cli('design', 'decide', cwd=linked)
        saved = overlay.read_text()
        self.assertIn('"design" = { impeccable = false } # preserve inline', saved)
        self.assertIn('# Preserve this comment', saved)
        self.assertIs(self.context(cwd=linked)['impeccable'], False)
        self.cli('design', 'decide')
        self.assertEqual(overlay.read_text(), saved)
        kickoff = self.cli('orchestrator', str(linked), '--predecessor', 'old-agent').stdout
        self.assertIn('The project declined Impeccable', kickoff)
        self.assertNotIn('Check for an existing owner answer', kickoff)

    def test_unrouted_owner_answer_does_not_enable(self):
        overlay = self.enroll('private')
        before = overlay.read_bytes()
        self.ask(route=False)
        self.answer('Yes', ok=False)
        self.cli('design', 'decide', ok=False)
        self.assertEqual(overlay.read_bytes(), before)

    def test_worker_answer_does_not_enable(self):
        overlay = self.enroll('shared')
        before = overlay.read_bytes()
        self.ask()
        self.answer('Yes', by='worker', ok=False)
        self.cli('design', 'decide', ok=False)
        self.assertEqual(overlay.read_bytes(), before)

    def test_private_context_is_shared_across_linked_worktrees_without_staging(self):
        overlay = self.enroll('private', '[design] # retain this heading')
        design = self.repo/'DESIGN.md'
        design.write_text('Incumbent design\n')
        self.git('add', 'DESIGN.md')
        self.git('commit', '-qm', 'Track incumbent design')
        linked = self.linked()
        self.cli('design', 'context', '--prepare', ok=False)
        self.ask()
        self.answer('Yes')
        self.cli('design', 'decide', cwd=linked)
        self.assertIs(tomllib.loads(overlay.read_text())['design']['impeccable'], True)
        draft = Path(self.context('--prepare', cwd=linked)['draft_directory'])
        product = ('# Product\n\n<!-- impeccable:product-schema 1 -->\n\n## Platform\n\n'
                   'adaptive\n\n## Surface Platforms\n\n- `apps/web`: web\n')
        (draft/'PRODUCT.md').write_text(product)
        (draft/'DESIGN.md').write_text('Do not replace design\n')
        (draft/'.impeccable').mkdir()
        (draft/'.impeccable'/'design.json').write_text('{}')
        result = json.loads(self.cli('design', 'context', '--publish', '--json', cwd=linked).stdout)
        [published] = result['published']
        self.assertTrue(Path(published).is_relative_to(self.repo/'.git'))
        self.assertEqual(Path(published).read_text(), product)
        for checkout in (self.repo, linked):
            context = self.context(cwd=checkout)
            self.assertEqual(context['platform'], 'adaptive')
            self.assertEqual(context['surface_platforms'], {'apps/web': 'web'})
            self.assertEqual(context['documents']['PRODUCT.md']['read'], published)
            self.assertEqual(context['documents']['DESIGN.md']['read'], str(checkout/'DESIGN.md'))
            self.assertIsNone(context['impeccable_context_dir'])
            self.assertEqual((checkout/'DESIGN.md').read_text(), 'Incumbent design\n')
            self.assertEqual(self.git('status', '--porcelain', cwd=checkout), '')
        self.assertFalse((self.repo/'agent-kit.toml').exists())
        self.assertTrue((draft/'.impeccable'/'design.json').is_file())
        (linked/'Screen.tsx').write_text('Native source\n')
        report = json.loads(self.cli('design', 'check', '--base', 'main', cwd=linked).stdout)
        self.assertEqual(report['native_paths'], ['Screen.tsx'])
        self.assertEqual(report['paths'], [])

    def test_shared_publish_only_promotes_the_two_new_markdown_files(self):
        self.enroll('shared', '[design]\nimpeccable = true')
        draft = Path(self.context('--prepare')['draft_directory'])
        for name in ('PRODUCT.md', 'DESIGN.md', 'preview.html', 'design.json'):
            (draft/name).write_text('Proposed context\n')
        result = json.loads(self.cli('design', 'context', '--publish', '--json').stdout)
        self.assertEqual([Path(path).name for path in result['published']], ['PRODUCT.md', 'DESIGN.md'])
        self.assertFalse((self.repo/'preview.html').exists())
        self.assertFalse((self.repo/'design.json').exists())
        self.assertEqual((self.repo/'PRODUCT.md').read_text(), 'Proposed context\n\n## Platform\n\nweb\n')
        self.assertEqual(self.context()['platform'], 'web')
        self.assertEqual(self.git('diff', '--cached', '--name-only'), '')
        (draft/'DESIGN.md').write_text('Different design\n')
        self.cli('design', 'context', '--publish')
        self.assertEqual((self.repo/'DESIGN.md').read_text(), 'Proposed context\n')

    def test_platform_comes_from_incumbent_product_document(self):
        self.enroll('shared', '[design]\nimpeccable = true')
        (self.repo/'docs').mkdir()
        product = self.repo/'docs'/'Product.md'
        product.write_text('# Product\n\nLegacy context\n')
        self.assertEqual(self.context()['platform'], 'web')
        for platform in ('ios', 'android'):
            with self.subTest(platform=platform):
                product.write_text(f'# Product\n\n## Platform\n\n{platform}\n')
                self.assertEqual(self.context()['platform'], platform)
        draft = Path(self.context('--prepare')['draft_directory'])
        (draft/'PRODUCT.md').write_text('## Platform\n\nweb\n')
        self.cli('design', 'context', '--publish')
        self.assertEqual(self.context()['platform'], 'android')
        self.assertFalse((self.repo/'PRODUCT.md').exists())

    def test_invalid_platform_draft_is_rejected(self):
        self.enroll('shared', '[design]\nimpeccable = true')
        draft = Path(self.context('--prepare')['draft_directory'])
        for content in ('## Platform\n\nweb, ios\n',
                        '## Platform\n\nweb\n\n## Surface Platforms\n\n- `../mobile`: ios\n'):
            with self.subTest(content=content):
                (draft/'PRODUCT.md').write_text(content)
                self.cli('design', 'context', '--publish', ok=False)
                self.assertFalse((self.repo/'PRODUCT.md').exists())

    def test_surface_overrides_reject_globs_on_publish_and_context(self):
        self.enroll('shared', '[design]\nimpeccable = true')
        draft = Path(self.context('--prepare')['draft_directory'])/'PRODUCT.md'
        product = self.repo/'PRODUCT.md'
        for path in ('apps/**/web', 'apps/site?/web', 'apps/[ab]/web', 'apps/{one,two}/web'):
            with self.subTest(path=path):
                content = f'## Platform\n\nadaptive\n\n## Surface Platforms\n\n- `{path}`: web\n'
                draft.write_text(content)
                result = self.cli('design', 'context', '--publish', ok=False)
                self.assertIn('literal repository-relative paths', result.stderr)
                self.assertFalse(product.exists())
                product.write_text(content)
                result = self.cli('design', 'context', '--json', ok=False)
                self.assertIn('literal repository-relative paths', result.stderr)
                product.unlink()

    def test_platform_headings_inside_fences_are_ignored(self):
        self.enroll('shared', '[design]\nimpeccable = true')
        product = self.repo/'PRODUCT.md'
        draft = Path(self.context('--prepare')['draft_directory'])/'PRODUCT.md'
        example = ('# Product\n\n````markdown\n## Platform\n\nandroid\n```\n'
                   '## Surface Platforms\n\n- `example/site`: web\n````\n\n'
                   '~~~markdown\n## Platform\n\nadaptive\n~~~\n')
        draft.write_text(example)
        self.cli('design', 'context', '--publish')
        self.assertEqual(product.read_text(), example+'\n## Platform\n\nweb\n')
        self.assertEqual(self.context()['platform'], 'web')
        product.write_text(example+'\n## Platform\n\nios\n\n## Surface Platforms\n\n- `apps/site`: web\n')
        context = self.context()
        self.assertEqual(context['platform'], 'ios')
        self.assertEqual(context['surface_platforms'], {'apps/site': 'web'})

    def test_entirely_private_context_exposes_upstream_fallback(self):
        self.enroll('private', '[design]\nimpeccable = true')
        initial = self.context('--prepare')
        draft = Path(initial['draft_directory'])
        (draft/'PRODUCT.md').write_text('Product context\n')
        (draft/'DESIGN.md').write_text('Design context\n')
        self.cli('design', 'context', '--publish')
        linked = self.context(cwd=self.linked())
        directory = Path(linked['impeccable_context_dir'])
        self.assertEqual(directory, Path(initial['impeccable_context_dir']))
        for name, info in linked['documents'].items():
            self.assertTrue(info['exists'])
            self.assertEqual(Path(info['read']), directory/name)

    def test_reserved_answer_requires_guarded_board_receipt(self):
        overlay = self.enroll('shared')
        before = overlay.read_bytes()
        self.ask()
        result = self.cli('board', 'answer', ITEM, QUESTION, '--text', 'Yes', '--by', OWNER, ok=False)
        self.assertIn('Confirm design enrollment through Work Board', result.stderr)
        self.answer('Yes', recipient='unrelated', ok=False)
        result = self.answer('Yes', other=True, ok=False)
        self.assertIn('requires an exact Yes or No choice', result.stderr)
        pending = json.loads(self.cli('board', 'show', ITEM, '--json').stdout)['item']
        self.assertIsNone(pending['questions'][0]['answer'])
        self.assertEqual(pending['delivery_receipts'], [])
        self.answer('Yes')
        board_file, = (self.base/'state/agent-kit/board').glob('*.json')
        state = json.loads(board_file.read_text())
        item = state['items'][ITEM]
        receipt = item.pop('delivery_receipts')
        board_file.write_text(json.dumps(state))
        self.cli('design', 'decide', ok=False)
        self.assertEqual(overlay.read_bytes(), before)
        item['delivery_receipts'] = [{**receipt[0], 'question_id': 'q-other'}]
        board_file.write_text(json.dumps(state))
        self.cli('design', 'decide', ok=False)
        receipt[0]['recipients'][0]['agentId'] = 'another-agent'
        item['delivery_receipts'] = receipt
        board_file.write_text(json.dumps(state))
        self.cli('design', 'decide', ok=False)
        self.assertEqual(overlay.read_bytes(), before)

    def test_checkout_document_and_ancestor_symlinks_are_preserved(self):
        self.enroll('shared', '[design]\nimpeccable = true')
        outside = self.base/'external'
        outside.mkdir()
        target = outside/'DESIGN.md'
        target.write_text('External document\n')
        link = self.repo/'DESIGN.md'
        link.symlink_to(target)
        self.git('add', 'DESIGN.md')
        self.git('commit', '-qm', 'Track incumbent symlink')
        self.cli('design', 'context', '--publish', ok=False)
        self.assertTrue(link.is_symlink())
        self.assertEqual(target.read_text(), 'External document\n')
        link.unlink()
        docs = self.repo/'docs'
        docs.symlink_to(outside, target_is_directory=True)
        self.cli('design', 'context', '--prepare', ok=False)
        self.assertTrue(docs.is_symlink())
        self.assertEqual(target.read_text(), 'External document\n')

    def test_private_context_symlink_is_preserved(self):
        self.enroll('private', '[design]\nimpeccable = true')
        data = self.context('--prepare')
        target = self.base/'external.md'
        target.write_text('External document\n')
        private_doc = Path(data['documents']['DESIGN.md']['destination'])
        private_doc.symlink_to(target)
        self.cli('design', 'context', '--publish', ok=False)
        self.assertTrue(private_doc.is_symlink())
        self.assertEqual(target.read_text(), 'External document\n')
