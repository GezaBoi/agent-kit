---
name: o
description: Owner walk-through of this project's work board. Validates every open goal, deliverable and question against live state, then goes through the items that need the owner one at a time, keeping open decisions on Work Board.
disable-model-invocation: true
argument-hint: "[goal or deliverable to start with]"
---

# /o — owner walk-through

`/o` walks through the open items on this project's Work Board. First reconcile the board, then walk the owner through what needs them, **one item at a time**. The command can be sent by the plugin or by the owner.

If `agent-kit` is unavailable on PATH, use the absolute launcher from the kickoff for every agent-kit command.
After each successful CLI answer, send the asker or their Lead the question ID and decision once. Confirmed plugin answers already attempt delivery.

## Phase 1 — Check the board

Do this quietly. Don't ask the owner anything yet.

1. Read the board from this project:
   - `agent-kit board goal list --json`;
   - `agent-kit board list --json` (keep the resolved `viewer` for recording any owner to-dos);
   - `agent-kit board lint`;
   - `agent-kit board check --stale`.
2. Check each open goal, deliverable, unresolved question and "waiting" marker (`owner_wait`) against live evidence before trusting it:
   - the assigned agents (`paseo` status and last activity);
   - the PR and branch state (`gh pr view`, whether the branch is merged);
   - the latest board activity;
   - what was already said in this chat.

   A question or wait with `derived.scheduled: true` belongs in Later. Leave it out of triage,
   follow-up, and escalation until activation, including when a stale goal points to it.
   Check independent active work on the same deliverable as usual.

   With more than about eight items, send the evidence gathering to a Scout subagent. Keep only its per-item verdicts.
3. Verify and reconcile stale-check and lint findings, then record each fix on the board. Verify low-confidence owner to-dos before recording them.
   - record progress that actually happened;
   - once the promised outcome is complete, run `agent-kit board done DELIVERABLE` before archiving its agent. The board updates linked goal steps automatically. If the promise includes shipment, keep the deliverable and its owner active with release as the next action until the release ships.
   - clear a "waiting" marker whose reason no longer holds, for example a PR it waits on has merged. Use `board start`, `board done` or `board block` with the true state;
   - acknowledge `open` questions with `board seen DELIVERABLE QUESTION_ID`. Triage those and existing `seen` questions with `board answer ... --text` within authority or `board with-owner DELIVERABLE QUESTION_ID` for owner decisions. For the canonical `design-enrollment` / `q-design` guided-setup consent, keep the Phase 1 agenda entry locator-only: do not copy the question prompt or consent choices from the card or `owner_wait` reason. Point to Work Board → Queue and identify the project, `design-enrollment` card, and `q-design` question; link the card wherever supported;
   - resolve handled answers with `board resolve ... --note`. Follow up on unanswered questions that still need a decision. For an obsolete unanswered question, answer with the reason if free text is allowed, then resolve. If no recorded choice applies, log why and leave it unanswered;
   - restart or re-dispatch stalled work that is within your authority.

   Record and route any new deliverable question that needs the owner on its source deliverable.
4. Refresh `board goal list --json` and run `board check --stale` before asking owner questions. Use the stale check's
   results for the stale-goal slots. Exclude schedule-only goals from those slots.
   Build the agenda in this order:
   1. question rows in each goal’s `owner_waits` (rows with a `question_id`), oldest `since` first;
   2. goals with no movement for 5 days or more;
   3. goals with no movement for 2 days or more;
   4. other goals or deliverables that need an owner decision.

   Include independent to-dos from the goal's `owner_waits` rows without a `question_id` when the corresponding deliverable has `derived.waiting_on_you: true`. Leave out items that need nothing from the owner. If the owner passed an argument, put that goal or deliverable first.
5. Write a short check summary:
   - meaningful fixes to active work, one line per completed fix. Keep Later
     lint details private. If the check also led to an independent fix, report
     the fix itself;
   - the agenda as a numbered list, one line per item;
   - a single Later count when nonzero. Sum `derived.scheduled_count` once per open
     deliverable across open goals. Keep Later entries out of the agenda.

   Post it right before the first item's brief. Do all checking and fixing before it, so no tool call comes between the summary and the first question. If the agenda is empty, end your turn with the summary.

## Phase 2 — Walk through, one item at a time

For the current item only:

