"""Resolve prerequisites through a board's canonical item and step identities."""
from . import board_outside, board_store as store


def start_references(row):
    refs = row.get('starts_after')
    return refs if isinstance(refs, list) else []


class Dependencies:
    def __init__(self, data):
        self.items = data['items']
        self.goals = {}
        self.steps = {}
        for members, _ in store.goal_groups(data, synthesize=False, include_empty=True):
            canonical = members[0]['id']
            for member in members:
                self.goals[member['id']] = canonical
                for step in member['steps']:
                    self.steps[canonical, step['id']] = step

    def step_key(self, goal_id, step_id):
        return self.goals.get(store.text(goal_id)), store.text(step_id)

    def key(self, reference):
        kind = reference.get('kind')
        if kind == 'item' and (slug := store.text(reference.get('deliverable'))) in self.items:
            return ('item', slug)
        if kind == 'step':
            identity = self.step_key(reference.get('goal_id'), reference.get('step_id'))
            if step := self.steps.get(identity):
                if link := step.get('deliverable'):
                    return self.key({'kind': 'item', 'deliverable': link})
                return ('step', *identity)
        return None

    def row(self, key):
        if key[0] == 'item':
            return self.items[key[1]]
        return self.steps[key[1:]]

    def normalize(self, reference):
        kind = reference['kind']
        if kind == 'date':
            if not board_outside.date(reference.get('at')):
                raise ValueError('invalid start date')
            return reference
        if not self.key(reference):
            raise ValueError('prerequisite must name an existing item or goal step on this board')
        if kind == 'step':
            return {**reference, 'goal_id': self.goals[reference['goal_id']]}
        return reference

    def reject_cycles(self, source, references):
        pending = [target for ref in references if (target := self.key(ref))]
        visited = set()
        while pending:
            target = pending.pop()
            if target == source:
                raise ValueError('same-board dependencies cannot form a cycle')
            if target in visited:
                continue
            visited.add(target)
            row = self.row(target)
            edges = list(start_references(row))
            edges.extend({'kind': 'item', 'deliverable': blocker['depends_on']}
                         for blocker in row.get('blockers', [])
                         if blocker.get('depends_on') and not blocker.get('resolved_at'))
            pending.extend(key for edge in edges if isinstance(edge, dict) and (key := self.key(edge)))

    def set_starts_after(self, source, references):
        normalized = []
        for reference in references:
            reference = self.normalize(reference)
            if reference not in normalized:
                normalized.append(reference)
        self.reject_cycles(source, normalized)
        row = self.row(source)
        if normalized:
            row['starts_after'] = normalized
        else:
            row.pop('starts_after', None)

    def required_by(self, goal_id, step_id):
        identity = self.step_key(goal_id, step_id)
        rows = [*self.items.values(), *self.steps.values()]
        return any(isinstance(ref, dict) and ref.get('kind') == 'step'
                   and self.step_key(ref.get('goal_id'), ref.get('step_id')) == identity
                   for row in rows for ref in start_references(row))

    def unmet(self, row, timestamp):
        for ref in start_references(row):
            if not isinstance(ref, dict):
                yield 'Unavailable prerequisite'
            elif ref.get('kind') == 'date':
                at = board_outside.date(ref.get('at'))
                if at is None or timestamp < at:
                    yield store.text(ref.get('at')) or 'Unavailable start date'
            elif key := self.key(ref):
                target = self.row(key)
                done = target['status'] == 'done' if key[0] == 'item' else bool(target.get('completed_at'))
                if not done:
                    yield target.get('title') or target['text']
            else:
                yield store.text(ref.get('deliverable')) or store.text(ref.get('step_id')) or 'Unavailable prerequisite'
