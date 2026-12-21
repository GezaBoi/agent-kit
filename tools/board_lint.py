"""Read-only checks on saved work-board state."""
from copy import deepcopy
from datetime import datetime
import json
from pathlib import Path
import re
import subprocess
from time import monotonic

from . import board_outside, board_store as store

REPO_PATH = r'[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+'
PR_URL = re.compile(r'https://github\.com/(' + REPO_PATH + r')/pull/([1-9][0-9]{0,11})(?![\w-])', re.I)
PR_NUMBER = re.compile(r'\b(?:PR|pull request)\s*#?\s*([1-9][0-9]{0,11})\b', re.I)
BARE_NUMBER = re.compile(r'(?<![\w./#&=?-])#([1-9][0-9]{0,11})(?![\w/-])')
ORIGIN = re.compile(r'(?:(?:https|ssh)://(?:[^/@\s]+@)?github\.com/|git@github\.com:)('
                    + REPO_PATH + r')(?:\.git)?/?', re.I)


def pr_references(wait, *, include_bare=True):
    if 'pr_number' in wait:
        yield None, wait['pr_number']
        return
    reason = wait['reason']
    for match in PR_URL.finditer(reason):
        yield 'github.com/' + match[1].lower(), int(match[2])
    reason = PR_URL.sub('', reason)
    for match in PR_NUMBER.finditer(reason):
        yield None, int(match[1])
    if include_bare:
        for match in BARE_NUMBER.finditer(PR_NUMBER.sub('', reason)):
            yield None, int(match[1])


class PullRequests:
    def __init__(self, cwd, repository_key, *, deadline=None):
        self.cwd = Path(cwd)
        self.repository_key = repository_key
        self.cache = {}
        self.verified = None
        self.origin = None
        self.unavailable = 0
        self.deadline = deadline

    def merged_wait(self, wait):
        references = list(pr_references(wait, include_bare=False))
        return bool(references) and all(self.get(repo, number)[1] == 'MERGED'
                                        for repo, number in references)

    def get(self, repository, number):
        if self.deadline is not None and monotonic() >= self.deadline:
            return repository, None
        self.verify()
        repository = repository or self.origin
        key = repository, number
        if key not in self.cache:
            self.cache[key] = self.lookup(repository, number)
            if self.cache[key] is None:
                self.unavailable += 1
        return repository, self.cache[key]

    def verify(self):
        if self.verified is None:
            self.verified = self.cwd.is_absolute() and store.same_repository(
                self.cwd, self.repository_key, deadline=self.deadline)
            if self.verified:
                try:
                    budget = self.deadline - monotonic() if self.deadline is not None else 3
                    remote = store.git(self.cwd, 'remote', 'get-url', 'origin', timeout=max(0.01, budget)) or ''
                except (OSError, subprocess.TimeoutExpired):
                    remote = ''
                match = ORIGIN.fullmatch(remote)
                if match:
                    self.origin = 'github.com/' + match[1].removesuffix('.git').lower()
            if self.deadline is None:
                self.deadline = monotonic() + 6

    def lookup(self, repository, number):
        remaining = self.deadline - monotonic()
        if not repository or remaining <= 0:
            return None
        try:
            result = subprocess.run(['gh', 'pr', 'view', str(number), '--repo', repository,
                                     '--json', 'state'], cwd=self.cwd if self.verified else '/',
                                    stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                                    timeout=min(3, remaining))
            if result.returncode == 0:
                data = json.loads(result.stdout)
                if isinstance(data, dict) and data.get('state') in ('OPEN', 'MERGED', 'CLOSED'):
                    return data['state']
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass
        return None

    def workflow_run(self, number):
        if self.deadline is not None and monotonic() >= self.deadline:
            return None
        self.verify()
        remaining = self.deadline - monotonic()
        if not self.origin or remaining <= 0:
            return None
        try:
            result = subprocess.run(['gh', 'run', 'view', str(number), '--repo', self.origin,
                                     '--json', 'databaseId,status,conclusion'],
                                    cwd=self.cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, text=True, timeout=min(3, remaining))
            if result.returncode == 0:
                row = json.loads(result.stdout)
                if isinstance(row, dict) and row.get('databaseId') == number and isinstance(row.get('status'), str):
                    return row
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass
        return None


