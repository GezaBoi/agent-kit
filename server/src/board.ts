import { normalize, object } from './contract.ts';
import type { Json, JsonObject } from './contract.ts';

export interface BoardRecord { key: string; payload: string }
type Location = (string | number)[];
interface Placement { path: Location; key: string }
export interface DecomposedBoard {
  shape: string;
  records: Map<string, BoardRecord>;
  placements: Placement[];
}

export class BoardConflict extends Error {
  readonly keys: string[];

  constructor(keys: Iterable<string>) {
    super('board_conflict');
    this.keys = [...new Set(keys)].sort();
  }
}

export function decompose(board: JsonObject, source: string): DecomposedBoard {
  const placements: Placement[] = [];
  const records = new Map<string, BoardRecord>();

  function split(value: JsonObject, path: Location, kind: string, localKey: Location) {
    const key = typeof value.global_id === 'string'
      ? normalize(['global', value.global_id])
      : normalize(['local', source, kind, ...localKey]);
    const payload = { ...value };
    const children = { owner_wait: 'wait', outside_wait: 'outside-wait', answer: 'answer' };
    for (const [field, childKind] of Object.entries(children)) {
      if (object(payload[field])) {
        split(payload[field], [...path, field], childKind, [...localKey, field]);
        delete payload[field];
      }
    }
    if (Array.isArray(payload.questions)) {
      payload.questions.forEach((question, index) => {
        if (!object(question)) return;
        const id = typeof question.id === 'string' ? question.id : index;
        split(question, [...path, 'questions', index], 'question', [...localKey, 'questions', id]);
      });
      // Placement owns the question order and count. The record owns item fields.
      delete payload.questions;
    }
    const encoded = normalize(payload);
    if (records.has(key)) throw new BoardConflict([key]);
    records.set(key, { key, payload: encoded });
    placements.unshift({ path, key });
  }

  const envelope = { ...board };
  for (const field of ['items', 'goals']) {
    const entries = board[field];
    if (!object(entries)) continue;
    for (const [id, value] of Object.entries(entries)) {
      if (object(value)) split(value, [field, id], field, [field, id]);
    }
    envelope[field] = {};
  }
  return { shape: normalize({ envelope, placements: placements as unknown as Json }), records, placements };
}

export function compose(shape: string, records: ReadonlyMap<string, JsonObject>): JsonObject {
  const { envelope, placements } = JSON.parse(shape) as { envelope: JsonObject; placements: Placement[] };
  for (const { path, key } of placements) {
    const record = records.get(key);
    if (!record) throw new Error('board_record_missing');
    const copy = structuredClone(record);
    if (path[0] === 'items' && path.length === 2) copy.questions = [];
    let parent: JsonObject | Json[] = envelope;
    for (const part of path.slice(0, -1)) {
      parent = Array.isArray(parent) ? parent[Number(part)] as JsonObject : parent[String(part)] as JsonObject | Json[];
    }
    const slot = path[path.length - 1];
    if (Array.isArray(parent)) parent[Number(slot)] = copy;
    else Object.defineProperty(parent, slot, { value: copy, enumerable: true, writable: true, configurable: true });
  }
  return envelope;
}

export function mergeShapes(previous: string, incoming: string): string {
  const prior = JSON.parse(previous) as { envelope: JsonObject; placements: Placement[] };
  const next = JSON.parse(incoming) as typeof prior;
  if (normalize(prior.envelope) !== normalize(next.envelope)) throw new BoardConflict([]);
  const merged = new Map(prior.placements.map(placement => [JSON.stringify(placement.path), placement]));
  for (const placement of next.placements) {
    const path = JSON.stringify(placement.path);
    const old = merged.get(path);
    if (old && old.key !== placement.key) throw new BoardConflict([old.key, placement.key]);
    merged.set(path, placement);
  }
  return normalize({
    envelope: prior.envelope,
    placements: [...merged.values()].sort((a, b) => a.path.length - b.path.length) as unknown as Json,
  });
}
