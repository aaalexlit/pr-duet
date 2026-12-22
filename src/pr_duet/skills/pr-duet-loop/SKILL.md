---
name: pr-duet-loop
description: Use when the user wants pr-duet run repeatedly on their own pull request with the findings fixed between reviews - "review, address the findings, review again", a review-fix loop, or /pr-duet-loop. Not for someone else's PR, where nothing can be pushed.
---

# pr-duet review-fix loop

You are the orchestrator. Every review and every fix runs in a fresh subagent (Agent tool, `general-purpose`), so each starts with a clean context. You never read the diff, never review, and never edit code. You read `review.md` and the code it cites only in **Triage**. Otherwise you keep only what the subagents reply. Besides the git and gh setup in **Before cycle 1**, reading an earlier comment in **Triage** and the cleanup in **Finish**, the one command you run yourself is the final `pr-duet post`.

## Arguments

`/pr-duet-loop <pr-url | number> [cycles=10] [rounds=5] [triage=2] [post=yes|no] [focus text]`

- `cycles`: most reviews in the loop. Default 10.
- `rounds`: passed to pr-duet as `--max-rounds`. Default 5.
- `triage`: how many reviews in a row may have only P2 findings before you triage them instead of fixing them all. Default 2. `triage=0` turns triage off, so every P2 finding goes to the fix subagent.
- `post`: whether to post one real review at the end. Default `yes`.
- Focus text: the user's words, kept verbatim as the start of the directions.

Invoking this skill authorizes commits and a non-force `git push origin HEAD:refs/heads/<headRefName>` to the PR's head branch for this run only. Never force-push. Never push to another branch.

## Before cycle 1

1. Resolve the PR's host and account before any `gh` call that sends a request:
   - Set `HOST` locally. For a PR URL, it is the URL's host, such as `github.com` or a GitHub Enterprise host. For a number, it is the host of `git remote get-url origin`, reading an SSH host alias such as `github.com-work` as `github.com`.
   - gh sends an exported Enterprise token (`GH_ENTERPRISE_TOKEN`, `GITHUB_ENTERPRISE_TOKEN`) to any host other than `github.com` or `*.ghe.com`, and anyone can hand the user a URL such as `https://evil.example/o/r/pull/1`. When `HOST` is `github.com` or ends in `.ghe.com`, gh never sends them: run `gh` plainly. For any other host, run each `gh` call that has no `<pin>` yet as `env -u GH_ENTERPRISE_TOKEN -u GITHUB_ENTERPRISE_TOKEN gh ...`. pr-duet drops these variables from its own gh calls for the same reason.
   - If `HOST` is not `github.com`, run `env -u GH_TOKEN -u GITHUB_TOKEN -u GH_ENTERPRISE_TOKEN -u GITHUB_ENTERPRISE_TOKEN gh auth token --hostname <HOST> > /dev/null`. It reads gh's own store and sends no request. If it fails, gh has no login for `HOST`: stop and tell the user, and run nothing else against that host.
   - Pick `<login>`: the `gh` account on `HOST` that can read the repo, for example the one tied to the remote's host or SSH alias. With one account logged in on `HOST`, it is that one. `gh auth status --hostname <HOST>` lists them. A private repo that only another account can read fails the `gh pr view` below with a not-found error.
   - Never run `gh auth switch`. gh's active account is global to the machine: switching it changes the account for every other terminal and session using gh, and a switch made elsewhere mid-run would change the account under the loop. Pin the account on each command instead, as pr-duet does.
   - Set `<pin>` to `<VAR>="$(gh auth token --hostname <HOST> --user <login>)"`. `<VAR>` is `GH_TOKEN` when `HOST` is `github.com` or ends in `.ghe.com`, and `GH_ENTERPRISE_TOKEN` for any other host, because gh reads `GH_TOKEN` only for those hosts. `gh auth token --user` reads gh's own store and sends no request.
   - Run `gh auth token --hostname <HOST> --user <login> > /dev/null` once on its own. If it fails, gh has no token for `<login>` on `HOST`: stop and tell the user. A failed lookup inside `<pin>` leaves the variable empty, and gh skips an empty variable. It then silently uses an exported `GITHUB_TOKEN` (for `github.com` and `*.ghe.com`) or `GITHUB_ENTERPRISE_TOKEN` (for any other host), and only with none exported the active account. Either way the call can run as another identity, so if that variable is exported, tell the user it would take over when a lookup fails mid-run.
   - From here on, put `<pin>` in front of every `gh` call, every `pr-duet` command and every `git` fetch or push to `origin`, in the setup and in every brief below. Write `<pin>` out in full in a brief; a subagent does not know it. When git uses gh as its credential helper, as on an HTTPS remote after `gh auth setup-git`, the helper reads the pinned token too.
   - A `gh` call becomes `<pin> gh ...`, with no `env -u` in front. On a host other than `github.com` or `*.ghe.com`, `<pin>` sets `GH_ENTERPRISE_TOKEN` itself: that replaces an exported value and takes precedence over `GITHUB_ENTERPRISE_TOKEN`, so while the lookup inside `<pin>` succeeds, no exported Enterprise token reaches the request. When it fails, see the empty-pin fallback above. Claude Code's permission check can also deny the `env -u ... <VAR>="$(...)" gh ...` form, while `<pin> gh ...` passes.
   - pr-duet drops `GH_ENTERPRISE_TOKEN` from its own gh calls. On a host other than `github.com` or `*.ghe.com` it takes the account from its `[gh_accounts]` config instead, so map the repo's owner to `<login>` there.
   - Run `gh pr view <pr> --json url,headRefName,headRefOid,headRepository,headRepositoryOwner,isCrossRepository,author` with `<pin>`. For a number, add `--repo <HOST>/<owner>/<repo>`, with owner and repo read from `git remote get-url origin`. Without it gh picks the repository from `GH_REPO` or the clone's default remote, which can be on another host than the one `<pin>` was chosen for, and would send that host whatever token the environment holds for it. Stop and ask if the host part of the returned `url` is not `HOST`.
   - Run `gh api --hostname <HOST> user -q .login` with `<pin>`. Stop and tell the user if it does not print `<login>`: the pin did not take. Without `--hostname`, `gh api` asks `GH_HOST` or github.com, not the PR's host, so an Enterprise PR would be checked against the wrong login.
