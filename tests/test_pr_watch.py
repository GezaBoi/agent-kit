"""PR check registration regressions; clock and GitHub are fully stubbed."""
import contextlib
import importlib.machinery
import importlib.util
import io
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

TOOL=Path(__file__).resolve().parents[1]/'tools/pr-watch'
loader=importlib.machinery.SourceFileLoader('pr_watch',str(TOOL))
spec=importlib.util.spec_from_loader(loader.name,loader); watch=importlib.util.module_from_spec(spec); loader.exec_module(watch)
PASS={'name':'CI','bucket':'pass'}; PENDING={'name':'E2E','bucket':'pending'}

class WatchTests(unittest.TestCase):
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
        args=['pr-watch','--repo','owner/repo','--pr','7','--notify','agent','--timeout','2m','--review-wait','0s','--dry-run',*extra]
        out=io.StringIO()
        with patch.object(sys,'argv',args), patch.object(watch,'get_head',return_value='exact-head'), patch.object(watch,'json_cmd',side_effect=fake_json), patch.object(watch.time,'monotonic',side_effect=lambda:clock[0]), patch.object(watch.time,'sleep',side_effect=sleep), contextlib.redirect_stdout(out):
            self.assertEqual(watch.main(),0)
        return out.getvalue(),calls,sleeps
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
