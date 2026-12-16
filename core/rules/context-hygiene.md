# Context hygiene

- Never write ad-hoc scripts that import the repository's own source modules (e.g. tsx/ts-node/python one-offs importing app code). Use the repository's declared entry points (package.json scripts, repo CLIs, Makefile/justfile targets) and shell tools. If a needed entry point is missing, report it instead of improvising.
- Before starting headed/UI work that needs the screen, check `agent-kit heavy status` holds.
- Class slots are authoritative. Submit tests, typechecks and lint as `unit-test`, builds as `next-build`, and dependency installs as `install`. Reserve `batch` for multi-hour sweeps. Use `heavy status --ticket ID` when a wait needs diagnosis.
- Before queueing a heavy job, check that the step's inputs exist and its arguments parse (files, bundles, result paths), so a queued slot isn't wasted on an instant failure.
- Run tests/builds quiet and failures-only: pytest `-q --tb=short` (`-x` while iterating), Vitest summary/dot reporter, Jest `--silent`, Playwright `--reporter=line`, and xcodebuild through a failure filter that preserves its exit status. Prefer the overlay's repository quiet/agent mode.
- Run long or verbose commands with `agent-kit run-quiet [--tail N] [--log PATH] [--label NAME] -- <command> [args...]`: retain full output in a file, show only status and a bounded failure tail. Read more only on failure with grep or ranged reads.
- Read ranges around relevant symbols. Never read large/generated lockfiles, snapshots, fixtures or minified/dist files whole. Do not reread files already in context unless changed.
- Bound searches to paths/globs excluding dist/build/node_modules/vendor; use `rg -m N`/`--max-count` or `| head`. Never use `ls -R` or unbounded find.
- Start with `git diff --stat`, then targeted hunks. Use `gh run view --log-failed`; avoid full `gh pr view` comment dumps unless needed.
- Always filter and cap Paseo agent/schedule lists. Never read agent timelines to check progress; use completion notifications.
- Prefer file plus grep. For material above ~20k tokens with many calls ahead, delegate to one read-only agent using exact Paseo profile `Reader`, labels `role=Reader` and the deliverable, and work from its summary; retain existing delegation authority limits.
