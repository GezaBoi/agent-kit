"""PR check registration regressions; clock and GitHub are fully stubbed."""
import contextlib
import importlib.machinery
import importlib.util
import io
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import unittest

from test_isolation import IsolatedTestCase
from unittest.mock import patch

TOOL=Path(__file__).resolve().parents[1]/'tools/pr-watch'
loader=importlib.machinery.SourceFileLoader('pr_watch',str(TOOL))
spec=importlib.util.spec_from_loader(loader.name,loader); watch=importlib.util.module_from_spec(spec); loader.exec_module(watch)
PASS={'name':'CI','bucket':'pass'}; PENDING={'name':'E2E','bucket':'pending'}

class WatchTests(IsolatedTestCase):
    def invoke(self,checks,extra=()):
        clock=[0]; sleeps=[]; calls=[]; responses=iter(checks); latest=[None]
        def fake_json(args):
            calls.append(args)
            self.assertEqual(args[:6],['gh','pr','checks','7','-R','owner/repo'])
            try: latest[0]=next(responses)
            except StopIteration: pass
            if isinstance(latest[0],Exception): raise latest[0]
            return latest[0]
        def sleep(seconds): sleeps.append(seconds); clock[0]+=seconds
        watch_clock=SimpleNamespace(monotonic=lambda:clock[0],sleep=sleep)
        args=['pr-watch','--repo','owner/repo','--pr','7','--notify','agent','--timeout','2m','--review-wait','0s','--dry-run',*extra]
        out=io.StringIO()
        with patch.object(sys,'argv',args), patch.object(watch,'get_head',return_value='exact-head'), patch.object(watch,'json_cmd',side_effect=fake_json), patch.object(watch,'time',watch_clock), contextlib.redirect_stdout(out):
            self.assertEqual(watch.main(),0)
        return out.getvalue()[out.getvalue().index('PR watch:'):],calls,sleeps
    def test_empty_set_is_not_pass(self):
        out,calls,sleeps=self.invoke([[]])
        self.assertIn('Overall: timeout',out); self.assertNotIn('Overall: pass',out)
        self.assertTrue(sleeps)
    def test_empty_grace_reports_no_checks(self):
        out,_,_=self.invoke([[]],['--no-checks-grace','1m'])
        self.assertIn('Overall: no checks',out)
    def test_empty_then_registered_pending_then_pass_waits(self):
        out,calls,sleeps=self.invoke([[],[PENDING],[PASS]])
        self.assertIn('Overall: pass',out); self.assertEqual(len(calls),3)
        self.assertEqual(sleeps,[60,60])
    def test_pending_all_checks_cannot_pass(self):
        out,calls,_=self.invoke([[PASS,PENDING]])
        self.assertIn('Overall: timeout',out)
        self.assertTrue(all('--required' not in call for call in calls))
    def test_required_only_preserves_repo_argument(self):
        out,calls,_=self.invoke([[PASS]],['--required-only'])
        self.assertIn('Overall: pass',out)
        self.assertIn('--required',calls[0])
    def test_no_checks_gh_error_still_waits(self):
        error=subprocess.CalledProcessError(1,['gh'],stderr='no checks reported')
        out,_,sleeps=self.invoke([error,[PASS]])
        self.assertIn('Overall: pass',out); self.assertEqual(sleeps,[60])

if __name__=='__main__': unittest.main()

# Opt-in review policy regressions. GitHub and the verifier are isolated from
# the network; git comparison tests below use complete real commit graphs.
import json
import tempfile
import pr_watch_policy as policy
import machine

OLD='a'*40
HEAD='b'*40
EVIDENCE={'version':1,'eligible':True,'carried_from':OLD,
          'original_review_provenance':{'reviewedHeadSha':OLD,'source':'review'},'reason':None}

class PolicyTests(IsolatedTestCase):
    def verify(self, code=0, output=None):
        proc=SimpleNamespace(returncode=code,stdout=json.dumps(EVIDENCE) if output is None else output)
        with patch.object(policy.subprocess,'run',return_value=proc) as run:
            result=policy.verify(['verifier'], '/repo', 'owner/repo',7,HEAD,OLD)
        self.assertEqual(run.call_args.kwargs['timeout'],120)
        self.assertEqual(run.call_args.kwargs['cwd'],'/repo')
        self.assertEqual(run.call_args.args[0][-2:],['--reviewed-source',OLD])
        return result
    def test_eligible(self): self.assertEqual(self.verify(),(EVIDENCE,None))
    def test_exit_two(self): self.assertIn('exit 2',self.verify(2)[1])
    def test_exit_one(self): self.assertIn('exit 1',self.verify(1)[1])
    def test_malformed(self): self.assertIsNone(self.verify(output='{} junk')[0])
    def test_mismatched_source(self):
        self.assertIsNone(self.verify(output=json.dumps({**EVIDENCE,'carried_from':HEAD}))[0])
    def test_mismatched_provenance(self):
        self.assertIsNone(self.verify(output=json.dumps({**EVIDENCE,'original_review_provenance':{'reviewedHeadSha':HEAD}}))[0])
    def test_timeout(self):
        with patch.object(policy.subprocess,'run',side_effect=subprocess.TimeoutExpired(['verify'],120)):
            self.assertIn('timeout',policy.verify(['verify'],'/repo','owner/repo',7,HEAD,OLD)[1])
    def test_missing_executable(self):
        with patch.object(policy.subprocess,'run',side_effect=FileNotFoundError('missing')):
            self.assertIsNone(policy.verify(['verify'],'/repo','owner/repo',7,HEAD,OLD)[0])
    def test_validation(self):
        for table in ({'codex_request':True},{'codex_request':'always'}, {'unknown':True},
                      {'review_carryover_verifier':[]},{'review_carryover_verifier':['x',2]}):
            with self.subTest(table=table), self.assertRaises(ValueError): machine.pr_watch({'pr_watch':table})
        self.assertEqual(machine.pr_watch({}),{'codex_request':'off'})

