# Suggested role profiles

The shipped role preferences, mixed-provider choices and Claude/Codex fallback chains live in [`../core/routing.toml`](../core/routing.toml). Machine owners can override any role under `[routing.profiles]` in `machine.toml`, using `claude`, `codex`, `mixed` and optional `thinking` values. For example:

```toml
[routing.profiles.Lead]
claude = "opus"
codex = "gpt-6.2-astra"
mixed = "claude"
thinking = "high"
```

The setup preview matches these preferences and fallback chains against the
models Paseo lists as available. It shows the model selected for each role
and why. Agent setup uses `--providers`, which requires a model list for
every selected provider. If a list is missing or has no match for a role,
the preview stops with guidance to check model availability or update routing.
Paseo's model list does not verify subscription access.

Manual machine setup with `--preset` or no provider flag can use the legacy
aliases when a list is unavailable. The preview identifies any such choices.
Agent-kit preserves existing Paseo profiles outside the shipped roles and
reports them as unknown.
