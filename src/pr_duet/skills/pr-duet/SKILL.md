---
name: pr-duet
description: Have Claude Code and Codex cross-review a GitHub pull request until they agree, then post one review from the user's own gh account. Use when the user asks to "pr-duet" a PR, run a duet review, or have both reviewers look at a pull request.
---

# pr-duet

You are the operator. You run one command and relay the result. Never review the diff yourself and never post to the PR yourself; the command does both.

## Run it

```bash
pr-duet review <pr-url | number> [--dry-run] [--yes --event comment|approve|request-changes] [--style facts|full] [--directions '<text>'] [--since <sha>] [--no-network]
```

- A bare number resolves against the current directory's `origin`; from anywhere else pass the PR URL.
- Run it in the background (`run_in_background`): a review is two or more model sessions and takes minutes. Do not poll tightly; report when it finishes.
- On the user's own PR the command posts a `COMMENT` review by itself.
- On someone else's PR it needs a TTY to ask, which a tool call does not have. Pass `--yes --event <e>` only when the user said which event they want in their request; otherwise run `--dry-run`, relay the printed review, ask the user which event to post with, and then run `pr-duet post <pr> --event <e>`. That posts the review the dry run printed, unchanged, whatever a later `review` run of the head rendered; a second `review` run would produce a different one. Exit 3 from `post` means the head got a review meanwhile; exit 1 with "no rendered review" means the head moved since the dry run, so review again.
- `--style` sets how the comments read. `facts` gives each finding, its evidence and the fix, with nothing that says Claude or Codex found it or how they argued it. `full` adds who found and confirmed each finding, the objection and reply on a disputed one, and the run's models and rounds. Without the flag, config `style_own` (default `full`) applies on the user's own PR and `style_others` (default `facts`) on anyone else's. Pass `--style` only when the user said which one they want. On someone else's PR, when you ask which event to post with, also ask whether to post the review as printed or in the other style; `pr-duet post <pr> --event <e> --style <s>` posts the other style the dry run saved. `pr-duet post <pr> --event <e> --blocking-only` posts only the agreed, introduced P0 and P1 findings, with a line that the rest was left out; use it only when the user asks for blocking findings only. `pr-duet post <pr> --event comment --followups --force` then posts only what the blocking-only review left out, when the user wants the rest too; it cannot be combined with `--blocking-only`. Both combine with `--style`; exit 1 with "saved no blocking-only review" or "saved no follow-ups review" means the dry run predates the flag, so review again.
- `--directions '<text>'` tells both reviewers what to pay attention to: an area, a risk, a question to settle. Pass it when the user said what the review should focus on, with their words verbatim. Without such a request, leave it out. Always single-quote the text and write each `'` in it as `'\''`: inside double quotes the shell runs backticks and `$(...)` and expands `$VAR`, so a request such as "check whether `git clean -fdx` is safe" would run that command.
- `--since <sha>` reviews only what changed since an earlier head (a full 40-character sha). Pass it only when the user asked for a follow-up review since a given commit. If the sha is not an ancestor of the head (a force-push or rebase) or cannot be found, a file was deleted, renamed, emptied or put back to its base version since it, a change inside a file was put back to base, a file's mode or binary content changed since it, a file whose mode the PR changes changed since it, or pr-duet's earlier comments cannot be read, the command warns on stderr and reviews the whole diff.
- `--no-network` is the air-gapped mode. Use it when the user says the PR comes from someone they do not trust: with network on, the reviewers run with the user's logged-in `gh` and a hostile PR could steer them.

## Read the result

- Exit 0 and a URL on stdout: posted. Relay the URL.
- Exit 0 after `--dry-run`: the review is on stdout. Relay it verbatim. Findings under `### Pre-existing issues` were already at base: say so when you relay them, and never count them as reasons to request changes.
- Exit 3: this head already has a pr-duet review. Say so; rerun with `--force` only if the user asks.
- Exit 2: usage error; the message says what is missing.
- Exit 1 with "is closed" or "is merged" on stderr: the PR is no longer open, so nothing was reviewed or posted and no artifacts were written. Say so; rerun with `--force` only if the user asks, whatever stderr suggests. `--force` also skips the check for an earlier pr-duet review of this head.
- Exit 1: the run aborted and nothing was posted. The reason is on stderr (secret in diff, tripwire, mutating command, too many refused calls, reviewer failure, head moved). A command the pre-run hook refused never ran and does not abort the run; stderr lists each one. Relay the reason. Artifacts stay under `~/.cache/pr-duet/<host>/<owner>__<repo>/<N>/<head12>/` by default (`$XDG_CACHE_HOME` or `--out-dir` move it) and `pr-duet show <pr>` prints the last run.

## Before the first run on a machine

`pr-duet check` reads GitHub through `gh` as each `[gh_accounts]` user (or the exported token, or the active account), sends a one-line brief to each reviewer with the real flags, and prints `ok` or `FAIL` per account and per side.