class RequestTests(IsolatedTestCase):
    def invoke(self, reviewed=False, changed=True, draft=False, no_post=False, carried=False, rerun=False):
        comments=[]; posts=[]
        def history(repo,pr): return ([("2026",OLD)] if reviewed else [],reviewed,comments)
        def run(argv,**kwargs):
            self.assertEqual(kwargs['timeout'],30)
            if argv[:3]==['gh','pr','view']:
                return SimpleNamespace(stdout=json.dumps({'state':'OPEN','isDraft':draft,'headRefOid':HEAD}))
            self.assertEqual(argv[:3],['gh','api','repos/owner/repo/issues/7/comments'])
            posts.append(argv)
            comments.append({'body':argv[-1][5:]})
            return SimpleNamespace(stdout='{}')
        with tempfile.TemporaryDirectory() as directory, patch.dict('os.environ',{'XDG_STATE_HOME':directory}), \
             patch.object(policy,'history',side_effect=history), patch.object(policy,'own_diff_changed',return_value=changed), \
             patch.object(policy.subprocess,'run',side_effect=run), contextlib.redirect_stderr(io.StringIO()):
            note=policy.request_review('/repo','owner/repo',7,HEAD,no_post,carried)
            if rerun: self.assertIsNone(policy.request_review('/repo','owner/repo',7,HEAD,no_post,carried))
        return note, posts
    def test_first_once(self):
        note,posts=self.invoke(rerun=True)
        self.assertEqual(len(posts),1); self.assertIn('first review',note)
        self.assertIn('@codex review',posts[0][-1]); self.assertIn('pr-watch-codex-request:v1',posts[0][-1])
    def test_mechanical_refresh(self): self.assertEqual(self.invoke(reviewed=True,changed=False),(None,[]))
    def test_own_diff_change(self): self.assertEqual(len(self.invoke(reviewed=True)[1]),1)
    def test_draft(self): self.assertEqual(self.invoke(draft=True),(None,[]))
    def test_no_post(self):
        note,posts=self.invoke(no_post=True); self.assertIn('Would post',note); self.assertEqual(posts,[])
    def test_carried(self): self.assertEqual(self.invoke(reviewed=True,carried=True),(None,[]))

class CarryWatchTests(IsolatedTestCase):
    def invoke(self, findings=(), thread=False, marker=None, config=None):
        opts=watch.parser().parse_args(['--repo','owner/repo','--pr','7','--notify','agent',
                                      '--review-wait','0s','--no-post','--dry-run'])
        overlay={'pr_watch':config} if config is not None else {'pr_watch':{'review_carryover_verifier':['verify']}}
        out=io.StringIO()
        with patch.object(watch.machine,'project_overlay',return_value=overlay), \
             patch.object(policy,'git',return_value='/repo'),patch.object(watch,'get_head',return_value=HEAD), \
             patch.object(watch,'json_cmd',return_value=[PASS]), \
             patch.object(policy,'review_evidence',side_effect=[policy.ReviewEvidence(marker=marker),
                 policy.ReviewEvidence(marker=marker, findings=tuple(findings))]), \
             patch.object(policy,'history',return_value=([('2026',OLD)],True,[])), \
             patch.object(policy,'verify',return_value=(EVIDENCE,None)),patch.object(policy,'unresolved',return_value=thread),patch.object(policy,'api',return_value=[]), \
             contextlib.redirect_stdout(out):
            self.assertEqual(watch.watch(opts,None),0)
        return out.getvalue()[out.getvalue().index('PR watch:'):]
    def test_carried_report_has_original_provenance(self):
        report=self.invoke(); self.assertIn('review carried from '+OLD,report)
        self.assertIn('"reviewedHeadSha": "'+OLD+'"',report)
    def test_p1_blocked(self): self.assertIn('Overall: blocked',self.invoke([('bug','P1')]))
    def test_unresolved_blocked(self): self.assertIn('Overall: blocked',self.invoke(thread=True))
    def test_negative_state_blocked(self):
        self.assertIn('Overall: blocked',self.invoke(marker={'status':'running','has_unresolved_findings':True}))
    def test_opt_out_golden(self):
        self.assertEqual(self.invoke(config={}),f'PR watch: owner/repo#7\nHead: {HEAD}\nOverall: pass\n')

    def test_blocker_refresh_error_keeps_eligible_head_from_being_requested(self):
        opts = watch.parser().parse_args(['--repo', 'owner/repo', '--pr', '7'])
        config = {'codex_request': 'on-demand', 'review_carryover_verifier': ['verify']}
        notes = []
        with patch.object(policy, 'history', return_value=([('2026', OLD)], True, [])), \
                patch.object(policy, 'verify', return_value=(EVIDENCE, None)), \
                patch.object(policy, 'review_evidence', side_effect=ValueError('unavailable')), \
                patch.object(policy, 'request_review', return_value=None) as request:
            _, carried, _ = watch.apply_review_policy(opts, config, '/repo', HEAD, policy.ReviewEvidence(), notes)
        self.assertIsNone(carried)
        self.assertIn('Review carry-over declined: current blockers unavailable', notes)
        request.assert_called_once_with('/repo', 'owner/repo', 7, HEAD, False, True)

