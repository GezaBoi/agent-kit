# Owner questions

File every owner decision on its deliverable with `agent-kit board ask ... --with-owner`, or file it with `board ask` and send the question ID to the Orchestrator for routing. End the turn so agent messages and callbacks can start new turns while the decision is pending.

Use a blocking in-chat question tool, such as Claude's `AskUserQuestion` or Codex's synchronous `request_user_input`, only if the owner's own chat message started the current turn. Even then, file the Board question first so it survives if the owner leaves. Never call a blocking question tool in a turn started by an agent message, callback, reminder or schedule, or when the turn source is unclear. If the board is unavailable, surface the blocker through the Orchestrator and end the turn.
