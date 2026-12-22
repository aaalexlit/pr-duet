# pr-duet

Claude Code and Codex review one pull request, cross-examine each other's findings until they agree or a round cap is hit, and one GitHub review with inline comments lands on the PR from your own `gh` account. Works from any repository.

How it works: [docs/](docs/README.md) covers the architecture, review protocol, runners, guards, GitHub side and rendering.

## Install

Requires Python 3.11+ via [uv](https://docs.astral.sh/uv/), plus `git`, `gh` (logged in), `claude` and `codex` on `PATH`.

```bash
uv tool install git+https://github.com/aaalexlit/pr-duet.git
pr-duet install-skills   # the /pr-duet and /pr-duet-loop Claude Code skills, into ~/.claude/skills (or $CLAUDE_CONFIG_DIR/skills)
pr-duet check            # gh reads GitHub as each [gh_accounts] user; each reviewer answers a one-line brief
```

To upgrade, run `uv tool upgrade pr-duet`, then `pr-duet install-skills` again so the skills match the new version. `install-skills` overwrites only what it wrote: when a skill directory of the same name is already there and pr-duet did not write it, it names the path, changes nothing and exits 1. `pr-duet install-skills --uninstall` removes what it wrote, nothing else.

Optional: Claude reads Linear through its own Linear connector. To give Codex the same read access, add Linear's MCP server to Codex once; `pr-duet check` lists the Codex MCP tools a run keeps on, or names the server when it is missing:

```bash
codex mcp add linear --url https://mcp.linear.app/mcp
codex mcp login linear
```

### Contributors

To fix pr-duet itself, say when a review blocks on a bug, install from a clone instead. The commands are the same, and edits to the code and the skills take effect without reinstalling:

```bash
git clone https://github.com/aaalexlit/pr-duet.git
cd pr-duet
uv tool install --editable .     # replaces the installed pr-duet
pr-duet install-skills --link    # symlinks the skills to the clone, replacing the copies install-skills wrote
pr-duet check
```

`uv run pytest -q` runs the tests and `uv run ruff check src tests` lints. [docs/](docs/README.md) explains how pr-duet works.

## Configure

`~/.config/pr-duet/config.toml` (or `$XDG_CONFIG_HOME/pr-duet/config.toml`). Every key is optional.

```toml
self_logins = ["me", "me-work"]   # PRs by these logins get an automatic COMMENT review
max_rounds = 4            # review, judge, respond, re-judge
min_confidence = 0.5
timeout_min = 20          # per reviewer call
max_refusals = 5          # per reviewer and run: calls the pre-run hook refuses before the run aborts
effort = "high"
network = true            # false = air-gapped reviewers (Read/Glob/Grep only, codex read-only sandbox, every Codex MCP server off)
style_own = "full"        # comment style on PRs by self_logins: "full" names who found, confirmed and disputed each finding
style_others = "facts"    # and on anyone else's: "facts" posts only the findings, evidence and fixes; --style overrides both

[gh_accounts]             # GitHub owner -> gh user; skipped when GH_TOKEN or GITHUB_TOKEN is exported and the PR is
                          # on github.com (or *.ghe.com), where gh reads them (`check` reads github.com);
                          # GH_ENTERPRISE_TOKEN and GITHUB_ENTERPRISE_TOKEN are dropped: they name no host
                          # the run takes that user's token from gh's store (`gh auth token --user`), or with no
                          # entry and no default the active account's token, read once at the start, and pins it
                          # for its own gh and git calls, so the active gh account is never switched
                          # and a `gh auth switch` elsewhere on the machine cannot change which account posts;
                          # the reviewers get that token, or an exported one, only through a private gh config
                          # dir (none when air-gapped), never as a GH_TOKEN-style variable they could print
default = "me"
"acme-corp" = "me-work"

[claude]
model = ""                # empty = CLI default
# allowed_tools = ["Read", "Glob", "Grep", "Bash(git log:*)"]   # replaces the built-in allowlist
# disallowed_tools = ["Edit", "Write", "NotebookEdit", "Bash(git push:*)"]   # replaces the built-in deny list

[codex]
model = ""
# allowed_tools = ["mcp__linear__get_issue", "mcp__linear__list_comments", "mcp__linear__list_issues"]
#   the default: the Codex MCP tools a networked run keeps on, as exact mcp__<server>__<tool> names (no globs),
#   from servers in ~/.codex/config.toml; every other server and tool is off; [] = none
# sandbox = "danger-full-access"   # only if the macOS seatbelt blocks network under workspace-write; ignored by --no-network (always read-only)

[repos."acme/app"]        # key = <owner>/<repo>; copied (0600) into the review worktree, never with network = false
trusted_clone = "~/src/app"
link = [".env", "config/local.toml", "CLAUDE.local.md", ".claude"]
```

The built-in allowlists suit a Python team that tracks work in Linear and queries Snowflake: both reviewers may read Linear issues, and Claude may run a read-only Snowflake query script. `[claude] allowed_tools` and `[codex] allowed_tools` replace them.

## Use

```bash
pr-duet review https://github.com/acme/app/pull/42                           # own PR: posts a COMMENT review
pr-duet review 42 --dry-run                                                  # number resolves against ./origin; prints instead
pr-duet review <url> --yes --event request-changes                           # someone else's PR, no prompt
pr-duet review <url> --no-network                                            # untrusted author: air-gapped reviewers
pr-duet review <url> --style facts                                           # findings only, nothing about how they were reached
pr-duet review <url> --directions 'Check the new retry loop for lost events'  # tell both reviewers what to pay attention to
pr-duet review <url> --since <sha>                                           # review only what changed since an earlier head
pr-duet post <url> --event approve                                           # post the review the last --dry-run printed, unchanged
pr-duet post <url> --event comment --style full                              # or the dry run's other style
pr-duet post <url> --event comment --blocking-only                           # only the agreed P0 and P1 findings; says the rest was left out
pr-duet post <url> --event comment --followups --force                      # then the rest: what --blocking-only left out
pr-duet show <url>                                                           # last run's review and finding states
```

In Claude Code, `/pr-duet <url>` runs one review and relays the result; on someone else's PR it shows the review first and asks which event to post with. `/pr-duet-loop <url>` works on your own PR: it reviews, has subagents fix the findings, commit and push, and reviews again until nothing is left to fix or its cycle cap is hit, then posts one final review.

`--directions` goes into both reviewers' first brief, apart from the PR body, and is recorded in `run.json`. It only steers their attention: the reviewers look hardest where it points, and the review bar, their tools and their limits stay as they are. Single-quote the text: inside double quotes the shell runs backticks and `$(...)` and expands `$VAR` before pr-duet sees it.

`--since <sha>` is for a follow-up review of a PR that changed after an earlier one. When `<sha>` (a full 40-character hex sha) is an ancestor of the head, the reviewers are scoped to `.pr-duet/delta.patch` (`git diff <sha> <head>`, limited to the PR diff's paths); the whole diff and the checkout stay as context. A new finding must anchor on a line the delta adds that is also in the PR diff (lines that came in from a merge of the base do not count), or, where the delta only removes lines, on the line just before or after the removal. Otherwise (force-push or rebase, `<sha>` equal to the head or unknown, not a full sha, nothing in the PR's paths changed since it, a file deleted, renamed, emptied or put back to its base version since it, a change put back to its base version inside a file the PR still changes, a mode-only or binary change since it, a change since it to a file whose mode the PR changes, pr-duet's earlier comments could not be read) pr-duet warns and reviews the whole diff, and the run still succeeds. `run.json` records the outcome as `scope`.

Exit codes: `0` posted, printed or skipped at the gate · `1` failure (nothing posted) · `2` usage · `3` this head already has a pr-duet review (exit 3; `--force` to post again). A closed or merged PR exits 1 without a review unless `--force` is given; a draft is reviewed as usual.

A run that is sent SIGTERM or SIGHUP (a closed terminal, a stopped background task) cancels both reviewers, removes the worktree and releases its lock like Ctrl-C does; a lock left by a process that no longer exists is taken over on the next run. The marker check is repeated right before posting, under a lock keyed by PR and head (in `~/.cache/pr-duet/locks`) that every run of yours shares whatever its `--out-dir`, so two runs on one head cannot both post. A reviewer call that fails or times out is scanned and fingerprinted all the same, so a write that happened before the failure is named; so is a write by the other reviewer, cancelled for that failure or for Ctrl-C, ahead of the failure that cancelled it. When GitHub rejects the inline comments (422), the review is posted once more with them in the body.

## What it does

1. Reads the PR with `gh pr view` on the PR's own host, as the account `[gh_accounts]` maps its owner to. A host other than github.com is used only when gh already has a login for it. Details: [docs/github.md](docs/github.md).
2. Fetches `refs/pull/N/head` into your clone (the cwd, when its origin is the PR's repo) or a blobless cache clone under `~/.cache/pr-duet/clones/`, adds a detached worktree, strips the PR's `.claude/ .codex/ .agents/ .mcp.json`, copies your trusted config in, and writes `.pr-duet/diff.patch`. Details: [docs/architecture.md](docs/architecture.md).
3. Round 1: both reviewers work in parallel, independently. They get the comments already on the PR from people with write access as already raised, so they do not repeat them; a resolved thread or a claimed fix is checked against the code at head. pr-duet's own earlier inline comments come with the replies in their threads as earlier findings, so a finding the author declined is settled and not raised again. A finding pr-duet posted in the review body has no thread: a PR comment that links that review answers it. Rounds 2+: each side judges the other's findings (`confirm`, `refute`, `downgrade`, `duplicate_of`) and answers verdicts on its own (`hold`, `withdraw`, `accept_downgrade`). Stops when nothing is open or at the cap. Details: [docs/review-protocol.md](docs/review-protocol.md).
4. Renders one review deterministically (P0 security blocking, P1 blocking, P2 non-blocking; disputed findings carry both sides) and posts it with inline comments anchored to the diff. A pre-existing finding, already at base on a function the PR touches, is listed under its own heading, gets no inline comment, and never counts toward the suggested request-changes. A review ends with a line saying that only agreed P0 and P1 findings block merging, and a run that finds nothing posts a one-line note instead of a table. Details: [docs/rendering.md](docs/rendering.md).

Guards: reviewers are read-only. A `PreToolUse` hook refuses a write-shaped shell command, a subagent, or an MCP call outside the allowlist before it runs, and the reviewer gets the reason back; more than `max_refusals` refusals per reviewer abort the run. Behind the hook, the PR's git hooks never run, the diff and the rendered review are scanned for secrets, the worktree is fingerprinted before and after each round, and every command a reviewer ran is scanned for writes, failing closed on anything it cannot prove read-only. Any hit aborts the run with nothing posted. Details: [docs/guards.md](docs/guards.md).

**Known gap (v1):** the guards mostly detect, they do not prevent. The hook refuses what the scan recognises before it runs, but a write the scan misses still runs. Reviewers run with your logged-in `gh`, so a hostile PR could steer one into a mutating call before the scan sees it. Review PRs from authors you trust with network on, and use `--no-network` for anyone else. [docs/guards.md](docs/guards.md#known-gap) lists what remains open and the planned read-only `gh` shim.

## Artifacts

`~/.cache/pr-duet/<host>/<owner>__<repo>/<N>/<head12>/` by default (`$XDG_CACHE_HOME` or `--out-dir` move it; host, owner and repo in lower case, as GitHub ignores their case) holds `run.json` (everything), `review.md` (what was or would be posted), `dry-run.json` (the review the last `--dry-run` printed, which `post` publishes; a later run of the head leaves it alone) and `round<k>/<side>/{brief.md, raw.jsonl, doc.json}`.

## GitHub Actions

Not shipped, designed for: set `GH_TOKEN`, `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`; run `pr-duet review <url> --yes --event comment --no-network --out-dir "$RUNNER_TEMP/pr-duet"`. Without a TTY, a PR whose author is not in `self_logins` needs `--yes --event <e>` (or `--dry-run`); put the token's login in `self_logins` so the bot's own PRs get the automatic COMMENT review.

## License

MIT. See [LICENSE](LICENSE).