def wait_findings(item, timestamp, prs):
    deliverable = item['deliverable']
    review_wait = [
        f'agent-kit board show {deliverable} --json',
        f'agent-kit board start {deliverable} --next "<next action>"',
        f'agent-kit board done {deliverable}',
        f'agent-kit board block {deliverable} --text "<current blocker>"',
    ]
    # Use the same effective activation for linked waits and questions as the board.
    scheduled = deepcopy(item)
    for question in scheduled['questions']:
        question['state'] = store.question_state(question)
    store.project_schedule(scheduled, timestamp, synthesized=False)
    questions = {question['id']: question for question in scheduled['questions']}
    wait = scheduled['owner_wait']
    for row in [wait, *questions.values()]:
        if not row or not store.is_scheduled(row) or not row.get('not_before'):
            continue
        fields = {'not_before': row['not_before'], 'fixes': [review_wait[0]]}
        if 'id' in row:
            fields['question_id'] = row['id']
        if datetime.fromisoformat(row['not_before']) - timestamp > 90*store.DAY:
            yield dict(code='schedule_over_90_days',
                       message='Activation is over 90 days away. Verify the recorded date.', **fields)
        if item['status'] == 'done':
            yield dict(code='schedule_on_done_deliverable',
                       message='Done deliverable has a scheduled wait or unanswered question. Verify where it belongs.',
                       **fields)
    for identifier, question in questions.items():
        if (question['answer'] is None and question.get('resolution') is None and not board_outside.active(question)
                and timestamp - datetime.fromisoformat(store.active_since(question, 'asked_at')) > 3*store.DAY):
            routed = store.question_state(question) == 'with_owner'
            follow_up = ('Follow up with the owner.' if routed
                         else 'Triage it and route it if it needs the owner.')
            fixes = [review_wait[0]]
            if not routed:
                fixes.append(f'agent-kit board seen {deliverable} {identifier}')
            fixes.append(f'agent-kit board resolve {deliverable} {identifier} --note "<outcome after answer>"')
            yield dict(code='old_unanswered_question', question_id=identifier,
                       asked_at=question['asked_at'],
                       message='Question has been active for over three days. Verify it. ' + follow_up + ' Resolve after an answer.',
                       fixes=fixes)

    if item['status'] == 'done' or not wait:
        return
    if reference := wait.get('question_id'):
        question = questions.get(reference)
        if question is None or question['answer'] is not None or question.get('resolution') is not None:
            yield dict(code='stale_question_wait', question_id=reference,
                       message='Linked question is answered, resolved or missing. Clear or replace the wait after checking the outcome.',
                       fixes=review_wait + [f'agent-kit board waiting {deliverable} --for owner --reason "<current wait>"'])
        return
    checked = set()
    for repository, number in pr_references(wait):
        repository, state = prs.get(repository, number)
        if state in ('MERGED', 'CLOSED') and (repository, number) not in checked:
            checked.add((repository, number))
            yield dict(code='terminal_pr_wait', pr_number=number, pr_repository=repository, pr_state=state,
                       message='Referenced PR is ' + state.lower() + '. Check what remains and record the current status.',
                       fixes=review_wait)


def owner_action_terms(text):
    text = re.sub(r'^(?:(?:can|could|will|would) you|please)\s+', '', text.strip().casefold())
    return tuple(re.findall(r'\w+', text))


