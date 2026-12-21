import type { JsonObject } from '../src/contract.ts';

const stamp = '2026-01-02T03:04:05Z';
const owner = { kind: 'person', id: 'owner-id', name: 'owner' };
const origin = { host: 'host-alpha', repository: 'repository-beta', instance: 'machine-alpha', remote_id: 'remote-1' };

export function fixture(style: 'orchestrator' | 'project' | 'kit' = 'project'): JsonObject {
  const item: JsonObject = {
    deliverable: 'deliverable-beta', title: 'Review the fixture', goal: 'Fixture review', worktree: '/fixture/checkout',
    branch: 'fixture', owner: 'owner', role: null, next: null, status: 'planned', done_at: null,
    blockers: [], checklist: [], pr: null, jobs: [], claim: null, design: null, created_at: stamp,
    updated_at: stamp, activity: [], global_id: 'item-id', origin,
    owner_wait: { for: 'owner', reason: 'Review the fixture', since: stamp, global_id: 'wait-id', origin },
    questions: [{
      id: 'q-1', text: 'Ready to review?', choices: [], free_text_allowed: true,
      asked_by: 'owner', asked_at: stamp, global_id: 'question-id', origin,
      answer: { text: 'Ready', by: 'partner', at: stamp, global_id: 'answer-id', origin },
    }],
  };
  const board: JsonObject = {
    version: 1, items: { 'deliverable-beta': item },
    repository: {
      repository_key: 'a'.repeat(64), project: 'project-beta', cwd: '/fixture/checkout', project_owner: 'owner',
    },
  };
  if (style !== 'orchestrator') {
    board.version = 2;
    board.goals = {
      'goal-beta': {
        id: 'goal-beta', title: 'Fixture review', implicit: false, created_at: stamp, updated_at: stamp, steps: [],
        closure: null, prior_closures: [], parked: null, global_id: 'goal-id', origin,
      },
    };
    item._goal_id = 'goal-beta';
  }
  if (style === 'kit') {
    board.schema_version = 1;
    board.ext = { 'x-fixture': { metadata: [null, 8, true, 'unknown', { notes: 'preserve this' }] } };
    item.owner_identity = owner;
    item.owner_wait = {
      for: 'owner', reason: 'Wait for owner review', since: stamp, global_id: 'wait-id', origin,
      recipient_identity: { kind: 'role', role: 'owner' },
    };
  }
  return structuredClone(board);
}

export function historicalActors(): JsonObject {
  const board = fixture('kit');
  const item = (board.items as Record<string, JsonObject>)['deliverable-beta'];
  const question = (item.questions as JsonObject[])[0];
  item.owner_identity = { kind: 'legacy', raw: 'Example assignee' };
  item.claim = { by: 'Example claimant', note: '', since: stamp, by_identity: { kind: 'agent', id: 'old-agent' } };
  question.asker_identity = { kind: 'agent', id: null };
  question.recipient_identity = { kind: 'outside', name: 'Example reviewer' };
  question.asked_by_identity = { kind: 'agent', id: 'old-agent' };
  (question.answer as JsonObject).by_identity = { kind: 'owner', name: 'Example owner' };
  (question.answer as JsonObject).recorded_by = { kind: 'role', role: 'lead' };
  question.preview = { port: 4100 };
  return board;
}
