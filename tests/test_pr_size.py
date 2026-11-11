import unittest, json, sys
from test_kit import KitTests as _Fixture, run, ROOT, generate
from tools import machine

class PrSizeTests(unittest.TestCase):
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
        for role in ('lead','implementer','reviewer'):
            self.assertIn('## PR size',after[f'.claude/skills/agent-kit-{role}/SKILL.md'])
        self.assertIn('## PR size',after['AGENTS.md'])

    def test_pr_refs_and_base_priority(self):
        from unittest.mock import patch
        from tools.pr_size import report
        import os, subprocess
        old=os.getcwd(); self.addCleanup(os.chdir,old); os.chdir(self.repo)
        real=subprocess.run
        def gh(args,**kwargs):
            if args[0]=='gh':
                return subprocess.CompletedProcess(args,0,json.dumps({'baseRefName':'main','headRefName':'main'}),'')
            return real(args,**kwargs)
        with patch('tools.pr_size.subprocess.run',side_effect=gh):
            self.assertEqual(report(pr=1)['base'],'origin/main')
            self.assertEqual(report(base='HEAD',pr=1)['base'],'HEAD')
        run('git','branch','-m','feature',cwd=self.repo)
        run('git','update-ref','-d','refs/remotes/origin/main',cwd=self.repo)
        with patch('tools.pr_size.subprocess.run',side_effect=gh):
            with self.assertRaisesRegex(ValueError,'not local'): report(pr=1)

    def test_names_subdirectories_and_default_patterns(self):
        for name in ('nested/__snapshots__/a','test.snap','app.min.js','app.min.css','nested/Cargo.lock','line\nname.py'):
            path=self.repo/name; path.parent.mkdir(parents=True,exist_ok=True); path.write_text('one\n')
        self.commit()
        r=json.loads(self.size('--json').stdout)
        self.assertEqual(r['counted_lines'],1)
        self.assertEqual(r['excluded_lines']['default'],5)
        self.assertEqual(r['top_files'][0]['path'],'line\nname.py')

del _Fixture
