import unittest, json, os, shutil, sys
from test_kit import KitTests as _Fixture, run, ROOT, generate
from tools import machine

from test_isolation import IsolatedTestCase


class PrSizeTests(IsolatedTestCase):
    setUp = _Fixture.setUp
    def test_validation(self):
        self.assertEqual(machine.pr_size({})['target'],400)
        self.assertEqual(machine.pr_size({'pr_size':{}})['split_above'],1000)
        for value in (False, [], {'unknown':1}, {'target':True}, {'target':-1}, {'target':1001}, {'exclude':['../x']}, {'base':''}, {'exempt_branches':[1]}):
            with self.subTest(value=value), self.assertRaises(ValueError): machine.pr_size({'pr_size':value})
    def size(self,*args,ok=True):
        return run(sys.executable,ROOT/'sync.py','pr-size',*args,cwd=self.repo,env=self.env,ok=ok)
    def commit(self):
        run('git','add','.',cwd=self.repo)
        run('git','-c','user.name=Test','-c','user.email=test@example.test','commit','-m','Changes',cwd=self.repo)
    def test_counting(self):
        (self.repo/'agent-kit.toml').write_text('[pr_size]\ntarget=2\nsplit_above=3\nexclude=["locale/**"]\n')
        for name,content in {'code.py':'a\nb\nc\nd\n','pnpm-lock.yaml':'lock\n','locale/en':'translation\n','.gitattributes':'generated linguist-generated\n','generated':'generated\n','image.bin':'\x00binary'}.items():
            p=self.repo/name; p.parent.mkdir(exist_ok=True); p.write_text(content)
        self.commit()
        result=json.loads(self.size('--json').stdout)
        self.assertEqual(result['excluded_lines'],{'default':1,'overlay':1,'generated':1})
        self.assertEqual(result['binary_files'],1)
        self.assertEqual(result['counted_lines'],9)
        self.assertEqual(result['counted_files'],3)
        self.assertEqual(result['excluded_files'],3)
        self.assertEqual(result['status'],'split')
        self.assertEqual(result['size_justification'],'unknown')
        self.assertEqual(self.size('--strict',ok=False).returncode,1)
        self.assertEqual(self.size().returncode,0)
    def test_thresholds_and_exempt(self):
        for lines,status in ((2,'ok'),(3,'large'),(4,'split')):
            (self.repo/'agent-kit.toml').unlink(missing_ok=True)
            (self.repo/'x').write_text('x\n'*lines)
            self.commit()
            (self.repo/'agent-kit.toml').write_text('[pr_size]\ntarget=2\nsplit_above=3\n')
            self.assertEqual(json.loads(self.size('--json').stdout)['status'],status)
        (self.repo/'agent-kit.toml').write_text('[pr_size]\nexempt_branches=["main"]\n')
        self.assertEqual(json.loads(self.size('--json','--strict').stdout)['status'],'exempt')
    def test_opt_out_and_errors(self):
        self.assertIn('not opted in',self.size().stdout)
        self.assertEqual(self.size('--base','missing-ref',ok=False).returncode,2)
    def test_rendering_opt_in(self):
        config=self.repo/'agent-kit.toml'; config.write_text((ROOT/'core/templates/agent-kit.toml').read_text())
        before=generate.outputs(self.repo,ROOT,config)
        self.assertNotIn('## PR size',before['AGENTS.md'])
        config.write_text(config.read_text()+'\n[pr_size]\n')
        after=generate.outputs(self.repo,ROOT,config)
        for tool in generate.SKILL_DIRS:
            for role in ('lead', 'implementer', 'reviewer', 'risk-reviewer'):
                with self.subTest(tool=tool, role=role):
                    skill = generate.skill_path(tool, role)
                    self.assertNotIn('## PR size', before[skill])
                    self.assertIn('## PR size', after[skill])
        self.assertNotIn('## PR size',after['AGENTS.md'])

    def test_pr_refs_and_base_priority(self):
        from unittest.mock import patch
        from tools.pr_size import report
        import os, subprocess
        old=os.getcwd(); self.addCleanup(os.chdir,old); os.chdir(self.repo)
        real=subprocess.run
        head = run('git','rev-parse','HEAD',cwd=self.repo).stdout.strip()
        def gh(args,**kwargs):
            if args[0]=='gh':
                return subprocess.CompletedProcess(args,0,json.dumps(
                    {'baseRefName':'main','headRefName':'main','headRefOid':head}),'')
            return real(args,**kwargs)
        with patch('tools.pr_size.subprocess.run',side_effect=gh):
            self.assertEqual(report(pr=1)['base'],'origin/main')
            self.assertEqual(report(base='HEAD',pr=1)['base'],'HEAD')
        head = 'f' * 40
        with patch('tools.pr_size.subprocess.run',side_effect=gh):
            with self.assertRaisesRegex(ValueError,'not local'): report(pr=1)

    def test_pr_body_reports_justification_without_printing_it(self):
        (self.repo/'work.py').write_text('line\n'*4)
        (self.repo/'generated.py').write_text('generated\n'*10)
        (self.repo/'.gitattributes').write_text('generated.py linguist-generated\n')
        run('git','branch','feature',cwd=self.repo)
        run('git','checkout','-b','pr-commit',cwd=self.repo)
        self.commit()
        head = run('git','rev-parse','HEAD',cwd=self.repo).stdout.strip()
        run('git','checkout','feature',cwd=self.repo)
        (self.repo/'.gitattributes').write_text('work.py linguist-generated\n')
        (self.repo/'agent-kit.toml').write_text('[pr_size]\ntarget=2\nsplit_above=3\n')
        bin_dir = self.base/'bin'
        bin_dir.mkdir()
        gh = bin_dir/'gh'
        gh.write_text('#!/bin/sh\n[ "$4" = --json ] && [ "$5" = baseRefName,headRefName,headRefOid,body ] || exit 99\n'
                      'printf "%s" "$TEST_PR_METADATA"\n')
        gh.chmod(0o700)
        self.env['PATH'] = str(bin_dir) + os.pathsep + os.environ['PATH']
        self.assertEqual(json.loads(self.size('--json').stdout)['counted_lines'], 0)
        metadata = {'baseRefName':'main', 'headRefName':'feature', 'headRefOid':head}
        cases = {
            '## Summary\nPrivate reason text': 'missing',
            '## Size\n\n## Testing\nPrivate testing text': 'missing',
            '## Size\n\nTesting\n-------\nPrivate testing text': 'missing',
            '## Size\n\nIntegration\nTesting\n-------\nTests passed.': 'missing',
            '## Size\n\nIntegration\n    Testing\n-------\nTests passed.': 'missing',
            '## Size\n\n    Private indented code example': 'missing',
            '## Size\n<!-- Private template text -->\n- **TBD**': 'missing',
            '~~~markdown\n## Size\nPrivate example text\n~~~': 'missing',
            '## Size\n> Private quoted text\n```\nPrivate sample\n```': 'missing',
            '## Size ##\n- Private reason requires an atomic compatibility change.': 'present',
        }
        for body, expected in cases.items():
            with self.subTest(expected=expected):
                self.env['TEST_PR_METADATA'] = json.dumps(dict(metadata, body=body))
                result = self.size('--pr','12','--json','--strict',ok=False)
                self.assertEqual(result.returncode, 1)
                report = json.loads(result.stdout)
                self.assertEqual((report['status'],report['size_justification']), ('split',expected))
                self.assertEqual(report['counted_lines'], 5)
                self.assertEqual(report['excluded_lines']['generated'], 10)
                self.assertNotIn('Private',result.stdout + result.stderr)
        self.env['TEST_PR_METADATA'] = json.dumps(
            dict(metadata, body='## Size\n<!-- Private template text -->'))
        human = self.size('--pr','12')
        self.assertIn('Missing justification',human.stdout)
        self.assertNotIn('Private',human.stdout + human.stderr)
        (self.repo/'agent-kit.toml').write_text('[pr_size]\nexempt_branches=["feature"]\n')
        exempt = json.loads(self.size('--pr','12','--json','--strict').stdout)
        self.assertEqual((exempt['status'], exempt['size_justification']), ('exempt','not_required'))

        git = bin_dir/'git'
        git.write_text("""#!/bin/sh
case "$1:$2" in
    check-attr:--source=*) printf '%s\n' 'error: unknown option' >&2; exit 129 ;;
esac
exec "$TEST_REAL_GIT" "$@"
""")
        git.chmod(0o700)
        self.env['TEST_REAL_GIT'] = shutil.which('git')
        older_git = json.loads(self.size('--pr','12','--json').stdout)
        self.assertEqual(older_git['counted_lines'], 5)
        self.assertEqual(older_git['excluded_lines']['generated'], 10)

    def test_rename_keeps_existing_counts_and_configured_exclusions(self):
        (self.repo/'old.txt').write_text('same\n'*20)
        self.commit()
        run('git','update-ref','refs/remotes/origin/main','HEAD',cwd=self.repo)
        run('git','mv','old.txt','renamed.txt',cwd=self.repo)
        (self.repo/'pnpm-lock.yaml').write_text('lock\n'*10)
        (self.repo/'translations').mkdir()
        (self.repo/'translations'/'en').write_text('translation\n'*20)
        self.commit()
        (self.repo/'agent-kit.toml').write_text('[pr_size]\ntarget=1\nsplit_above=3\nexclude=["translations/**"]\n')
        result = json.loads(self.size('--base','origin/main','--json').stdout)
        self.assertEqual((result['status'], result['counted_lines']), ('split', 40))
        self.assertEqual(result['excluded_lines'], {'default':10,'overlay':20,'generated':0})

    def test_names_subdirectories_and_default_patterns(self):
        for name in ('nested/__snapshots__/a','test.snap','app.min.js','app.min.css','nested/Cargo.lock','line\nname.py'):
            path=self.repo/name; path.parent.mkdir(parents=True,exist_ok=True); path.write_text('one\n')
        self.commit()
        r=json.loads(self.size('--json').stdout)
        self.assertEqual(r['counted_lines'],1)
        self.assertEqual(r['excluded_lines']['default'],5)
        self.assertEqual(r['top_files'][0]['path'],'line\nname.py')

    def test_new_config_validation(self):
        good={'exempt_bases':['main','project/*'], 'separate':['docs/**','openspec/changes/**']}
        self.assertEqual(machine.pr_size({'pr_size':good})['separate'],good['separate'])
        for value in ({'exempt_bases':True},{'exempt_bases':[1]},{'exempt_bases':['']},
                      {'separate':False},{'separate':['../docs']},{'separate':['/docs']}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                machine.pr_size({'pr_size':value})

    def test_separate_subtotal_and_messages_count(self):
        contents={'docs/guide.md':'a\nb\n', 'openspec/changes/idea.md':'c\n',
                  'messages/chat.py':'d\ne\nf\n', 'docs/ignored.md':'excluded\n',
                  'docs/binary':'\x00binary'}
        for name,text in contents.items():
            path=self.repo/name; path.parent.mkdir(parents=True,exist_ok=True); path.write_text(text)
        self.commit()
        (self.repo/'agent-kit.toml').write_text('[pr_size]\nseparate=["docs/**","docs/*.md","openspec/changes/**"]\nexclude=["docs/ignored.md"]\n')
        r=json.loads(self.size('--json').stdout)
        self.assertEqual(r['counted_lines'],6)
        self.assertEqual(r['separate'],{'patterns':['docs/**','docs/*.md','openspec/changes/**'],'lines':3,'files':2})
        self.assertIn('of which separate (docs/** docs/*.md openspec/changes/**): 3 lines in 2 files',self.size().stdout)

    def test_adopter_exemptions(self):
        config=self.repo/'agent-kit.toml'
        config.write_text('[pr_size]\nexempt_branches=["staging","project/*","feature/*-sync-*"]\nexempt_bases=["main"]\n')
        for head,base in (('staging','main'),('project/my-long-slug','staging'),
                          ('feature/my-long-slug-sync-2026-11','project/my-long-slug'),
                          ('feature/ordinary-work','main')):
            run('git','branch','-f',head,'HEAD',cwd=self.repo)
            run('git','update-ref','refs/remotes/origin/'+base,'HEAD',cwd=self.repo)
            run('git','checkout',head,cwd=self.repo)
            self.assertEqual(json.loads(self.size('--base','origin/'+base,'--json','--strict').stdout)['status'],'exempt')
        run('git','checkout','feature/ordinary-work',cwd=self.repo)
        self.assertEqual(json.loads(self.size('--base','origin/staging','--json').stdout)['status'],'ok')
        # Default origin/HEAD must normalize to main as well.
        self.assertEqual(json.loads(self.size('--json').stdout)['status'],'exempt')

    def test_pr_exemption_uses_metadata_even_with_base_override(self):
        from unittest.mock import patch
        from tools.pr_size import report
        import os, subprocess
        old=os.getcwd(); self.addCleanup(os.chdir,old); os.chdir(self.repo)
        (self.repo/'agent-kit.toml').write_text('[pr_size]\nexempt_bases=["main"]\n')
        run('git','branch','pr-head',cwd=self.repo)
        head = run('git','rev-parse','pr-head',cwd=self.repo).stdout.strip()
        real=subprocess.run
        def gh(args,**kwargs):
            if args[0]=='gh':
                return subprocess.CompletedProcess(args,0,json.dumps(
                    {'baseRefName':'main','headRefName':'pr-head','headRefOid':head}),'')
            return real(args,**kwargs)
        with patch('tools.pr_size.subprocess.run',side_effect=gh):
            self.assertEqual(report(base='HEAD',pr=1)['status'],'exempt')

    def test_generated_attributes_are_batched(self):
        from unittest.mock import patch
        from tools.pr_size import report
        import os, subprocess
        for name in ('one.py','two.py','generated.py'):
            (self.repo/name).write_text('changed\n')
        (self.repo/'.gitattributes').write_text('generated.py linguist-generated\n')
        self.commit()
        old=os.getcwd(); self.addCleanup(os.chdir,old); os.chdir(self.repo)
        real=subprocess.run
        with patch('tools.pr_size.subprocess.run',side_effect=real) as calls:
            r=report(base='origin/main')
        attrs=[call for call in calls.call_args_list if call.args[0][:2]==['git','check-attr']]
        self.assertEqual(len(attrs),1)
        self.assertIn('--stdin',attrs[0].args[0])
        self.assertIn(b'generated.py\0',attrs[0].kwargs['input'])
        self.assertEqual(r['excluded_lines']['generated'],1)

del _Fixture
