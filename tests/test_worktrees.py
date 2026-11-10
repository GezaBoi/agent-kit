import datetime as dt
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


def git(cwd, *args):
    subprocess.run(['git', '-c', 'user.name=T', '-c', 'user.email=t@example.test', *args], cwd=cwd, check=True, capture_output=True)


class WorktreeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='agent-kit-worktrees-')
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        origin, self.repo = self.base/'origin.git', self.base/'repo'
        git(self.base, 'init', '-q', '--bare', '-b', 'main', str(origin))
        git(self.base, 'clone', '-q', str(origin), str(self.repo))
        (self.repo/'.gitignore').write_text('logs/\n.venv/\n')
        git(self.repo, 'add', '.gitignore')
        git(self.repo, 'commit', '-qm', 'init')
        git(self.repo, 'push', '-q', 'origin', 'HEAD:main')
        git(self.repo, 'remote', 'set-head', 'origin', 'main')
        (self.repo/'.git/info/exclude').write_text('# agent-kit local instruction files\n/CLAUDE.local.md\n/.claude/skills/agent-kit-lead/SKILL.md\n')
        self.paseo = self.base/'paseo'
        (self.paseo/'agents').mkdir(parents=True)
        bin_dir = self.base/'bin'
        bin_dir.mkdir()
        (bin_dir/'paseo').write_text('#!/bin/sh\nexit 1\n')
        (bin_dir/'paseo').chmod(0o755)
        self.env = {**os.environ, 'PASEO_HOME': str(self.paseo), 'PATH': f'{bin_dir}:{os.environ["PATH"]}'}

    def worktree(self, name):
        path = self.base/name
        git(self.repo, 'worktree', 'add', '-q', '-b', name, str(path), 'origin/main')
        return path

    def agent(self, identifier, path, status='closed', hours_ago=48, **labels):
        seen = (dt.datetime.now(dt.timezone.utc)-dt.timedelta(hours=hours_ago)).isoformat()
        (self.paseo/f'agents/{identifier}.json').write_text(json.dumps(
            {'id': identifier, 'cwd': str(path), 'lastStatus': status, 'lastActivityAt': seen, 'title': identifier, 'labels': labels}))

    def verdicts(self):
        result = subprocess.run([sys.executable, str(ROOT/'sync.py'), 'worktrees', str(self.repo), '--json'],
                                env=self.env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return {Path(row['path']).name: (row['verdict'], row['reasons']) for row in json.loads(result.stdout)['worktrees']}

    def test_classification(self):
        self.worktree('clean')
        kit = self.worktree('kit-only')
        (kit/'CLAUDE.local.md').write_text('rules')
        (kit/'.claude/skills/agent-kit-lead').mkdir(parents=True)
        (kit/'.claude/skills/agent-kit-lead/SKILL.md').write_text('x')
        (kit/'.venv').mkdir()
        (kit/'.venv/lib').write_text('x')
        unmerged = self.worktree('unmerged')
        (unmerged/'f.txt').write_text('x')
        git(unmerged, 'add', 'f.txt')
        git(unmerged, 'commit', '-qm', 'work')
        dirty = self.worktree('dirty')
        (dirty/'notes.txt').write_text('x')
        logs = self.worktree('logs')
        (logs/'logs').mkdir()
        (logs/'logs/run.log').write_text('x')
        old = self.worktree('old-agents')
        self.agent('a1', old)
        self.agent('a2', self.worktree('idle-agent'), status='idle')
        self.agent('a3', self.worktree('orchestrator'), role='Orchestrator')
        parent = self.worktree('parent')
        self.agent('p1', parent)
        self.agent('c1', self.base/'elsewhere', **{'paseo.parent-agent-id': 'p1'})
        self.agent('r1', self.worktree('recent'), hours_ago=2)
        v = self.verdicts()
        for name in ('clean', 'kit-only', 'old-agents'):
            self.assertEqual(v[name][0], 'removable', (name, v[name]))
        expected = {'unmerged': 'commits not in origin/main', 'dirty': '1 uncommitted or untracked files',
                    'logs': 'ignored data: logs', 'idle-agent': 'agent idle', 'orchestrator': 'orchestrator',
                    'parent': 'agent with live children', 'recent': 'agent active < 24h'}
        for name, reason in expected.items():
            self.assertEqual(v[name][0], 'keep', name)
            self.assertIn(reason, v[name][1], name)

    def test_text_output_suggests_git_removal_without_paseo(self):
        self.worktree('clean')
        out = subprocess.run([sys.executable, str(ROOT/'sync.py'), 'worktrees', str(self.repo)],
                             env=self.env, capture_output=True, text=True).stdout
        self.assertIn('worktree remove', out)
        self.assertIn('owner/orchestrator decision', out)


if __name__ == '__main__':
    unittest.main()
