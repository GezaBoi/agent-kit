"""Read-only board freshness checks using saved agent and local Git evidence."""
from datetime import datetime
from functools import cached_property
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from time import monotonic

from . import board_store as store
from .board_lint import ORIGIN, PR_URL

OWNER_CHECK_STATUSES = ('planned', 'in_progress')
OPEN_STATUSES = (*OWNER_CHECK_STATUSES, 'in_review', 'blocked', 'waiting_on_owner')
VERSION = r'(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2}'
OID = r'[0-9a-f]{7,64}'
NEXT_ACTION = re.compile(
    rf'(?P<action>merge|release|ship) (?:commit )?(?P<commit>{OID})'
    rf'(?: into (?P<destination>[\w./-]+))?[.!]?', re.I)
VERSION_ACTION = re.compile(
    rf'(?:release|ship|cut(?: the)? release) (?:in )?(?:version )?v?(?P<version>{VERSION})[.!]?', re.I)
PR_ACTION = re.compile(r'merge (?:pr|pull request) #?(?P<number>[1-9][0-9]{0,11})'
                       r'(?: into (?P<destination>[\w./-]+))?[.!]?', re.I)
PENDING_RELEASE = re.compile(r'(?:merged[,.;] )?(?:release|ship) in (?:the )?next version[.!]?', re.I)
PR_SUBJECT = re.compile(r'\(#([1-9][0-9]{0,11})\)\Z|\AMerge pull request #([1-9][0-9]{0,11}) from ')
ORIGIN_REF = re.compile(r'refs/remotes/origin/(?!HEAD\Z)[A-Za-z0-9_][\w./-]*\Z')
GIT_PROBE_SECONDS = 0.5
GIT_REPORT_SECONDS = 4
RELEASE_TAG_LIMIT = 32
INTEGRATION_LOG_LIMIT = 128


def owner_activity(boards):
    owners = {owner for board in boards for item in board['items'].values()
              if item['status'] in OPEN_STATUSES and isinstance(owner := item.get('owner'), str) and owner}
    if not owners:
        return {}
    from .agent_liveness import read_agent_activity
    return read_agent_activity(owners)


def owner_finding(item, activity, timestamp, idle_hours):
    owner = item.get('owner')
    if item['status'] not in OWNER_CHECK_STATUSES or not isinstance(owner, str) or owner not in activity:
        return None
    evidence = activity[owner]
    status = evidence['status']
    last_activity = evidence['last_activity_at']
    if evidence['archived']:
        code = 'owner_archived'
    elif status == 'stopped':
        code = 'owner_stopped'
    elif (status in ('idle', 'closed') and isinstance(last_activity, datetime)
          and last_activity.utcoffset() is not None):
        elapsed = (timestamp - last_activity).total_seconds() / 3600
        if elapsed <= idle_hours:
            return None
        code = 'owner_idle'
    else:
        return None
    return dict(code=code, owner=owner, status=status, archived=evidence['archived'],
                last_activity_at=store.iso(last_activity) if last_activity is not None else None,
                idle_hours=idle_hours)