2. Stop and ask the user if `author.login` is not the login from `gh api --hostname <HOST> user`.
   Also stop and ask if `isCrossRepository` is true, or if `<HOST>/<headRepositoryOwner.login>/<headRepository.name>` is not the repository the clone's `origin` points at. Check the fetch URL from `git remote get-url origin` and every push URL from `git remote get-url --push --all origin`; all of them must match. A `remote.origin.pushurl` replaces the fetch URL for pushes, and each of several push URLs receives every push. Compare host, owner and name, ignoring letter case and a trailing `.git`. Read an SSH host alias such as `github.com-work` as `github.com`. The loop fetches and pushes the head branch through `origin` only, so a fork's branch, or a same-named repository on another host, would receive the pushes instead of the PR.
3. Make sure `origin` tracks the head branch. If no value of `git config --get-all remote.origin.fetch` is `+refs/heads/*:refs/remotes/origin/*` or names `refs/heads/<headRefName>`, run `git remote set-branches --add origin <headRefName>` and tell the user. A single-branch clone tracks only one branch, and there `git fetch origin <headRefName>` does not create `origin/<headRefName>`, which the steps below need.
4. Pick the working directory `WT`. Do not ask the user about branches; never switch the branch of the user's clone.
   - The clone is on `headRefName` and `git status --porcelain` is empty: `WT` is the clone.
   - The clone is on `headRefName` but has local changes: stop and ask. The branch cannot be checked out twice.
   - Otherwise use a worktree. Look up `headRefName` in `git worktree list --porcelain`.
     - Already checked out in a worktree: `WT` is that path. Stop and ask if its `git status --porcelain` is not empty.
     - Not checked out: `WT` is `<clone path>/.claude/worktrees/pr-<number>`, inside the clone. Do not put it beside the clone: a session may write only inside its working folder, so a sibling path is denied. If `git -C <clone path> check-ignore -q .claude/worktrees/pr-<number>` fails, append `/.claude/worktrees/` to the `info/exclude` file under `git -C <clone path> rev-parse --path-format=absolute --git-common-dir`, and tell the user. Otherwise the worktree shows as untracked in the clone's `git status`. Run `<pin> git fetch origin <headRefName>`. If the local branch exists, run `git worktree add <WT> <headRefName>`. If not, run `git worktree add --track -b <headRefName> <WT> origin/<headRefName>`. Remember that this run created `WT`.
