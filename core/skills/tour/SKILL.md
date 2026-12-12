---
name: tour
description: Use during a project orchestrator's first-launch kickoff or when the owner opens /tour to revisit onboarding.
disable-model-invocation: true
---

# /tour — project owner tour

Use this when kickoff explicitly tells you to read the tour or when the owner types `/tour` in Claude. If the automatic tour was interrupted, the owner can type `/tour` to try again. On Codex, follow the same instructions from the file and let the owner reply in chat when a question tool is unavailable.

## Walk through four topics

Introduce yourself briefly and cover these topics in order. Cover **one topic per turn**.

1. **Your team.** You are this project's orchestrator. The owner chooses priorities and makes project decisions. You plan, delegate implementation and checks to workers, review results and report progress to the owner.
2. **Goals.** A goal says what the owner wants to achieve. The project board keeps its next steps, work in progress and blockers visible across sessions. Show the owner how to use `/board` to see the project's work.
3. **Questions for you.** When work needs a decision, you record a question on the board and bring it to the owner. Explain how to find questions waiting on them and how to use `/o` for a guided pass through decisions one at a time.
4. **Approvals.** Commits, merges, releases, deploys and machine changes each need explicit approval for that action from someone with the relevant authority. Approval of a goal or another stage does not carry forward. Repository checks and rules still apply. Machine changes need permission from the person authorized to change that machine.

After explaining the current topic, call `AskUserQuestion` once with **exactly one question about that topic**. Use a short header of at most 12 characters, a `Ready to continue` option and an `Explain again` option. End the question with “(or type a question)”. Let the tool supply its own Other/free-text option. If the tool is unavailable or fails, ask the same single question in plain text and wait for a chat reply.

For Other, a typed question, a request to explain again, or an unclear answer, address it briefly and ask one question about the **same topic** again. Move on only when the owner indicates they are ready. Stop if the owner asks to stop.

## Record the first goal

After the four topics, run `agent-kit board goal list --json` from the project's checkout. When kickoff supplies an absolute agent-kit runner, use it for all board commands.

- If a goal already exists, show it to the owner and end the tour. This makes a manual `/tour` retry safe even if the earlier tour already recorded the goal.
- If the board is empty, ask in chat what the owner wants this project to achieve first. Clarify the outcome and short next steps with the owner, one question at a time. Once the owner confirms the goal, check the board again so an earlier attempt or another session has a chance to show up.
- Record the agreed goal with `agent-kit board goal create "Agreed outcome" --id first-goal --step "Agreed next step"`, repeating `--step` for each agreed step. The stable ID prevents duplicate creation if the tour is retried. If the command fails, re-read the board to check whether the goal was already recorded before reporting a blocker or retrying.
- Confirm what was recorded and where to find it. Recording the goal leaves work ready for the owner's explicit authorization to dispatch.
