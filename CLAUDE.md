# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A stdlib-only Python 3.11+ CLI (`pr-duet`) that has Claude Code and Codex cross-review a GitHub PR, then posts one review from the user's own `gh` account. Managed with uv, src layout, no runtime dependencies.

## Docs

`docs/` explains how the system works; `docs/README.md` is the index. Read only the page for the area you touch, before changing it. Module docstrings name their page.

- `docs/architecture.md`: pipeline, module map, checkout, artifacts, failure handling, exit codes. Start here.
- `docs/review-protocol.md`: briefs, rounds, verdicts, finding lifecycle, document schemas, review bar.
- `docs/runners.md`: how Claude and Codex are launched, resumed and parsed; allow and deny lists; `pr-duet check`.
- `docs/guards.md`: every layer of the read-only invariant below, and the known gap.
- `docs/github.md`: accounts, hosts, PR comments, gate, marker, posting, anchoring.
- `docs/rendering.md`: review text, levels, styles, templates.

Code and tests win over the docs. When a change alters behavior a page describes, update that page in the same change. User-facing config and usage live in `README.md`, not in `docs/`.

## Commands

- Tests: `uv run pytest -q`. The full suite is ~1600 tests and takes about 3 minutes; run the matching `tests/test_<module>.py` while iterating and the full suite before finishing.
- Install locally: `uv tool install --editable .`, `pr-duet install-skills --link`, then `pr-duet check`. The skills live in `src/pr_duet/skills/` so the wheel ships them; the root `skills` is a symlink to it.
- Lint and format: `uv run ruff check src tests` and `uv run ruff format src tests`. Config is `[tool.ruff]` in `pyproject.toml` (line length 120, rules E4/E7/E9/F/I, E731 ignored under `tests/`). A PostToolUse hook in `.claude/settings.json` formats and lints every `.py` file Claude edits, so lint output after an edit is the hook, not a test.
- No type checker or CI is configured. Do not add config for them unless asked.

## Testing harness

- `tests/fakes/{claude,codex,gh}` are fake executables. Tests prepend them to `PATH` and script each call with `$PR_DUET_FAKE_DIR/<tool>/callN.json`; fake `gh` keeps state in `gh.json` and records posts in `posted.jsonl`. Add tests by scripting the fakes, not by mocking subprocess.
- An autouse fixture in `tests/conftest.py` redirects `tempfile.tempdir` and `XDG_CACHE_HOME` per test. `remote_and_clone` gives a bare origin with `refs/pull/7/head`.
- `tests/test_skill.py` asserts on the text of `skills/pr-duet/SKILL.md` and `README.md`. When behavior changes, update both files in the same change and keep the asserted phrases present.
- In SKILL.md, `--directions` must be quoted with single quotes only (`--directions '<text>'`); double quotes would let user text run backticks and `$(...)`.
- Never write a credential-shaped value whole in a tracked file: an `sk-...` key, an `AKIA...` id, a `Bearer` token, a long value after a key such as `PASSWORD=`, or a private-key header. pr-duet scans each PR's diff for secrets and refuses to review it. Split the value with string concatenation (`"sk-ant-secret-value-" + "1234"`, or adjacent literals) so no line holds it whole, and check that `scan_secrets` on the diff returns `[]`.

## Invariant: reviewers are read-only

Every guard aborts with nothing posted. Do not weaken any layer without updating `docs/guards.md` and the tests:

- Reviewers run in a detached worktree with the PR's `.claude/ .codex/ .agents/ .mcp.json` stripped, and every git call sets `core.hooksPath=/dev/null` (`checkout.py`).
- The worktree is fingerprinted before and after each round, not each call, because both reviewers share one worktree in parallel. Cache env vars send caches to a sibling directory; `python -I` ignores them, so new `__pycache__` dirs holding only `*.pyc` are swept before the after-fingerprint (`checkout.py`).
- `scans.py` scans the diff for secrets before any model sees it, the rendered review before posting, and the transcripts for any write-shaped command. It fails closed on wrappers (`timeout`, `xargs`, `env`, `uv run`, `eval`, `sh -c`, `find -exec`), variable command names, globs, and any `git`/`gh` subcommand outside the read-only allowlist.
- `pr_duet.hook` is a PreToolUse hook run as `/usr/bin/env -i <python> -I -m pr_duet.hook`. Claude gets it via `--settings`; Codex gets it via one `-c hooks={...}` override carrying the trust hash. The hash must be computed with `json.dumps(..., ensure_ascii=False)` to match serde_json, otherwise Codex silently skips the hook. Never write to `~/.codex` and never use `--dangerously-bypass-hook-trust`.
- Where a managed Claude Code policy allows `Bash(*)`, the `--disallowedTools` deny list is the real lock; the allowlist cannot restrict Bash.
- The active `gh` account is never switched. Each run pins one token at the start: the `[gh_accounts]` user's, or with no entry the active account's, read once (`forge.account`).

## Git

- Commit subject: `scope: Sentence-case imperative`, where scope is the module touched (`review`, `render`, `hook`, `checkout`, `scans`, `docs`). Body is plain prose on what was wrong and why the fix is right.
- Feature branches are short kebab-case; PRs are squash-merged into `main`.
- `.claude_docs/`, `.claude_scripts/`, `.claude_logs/` are gitignored local scratch.
