# Architecture

This page is the map of pr-duet: what it does and never does, the pipeline from a PR URL to a posted review, which module owns each step, and what lands on disk. Read it first after the README, then open the topic page or module it points you to.

## Goal and scope

pr-duet replaces a manual loop: start a Claude session, start a Codex session, copy each review into the other until they agree, paste the result into the PR. One command runs both reviewers on the PR, lets them cross-examine each other's findings, and posts one GitHub review with inline comments from the user's own `gh` account.

pr-duet does:

- Review the PR diff with both CLIs in a disposable, detached worktree at the PR head.
- Run cross-examination rounds until no finding is open or the round cap is hit. See [review-protocol.md](review-protocol.md).
- Render one review deterministically, with no model in the loop. See [rendering.md](rendering.md).
- Keep every brief, raw transcript and decision on disk, so a surprising comment can be traced.

pr-duet never does:

- Edit, commit or push. The reviewers are read-only by policy, a pre-run hook, a worktree tripwire and a transcript scan. These layers mostly detect rather than prevent; see the known gap in [guards.md](guards.md).
- Approve or request changes on the user's own PR. A PR whose author is in `self_logins` always gets a `COMMENT` review, and `--event approve|request-changes` on it is a usage error (`run._review`, `run._post`, `run._choose_event`).
- Post twice for one head without `--force`. The review marker `<!-- pr-duet head=<sha>` is checked before the run starts and again right before posting, under a per-head lock (`forge.has_marker`, `run._publish`).
- Run the PR's own agent config, hooks or MCP servers. The PR's `.claude/ .codex/ .agents/ .mcp.json` are stripped from the worktree, and every git call on the clone and worktree disables git hooks. See [guards.md](guards.md).
- Post anything when a guard fires. Every guard raises an abort before the post step, and the run exits 1.

## Pipeline

`cli.main` parses the command and loads the config, then calls `run.review` or `run.post`. The flowchart below is `run._review` and `run._post`.

```mermaid
flowchart TD
  A["pr-duet review PR"] --> B["parse target, trust host,<br/>pin gh account, gh pr view"]
  B --> C{"usage checks:<br/>own PR event, --yes/--event, TTY"}
  C -- fail --> X2["exit 2"]
  C --> D{"head already has<br/>a pr-duet marker?"}
  D -- "yes, no --force" --> X3["exit 3"]
  D -- no --> E["take run-dir .lock,<br/>read existing PR comments"]
  E --> F["resolve clone, fetch refs/pull/N/head,<br/>verify head sha and base"]
  F --> G["detached worktree in temp dir:<br/>strip agent config, copy trusted files,<br/>write .pr-duet/diff.patch"]
  G --> H{"diff empty or<br/>secret in diff?"}
  H -- yes --> X1["abort, exit 1"]
  H -- no --> I["round 1: Claude and Codex<br/>in parallel, independently"]
  I --> J{"open findings<br/>and rounds left?"}
  J -- yes --> K["round k: each side judges the other's<br/>findings and answers verdicts on its own"]
  K --> J
  J -- no --> L["render both styles,<br/>secret scan of the review"]
  L --> M{"--dry-run?"}
  M -- yes --> N["print review, save dry-run.json, exit 0"]
  N -.-> P["later: pr-duet post PR<br/>--event, --style"]
  P --> Q
  M -- no --> O{"gate: own PR = COMMENT,<br/>--yes = --event, else prompt"}
  O -- skip --> X0["exit 0, nothing posted"]
  O --> Q["post lock: recheck marker and head,<br/>post review (422: comments folded into body)"]
  Q --> Z["print review URL, exit 0"]
```

Every round is followed by the worktree tripwire, and every reviewer call by the transcript scan; any hit aborts with exit 1. After the run, success or failure, the worktree is removed (unless `--keep`), the reviewers' private gh config dirs are deleted, and the run lock is released.

`pr-duet post` reads the review a `--dry-run` saved for the PR's current head, scans it for secrets again, and posts it unchanged, or in the other style with `--style`. It runs no reviewer. If the head moved since the dry run, it finds no saved review and exits 1.

## Module map

All modules live under `src/pr_duet/`.