def goal_findings(goal, items, repository):
    owner = repository['project_owner']
    steps = store.project_steps(goal['steps'], items)
    if store.goal_done_at(goal, items, steps):
        return
    identifier = goal['id']
    create = f'agent-kit board add "<deliverable title>" --deliverable "<slug>" --goal-id {identifier}'
    for step in goal['steps']:
        if step.get('completed_at') and 'deliverable' not in step:
            continue
        target = next((item for item in items if item['deliverable'] == step.get('deliverable')), None)
        if target is None:
            yield dict(code='unlinked_goal_step' if 'deliverable' not in step else 'dangling_goal_step',
                       step_id=step['id'], message='This step needs a link to a deliverable in its goal.',
                       fixes=[f'agent-kit board goal step link {identifier} {step["id"]} DELIVERABLE'])
        elif target['status'] == 'done' and not step['completed_at']:
            yield dict(code='goal_step_deliverable_done', step_id=step['id'],
                       message='The linked deliverable is done. The goal now projects this step as complete.',
                       fixes=['agent-kit board goal list'])
    active = [item for item in items if item['status'] != 'done']
    owner_party = r'\b(?:owner|' + re.escape(owner) + r')\b(?!-\w)'
    owner_action = owner_party + r"(?:['’]s)?(?:\s*[:—-]|\s+(?:to|needs? to|must|should)\b)"
    parked = goal['parked']
    owner_waits = []
    for item in active:
        wait = item['owner_wait']
        if not wait or not store.owner_wait_matches(wait, repository, owner):
            continue
        reference = wait.get('question_id')
        if not reference or any(question['id'] == reference and store.question_state(question) in store.OPEN_QUESTIONS
                                and not board_outside.active(question) for question in item['questions']):
            owner_waits.append(item)
    pending = [(item['deliverable'], question) for item in active for question in item['questions']
               if (state := store.question_state(question)) in store.OPEN_QUESTIONS
               and not board_outside.active(question)
               and (state == 'with_owner' or (question.get('recipient_identity') or {}).get('kind') == 'owner')]
    routed = [(deliverable, question) for deliverable, question in pending
              if store.question_state(question) == 'with_owner']
    if parked and (owner_waits or routed):
        yield dict(code='parked_for_owner',
                   message='A linked deliverable records an owner wait or has a question routed to the owner.',
                   fixes=[f'agent-kit board goal reopen {identifier}'])

    remaining = [step for step in steps if step['completed_at'] is None]
    if not parked and not remaining and not routed and not any(
            item['status'] in store.RUNNING or board_outside.pending(item) for item in active):
        yield dict(code='goal_without_work', message='Open goal has no remaining steps or running deliverables.',
                   fixes=[f'agent-kit board goal step add {identifier} "<next step>"'])

    if owner_waits:
        return
    tracked = {(deliverable, owner_action_terms(text)) for deliverable, question in pending
               for text in (question.get('headline', ''), question['text']) if text}
    for step in remaining:
        if match := re.match(owner_action, step['text'], re.I):
            terms = owner_action_terms(step['text'][match.end():])
            if terms and any(action == terms and step.get('deliverable') in (None, deliverable)
                             for deliverable, action in tracked):
                continue
            fixes = [f'agent-kit board waiting {item["deliverable"]} --for owner --reason "<owner to-do>"' for item in active]
            yield dict(code='owner_todo_without_wait', step_id=step['id'], confidence='low',
                       message='Possible owner to-do (low confidence). Verify before recording an owner wait.',
                       fixes=fixes or [create, 'agent-kit board waiting DELIVERABLE --for owner --reason "<owner to-do>"'])


