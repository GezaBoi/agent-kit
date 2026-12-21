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

from . import board_goal_review, board_outside, board_store as store

OWNER_CHECK_STATUSES = ('planned', 'in_progress')
OPEN_STATUSES = (*OWNER_CHECK_STATUSES, 'in_review', 'blocked', 'waiting_on_owner')
VERSION = r'(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2}'
OID = r'[0-9a-f]{7,64}'
NEXT_ACTION = re.compile(
    rf'(?P<action>merge|release|ship) (?:commit )?(?P<commit>{OID})'
    rf'(?: into (?P<destination>[\w./-]+))?[.!]?', re.I)
VERSION_ACTION = re.compile(
    rf'(?:release|ship|cut(?: the)? release) (?:in )?(?:version )?v?(?P<version>{VERSION})[.!]?', re.I)
AFTER_RELEASE = re.compile(
    rf'(?:plan|start|continue|resume|proceed) after v?(?P<version>{VERSION}) (?:ships|is released)[.!]?', re.I)
QUESTION_ACTION = re.compile(r'(?:wait|waiting) for (?:an answer to )?(?P<id>q-[a-z0-9_-]+)[.!]?', re.I)
MERGED_RELEASE = re.compile(rf'merged commit (?P<commit>{OID}),? release in (?:the )?next version[.!]?', re.I)
ORIGIN_REF = re.compile(r'refs/remotes/origin/(?!HEAD\Z)[A-Za-z0-9_][\w./-]*\Z')
GIT_PROBE_SECONDS = 0.5
GIT_REPORT_SECONDS = 4
RELEASE_TAG_LIMIT = 32


def owner_finding(item, activity, timestamp, idle_hours):
    owner = item.get('owner')
    if item['status'] not in OWNER_CHECK_STATUSES or not isinstance(owner, str) or owner not in activity:
        return None
    if board_outside.only_waiting(item, board_outside.pending(item)):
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

    def matches_repository(self):
        if not self.cwd.is_absolute():
            return False
        common = self.run('rev-parse', '--path-format=absolute', '--git-common-dir')
        if common:
            try:
                return store.repository_key(Path(common).resolve()) == self.repository_key
            except (OSError, RuntimeError):
                return False
        return False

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


def next_release_finding(action, reference, git):
    if len(action) > 256 and reference.get('kind') != 'release':
        return None
    parsed_action = action[:-1] if action.endswith('.') else action
    tagged = re.fullmatch('v?(' + VERSION + ')', store.text(reference.get('tag')))
    version_action = VERSION_ACTION.fullmatch(parsed_action) or AFTER_RELEASE.fullmatch(parsed_action)
    version = tagged[1] if tagged and reference.get('kind') == 'release' else (
        version_action['version'] if version_action else None)
    match = NEXT_ACTION.fullmatch(parsed_action)
    merged_release = MERGED_RELEASE.fullmatch(parsed_action)
    if not (version or match or merged_release) or not git.verify():
        return None
    if version:
        evidence = git.release_version(version)
        if evidence:
            return dict(code='next_already_released', version=version, next=action, **evidence)
        return None

    if match:
        kind, prefix, destination = match.group('action', 'commit', 'destination')
        commit = git.commit(prefix)
    else:
        kind = 'release' if merged_release else None
        destination = None
        commit = git.commit(merged_release['commit']) if merged_release else None
    if not commit:
        return None

    scope = dict(commit=commit, next=action)
    if kind.lower() == 'merge':
        ref, tip = git.integration_for(destination)
        if git.ancestor(commit, tip):
            return dict(code='next_already_merged', integration_ref=ref, integration_commit=tip, **scope)
    elif not destination:
        evidence = git.shipped(commit)
        if evidence:
            return dict(code='next_already_released', **scope, **evidence)
    return None


def next_finding(item, git, timestamp, stale_hours, *, projected=False):
    updated = board_outside.date(item.get('next_updated_at')) if projected else store.next_updated_at(item)
    if item['status'] == 'done' or updated is None:
        return None
    action = store.text(item['next'])
    reference = item.get('next_ref')
    if not isinstance(reference, dict):
        reference = {}
    question_id = reference.get('question_id') if reference.get('kind') == 'question' else None
    if not reference and (waiting := QUESTION_ACTION.fullmatch(action)):
        question_id = waiting['id'].lower()
    if question_id:
        question = next((row for row in item['questions'] if row['id'] == question_id), None)
        if question and question.get('answer') is not None:
            return dict(code='next_question_answered', next=action, question_id=question_id,
                        next_updated_at=store.iso(updated), suggested_action='Update Next using the recorded answer.')
    if finding := next_release_finding(action, reference, git):
        return {**finding, 'next_updated_at': store.iso(updated)}
    if (timestamp - updated).total_seconds() >= stale_hours * 3600:
        return dict(code='next_stale', next=action, next_updated_at=store.iso(updated),
                    suggested_action='Confirm the current action and update Next.')
    return None


def goal_findings(data):
    for members, items in store.goal_groups(data):
        goal = store.combined_goal(members, items)
        items = list(items)
        if goal['parked'] or not items or not goal['steps']:
            continue
        remaining = [step['id'] for step in store.project_steps(goal['steps'], items)
                     if step['completed_at'] is None]
        open_items = sorted(item['deliverable'] for item in items if item['status'] != 'done')
        if bool(remaining) != bool(open_items):
            yield dict(code='goal_step_deliverable_mismatch', goal_id=goal['id'],
                       remaining_step_ids=remaining, open_deliverables=open_items,
                       deliverables=sorted(item['deliverable'] for item in items))


def next_deadline(settings):
    if not isinstance(settings, dict):
        raise ValueError('agent-kit.toml work_board must be a table')
    stale_hours = settings.get('stale_next_hours', 24)
    if type(stale_hours) is not int or stale_hours <= 0:
        raise ValueError('work_board.stale_next_hours must be a positive integer')
    return stale_hours


def findings(data, repo, cwd, activity, timestamp, idle_hours, deadline, repository_matches):
    git = LocalGit(cwd, repo['repository_key'], deadline)
    settings = store.project_overlay(identity=(git.cwd, git.common)).get('work_board', {}) if git.verify() else {}
    stale_hours = next_deadline(settings)
    result = []
    for deliverable, item in sorted(data['items'].items()):
        identifier = store.goal_id(item)
        effective = store.effective_next(item, repo, repository_matches)
        for finding in (owner_finding(item, activity, timestamp, idle_hours),
                        next_finding(effective, git, timestamp, stale_hours)):
            if finding:
                result.append(dict(finding, deliverable=deliverable, goal_id=identifier))
    result.extend(goal_findings(data))
    interval = board_goal_review.delay(repo, git.cwd, git.common) if git.verified else board_goal_review.delay(repo)
    result.extend({'code': 'goal_ready_to_close', 'goal_id': goal_id, 'ready_to_close_at': at,
                   'suggested_action': 'Review the completed outcome and surface the goal on Work Board.'}
                  for goal_id, at in board_goal_review.reminders(data, timestamp, interval, include_notified=True))
    return result


def warn_open_items(identifiers):
    """Warn before archive without projecting checkpoints or contacting Paseo."""
    def unavailable(_key=None):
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
