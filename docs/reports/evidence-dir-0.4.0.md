# Evidence directory 0.4.0 validation

Durable evidence belongs in committed reports or an external evidence directory.
Worktrees remain disposable. Evacuation moves non-disposable ignored data;
reproducible ignored environments remain for archive deletion and are inventoried
with sizes and nearest lockfile/HEAD in manifest comments.

## Review

One adversarial round: Code Reviewer, codex/gpt-6.1-sol, full-access, medium;
Paseo agent `00000000-0000-4000-8000-000000000002`.
Fixed nested secret-name matching, destination symlink validation, and copied-data
and directory durability before source deletion. The review's suggested explicit
command byte cap was not adopted: the requested 50 GB cap applies to janitor runs.
Dry-run janitor plans honor it too.

Owner-directed policy refinements: SSH key basenames replace broad `id_*`;
`.env.example`, `.env.sample`, `.env.template` are allowed templates. Built-in
secret patterns apply only to regular file basenames, never directories or
symlinks. Links move as links and are never followed; regular files inside the
selected tree are checked independently. Overlay `never_evacuate` still applies
to files, directories and links.

## Read-only live checks

All live checks used `worktrees evacuate <path> --dry-run` and a temporary copy
of the private project overlay via `AGENT_KIT_CONFIG_HOME`. Evidence destinations
were temporary directories. Real overlays were never modified. Initial checks
correctly refused process and secret blockers, informing the owner's policy
refinements. Final estimates:

- `/Users/me/.paseo/worktrees/example-project/sample-a`: 86,423 candidate files / 1.764 GB; 4.992 GB disposable retained for archive deletion.
- `/Users/me/.paseo/worktrees/example-project/sample-b`: 70 files / 0.001 GB; 0.843 GB disposable retained.

Default regenerable components include `uv-cache`, `.uv-cache`, `site-packages`,
`__pypackages__`, `.venv`, `venv`. `preserve` wins. Names like `private-uv-cache`
do not match an exact default component unless descendants match or an overlay
explicitly marks them disposable. Caches and virtualenvs must not be written into
the evidence directory; `UV_CACHE_DIR` remains at its shared default.

No live evacuation, archive, tag, push or merge was performed.

Final live run: both commands exit 0 with no blockers, using temporary config
`/tmp/agent-kit-evidence-example`.

## Gates

- Final Python suite: `python3 -m unittest discover -s tests -q`, 124 tests passed.
- Focused evidence suite: 12 tests passed, covering path validation, CLI creation,
  rename and simulated cross-device copy, manifest and lockfile provenance,
  hash-verification failure retaining source, secret policy, links, blockers and
  recheck, space refusal, auto-evacuation gating, byte cap, dry runs and archive.
- `sh tests/test-pr-watch.sh`: passed.
- `git diff --check`: clean.
