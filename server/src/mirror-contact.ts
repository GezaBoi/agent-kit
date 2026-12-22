import { unsafeText } from './board-contact.ts';
import { declaredRecord, object, unsafeMirrorField } from './contract.ts';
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

export function mirrorProjection(board: JsonObject, handles: ReadonlySet<string>) {
  const result = declaredRecord(board, 'StoredBoard');
  let withheld = false;
  for (const [field, definition] of [['items', 'StoredItem'], ['goals', 'StoredGoal']] as const) {
    const entries = board[field];
    if (!object(entries)) continue;
    result[field] = Object.fromEntries(Object.entries(entries).flatMap(([key, value]) => {
      if (!object(value)) { withheld = true; return []; }
      const { questions, ...rest } = value;
      if (unsafeText(key, handles) || unsafeMirrorField(rest, handles, definition)) {
        withheld = true;
        return [];
      }
      const visible = declaredRecord(value, definition);
      if (Array.isArray(questions)) {
        visible.questions = questions.flatMap(question => {
          if (!object(question) || questionWithheld(question, handles)) { withheld = true; return []; }
          return [declaredRecord(question, 'StoredQuestion')];
        });
      }
      return [[key, visible]];
    }));
  }
  for (const [field, value] of Object.entries(board)) {
    if (field === 'items' || field === 'goals') continue;
    if (unsafeMirrorField({ [field]: value }, handles)) {
      delete result[field];
      withheld = true;
    }
  }
  return { board: result, withheld };
}