class GitComparisonTests(IsolatedTestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)/'work'; self.root.mkdir()
        self.remote = Path(self.directory.name)/'owner/repo'; self.remote.parent.mkdir()
        self.git('init','-b','main'); self.git('config','user.email','test@example.org'); self.git('config','user.name','Test')
        (self.root/'base').write_text('base\n'); self.git('add','.'); self.git('commit','-m','base')
        self.base = self.git('rev-parse','HEAD')
        self.git('checkout','-b','feature'); (self.root/'own').write_text('print("a b")\nif True:\n    print("code")\n')
        self.git('add','.'); self.git('commit','-m','own'); self.old=self.git('rev-parse','HEAD')
        self.git('checkout','main'); (self.root/'base').write_text('refreshed\n')
        self.git('commit','-am','advance base'); self.git('checkout','feature'); self.git('merge','main','--no-edit')
        self.git('clone','--bare',str(self.root),str(self.remote)); self.git('remote','add','origin',str(self.remote))
        # This intentionally stale remote-tracking ref reproduces the refmap
        # side effect. A normal fetch would advance it to the remote main.
        self.git('update-ref','refs/remotes/origin/main',self.base)
        self.fetch_head = self.root/'.git/FETCH_HEAD'
        self.fetch_head.write_bytes(b'leave this fetch record alone\n')
        self.real_run = subprocess.run

    def git(self,*args): return policy.git(self.root,*args)

    def changed(self, original=None, fail_diff=False, hang_fetch=False, through_request=False):
        import os
        head=self.git('rev-parse','HEAD')
        self.git('push',str(self.remote),'HEAD:refs/pull/7/head','main:main')
        self.git('update-ref','refs/remotes/origin/main',self.base)
        before=self.git('show-ref'); before_fetch_head=self.fetch_head.read_bytes()
        namespaces=[]
        def run(argv,**kwargs):
            if argv[0]=='gh':
                self.assertEqual(kwargs['timeout'],30)
                self.assertNotIn('POST',argv,'a timeout must not post a request')
                return SimpleNamespace(stdout=json.dumps({'baseRefName':'main','headRefOid':head,'state':'OPEN','isDraft':False}))
            if argv[:4]==['git','-C',str(self.root),'fetch']:
                self.assertIn('--refmap=',argv); self.assertIn('--no-write-fetch-head',argv)
                self.assertEqual(kwargs['timeout'],0.1 if hang_fetch else 120)
                namespaces.append(argv[-1].split(':',1)[1].rsplit('/',1)[0])
                result=self.real_run(argv,**kwargs) # Create refs even on the failure path.
                if hang_fetch:
                    # A real hanging executable after refs exist, exercising
                    # timeout conversion, finally cleanup and lock release.
                    return self.real_run([sys.executable,'-c','import time; time.sleep(60)'],**kwargs)
                return result
            if argv[:4]==['git','-C',str(self.root),'diff'] and fail_diff:
                raise subprocess.CalledProcessError(1,argv,stderr='injected diff failure')
            return self.real_run(argv,**kwargs)
        try:
            with patch.object(policy.subprocess,'run',side_effect=run), \
                 patch.object(policy,'FETCH_TIMEOUT',0.1 if hang_fetch else 120):
                if through_request:
                    with patch.dict(os.environ,{'XDG_STATE_HOME':str(self.root/'state')}), \
                         patch.object(policy,'history',return_value=([('2026',self.old)],True,[])):
                        return policy.request_review(self.root,'owner/repo',7,head,False)
                return policy.own_diff_changed(self.root,'owner/repo',7,original or self.old,head)
        finally:
            self.assertEqual(self.git('show-ref'),before,'no ref outside the temporary namespace may move')
            self.assertEqual(self.fetch_head.read_bytes(),before_fetch_head)
            self.assertEqual(self.git('for-each-ref','--format=%(refname)','refs/agent-kit/pr-watch/'),'')
            self.namespaces=getattr(self,'namespaces',[])+namespaces

    def test_complete_diff_refresh_and_own_change(self):
        self.assertFalse(self.changed(), 'base-only merge must not request another review')
        (self.root/'own').write_text('own changed\n'); self.git('commit','-am','change own work')
        self.assertTrue(self.changed())
        self.assertEqual(len(set(self.namespaces)),2,'each comparison needs its own namespace')

    def test_whitespace_inside_string_requests_review(self):
        (self.root/'own').write_text('print("ab")\nif True:\n    print("code")\n')
        self.git('commit','-am','change string whitespace')
        self.assertTrue(self.changed())

    def test_whitespace_inside_code_requests_review(self):
        (self.root/'own').write_text('print("a b")\nif True:\n  print("code")\n')
        self.git('commit','-am','change code indentation')
        self.assertTrue(self.changed())

    def test_cleanup_after_diff_failure(self):
        with self.assertRaises(subprocess.CalledProcessError): self.changed(fail_diff=True)

    def test_cleanup_after_fetch_timeout(self):
        with self.assertRaisesRegex(ValueError,'git fetch timed out'):
            self.changed(hang_fetch=True,through_request=True)
        self.assert_lock_released(self.root/'state')

    def assert_lock_released(self, directory):
        for path in (directory/'pr-watch/locks').glob('*.lock'):
            with path.open('a') as handle:
                policy.fcntl.flock(handle,policy.fcntl.LOCK_EX | policy.fcntl.LOCK_NB)

    def test_cleanup_after_failed_fetch(self):
        self.git('config','remote.origin.url',str(self.remote.parent/'missing'/'owner/repo'))
        with self.assertRaises(subprocess.CalledProcessError): self.changed()