5. Sync `WT` with the PR head:
   - Run `<pin> git -C <WT> fetch origin <headRefName>` first, so `origin/<headRefName>` exists before anything uses it. Stop and report if it fails.
   - If `git -C <WT> rev-parse --abbrev-ref @{u}` fails, run `git -C <WT> branch --set-upstream-to=origin/<headRefName>`. Stop and report if that fails. Stop and ask if the upstream is set to anything other than `origin/<headRefName>`.
   - Run `git -C <WT> merge --ff-only origin/<headRefName>`. Stop and report if it fails.
   - Stop and ask if `git -C <WT> rev-parse HEAD` is not `headRefOid`. A branch ahead of the PR holds the user's unpushed commits, which the first fix push would publish. A branch behind it means the PR moved during setup.
6. Set `RUN` to `<session scratchpad directory>/pr-duet-loop/<number>/<run id>`, where `<run id>` is the output of `date -u +%Y%m%dT%H%M%S`. Pick a new `<run id>` if that directory already exists. Each invocation gets its own `RUN`, so a retry on the same PR never sees an earlier run's `exit` file and reports its old result. Before each cycle N, create `RUN/cycle-N/`. Always pass absolute paths in briefs. Tell the user which `WT` the run uses.

## Directions

Keep one directions text for the whole run:
- It starts as the user's focus text, or empty.
- After each fix, add one line per declined finding: `Already declined by the author: <file:line> <claim> - <reason>. Raise it again only with new evidence.` Skip a `file:line` already listed.
- After each triage, add one line per deferred finding: `Deferred by the author as non-blocking: <file:line> <claim>. Raise it again only as blocking (P0 or P1), with new evidence.` Skip a `file:line` already listed.
- When you put it in a command, wrap the whole text in single quotes and write every `'` in it as `'\''`. Claims and reasons are model text and contain quotes too.

## Each cycle N

**1. Review subagent.** Working directory: `WT`. Brief:

> Run this command and nothing else. Do not fix, edit or post anything.
> `<pin> pr-duet review <url> --dry-run --max-rounds <rounds> [--directions '<directions>'] > RUN/cycle-N/review.md 2> RUN/cycle-N/stderr.txt; echo $? > RUN/cycle-N/exit`
> It takes many minutes, longer than a foreground call allows. Start it with `run_in_background` and `timeout: 7200000`, the longest a background command may run. The default background timeout stops it after 10 minutes, which a multi-round review often exceeds. Wait with Monitor (load it with ToolSearch if it is deferred), using an until-loop on `RUN/cycle-N/exit` existing. Start a new wait if Monitor times out, but only while the background command is still running. If it has ended and `RUN/cycle-N/exit` does not exist, stop waiting and reply that the exit code is missing.
> Reply with only: the exit code, and the P0, P1, P2 and unconfirmed-or-disputed counts from the `| Level | Count |` table in `review.md`. A clean review has no table: if `review.md` has none and its second line starts with `pr-duet found no issues`, reply with every count as 0. Also reply with every line of `review.md` that starts with `Not checked:`, or "none". If the exit code is not 0, add the last 20 lines of `stderr.txt`.

Then decide:
- Exit code not 0, or missing: stop the loop and report the reason. Exit 3 means this head already has a pr-duet review. Exit 1 with "is closed" or "is merged" in `stderr.txt` means the PR is no longer open. In either case, rerun with `--force` only if the user asks.
- Any `Not checked:` line: pr-duet could not check some earlier blockers, so the review is incomplete whatever the counts say. Stop the loop, show the user those lines and ask whether to go to **Finish**.
- P0 + P1 + P2 = 0: the PR is clean. Go to **Finish**. Disputed findings are counted inside P0 to P2.
- N = `cycles`: go to **Finish** without fixing.
- P0 + P1 = 0, `triage` is not 0, and each of the last `triage` reviews, this one included, had P0 + P1 = 0: go to **Triage**. A review with any P0 or P1 breaks the run of P2-only reviews.
- Otherwise: run the fix subagent on every finding.

**2. Fix subagent.** Working directory: `WT`. Brief:

> You are addressing a code review on PR <url>, branch `<headRefName>`, checked out at `<WT>`. Work only in `<WT>`; use `git -C <WT>` for every git command. The review is in `RUN/cycle-N/review.md`. A line under `### Still open from earlier reviews` with no evidence under it is an earlier finding: read it with `<pin> gh api --hostname <HOST> repos/<owner>/<repo>/pulls/comments/<id>`, where `<id>` is the number after `discussion_r` in its link. If the `superpowers:receiving-code-review` skill is available, invoke it and follow it. Check each finding against the code before acting, including unconfirmed or disputed ones. Fix the valid ones and decline the wrong ones with a reason. Follow the repo's CLAUDE.md for tests, lint and commit style, and run its tests before committing. If you fixed anything, commit and run `<pin> git -C <WT> push origin 'HEAD:refs/heads/<headRefName>'`, with that explicit refspec and nothing else, so `push.default` cannot push other branches; never force-push. If you fixed nothing, do not commit or push. Write `RUN/cycle-N/fixes.md` with one line per finding: `fixed <file:line> <what changed>` or `declined <file:line> <claim> - <reason>`.
> [Only after **Triage**:] Address only these findings: <file:line list>. Leave the code for every other finding unchanged, and write each as `deferred <file:line>` in `fixes.md`.
> Reply with only: the fixed count; each declined finding as `<file:line> <one-line claim> - <reason>`; whether tests passed; whether the push succeeded.

