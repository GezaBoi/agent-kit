"""Reconcile conflicting owner questions and queue at most one agent prompt per check."""
from datetime import datetime, timedelta
from pathlib import Path
import subprocess
import sys
from uuid import uuid4

from . import agent_liveness, board_outside, board_store as store, machine, notifications


def unanswered_target(item, reference):
    return bool(reference and any(
        row['id'] == reference and unanswered(row) and not board_outside.active(row)
        for row in item['questions']))


def linked_target(item):
    reference = (item.get('owner_wait') or {}).get('question_id')
    return reference if item['status'] != 'done' and unanswered_target(item, reference) else None


def eligible(question):
    return unanswered(question) and question.get('with_owner_at') and not board_outside.active(question)


def candidate(item, question):
    reference = linked_target(item)
    return reference if reference != question['id'] and eligible(question) else None


def unanswered(question):
    return question['answer'] is None and not question.get('resolution')


def aware_date(value):
    try:
        return datetime.fromisoformat(value).utcoffset() is not None
    except (TypeError, ValueError):
        return False


def valid(check):
    return (isinstance(check, dict) and check.get('state') in ('checking', 'confirmed', 'unconfirmed', 'no_agent')
            and isinstance(check.get('reference'), str) and aware_date(check.get('since'))
            and aware_date(check.get('deadline')) and isinstance(check.get('_generation'), str)
            and ('note' not in check or isinstance(check['note'], str)))


def retained(item, question):
    check = question.get('agent_check')
    if valid(check) and check.get('_owner') == item.get('owner'):
        return check
    return None


def current(item, question):
    return retained(item, question) if candidate(item, question) else None


def make_check(item, reference, timestamp, timeout, state):
    return {'state': state, 'reference': reference, 'since': store.iso(timestamp),
            'deadline': store.iso(timestamp + timeout), '_owner': item.get('owner'), '_generation': uuid4().hex}


def project(item, question, timestamp):
    reference = candidate(item, question)
    if reference is None:
        return None
    check = retained(item, question)
    if check is None:
        if 'agent_check' in question and not valid(question['agent_check']):
            stamp = store.iso(timestamp)
            return {'state': 'unconfirmed', 'reference': reference, 'since': stamp, 'deadline': stamp}
        return None
    result = {key: value for key, value in check.items() if not key.startswith('_')}
    result['reference'] = reference
    if result['state'] == 'checking' and timestamp >= datetime.fromisoformat(result['deadline']):
        result['state'] = 'unconfirmed'
    return result


def reconcile(item, timestamp, timeout, activity=None, *, begin=True, confirmed_question=None, before=None):
    """Update an item under the Board transaction, reserving nothing until the worker."""
    changed = False
    pending = False
    owner = item.get('owner')
    evidence = (activity or {}).get(notifications.agent_id(owner), {})
    no_agent = not owner or evidence.get('archived')
    target = linked_target(item)
    previous_target = linked_target(before) if before else None
    ended = (target and previous_target and target != previous_target
             and not unanswered_target(item, previous_target))
    for question in item['questions']:
        qualifies = target and eligible(question)
        is_target = target == question['id']
        if ended or not qualifies or (is_target and retained(item, question) is None):
            if unanswered(question) and 'agent_check' in question:
                del question['agent_check']
                changed = True
        if not qualifies or is_target:
            continue
        if store.scheduled_projection(timestamp, question)['scheduled']:
            continue
        if question['id'] == confirmed_question:
            question['agent_check'] = {**make_check(item, target, timestamp, timeout, 'confirmed'),
                                       'note': 'Handed back after the outside answer'}
            changed = True
            continue
        check = retained(item, question)
        if check is None:
            if not begin:
                continue
            damaged = 'agent_check' in question and not valid(question['agent_check'])
            state = 'no_agent' if no_agent else 'unconfirmed' if damaged else 'checking'
            check = make_check(item, target, timestamp, timeout, state)
            question['agent_check'] = check
            changed = True
        if check['state'] == 'checking':
            if no_agent or timestamp >= datetime.fromisoformat(check['deadline']):
                check['state'] = 'no_agent' if no_agent else 'unconfirmed'
                changed = True
            else:
                pending |= not check.get('_attempted_at')
    return changed, pending