class VerifierExecutableTests(IsolatedTestCase):
    def test_external_verifier_contract(self):
        with tempfile.TemporaryDirectory() as directory:
            script=Path(directory)/'verify.py'
            script.write_text('import json,sys\nassert sys.argv[1:]=='+repr(['--repository','owner/repo','--pr','7','--head',HEAD,'--reviewed-source',OLD])+'\nprint('+repr(json.dumps(EVIDENCE))+')\n')
            self.assertEqual(policy.verify([sys.executable,str(script)],directory,'owner/repo',7,HEAD,OLD),(EVIDENCE,None))

class FakeCommandTests(IsolatedTestCase):
    def test_fake_gh_and_verifier_end_to_end(self):
        import os
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory); binary=root/'bin'; binary.mkdir()
            subprocess.run(['git','init',str(root)],check=True,capture_output=True)
            gh=binary/'gh'
            gh.write_text('#!'+sys.executable+'\n'+'''
import json,sys,os
args=sys.argv[1:]
head='b'*40
old='a'*40
marker='<!-- codex-review-state:v1 '+json.dumps({'code_review':{'commit_sha':old,'status':'completed'}})+' -->'
if args[:2]==['pr','view']: value={'headRefOid':head}
elif args[:2]==['pr','checks']: value=[{'name':'CI','bucket':'pass'}]
elif args[:2]==['api','graphql']:
    value=[{'data':{'repository':{'pullRequest':{'reviewThreads':{'nodes':[]}}}}}]
elif args[0]=='api':
    endpoint=args[1]
    if endpoint.endswith('/reviews'): value=[[{'user':{'login':'chatgpt-codex-connector[bot]'},'commit_id':old,'state':'COMMENTED','submitted_at':'2026'}]]
    elif '/issues/' in endpoint: value=[[{'user':{'login':'chatgpt-codex-connector[bot]'},'body':marker,'created_at':'2025'}]]
    elif endpoint.endswith('/comments'): value=[[]]
    elif '/commits/' in endpoint: value={'commit':{'committer':{'date':'2026'}}}
    else: raise Exception(args)
else: raise Exception(args)
print(json.dumps(value))
''')
            gh.chmod(0o755)
            verifier=root/'verify.py'
            verifier.write_text('import os,sys\nprint(os.environ["VERIFY_OUTPUT"])\nsys.exit(int(os.environ["VERIFY_EXIT"]))\n')
            (root/'agent-kit.toml').write_text('[pr_watch]\nreview_carryover_verifier = '+json.dumps([sys.executable,str(verifier)])+'\n')
            for code,output,expected in [(0,json.dumps(EVIDENCE),'review carried from '+OLD),
                                         (2,'{}','verifier exit 2'),(1,'{}','verifier exit 1'),
                                         (0,'not JSON','malformed'),
                                         (0,json.dumps({**EVIDENCE,'carried_from':HEAD}),'invalid verifier evidence')]:
                with self.subTest(code=code,expected=expected):
                    env={**os.environ,'PATH':str(binary)+os.pathsep+os.environ['PATH'],
                         'AGENT_KIT_CONFIG_HOME':str(root/'config'), 'VERIFY_EXIT':str(code),'VERIFY_OUTPUT':output}
                    proc=subprocess.run([sys.executable,str(TOOL),'--repo','owner/repo','--pr','7','--notify','agent',
                                         '--dry-run','--no-post','--timeout','0s','--review-wait','0s'],cwd=root,env=env,
                                        capture_output=True,text=True,timeout=10)
                    self.assertEqual(proc.returncode,0,proc.stderr)
                    self.assertIn(expected,proc.stdout)
                    if code or output=='not JSON' or 'invalid' in expected:
                        self.assertNotIn('review carried from',proc.stdout)