For the canonical guided-setup consent card `design-enrollment` / `q-design`, do not call the question tool or repeat the prompt in chat. Point the owner to that card, using a supported card link or the locator Work Board → Queue → project → `design-enrollment` → `q-design`. This applies in Phase 2 even when `owner_wait` contains the full prompt. End the turn so the owner can answer it on Work Board.

Follow the Owner questions rule on each turn. Record each owner decision on its deliverable and route it with `board ask ... --with-owner` or `board with-owner` before presenting it. Reuse an existing question. Use a blocking question tool only when the question is filed and the turn's origin confirms that the owner's own chat message started it. A queued plugin prompt, the text `/o` alone, and an unclear origin are insufficient. Otherwise point to the Board question in your final message and end the turn. For informational steps without a Board question, use plain chat and end the turn.

If the blocking question tool is available and allowed, write the brief as normal text immediately before calling it, with no intervening tool calls. Make the question stand on its own.

1. Call the question tool with **exactly one question, about this item only**. Never put several agenda items in one call. Never ask several questions in one call.
   - The brief, at most 8 lines:
     - what the item is and why it matters;
     - where it really stands, with the evidence;
     - your recommendation: what problem it solves, whether it fixes the cause or only patches a symptom, and what happens if the owner says no.
   - The question text repeats the core in 2–4 short lines (the point, the recommendation and the decision needed), so it reads on its own.
   - Option descriptions state what happens after each choice.
   - Options: 2–3 concrete choices, with your recommended choice first and marked "(Recommended)". Use recorded choices when required. Then "Skip for now".
   - End the question text with "(or type a question)". The free-text answer is how the owner asks back.
   - The header is the item's short name, at most 12 characters.
2. If the answer is a question, an objection, a request to explain, or unclear:
   - investigate first if you need to;
   - answer in text immediately before the new question, and repeat the core of the answer in the new question text;
   - start the new question with what is new ("You asked X: …"), and change the options when what you now know changes them. Never repeat the previous question with the same options.

   Repeat until the owner decides or skips. Leave skipped questions unanswered. There is no limit on rounds. Depth on one item beats speed through the list.
3. Once the owner decides, act right away:
   - if the board question is unanswered, record the decision with `board answer DELIVERABLE QUESTION_ID --text "DECISION" --by "PROJECT OWNER"`, using the exact recorded choice when required. Once handled, use `board resolve` or `board ask --follow-up`. Route a follow-up that needs the owner with `board with-owner`;
   - update other board state as needed with `board next`, `board goal park|reopen|step`, or `board goal done GOAL --owner-approval "/o <date>: <decision>"`;
   - start any work the decision authorizes, following the routing rules;
   - if the decision gives the owner something to do (send a message, run a query, approve later), record it with `board waiting <deliverable> --for "<resolved viewer>" --reason "<the to-do, with any time window>"` so it shows under "Waiting on you" and comes back at the next `/o`. When the owner names an earliest date or time, add `--not-before YYYY-MM-DD` or `--not-before YYYY-MM-DDTHH:MM` here or on `board ask`. Use `--question q-N` or `--pr N` when the wait depends on that question or PR. One marker per deliverable, so combine the owner's to-dos for the same deliverable into one reason;
   - save any draft the owner has to send or use (a message, a query) to a file under `agent-kit evidence path <deliverable> --create`, then reference that path in the reason. Never leave a draft only in the chat;
   - confirm in one line;
   - move to the next item.

   Do not prepare later items while the current one is open.
4. If the owner says stop, or writes something unrelated, end the walk-through. Leave the remaining items as they are.

## Wrap-up

Make all board writes first, so the wrap-up is your final message of the turn with no tool call after it. Otherwise Paseo collapses it. Post a compact table with one row per item: the item, the decision (or "skipped"), and the board change or work you started. For `design-enrollment` / `q-design`, keep the row locator-only and do not reproduce the consent prompt or choices; use Work Board → Queue → project → `design-enrollment` → `q-design` or a supported card link. Then list the owner's to-dos as recorded on the board, with each draft's file path. If a to-do is not on the board, record it first. Then list what is still open and when it will come back:
- skipped items show up again on the next `/o`;
- dispatched work reports back through the board.

## Limits

- A decision covers exactly what the owner chose. Merges, releases, deploys and other gated stages still need their own explicit approval and the repository's rules.
- Keep the project's privacy rules in questions too. For example, a project board can omit private metrics.
- Only walk through the project you're in. Another project's items belong to that project's orchestrator.
