---
name: o
description: Owner walk-through of this project's work board. Validates every open goal, deliverable and question against live state, then goes through the items that need the owner one at a time, keeping open decisions on Work Board.
disable-model-invocation: true
argument-hint: "[goal or deliverable to start with]"
---

# /o — owner walk-through

`/o` walks through the open items on this project's Work Board. The typed command and the Work Board button follow the same steps. Reconcile the board, then cover **one owner item per turn**. Never call a blocking question tool during this walk-through.

If `agent-kit` is unavailable on PATH, use the absolute launcher from the kickoff for every agent-kit command.
After each successful CLI answer, send the asker or their Lead the question ID and decision once. Confirmed plugin answers already attempt delivery.

## Phase 1 — Check the board

Do this quietly. Don't ask the owner anything yet.

1. Read the board from this project:
   - `agent-kit board goal list --json`;
   - `agent-kit board list --json`;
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
5. Keep the agenda in your working context. If there are no owner items, end the turn with a short summary of meaningful fixes and any Later count. Sum `derived.scheduled_count` once per open deliverable across open goals. Keep individual Later entries and lint details private.

## Phase 2 — Walk through, one item at a time

1. Pick only the current item. Follow the Owner questions rule for recording decisions. Reuse its existing open question, or file one on the source deliverable. Use `board ask ... --with-owner` or `board with-owner DELIVERABLE QUESTION_ID` before presenting it. Preserve the recorded question, choices, required notes and answer routing.
2. Put the walkthrough in the active owner question's card. For guided-setup consent and informational items, use the plain-chat paths below. Read the current item with `agent-kit board show DELIVERABLE --json` and use its `item.updated_at` for `agent-kit board question-context DELIVERABLE QUESTION_ID --if-updated-at ITEM_REVISION --json`. Pass the context JSON on stdin. Include:
   - `summary` with the decision, why it matters and the recommendation in up to 1000 characters of plain text.
   - `optionNotes` with up to six `{ "optionId": "...", "note": "..." }` entries for the concrete consequences. Use the exact recorded choice text as the ID and up to 500 characters for each note. Preserve any consequences already recorded by the asker.
   - `sources` with up to eight known Board references when they support the decision. Use `{ "kind": "project|goal|deliverable|attachment", "ref": "GLOBAL_ID", "label": "..." }` with one actual kind per entry. Use only verified reference IDs. Put supporting web and repository file links in the original question when filing it. Links already there carry through to the walkthrough card.

   Use current context when it already explains the decision and consequences. After publishing, check that the board projects the new context for this question. If the item changed, reread it before deciding whether it still needs context. If context is unavailable, the card still shows the recorded question. Include any essential missing detail in chat.

   When the card has current context, use one sentence pointing to it. If the answer goes to another agent, the sentence can say to answer in the card, then say `continue` here. Finish with the exact plain-text line below, replacing both placeholders with the filed question's IDs. Use one reference, at the end of the final message, with no tool call after it.

   ```text
   Work Board walk-through · DELIVERABLE/QUESTION_ID
   ```

   The plugin uses that reference to show the same Board question in the orchestrator's chat at turn end. The owner can answer in the inline row or in Queue. End the turn.

   For an informational item, use plain chat and finish with the exact line `Say continue for the next Work Board item.` For the guided-setup consent `design-enrollment` / `q-design`, give only the supported card link or locator Work Board → Queue → project → `design-enrollment` → `q-design`. Use the same plain-chat ending and leave the consent prompt and choices in Queue.
3. On the next turn, read the current question from Work Board before acting. An answer from the row or Queue is already recorded. If the owner gives an explicit decision in chat and the question is still unanswered, use `board answer DELIVERABLE QUESTION_ID --text "DECISION" --by "PROJECT OWNER"`, with the exact recorded choice when required. Once handled, use `board resolve` or `board ask --follow-up`. Route a follow-up that needs the owner with `board with-owner`.
   - If the owner asks a question or raises an objection, answer it and stay on this item. Refresh the card context if the explanation belongs with the existing decision. File a follow-up when new information changes the decision. End the turn with the current question reference.
   - If the owner says to skip, leave the question unanswered and move to the next item on this turn. A skipped item returns on the next `/o`.
4. Once the owner decides, act right away:
   - update other board state as needed with `board next`, `board goal park|reopen|step`, or `board goal done GOAL --owner-approval "/o <date>: <decision>"`;
   - start any work the decision authorizes, following the routing rules;
   - if the decision gives the owner something to do (send a message, run a query, approve later), record it with `board waiting DELIVERABLE --for owner --reason "TO-DO"` so it shows under "Waiting on you" and comes back at the next `/o`. When the owner names an earliest date or time, add `--not-before YYYY-MM-DD` or `--not-before YYYY-MM-DDTHH:MM` here or on `board ask`. Use `--question q-N` or `--pr N` when the wait depends on that question or PR. One marker per deliverable, so combine the owner's to-dos for the same deliverable into one reason;
   - save any draft the owner has to send or use (a message, a query) to a file under `agent-kit evidence path <deliverable> --create`, then reference that path in the reason. Never leave a draft only in the chat;
   - confirm in one line. If there is a next item, present only that item on this turn and end with its question reference or the plain-chat ending.

   Do not prepare later items while the current one is open.
5. If the owner says stop or writes something unrelated, end the walk-through. Leave the remaining items as they are.

## Wrap-up

When the walk-through ends, make any board writes before your final message. Summarize only the items covered, with their decisions and next actions. For `design-enrollment` / `q-design`, keep the summary locator-only. Include the owner's recorded to-dos and draft file paths. Give a count of unvisited items and leave their details on Work Board:
- skipped items show up again on the next `/o`;
- dispatched work reports back through the board.

## Limits

- A decision covers exactly what the owner chose. Merges, releases, deploys and other gated stages still need their own explicit approval and the repository's rules.
- Keep the project's privacy rules in questions too. For example, a project board can omit private metrics.
- Only walk through the project you're in. Another project's items belong to that project's orchestrator.