class TimeoutAndDiscoveryTests(WatchTests):
    def test_opt_out_unavailable_config_is_legacy(self):
        expected='PR watch: owner/repo#7\nHead: exact-head\nOverall: pass\n'
        for failure in (ValueError('bad unrelated overlay'), FileNotFoundError('private overlay missing'),
                        subprocess.TimeoutExpired(['git'],30)):
            with self.subTest(failure=failure), patch.object(machine,'project_overlay',side_effect=failure):
                self.assertEqual(self.invoke([[PASS]])[0],expected)

    def test_unrelated_machine_and_overlay_validation_not_required(self):
        import os
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory); config=root/'config'; config.mkdir()
            subprocess.run(['git','init',str(root)],check=True,capture_output=True)
            (config/'machine.toml').write_text('this is not valid TOML = [')
            (root/'agent-kit.toml').write_text('heavy = "invalid unrelated settings"\n')
            cwd=Path.cwd()
            try:
                os.chdir(root)
                with patch.dict(os.environ,{'AGENT_KIT_CONFIG_HOME':str(config)}):
                    self.assertEqual(machine.project_overlay(),{'heavy':'invalid unrelated settings'})
                    out,_,_=self.invoke([[PASS]])
                    self.assertIn('Overall: pass',out)
                    (root/'agent-kit.toml').write_text('invalid TOML [')
                    self.assertEqual(self.invoke([[PASS]])[0],out)
                    (root/'agent-kit.toml').unlink()
                    common=policy.git(root,'rev-parse','--path-format=absolute','--git-common-dir')
                    (config/'repos.toml').write_text('[repos.'+json.dumps(common)+']\nmode="private"\n')
                    self.assertEqual(self.invoke([[PASS]])[0],out)
            finally:
                os.chdir(cwd)

    def test_hanging_gh_is_undetermined_and_releases_lock(self):
        import os
        import time
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory); gh=root/'gh'
            gh.write_text('#!'+sys.executable+'\nimport time\ntime.sleep(60)\n'); gh.chmod(0o755)
            opts=watch.parser().parse_args(['--repo','owner/repo','--pr','7','--notify','agent',
                                          '--review-wait','0s','--dry-run'])
            out=io.StringIO(); started=time.monotonic()
            with patch.dict(os.environ,{'PATH':str(root)+os.pathsep+os.environ['PATH'],'XDG_STATE_HOME':str(root)}), \
                 patch.object(machine,'project_overlay',return_value={'pr_watch':{'codex_request':'on-demand'}}), \
                 patch.object(policy,'git',return_value=str(root)),patch.object(policy,'GH_TIMEOUT',0.1), \
                 patch.object(watch,'get_head',return_value=HEAD),patch.object(watch,'json_cmd',return_value=[PASS]), \
                 patch.object(policy,'review_evidence',return_value=policy.ReviewEvidence()),contextlib.redirect_stdout(out):
                self.assertEqual(watch.watch(opts,None),0)
            self.assertLess(time.monotonic()-started,3)
            self.assertIn('codex request undetermined: gh api timed out',out.getvalue())
            self.assertNotIn('codex request: owner/repo',out.getvalue())
            paths=list((root/'pr-watch/locks').glob('*.lock')); self.assertEqual(len(paths),1)
            with paths[0].open('a') as handle:
                policy.fcntl.flock(handle,policy.fcntl.LOCK_EX | policy.fcntl.LOCK_NB)

class DiffSignatureTests(IsolatedTestCase):
    def test_offsets_and_base_blob_ids_ignored_but_all_whitespace_preserved(self):
        before=b'diff --git a/x b/x\nindex 111..222 100644\n--- a/x\n+++ b/x\n@@ -1 +1 @@ label\n-old\n+print("a b") \r\n'
        moved=before.replace(b'111..222',b'333..444').replace(b'@@ -1 +1 @@ label',b'@@ -10 +40 @@ other')
        self.assertEqual(policy.patch_signature(before),policy.patch_signature(moved))
        for old,new in ((b'a b',b'ab'),(b') \r',b')\r'),(b' \r',b' ')):
            with self.subTest(old=old):
                self.assertNotEqual(policy.patch_signature(before),policy.patch_signature(before.replace(old,new)))