class LocalGit:
    """Resolve immutable evidence against a verified checkout within the report budget."""

    def __init__(self, cwd, repository_key, deadline):
        self.cwd = Path(cwd)
        self.repository_key = repository_key
        self.deadline = deadline
        self.common = None
        self.verified = False
        self.env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
        self.env.update(GIT_NO_LAZY_FETCH='1', GIT_ALLOW_PROTOCOL='', GIT_NO_REPLACE_OBJECTS='1',
                        GIT_GRAFT_FILE=os.devnull)

    def run(self, *args):
        remaining = self.deadline - monotonic()
        if remaining <= 0:
            return None
        location = ['--git-dir=' + str(self.common)] if self.common else ['-C', str(self.cwd)]
        try:
            result = subprocess.run(['git', '--no-optional-locks', *location, *args], env=self.env,
                                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, text=True, errors='replace',
                                    timeout=min(remaining, GIT_PROBE_SECONDS))
            if result.returncode == 0:
                return result.stdout.rstrip('\n')
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass
        return None

    def verify(self):
        if not self.verified:
            self.verified = True
            if self.cwd.is_absolute():
                result = self.run('rev-parse', '--show-cdup', '--path-format=absolute', '--git-common-dir')
                parent, _, common_path = (result or '').partition('\n')
                if not parent and common_path:
                    try:
                        common = Path(common_path).resolve()
                    except (OSError, RuntimeError):
                        return False
                    if store.repository_key(common) == self.repository_key:
                        self.common = common
        return self.common is not None

    def commit(self, prefix):
        matches = (self.run('rev-parse', '--disambiguate=' + prefix.lower()) or '').splitlines()
        if len(matches) == 1 and self.run('cat-file', '-t', matches[0]) == 'commit':
            return matches[0]
        return None

    def ref_commit(self, ref):
        # Resolve only the exact, direct ref. Revision DWIM can otherwise turn
        # a missing remote ref or tag into a differently named local ref.
        rows = self.run('for-each-ref', '--count=1', '--format=%(refname)%09%(objectname)%09%(symref)', ref)
        if rows is None:
            return None
        name, _, target = rows.partition('\t')
        oid, _, symbolic = target.partition('\t')
        if name == ref and not symbolic and re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', oid):
            return self.run('rev-parse', '--verify', '--end-of-options', oid + '^{commit}')
        return None

    @cached_property
    def integration(self):
        ref = self.run('symbolic-ref', '--quiet', 'refs/remotes/origin/HEAD')
        if ref is None:
            ref = 'refs/remotes/origin/main'
        if ORIGIN_REF.fullmatch(ref):
            return ref, self.ref_commit(ref)
        return None, None

    def integration_for(self, destination):
        ref, tip = self.integration
        if ref and (not destination or destination in (ref, ref.removeprefix('refs/remotes/'),
                                                       ref.removeprefix('refs/remotes/origin/'))):
            return ref, tip
        return None, None

    @cached_property
    def origin(self):
        return ORIGIN.fullmatch(self.run('remote', 'get-url', 'origin') or '')

    @cached_property
    def integrated_prs(self):
        _, tip = self.integration
        if not tip:
            return {}
        result = self.run('log', '--first-parent', f'--max-count={INTEGRATION_LOG_LIMIT}',
                          '--format=%H%x09%s', tip, '--')
        prs = {}
        for line in (result or '').splitlines():
            commit, _, subject = line.partition('\t')
            match = PR_SUBJECT.search(subject)
            if match:
                number = match[1] or match[2]
                # Repeated PR markers in the inspected history are ambiguous.
                prs[number] = None if number in prs else commit
        return prs

    def linked_pr(self, item, expected=None):
        pr = item.get('pr')
        if not isinstance(pr, dict):
            return None, None
        url = PR_URL.fullmatch(store.text(pr.get('url')))
        if (not url or not self.origin or str(pr.get('number')) != url[2]
                or self.origin[1].lower().removesuffix('.git') != url[1].lower()
                or (expected is not None and expected != url[2])):
            return None, None
        return self.integrated_prs.get(url[2]), int(url[2])

    def ancestor(self, commit, tip):
        return tip and self.run('merge-base', '--is-ancestor', commit, tip) == ''

    def release_version(self, version):
        tags = {tag: tip for tag in ('v'+version, version)
                if (tip := self.ref_commit('refs/tags/'+tag))}
        if tags and len(set(tags.values())) == 1:
            tag, tip = next(iter(tags.items()))
            return dict(tag=tag, tag_commit=tip)
        return None

    def shipped(self, commit):
        refs = self.run('for-each-ref', '--sort=-version:refname', f'--count={RELEASE_TAG_LIMIT}',
                        '--format=%(refname)', 'refs/tags/v[0-9]*', 'refs/tags/[0-9]*')
        versions = dict.fromkeys(ref.removeprefix('refs/tags/').removeprefix('v')
                                 for ref in (refs or '').splitlines()
                                 if re.fullmatch(r'refs/tags/v?' + VERSION, ref))
        for version in versions:
            evidence = self.release_version(version)
            if evidence and self.ancestor(commit, evidence['tag_commit']):
                return evidence
        return None


