# Token Policy

Never wait inside a model turn: dispatch a notifier and end the turn. Keep contexts small; hand off long-lived leads near 200k tokens with a concise checkpoint and full safety prelude. Targeted tests while iterating; one full project gate on the final tree. At most two review rounds, then escalate. Verify live Git/remote state only when a decision depends on it. Prefer one blocking call for a long command to repeated short polling.