class FailFastAndPhaseTests(IsolatedTestCase):
    def invoke(self, checks, extra=(), overlay=None, reviews=None, interim_error=None, heads=None):
        opts=watch.parser().parse_args(['--repo','owner/repo','--pr','7','--notify','agent',
                                      '--timeout','10m','--review-wait','10m',*extra])
        clock=[0]; out=io.StringIO(); events=[]
        def sleep(seconds): clock[0]+=seconds
        watch_clock=SimpleNamespace(monotonic=lambda:clock[0],sleep=sleep)
        def update(*args):
            events.append('interim')
            if interim_error: raise interim_error
            return True
        def final(*args): events.append('final'); return True
        with patch.object(machine,'project_overlay',return_value=overlay or {}), \
             patch.object(watch,'get_head',side_effect=heads,return_value=HEAD), \
             patch.object(watch,'json_cmd',side_effect=checks) as gh, \
             patch.object(policy,'review_evidence',side_effect=reviews,return_value=policy.ReviewEvidence(formal_verdict='clean')) as review, \
             patch.object(policy,'git',return_value='/repo'), \
             patch.object(policy,'verify') as verify, patch.object(policy,'request_review',return_value=None) as request, \
             patch.object(watch.notifications,'interim',side_effect=update) as interim, \
             patch.object(watch.notifications,'deliver',side_effect=final) as deliver, \
             patch.object(watch,'time',watch_clock),contextlib.redirect_stdout(out):
            self.assertEqual(watch.watch(opts,'record'),0)
        return SimpleNamespace(report=deliver.call_args.args[1], gh=gh, review=review, verify=verify,
                               request=request, interim=interim, deliver=deliver, events=events, log=out.getvalue())

    def test_red_delivers_once_without_review_or_post(self):
        result=self.invoke([[{'name':'unit','bucket':'fail'},PENDING]],
                           overlay={'pr_watch':{'codex_request':'on-demand','review_carryover_verifier':['verify']}})
        self.assertIn('Overall: fail',result.report)
        self.assertIn('Failing check: unit',result.report)
        self.assertIn('Remaining checks were not awaited: E2E',result.report)
        self.assertEqual(result.events,['final']); self.assertEqual(result.gh.call_count,1)
        result.review.assert_not_called(); result.verify.assert_not_called(); result.request.assert_not_called()
        self.assertIn('pending=1 fail=1 pass=0',result.log)

    def test_cancellation_waits_for_pending_checks_and_skips_foreground_review(self):
        cancelled = {'name': 'unit', 'bucket': 'cancel'}
        result = self.invoke([[cancelled, PENDING], [cancelled, PASS]])
        self.assertIn('Overall: cancelled', result.report)
        self.assertIn('Cancelled check: unit', result.report)
        self.assertEqual(result.events, ['final'])
        self.assertEqual(result.gh.call_count, 2)
        result.review.assert_not_called()

    def test_no_fail_fast_waits_but_skips_review_on_red(self):
        red={'name':'unit','bucket':'fail'}
        result=self.invoke([[red,PENDING],[red,PASS]],['--no-fail-fast'])
        self.assertEqual(result.gh.call_count,2); self.assertEqual(result.events,['final'])
        result.review.assert_not_called(); self.assertNotIn('not awaited',result.report)

    def test_green_interim_then_final(self):
        result=self.invoke([[PASS]])
        self.assertEqual(result.events,['interim','final'])
        self.assertIn('CI PASS on '+HEAD[:8],result.interim.call_args.args[1])
        self.assertIn('waiting up to 10 min',result.interim.call_args.args[1])
        self.assertIn('review_deadline=',result.log); self.assertIn(' review ',result.log)

    def test_no_review_phase_final_only(self):
        result=self.invoke([[PASS]],['--review-wait','0s'])
        self.assertEqual(result.events,['final']); result.review.assert_not_called()

    def test_enabled_policy_runs_even_with_zero_wait(self):
        result=self.invoke([[PASS]],['--review-wait','0s'],overlay={'pr_watch':{'codex_request':'on-demand'}})
        self.assertEqual(result.events,['interim','final']); result.request.assert_called_once()

    def test_interim_exception_does_not_abort(self):
        result=self.invoke([[PASS]],interim_error=OSError('unavailable'))
        self.assertEqual(result.events,['interim','final']); self.assertIn('interim notification failed',result.log)

    def test_check_timeouts_retry_five_then_report(self):
        error=subprocess.TimeoutExpired(['gh','pr','checks'],30,stderr='token=secret ghp_abc123')
        result=self.invoke([error]*5)
        self.assertEqual(result.gh.call_count,5); self.assertEqual(result.events,['final'])
        self.assertIn('Overall: polling failed',result.report); self.assertIn('gh pr timed out',result.report)
        self.assertNotIn('secret',result.log+result.report); self.assertNotIn('ghp_abc123',result.log+result.report)

    def test_review_timeouts_retry_five_then_report(self):
        error=subprocess.TimeoutExpired(['gh','api','reviews'],30)
        result=self.invoke([[PASS]],reviews=[error]*5)
        self.assertEqual(result.review.call_count,5); self.assertEqual(result.events,['interim','final'])
        self.assertIn('Review polling failed: gh api timed out',result.report)

    def test_policy_review_timeout_keeps_operation_in_report(self):
        error = subprocess.TimeoutExpired(['gh', 'api', 'reviews'], 30)
        with patch.object(policy.subprocess, 'run', side_effect=error):
            with self.assertRaises(ValueError) as caught:
                policy.review_evidence('owner/repo', 7, HEAD)
        result = self.invoke([[PASS]], reviews=[caught.exception] * 5)
        self.assertIn('Review polling failed: gh api timed out', result.report)

    def test_success_resets_consecutive_errors(self):
        error=subprocess.TimeoutExpired(['gh','pr'],30)
        result=self.invoke([error,error,[PENDING],error,error,[PASS]])
        self.assertIn('Overall: pass',result.report); self.assertEqual(result.gh.call_count,6)

    def test_head_poll_timeouts_retry(self):
        error=subprocess.TimeoutExpired(['gh','pr','view'],30)
        result=self.invoke([],heads=[error]*5)
        self.assertIn('Overall: polling failed',result.report); result.gh.assert_not_called()

    def test_superseded_head_exits_before_checks(self):
        result=self.invoke([],heads=[HEAD,OLD])
        self.assertEqual(result.events,['final']); result.gh.assert_not_called()
        result.review.assert_not_called(); self.assertIn('Overall: superseded head',result.report)

    def test_hung_gh_executable_retries_and_delivers(self):
        import os
        with tempfile.TemporaryDirectory() as directory:
            gh=Path(directory)/'gh'
            gh.write_text('#!'+sys.executable+'\nimport time\ntime.sleep(60)\n'); gh.chmod(0o755)
            original=watch.json_cmd
            with patch.dict(os.environ,{'PATH':directory+os.pathsep+os.environ['PATH']}), \
                 patch.object(watch,'COMMAND_TIMEOUT',0.05):
                # The harness calls these functions as mocked gh responses; each
                # executes the real hanging gh through the bounded runner.
                class Hung:
                    def __iter__(self): return self
                    def __next__(self): return original(['gh','pr','checks','7'])
                result=self.invoke(Hung())
            self.assertEqual(result.gh.call_count,5)
            self.assertIn('Overall: polling failed',result.report)
            self.assertEqual(result.events,['final'])

    def test_hung_executable_is_bounded(self):
        with self.assertRaises(subprocess.TimeoutExpired), patch.object(watch.subprocess,'run',side_effect=subprocess.TimeoutExpired(['gh'],30)) as run:
            watch.get_head('owner/repo',7)
        self.assertEqual(run.call_args.kwargs['timeout'],30)

    def test_pending_and_failed_gh_json_exit_codes(self):
        for code in (1,8):
            with patch.object(watch.subprocess,'run',return_value=SimpleNamespace(returncode=code,stdout=json.dumps([PENDING]),stderr='')):
                self.assertEqual(watch.json_cmd(['gh','pr','checks','7']),[PENDING])