def timeout():
    return timedelta(minutes=machine.board_question_check_minutes())


def launch(root, repository_key):
    # The plugin's writes have an RPC deadline. Admission and agent probing happen
    # after commit in a detached worker, with the stale sweep able to restart it.
    subprocess.Popen([sys.executable, '-m', 'tools.board_question_check', str(root), repository_key],
                     cwd=Path(__file__).resolve().parents[1], start_new_session=True,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def reserve(directory, repo, root, common):
    jobs = []
    with store.transaction(directory, repo, root, common, preserve_repository=True) as data:
        stamp = store.now()
        for item in data['items'].values():
            for question in item['questions']:
                check = current(item, question)
                if (check and check['state'] == 'checking' and not check.get('_attempted_at')
                        and not store.scheduled_projection(stamp, question)['scheduled']
                        and stamp < datetime.fromisoformat(check['deadline'])):
                    # Reserve before calling Paseo. An interrupted or uncertain send
                    # is not retried. The question becomes actionable at the deadline.
                    check['_attempted_at'] = store.iso(stamp)
                    jobs.append((item['deliverable'], question['id'], dict(check)))
    return jobs


def question_check(data, deliverable, question_id, timestamp):
    item = (data or {}).get('items', {}).get(deliverable)
    if item is None:
        return None
    question = next((row for row in item['questions'] if row['id'] == question_id), None)
    if question is None or store.scheduled_projection(timestamp, question)['scheduled']:
        return None
    check = current(item, question)
    return check if check and timestamp < datetime.fromisoformat(check['deadline']) else None


def set_no_agent(directory, repo, root, common, deliverable, question_id, attempt):
    with store.transaction(directory, repo, root, common, preserve_repository=True) as data:
        check = question_check(data, deliverable, question_id, store.now())
        if check == attempt:
            check['state'] = 'no_agent'
            data['items'][deliverable]['updated_at'] = store.iso(store.now())


def deliver(root, key):
    root, common, repo = store.context(Path(root))
    if repo['repository_key'] != key:
        raise ValueError('repository changed before agent check delivery')
    directory = store.board_directory()
    jobs = reserve(directory, repo, root, common)
    directory_evidence = agent_liveness.read_agent_activity(
        notifications.agent_id(check['_owner']) for _, _, check in jobs)
    agents = {}
    for deliverable, identifier, check in jobs:
        owner = notifications.agent_id(check['_owner'])
        if owner not in agents:
            try:
                agents[owner] = notifications.inspect(owner, timeout=2)
            except notifications.ProbeError:
                agents[owner] = None
        agent = agents[owner]
        if (notifications.archived(agent) or directory_evidence.get(owner, {}).get('archived')
                or (agent is None and owner not in directory_evidence)):
            set_no_agent(directory, repo, root, common, deliverable, identifier, check)
            continue
        data = store.read_board(directory, key)
        if question_check(data, deliverable, identifier, store.now()) != check:
            continue
        guard = f'--if-check {check["_generation"]}'
        question = next(row for row in data['items'][deliverable]['questions'] if row['id'] == identifier)
        workflow = store.unanswered_question_workflow(data, deliverable, question)
        target = linked_target(data['items'][deliverable])
        message = f'Work Board {deliverable}: {identifier} is open but you are waiting on {target}. '
        confirm = f'`agent-kit board confirm {deliverable} {identifier} {guard}`'
        if workflow:
            message += f'Confirm it with {confirm} from the deliverable repository so the owner can decide the {workflow}.'
        else:
            resolve = f'`agent-kit board resolve {deliverable} {identifier} --note "REASON" {guard}`'
            message += f'From the deliverable repository, resolve it with {resolve} or confirm it with {confirm}.'
        try:
            subprocess.run(['paseo', 'send', owner, message, '--behavior', 'queue', '--no-wait'],
                           cwd=root, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=5, check=False)
        except (OSError, subprocess.TimeoutExpired):
            pass


if __name__ == '__main__':
    deliver(*sys.argv[1:])
