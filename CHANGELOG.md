# Changelog

## 0.1.1 — 2026-11-09

Heavy runner and doctor discover machine-local scheduler configuration, with
explicit environment precedence and direct fallback. Config/registry and release
locations respect XDG directories; explicit agent-kit overrides still win.
Doctor reports the resolved heavy mode and unusable scheduler configurations.
The companion machine scheduler now bridges memory-heavy work to legacy lockf
callers during migration (implementation lives in the Dev repository).

## 0.1.0 — 2026-11-09

Initial portable rules, overlay validation, deterministic adapters, pinned sync,
shared/private visibility, common-directory registry and worktree hook chaining,
doctor, PR notifier, heavy runner and safety-prelude checkpoint tool. No project
rollout, daemon installation or profile changes.