class InterimRecordTests(IsolatedTestCase):
    def test_interim_routes_without_consuming_final_delivery(self):
        import os
        notify=watch.notifications
        for failed,archived in ((False,False),(True,False),(False,True)):
            with self.subTest(failed=failed,archived=archived), tempfile.TemporaryDirectory() as directory, \
                 patch.dict(os.environ,{'HEAVY_STATE_DIR':directory,'AGENT_KIT_NOTIFY_RESUME_WAIT':'0'}):
                sends=[]
                def inspect(agent,**kwargs):
                    return {'id':agent,'status':'closed' if archived and agent=='agent' else 'idle',
                            'archived':archived and agent=='agent','capabilities':{'persistence':archived}}
                def send(args,**kwargs):
                    sends.append(args)
                    return SimpleNamespace(returncode=1 if failed else 0)
                with patch.object(notify,'inspect',side_effect=inspect),patch.object(notify.subprocess,'run',side_effect=send):
                    identifier=notify.register('pr-watch','agent','parent')
                    self.assertEqual(notify.interim(identifier,'CI PASS'),not failed)
                    with notify.record(identifier) as (_,row):
                        self.assertEqual(row['state'],'pending'); self.assertIsNone(row['report'])
                        self.assertEqual(len(row['interim']),1)
                        self.assertEqual(row['interim'][0]['state'],'orphaned' if failed else 'accepted')
                        if archived and not failed: self.assertEqual(row['interim'][0]['recipient'],'parent')
                    self.assertEqual(len(notify.status(probe=False)['pending']),1)
                    with patch.object(notify.subprocess,'run',return_value=SimpleNamespace(returncode=0)):
                        self.assertTrue(notify.deliver(identifier,'final report'))
                    with notify.record(identifier) as (_,row):
                        self.assertEqual(row['state'],'accepted'); self.assertEqual(row['report'],'final report')
                    self.assertEqual(notify.status(probe=False),{'pending':[],'orphaned':[]})