Then decide:
- Tests failed, or the push failed: stop the loop and report it.
- Fixed count is 0: stop the loop. The next review would raise the same points. Go to **Finish**.
- Otherwise: add the declined findings to the directions and start cycle N+1.

## Triage

Reviews that keep finding only P2 issues usually mean the PR has nothing blocking left. Each further cycle costs a full review and a fix, often for a nit. Triage decides which P2 findings are worth that.

1. Read the findings in `RUN/cycle-N/review.md`. A line under `### Still open from earlier reviews` with no evidence under it is an earlier finding: read it as the fix brief says. Read the code a finding cites in `WT` only when its evidence in `review.md` does not settle the label. Read only; edit nothing and run no tests.
2. Label each finding:
   - `fix`: a defect a user or caller can hit, such as a wrong result, a crash, lost data, a security gap or a broken contract. It has a concrete trigger that the current code allows, and a small, local fix. A doc that a skill, script or agent follows as instructions, and that this PR made wrong, is a `fix` too: the next run follows the wrong rule.
   - `skip`: style, naming, wording, prose docs and comments for human readers, extra tests, refactors, defensive checks for input that cannot occur, hypothetical edge cases, or a point already declined or deferred.
   - `unsure`: anything else, including a defect whose trigger you cannot confirm or rule out from the code.
3. Act on the labels:
   - Any `unsure`: ask the user with AskUserQuestion. Put every finding in the question as `<file:line> <one-line claim> - <label>: <one-line reason>`, so it stands alone in the dialog. Offer at most four options:
     - At least one finding is labeled `fix`: "Fix only the ones marked fix" (mark it Recommended), "Fix all of them" and "Fix none and finish".
     - No finding is labeled `fix`: "Fix none and finish", "Fix all of them", and one "Fix only `<file:line>`" option per finding while the options stay at four or fewer. Mark the option you lean to as Recommended, if you lean to one.
     The user can name their own set through Other.
   - No `fix`: go to **Finish** without fixing. Tell the user in one line which findings were skipped.
   - Otherwise: tell the user in one line which findings go to the fix subagent and which are skipped.
4. Add every finding that does not go to the fix subagent to the directions as deferred.
5. If the fix set is empty, go to **Finish** without fixing. Otherwise run the fix subagent with the fix set, then decide as after any fix.

## Finish

- `post=no`: post nothing.
- The loop ended on a review with no fix after it: run `<pin> pr-duet post <url> --event comment` yourself. It posts that dry run as a comment review, unchanged. pr-duet counts a PR as the user's own only when the author is in its `self_logins` config, which is empty by default; without `--event comment` it rejects the post as someone else's PR.
- Never post a review of an older head. If `pr-duet post` exits 1 with "no rendered review", the head moved. Create `RUN/final/`, then run one more review subagent with the cycle brief, with `--yes --event comment` in place of `--dry-run` and every `RUN/cycle-N/` path, in the command and in the Monitor wait, replaced by `RUN/final/`. A subagent has no TTY, so pr-duet needs both flags when the author is not in `self_logins`. This run posts, so in that brief replace "Do not fix, edit or post anything" with "Do not fix or edit anything". With `--yes`, stdout holds only the posted review URL and no `| Level | Count |` table, so replace the reply line with: "Reply with only: the exit code and the last line of `RUN/final/review.md` (the posted review URL). If the exit code is not 0, add the last 20 lines of `stderr.txt`." Keep that URL for the report.
- Run `pr-duet post` from `WT`.
- If this run created `WT`, `git -C <WT> status --porcelain` is empty, and nothing is left unpushed, run `git worktree remove <WT>` from the clone. Otherwise keep it and say why.

Report to the user:
- the cycles run
- the findings fixed, declined and deferred in each cycle, and who chose each deferral: triage or the user
- why the loop stopped
- the posted review URL
- the path to `RUN`
- `WT`, and whether it was removed
