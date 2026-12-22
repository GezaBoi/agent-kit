import { hasHandle, unsafeText } from './board-contact.ts';
import { declaredRecord, mirrorFieldHasHandle, object, unsafeMirrorField } from './contract.ts';
import type { JsonObject } from './contract.ts';
import type { Sql } from './sql.ts';

export async function organizationHandles(db: Sql, org: string) {
  return new Set((await db.all('SELECT handle FROM accounts WHERE org = ?', org)).map(row => String(row.handle)));
}

export function publicDisplayName(name: string, handles: ReadonlySet<string>) {
  return unsafeText(name, handles) ? 'Name withheld' : name;
}

export function questionWithheld(question: JsonObject, handles: ReadonlySet<string>) {
  return unsafeMirrorField(question, handles, 'StoredQuestion');
}

export function mirrorProjection(board: JsonObject, handles: ReadonlySet<string>, erase = false) {
  const scan = erase ? mirrorFieldHasHandle : unsafeMirrorField;
  const unsafeKey = erase ? hasHandle : unsafeText;
  const result = erase ? { ...board } : declaredRecord(board, 'StoredBoard');
  let withheld = false;
  for (const [field, definition] of [['items', 'StoredItem'], ['goals', 'StoredGoal']] as const) {
    const entries = board[field];
    if (!object(entries)) continue;
    result[field] = Object.fromEntries(Object.entries(entries).flatMap(([key, value]) => {
      if (!object(value)) { withheld = true; return []; }
      const { questions, ...rest } = value;
      if (unsafeKey(key, handles) || scan(rest, handles, definition)) {
        withheld = true;
        return [];
      }
      const visible = erase ? { ...value } : declaredRecord(value, definition);
      if (Array.isArray(questions)) {
        visible.questions = questions.flatMap(question => {
          if (!object(question) || scan(question, handles, 'StoredQuestion')) { withheld = true; return []; }
          return [erase ? question : declaredRecord(question, 'StoredQuestion')];
        });
      }
      return [[key, visible]];
    }));
  }
  for (const [field, value] of Object.entries(board)) {
    if (field === 'items' || field === 'goals') continue;
    if (!scan({ [field]: value }, handles, 'StoredBoard')) continue;
    if (erase && field === 'repository' && object(value)) {
      // These four fields are required by the stored Board schema.
      const required: JsonObject = { repository_key: '0'.repeat(64), project: 'Withheld', cwd: '/', project_owner: 'Withheld' };
      result.repository = Object.fromEntries(Object.entries(value).flatMap(([key, child]) => {
        if (!scan({ [key]: child }, handles, 'Repository')) return [[key, child]];
        return Object.hasOwn(required, key) ? [[key, required[key]]] : [];
      }));
    } else delete result[field];
    withheld = true;
  }
  return { board: result, withheld };
}