def next_finding(item, git):
    action = store.text(item.get('next'))
    if item['status'] == 'done' or len(action) > 256:
        return None
    version = VERSION_ACTION.fullmatch(action)
    match = NEXT_ACTION.fullmatch(action)
    merge_pr = PR_ACTION.fullmatch(action)
    pending_release = PENDING_RELEASE.fullmatch(action)
    if not (version or match or merge_pr or pending_release) or not git.verify():
        return None
    if version:
        number = version['version']
        evidence = git.release_version(number)
        if evidence:
            return dict(code='next_already_released', version=number, next=action, **evidence)
        return None

    if match:
        kind, prefix, destination = match.group('action', 'commit', 'destination')
        commit = git.commit(prefix)
        pr_number = None
    else:
        kind = 'merge' if merge_pr else 'release'
        destination = merge_pr['destination'] if merge_pr else None
        commit, pr_number = git.linked_pr(item, merge_pr['number'] if merge_pr else None)
    if not commit:
        return None

    scope = dict(commit=commit, next=action)
    if pr_number:
        scope['pr_number'] = pr_number
    if kind.lower() == 'merge':
        ref, tip = git.integration_for(destination)
        if git.ancestor(commit, tip):
            return dict(code='next_already_merged', integration_ref=ref, integration_commit=tip, **scope)
    elif not destination:
        evidence = git.shipped(commit)
        if evidence:
            if pr_number:
                scope['integration_ref'], scope['integration_commit'] = git.integration
            return dict(code='next_already_released', **scope, **evidence)
    return None


def goal_findings(data):
    for members, items in store.goal_groups(data):
        goal = store.combined_goal(members)
        items = list(items)
        if not items or not goal['steps']:
            continue
        remaining = [step['id'] for step in store.project_steps(goal['steps'], items)
                     if step['completed_at'] is None]
        open_items = sorted(item['deliverable'] for item in items if item['status'] != 'done')
        if bool(remaining) != bool(open_items):
            yield dict(code='goal_step_deliverable_mismatch', goal_id=goal['id'],
                       remaining_step_ids=remaining, open_deliverables=open_items,
                       deliverables=sorted(item['deliverable'] for item in items))


def findings(data, repo, cwd, activity, timestamp, idle_hours, deadline):
    git = LocalGit(cwd, repo['repository_key'], deadline)
    result = []
    for deliverable, item in sorted(data['items'].items()):
        identifier = store.goal_id(item)
        for finding in (owner_finding(item, activity, timestamp, idle_hours), next_finding(item, git)):
            if finding:
                result.append(dict(finding, deliverable=deliverable, goal_id=identifier))
    result.extend(goal_findings(data))
    return result


def warn_open_items(identifiers):
    """Warn before archive without projecting checkpoints or contacting Paseo."""
    def unavailable():
        print('Warning: could not check all work boards for open deliverables.', file=sys.stderr)

    try:
        for data in store.discovery(store.board_directory(), on_error=unavailable):
            repository = data['repository']
            project = json.dumps(store.text(repository.get('project')) or repository['repository_key'],
                                 ensure_ascii=False)
            for slug, item in sorted(data['items'].items()):
                if not isinstance(item, dict):
                    unavailable()
                    continue
                owner = item.get('owner')
                status = item.get('status')
                if isinstance(owner, str) and owner in identifiers and status in OPEN_STATUSES:
                    print(f'Warning: {owner} owns open deliverable {json.dumps(slug)} '
                          f'({status}) on board {project}.', file=sys.stderr)
    except (OSError, ValueError, RecursionError):
        unavailable()
