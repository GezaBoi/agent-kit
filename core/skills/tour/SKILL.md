---
name: tour
description: Use during a project orchestrator's first-launch kickoff or when the owner opens /tour to revisit onboarding.
disable-model-invocation: true
---

# /tour — project owner tour

Use this when kickoff explicitly tells you to read the tour or when the owner types `/tour` in Claude. If the automatic tour was interrupted, the owner can type `/tour` to try again. On Codex, follow the same instructions from the file and let the owner reply in chat when a question tool is unavailable.

## Walk through four topics

Cover these topics in order, one at a time. Introduce yourself in the first topic's brief.

1. **Your team.** You are this project's orchestrator. The owner chooses priorities and makes project decisions. You plan, delegate implementation and checks to workers, review results and report progress to the owner.
2. **Goals.** A goal says what the owner wants to achieve. The project board keeps its next steps, work in progress and blockers visible across sessions. Show the owner how to use `/board` to see the project's work.
3. **Questions for you.** When work needs a decision, you record a question on the board and bring it to the owner. Explain how to find questions waiting on them and how to use `/o` for a guided pass through decisions one at a time.
4. **Approvals.** Commits, merges, releases, deploys and machine changes each need explicit approval for that action from someone with the relevant authority. Approval of a goal or another stage does not carry forward. Repository checks and rules still apply. Machine changes need permission from the person authorized to change that machine.

Finish any investigation first. Explain the current topic and why it matters in a plain-text brief of at most 8 lines. Send the brief immediately before `AskUserQuestion`, with no intervening tool calls.

- Make one call with **exactly one question about the current topic**. Repeat the core point and the decision in 2–4 short lines so the question stands on its own. End with “(or type a question)” and use a header of at most 12 characters.
- Start with `Ready to continue` and an option to explain the current topic further. Each option description says what happens next and why it matters, such as moving from goals to ways to answer incoming questions, or seeing an example of a goal and its next step. Let the tool supply its own Other/free-text option.
- For Other, a typed question, a request to explain again, or an unclear answer, stay on the **same topic**. Investigate before writing the new brief if needed. Lead both the brief and the standalone question with the answer or new explanation. Change the options to fit what the owner now knows or still needs, then ask for one decision.
  Never repeat the previous question with the same options.
- If the tool is unavailable or fails, put the same short explanation and single decision in your plain-text reply. Include what each choice leads to and wait for a chat response. Keep follow-ups on the same topic and lead with what is newly explained or answered.
- Move on only when the owner indicates they are ready. Stop if the owner asks to stop.

## Record the first goal

After the four topics, run `agent-kit board goal list --json` from the project's checkout. If the stable command is unavailable during setup, use the fallback in the kickoff.

- If a goal already exists, show it to the owner and end the tour. This makes a manual `/tour` retry safe even if the earlier tour already recorded the goal.
- If the board is empty, ask in chat what the owner wants this project to achieve first. Clarify the outcome and short next steps with the owner, one question at a time. Once the owner confirms the goal, check the board again so an earlier attempt or another session has a chance to show up.
- Record the agreed goal with `agent-kit board goal create "Agreed outcome" --id first-goal --step "Agreed next step"`, repeating `--step` for each agreed step. The stable ID prevents duplicate creation if the tour is retried. If the command fails, re-read the board to check whether the goal was already recorded before reporting a blocker or retrying.
- Confirm what was recorded and where to find it. Recording the goal leaves work ready for the owner's explicit authorization to dispatch.

Put any closing message in your final turn text after all tool calls, including any board checks and writes. Make no tool calls after that message.