| Module | Owns |
| --- | --- |
| `cli.py` | argparse for `review`, `post`, `check`, `show`, `install-skills`; config load and CLI overrides; the `check` and `show` commands. |
| `install.py` | `pr-duet install-skills`: copies or links the packaged skills into Claude Code's skills directory, or removes them. See [Skills](#skills). |
| `run.py` | Orchestration: target and gate checks, locks, clone resolution, rounds, render, dry run, posting, `run.json`, exit codes, signal handling. |
| `config.py` | `Config` defaults, loading `config.toml`, validation, CLI overrides, default tool allow and deny lists, `[gh_accounts]` and `[repos]` lookups. |
| `forge.py` | Everything that talks to GitHub through `gh`: target parsing, host trust, account pinning, PR info, existing comments, write checks, marker, post. See [github.md](github.md). |
| `checkout.py` | Clone cache, PR fetch, detached worktree, agent-config strip, trusted-file copy, `.pr-duet/` inputs, fingerprint tripwire, worktree cleanup. |
| `briefs.py` | Round-1, cross-examination and correction briefs, filled from the templates in `prompts/`; sanitizes PR text and comments. |
| `prompts/` | `round1.md`, `cross.md`, `correction.md`: `string.Template` texts the briefs fill in. |
| `protocol.py` | The `pr-duet.findings.v2` and `pr-duet.cross.v2` schemas, their dataclasses and strict parsing. See [review-protocol.md](review-protocol.md). |
| `state.py` | `ReviewState`: the deterministic finding lifecycle and stop condition. |
| `priors.py` | pr-duet's own earlier inline comments as priors: building them with their thread replies, reading a comment's level and claim, and what `run.json` keeps of each. See [review-protocol.md](review-protocol.md#earlier-pr-duet-findings). |
| `render.py` | Deterministic review body and inline comments in the `facts` and `full` styles; folding comments into the body. See [rendering.md](rendering.md). |
| `diff.py` | New-side line map of the unified diff, and anchoring of findings onto it. |
| `scans.py` | Secret scan (diff and rendered review) and mutating-command scan of reviewer transcripts. See [guards.md](guards.md). |
| `hook.py` | The `PreToolUse` hook both reviewers run, the settings and `-c` override that install it, and the log of shell commands it lets Codex run. See [guards.md](guards.md). |
| `runners/base.py` | `Runner` protocol, `Result`, `RunnerError`, the watchdog, JSON extraction, the cache environment. See [runners.md](runners.md). |
| `runners/claude.py` | Claude Code headless runner: start, resume, cancel, transcript parsing. |
| `runners/codex.py` | Codex CLI headless runner, the listing that disables Codex MCP servers, and `as_the_hook_saw`, which matches a command Codex redacted to the one the hook logged. |

| `skills/` | The two Claude Code skills, shipped inside the wheel. The repository root's `skills` is a symlink to this directory. See [Skills](#skills). |

The skills:

- `skills/pr-duet/SKILL.md` is a thin Claude Code skill. It runs `pr-duet review` in the background, relays the result, and uses `--dry-run` then `pr-duet post` on someone else's PR. It never reviews or posts by itself.
- `skills/pr-duet-loop/SKILL.md` runs pr-duet repeatedly on the user's own PR, with fresh subagents fixing findings, committing and pushing between reviews, then posts one final review. After two reviews in a row with only P2 findings (`triage=<n>`), the main session triages them: it fixes the real defects, skips nits, and asks the user when unsure.

## Skills

The skills live in `src/pr_duet/skills/`, so the wheel carries them with no build-time include and an editable install finds them at the same path inside the clone. `install.package_skills` is that directory, resolved from `install.py` itself.

`pr-duet install-skills` writes each `skills/<name>/` to `<claude dir>/skills/<name>`, where `<claude dir>` is `$CLAUDE_CONFIG_DIR` if set, else `~/.claude`. It needs no config, so it runs even when `config.toml` is invalid.

- Default: copy. The copy is made in a hidden staging directory next to the target, gets a marker file `.installed-by-pr-duet`, and is then renamed into place, so a failed copy never leaves a half-written skill.
- `--link`: a symlink to the package's skill directory. With an editable install that is the clone, so edits to the skill take effect at once.
- `--uninstall`: removes each target that pr-duet wrote.

A target counts as pr-duet's when it is a directory with the marker, or a symlink to this package's skill directory or to any directory named `<name>` inside a directory named `skills` whose `SKILL.md` front matter says `name: <name>` (a link into another clone, such as one made by hand with `ln -sfn` before this command existed). Anything else at a target path, a dangling link included, is the user's. When any target is the user's, the command prints each such path, changes nothing, and exits 1. It prints one line per skill otherwise.

## Checkout and inputs

`run._resolve_clone` picks the git clone the worktree is added to:

1. `--repo-dir`, used even when its `origin` does not match the PR (a warning is printed).
2. Else the current directory, when its `origin` names the PR's host, owner and repo in any letter case (`checkout.origin_matches`). An SSH alias such as `github.com-work` counts as `github.com`.
3. Else a blobless cache clone made with `gh repo clone`, under `<artifacts root>/clones/<owner>__<repo>`, or `clones/<host>/<owner>__<repo>` for a host other than `github.com` (`checkout.ensure_clone`). An existing cache clone is fetched instead.

`checkout.fetch_pr` fetches `refs/pull/N/head` and the base branch from `origin`. The run aborts if the fetched head differs from the sha `gh` reported, or if the base sha is still not reachable after one extra fetch. `checkout.prune_own` then deregisters pr-duet worktrees whose directory is gone; it never runs `git worktree prune` across the board.

The worktree is a fresh private directory from `tempfile.mkdtemp(prefix="pr-duet-<N>-<head12>-")`, so two runs never share one. A sibling `<worktree>.caches` directory, outside the fingerprinted tree, takes the reviewers' tool caches and `codex-hook.jsonl`, the hook's log of the shell commands it let Codex run. `checkout.prepare` then:

- Adds a detached worktree at the head sha.
- Refuses a head that already contains `.pr-duet`, or any path component that starts with `-`.
- Strips the PR's agent config; see [guards.md](guards.md).
- Copies the `[repos."<owner>/<repo>"].link` paths from `trusted_clone` (skipped when the network is off); see [guards.md](guards.md).
- Writes `.pr-duet/diff.patch` (base...head, with a pinned diff format so line numbers match GitHub's) and `.pr-duet/commits.txt`.
- With `--since <sha>`, also writes `.pr-duet/delta.patch` and `.pr-duet/delta-commits.txt` for the brief's focus section; see [Since an earlier head](review-protocol.md#since-an-earlier-head). Without a usable `since` there is no section; the review is the same full review.

Every git call through `checkout.git` runs with `core.hooksPath=/dev/null`; see [guards.md](guards.md).

On exit, success or failure, `checkout.remove_worktree` removes the worktree and its caches directory. `--keep` leaves both in place and prints a warning that credential copies remain there.

## Artifacts and run.json

The artifacts root is `--out-dir`, else `$XDG_CACHE_HOME/pr-duet`, else `~/.cache/pr-duet` (`run.artifacts_root`). Each run writes to `<root>/<host>/<owner>__<repo>/<N>/<head12>/`, with host, owner and repo in lower case. The run directory is set to mode 0700.

| Path | Content |
| --- | --- |
| `run.json` | The full run record, described below. |
| `review.md` | The review in the selected style, as posted or as it would be posted. |
| `dry-run.json` | The review a `--dry-run` printed, in both styles. Only `pr-duet post` reads it, and a later `review` run leaves it alone. |
| `round<k>/<side>/` | `brief.md`, `raw.jsonl` (the CLI's raw output) and `doc.json`. A `correction/` or `fresh/` subdirectory holds a correction turn or a fresh session after a failed resume. |
| `.lock` | The run lock, holding the pid of the run. |
| `gh-*/` | The reviewers' private gh config dir with the run's token. Removed when the run ends. |

`run.json` records `status` (`running`, `printed`, `skipped`, `posted`, or `aborted: <reason>`), `started`, `target`, `pr`, the effective `config`, `directions`, `pr_comments` (counts and the write check used), `checkout` (clone, worktree, removed paths, warnings), `scope` (`{"mode": "delta", "since": <sha>}` when the brief has the focus section, else `{"mode": "full", "since": null}`), `refusals`, per-round per-side `rounds` (brief and raw paths, the parsed doc, seconds, commands, tools, session id, refused calls, model), `state` (each finding carries `held_back`: true when it settled agreed or disputed but `ReviewState.posted()` leaves it out, as a repeat of a declined prior that is not an agreed P0), `priors` (each earlier pr-duet inline finding: `id`, `path`, `line`, `level`, `confirmed`, `claim`, `url`, `status`, `reply_excerpt` and `carried`), `review`, `styles`, `blocking_only` and `followups` (each style's blocking-only variant and the follow-ups it leaves out, for `post --blocking-only` and `post --followups`), `log` and `post` (event, style, URL, comment count). `run._Run.save` rewrites it after the PR comments are read, after checkout, after each round, after rendering, at the final status and on any abort, so a crashed run can be inspected. `pr-duet show` prints the latest run's `review.md` and finding table.

Two locks guard a head:

- The run lock `.lock` in the run directory, created with `O_EXCL` (`run._take_lock`). A second run of the same head under the same root exits 1 with the lock path. A lock whose pid no longer exists is taken over.
- The post lock, an `flock` on `<cache root>/pr-duet/locks/<host>__<owner>__<repo>__<N>__<head>.lock` (`run._post_lock`). It ignores `--out-dir`, so every run of the user's on one head shares it. The marker and head re-check and the post happen under it.

## Failure handling

Nothing is posted unless a row says the run goes on or posts.

| Failure | Behaviour |
| --- | --- |
| Bad flag, invalid config, approve/request-changes on own PR, `--yes` without `--event`, no TTY on someone else's PR without `--yes` or `--dry-run`, no or unknown answer at the gate | Exit 2. |
| Head already has a pr-duet review, at start or right before posting | Exit 3; `--force` posts again. |
| PR host has no `gh` login, or no token for the `[gh_accounts]` user | Exit 1 before the run starts. |
| PR is closed or merged, at `review` or at `post` | Exit 1 before the marker check; `--force` goes ahead. |
| Run lock held by a live process | Exit 1 with the lock path. A dead holder's lock is taken over. |
| Existing PR comments or thread resolution unreadable | The run goes on without them, or with every thread treated as maybe resolved; stderr says so. |
| Head moved between `gh` and the fetch, base unreachable, head contains `.pr-duet` or an option-like path, empty diff | Abort, exit 1. |
| Secret in the diff | Abort before any model sees it. |
| A reviewer fails or times out | The other side is cancelled; both transcripts are scanned and the tripwire runs, so a write is named first. Exit 1. |
| Invalid findings or cross document | One correction turn in the same session, then abort. |
| Resume fails | Fresh session with the round-1 brief and the exchange so far, only when the resumed session produced no output and did not time out; otherwise abort. |
| Mutating command, disallowed tool, child agent, more than `max_refusals` refused calls, or a worktree change | Abort, exit 1. See [guards.md](guards.md). |
| Secret in the rendered review | Abort; the review stays in `review.md` or `run.json` for inspection. The message names `review.md` when the printed style holds the hit, else `run.json` and the first key whose variants hold it (`styles`, `blocking_only`, `followups`). |
| Head moved during the review | Abort at the post step. |
| Ctrl-C, SIGTERM or SIGHUP | Both reviewers cancelled, worktree removed, lock released, `run.json` marked `aborted: interrupted`, exit 1. |
| GitHub rejects the inline comments with 422 | Posted once more with the comments folded into the body. |
| Any other post failure | Exit 1; the rendered review stays in `review.md`. No marker was posted, so a plain rerun works. |
| Worktree removal fails | Warning on stderr only. |

CLI exit codes (`run.EXIT_*`):

| Code | Meaning |
| --- | --- |
| 0 | Posted, printed by `--dry-run`, or skipped at the gate. `check`, `show` and `install-skills` succeeded. |
| 1 | Failure; nothing posted. `install-skills` found a target it did not write, or could not write one. |
| 2 | Usage error. |
| 3 | This head already has a pr-duet review. |

## Configuration and CLI

The README owns user-facing configuration and usage: every config key, every flag, and examples. This page does not repeat them.

Precedence is CLI flag, then config file, then built-in default. `config.load_config` reads `$XDG_CONFIG_HOME/pr-duet/config.toml` or `~/.config/pr-duet/config.toml` over the `Config` defaults and validates it. An unknown key or a bad value is a usage error. `cli.main` then applies the `review` flags through `config.apply_overrides`, which validates again. `--style` is resolved in `run._review`: the flag, else `style_own` or `style_others`.

## GitHub Actions readiness

No Action ships. The design keeps one possible through these constraints:

- Without a TTY, a PR whose author is not in `self_logins` needs `--yes --event <e>` or `--dry-run`. Put the token's login in `self_logins` so the bot's own PRs get the automatic `COMMENT` review.
- An exported `GH_TOKEN` (or `GITHUB_TOKEN`) for a `github.com` or `*.ghe.com` PR pins the account by itself, and `[gh_accounts]` is skipped.
- The reviewers authenticate with `ANTHROPIC_API_KEY` and `OPENAI_API_KEY`.
- `--no-network` keeps the reviewers air-gapped; nothing defaults it off in CI, so pass it.
- `--out-dir "$RUNNER_TEMP/pr-duet"` moves the artifacts and the clone cache. The post lock stays under the cache root.

The README has the full command.
