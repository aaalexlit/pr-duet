# pr-duet developer docs

These pages explain how pr-duet works and why it is shaped the way it is. The top-level [README](../README.md) covers install, configuration and usage. Start with architecture, then open only the page for the part you are changing. The code and tests are the source of truth; when you change behavior a page describes, update the page in the same change.

| Page | What it covers | Read it before you change |
| --- | --- | --- |
| [architecture.md](architecture.md) | What pr-duet does and never does, the pipeline, the module map, checkout, artifacts and `run.json`, locks, failure handling, exit codes | Anything that spans modules, `run.py`, `cli.py`, `checkout.py` |
| [review-protocol.md](review-protocol.md) | Briefs, cross-examination rounds, verdicts and responses, the finding lifecycle, the two JSON documents, the review bar, origin, the round cap | `briefs.py`, `protocol.py`, `state.py`, `prompts/` |
| [runners.md](runners.md) | How Claude Code and Codex are launched, parsed, resumed and corrected; allow and deny lists; Codex MCP preflight; data access; `pr-duet check` | `runners/`, the `[claude]` and `[codex]` config |
| [guards.md](guards.md) | The read-only invariant: threat model, worktree preparation, secret scans, the pre-run hook, the transcript scan, the tripwire, air-gapped mode, the known gap | `hook.py`, `scans.py`, any guard or abort path |
| [github.md](github.md) | Accounts and tokens, hosts, existing PR comments, the gate, the idempotency marker, dry run then `post`, diff anchoring, posting | `forge.py`, `diff.py`, the post path in `run.py` |
| [rendering.md](rendering.md) | Levels, `full` and `facts` styles, pre-existing findings, body and inline templates, HTML markers | `render.py` |