class FailureExcerptTests(IsolatedTestCase):
    def fixture(self, name):
        return (TOOL.parents[1]/'tests/fixtures/pr-watch'/f'{name}.log').read_text()

    def test_report_omits_env_and_keeps_vitest_failure(self):
        from types import SimpleNamespace
        with patch.object(watch, 'run', return_value=SimpleNamespace(stdout=self.fixture('env'))):
            report = watch.make_report('o/r', 7, 'abc', 'fail',
                [{'link': 'https://github.com/o/r/actions/runs/123'}], skip_review=True)
        for expected in ('FAIL', 'AssertionError', 'auth.test.ts:42', 'Test Files', 'Tests', 'exit code 1'):
            self.assertIn(expected, report)
        for excluded in ('fake-', '5432', 'env:', 'shell:', 'npm test', '##[group]'):
            self.assertNotIn(excluded, report)

    def test_pytest_and_exit(self):
        for name in ('pytest', 'exit'):
            excerpt = '\n'.join(watch.failure_excerpt(self.fixture(name)))
            self.assertIn('exit code', excerpt)
            if name == 'pytest':
                self.assertIn('AssertionError', excerpt)
                self.assertIn('assert response', excerpt)
                self.assertIn('tests/test_auth.py:12', excerpt)

    def test_stray_pairs_and_url_credentials(self):
        raw = 'Error: AUTH_SECRET=fake-one TOKEN: fake-two API_KEY="fake three" PASSWORD=fake-four PASS: fake-five AUTH=fake-six DSN=fake-seven DATABASE_URL=fake-eight SERVICE_URL=https://user:pass@host/db other=https://u:p@host/path'
        excerpt = '\n'.join(watch.failure_excerpt(raw))
        self.assertIn('Error:', excerpt)
        self.assertNotIn('fake', excerpt)
        self.assertNotIn('user:pass', excerpt)
        self.assertNotIn('u:p@', excerpt)
        self.assertIn('TOKEN=<redacted>', excerpt)

    def test_fallback_excludes_ungrouped_env_and_is_bounded(self):
        raw = 'env:\n  PORT: fake-port\n  AUTH_SECRET: fake-env\nshell: /bin/bash\n' + '\n'.join('ordinary '+str(i) for i in range(30))
        excerpt = watch.failure_excerpt(raw)
        self.assertEqual(len(excerpt), 20)
        self.assertIn('ordinary 29', excerpt[-1])
        self.assertNotIn('fake', '\n'.join(excerpt))
        self.assertEqual(watch.failure_excerpt('env:\n  TOKEN: fake-only'), [])
        self.assertLessEqual(len(watch.failure_excerpt('Error: '+ 'x'*1000)[0]), 300)

    def test_fallback_redaction_and_nested_preamble(self):
        raw = ('##[group]Run setup\n##[group]nested\nTOKEN=fake-nested\n'
               '##[endgroup]\nPORT: fake-port\n##[endgroup]\n'
               'diagnostic TOKEN=fake-fallback url=https://user:pass@host/path')
        excerpt = '\n'.join(watch.failure_excerpt(raw))
        self.assertIn('diagnostic TOKEN=<redacted>', excerpt)
        self.assertNotIn('fake', excerpt)
        self.assertNotIn('user:pass', excerpt)

    def test_diagnostic_group_keeps_errors_and_bounds_stack(self):
        raw = '##[group]Test results\nError: broken\n' + '\n'.join(
            '    at file.js:'+str(i) for i in range(100)) + '\n##[endgroup]'
        excerpt = watch.failure_excerpt(raw)
        self.assertIn('Error: broken', excerpt)
        self.assertIn('    at file.js:0', excerpt)
        self.assertLessEqual(len(excerpt), 20)
        self.assertNotIn('file.js:99', '\n'.join(excerpt))

    def test_password_punctuation_is_fully_redacted(self):
        self.assertEqual(watch.failure_excerpt('Error: PASSWORD=fake,password;tail'),
                         ['Error: PASSWORD=<redacted>'])

    def test_context_cannot_crowd_out_failure(self):
        raw = '\n'.join('Tests running\n' + '\n'.join('info' for _ in range(7)) for _ in range(3))
        raw += '\nAssertionError: actual failure\n##[error]Process completed with exit code 1.'
        excerpt = '\n'.join(watch.failure_excerpt(raw))
        self.assertIn('AssertionError: actual failure', excerpt)
        self.assertIn('exit code 1', excerpt)