def lint_repository(data, repository, cwd, timestamp):
    findings = []
    prs = PullRequests(cwd, repository['repository_key'])
    goals = data['goals']
    outside = store.outside_recipients(data['items'].values(), data.get('repository', {}).get('outside_people', []))
    for deliverable, item in sorted(data['items'].items()):
        identifier = store.goal_id(item)
        if identifier not in goals:
            findings.append(dict(code='unlinked_deliverable' if identifier is None else 'dangling_deliverable',
                                 deliverable=deliverable, goal_id=identifier,
                                 message='Deliverable needs a saved goal link.',
                                 fixes=[f'agent-kit board goal attach OPEN_GOAL_ID {deliverable}']))
        if item['status'] == 'blocked' and any(re.search(r'\b(?:superseded|parked)\b', row['text'], re.I)
                                               for row in item['blockers']):
            findings.append(dict(code='supersession_recorded_as_blocker', deliverable=deliverable, goal_id=identifier,
                                 message='Blocker mentions supersession or parked work. Verify its disposition.',
                                 fixes=[f'agent-kit board show {deliverable}']))
        for finding in wait_findings(item, timestamp, prs):
            findings.append(dict(finding, deliverable=deliverable, goal_id=identifier))
        if item['status'] != 'done':
            for blocker in item['blockers']:
                if blocker.get('resolved_at'):
                    continue
                if blocker.get('kind', 'legacy') == 'legacy':
                    findings.append(dict(code='untyped_blocker', deliverable=deliverable, goal_id=identifier,
                                         message='Record the blocker as an owner, outside person, CI, time or dependency wait.',
                                         fixes=[f'agent-kit board show {deliverable}']))
            waits = [*item['blockers'], item['owner_wait']]
            if any(row and not row.get('resolved_at') and
                   (row.get('default_check_in') or not row.get('next_check_in_at')) for row in waits):
                findings.append(dict(code='default_wait_check_in', deliverable=deliverable, goal_id=identifier,
                                     message='Using the default check-in. Record an explicit interval if needed.',
                                     fixes=[f'agent-kit board show {deliverable}']))
        wait = item['owner_wait']
        if (item['status'] != 'done' and wait
                and store.wait_recipient_identity(wait['for'], repository, outside) is None):
            findings.append(dict(code='unknown_wait_recipient', deliverable=deliverable, goal_id=identifier,
                                 message='Wait recipient matches no project owner, owner alias or outside person.',
                                 fixes=[f'agent-kit board show {deliverable}']))
    for members, items in store.goal_groups(data, synthesize=False):
        goal = store.combined_goal(members, items)
        for finding in goal_findings(goal, items, repository):
            findings.append(dict(finding, goal_id=goal['id']))
    return {**repository, 'findings': findings, 'unavailable_pr_checks': prs.unavailable}


def report(directory, all_repositories, timestamp):
    if all_repositories:
        return {'repositories': [
            lint_repository(store.migrate(data), data['repository'], data['repository']['cwd'], timestamp)
            for data in store.discovery(directory, configured_owner=store.configured_owner_name)]}
    root, _, repository = store.context(Path.cwd())
    data = store.read_board(directory, repository['repository_key'])
    return lint_repository(store.migrate(data) if data else {'items': {}, 'goals': {}},
                           repository, root, timestamp)


def emit(result, as_json):
    if as_json:
        print(json.dumps(result, ensure_ascii=False))
        return
    repositories = result.get('repositories', [result])
    if not repositories:
        print('No known work boards.')
    for repository in repositories:
        print(f"{repository['project']} ({repository['repository_key']}, {repository['cwd']})")
        for finding in repository['findings']:
            scope = [f'{key}={finding[key]}' for key in ('goal_id', 'deliverable', 'step_id', 'question_id')
                     if finding.get(key) is not None]
            if 'pr_number' in finding:
                scope.append(f"{finding['pr_repository']}#{finding['pr_number']}")
            print(f"  {finding['code']} ({', '.join(scope)}): {finding['message']}")
            for fix in finding['fixes']:
                print('    ' + fix)
        if not repository['findings']:
            print('  No findings.')
        if repository['unavailable_pr_checks']:
            print(f"  Could not verify {repository['unavailable_pr_checks']} PR reference(s).")
