# GitHub interaction

This page covers everything pr-duet sends to or reads from GitHub: which account it uses, which host it talks to, how it reads the PR and its existing comments, and how it posts the review. Read it before you change a `gh` call, the token handling, the gate, or the post path. How the review text itself is built is in [rendering.md](rendering.md).

## Where the code lives

- `src/pr_duet/forge.py` holds every `gh` call: target parsing, token pinning, host trust, PR info, existing comments, the marker check, the post and the head check.
- `src/pr_duet/diff.py` maps the diff's new side and anchors findings onto it.
- `src/pr_duet/run.py` decides when each call happens: `_review` for `pr-duet review`, `_post` for `pr-duet post`, `_existing_comments`, `_choose_event`, `suggest_event`, `_publish` and `_post_with_fallback`.
- `src/pr_duet/cli.py` defines the flags and `check_gh`, the GitHub part of `pr-duet check`.

All `gh` calls go through one `forge.Gh` object. It carries its own copy of the environment, so a token pinned for the run never leaks into `os.environ`. The fake `gh` in `tests/fakes/gh` scripts these calls in tests.

## Accounts and tokens

`[gh_accounts]` in the config maps a GitHub owner to a `gh` user. `config.gh_user_for` looks up the PR's owner case-insensitively and falls back to the `default` key. The table is keyed by owner, not host, because a PR URL carries no SSH host alias.

`forge.account(gh, user, host)` pins that user for the run. It reads the user's token from gh's own store with `gh auth token --hostname <host> --user <user>` and puts it into the run's `gh` environment. `forge.token_var` picks the variable: `GH_TOKEN` for github.com and `*.ghe.com`, `GH_ENTERPRISE_TOKEN` for any other host. The variable is removed when the context exits. A user with no stored token stops the run before anything is fetched.

When no user maps to the owner and there is no `default`, `account` runs `gh auth token --hostname <host>` with no `--user`. That returns the token of the account active on that host at the start of the run, and `account` pins it the same way. If gh has no login on the host, the run stops before anything is fetched.

pr-duet never changes gh's active account. It never runs `gh auth switch`, and it reads the active account at most once, at the start. The active account is global state that anything on the machine can switch mid-run; when the run depended on it, a `gh auth switch` in another terminal made the post fail with 404. With the token pinned, runs on different accounts do not interfere, and a later switch moves none of the run's calls.

`account` pins nothing only when a token for the PR's host is already exported (`Gh.has_token_for`): `GH_TOKEN` or `GITHUB_TOKEN` for github.com and `*.ghe.com`. That token is used as it is. A `GH_TOKEN` says nothing about an Enterprise Server host, so it does not count there.

`forge.trust_host` drops `GH_ENTERPRISE_TOKEN` and `GITHUB_ENTERPRISE_TOKEN` from the run's environment before the first `gh` call. Those variables name no host, and `gh` sends them to any Enterprise Server host it is pointed at. For an Enterprise Server PR the user's stored token is pinned in their place.

The same environment is passed to the git fetches (through gh's credential helper) and to `gh repo clone` for the cache clone, so they use the run's account too.

The reviewers never get a token variable. `forge.reviewer_env` strips all four token variables and writes the token into a private `GH_CONFIG_DIR` (`gh-*` under the owner-only run directory). The run removes it when it ends. With network off, no directory is made. See [runners.md](runners.md) and [guards.md](guards.md).

`pr-duet check` (`cli.check_gh`) runs `gh api user` once per distinct `[gh_accounts]` user, or once with the exported token. It checks github.com only, since `[gh_accounts]` names no host.

## Hosts

Every `gh` call names the PR's host. `Target.repo_ref` gives `HOST/OWNER/REPO` for `gh pr view --repo` and `gh repo clone`, and every `gh api` call passes `--hostname HOST`. Given a bare `OWNER/REPO`, or `gh api` without a hostname, `gh` picks a host of its own (`GH_HOST`, else its default). An Enterprise PR read from outside its clone once went to github.com this way. `test_every_call_names_the_pr_s_host` in `tests/test_forge.py` guards the rule; any new call must follow it.

The PR URL picks the host, and anyone can hand the user a URL. So `forge.trust_host` lets github.com through and requires every other host, `*.ghe.com` included, to have a login in gh's own store. It asks with `gh auth token --hostname <host>` and every token variable removed, which reads the store and sends no request. Any other host stops the run with exit 1 before `gh` contacts it. Without this, `https://evil.example/o/r/pull/1` would collect the user's token.

Hosts are lower-cased. `forge.parse_remote` treats an SSH alias of github.com such as `github.com-work` as github.com. A real DNS name such as `github.company.com` keeps its own host.

## Parsing the target

`forge.parse_target(arg, origin_url)` accepts two forms:

- A PR URL, `https://HOST/OWNER/REPO/pull/N`, with an optional trailing path, query or fragment.
- A bare number, `N` or `#N`. It resolves against the `origin` remote of `--repo-dir` or the current directory for `review`, and of the current directory for `post` and `show`. Without an origin remote it fails and asks for a URL.

Anything else is a usage error (exit 2).

## The author gate

`forge.pr_info` runs `gh pr view N --repo HOST/OWNER/REPO --json <PR_FIELDS>`. The PR is the user's own when its author's login is in `self_logins`, compared case-insensitively.

- Own PR: the event is always `COMMENT`, there is no prompt, and the style defaults to `style_own`. `--event approve` or `--event request-changes` is a usage error.
- Someone else's PR: the event comes from the gate or `--event`, and the style defaults to `style_others`.

A PR whose state is not `OPEN` (closed or merged) stops the run with exit 1 before the marker check, unless `--force` is given (`run._check_open`). The same check runs in `pr-duet post`, since a PR can be merged between the dry run and the post. A draft is reviewed like any other open PR.

## Existing PR comments

`run._existing_comments` reads the comments already on the PR, so the reviewers do not raise them again. It runs before checkout, with network on or off, because the run reads them and not the reviewers. A read that fails is a warning, and the review goes on without comments.

### Fetching

`forge.pr_comments` reads three endpoints with `gh api --paginate --slurp`:

- `repos/O/R/pulls/N/comments`: inline review comments.
- `repos/O/R/pulls/N/reviews`: review bodies.
- `repos/O/R/issues/N/comments`: conversation comments.

It drops empty bodies, such as an approval with no text. It also drops a review still `PENDING` and the inline comments posted with it (matched by `pull_request_review_id`). GitHub shows an unsubmitted review to its author alone, so nobody else has seen what it raises.

### pr-duet's own comments

A body that opens with `<!-- pr-duet head=` or `<!-- pr-duet:` is pr-duet's own (`run._marked`); its review bodies are left out. A marker is text anyone can type, so a marked comment or review counts as pr-duet's only when its author passes the write check below (it need not be the run's own account); otherwise it is dropped, neither kept nor a prior. A facts-style inline comment has no marker, so it is known by its `pull_request_review_id` naming a marked review. A person who quotes the marker further into a comment is not treated as pr-duet. pr-duet's own inline comments are not shown as "already raised", which would let a finding nobody fixed go unraised: they become priors, and the replies by writers in their threads go with them (see [review-protocol.md](review-protocol.md#earlier-pr-duet-findings)).

### Write-access filter

Anyone can comment on a public PR, and a comment is text a stranger puts in front of both models. So only comments by users with write access reach the reviewers. `forge.can_write` asks `GET repos/O/R/collaborators/LOGIN/permission` once per distinct author:

- `admin` or `write` counts as write access.
- A 404 (unknown user), or a login that is not a user login (an app's `name[bot]`), counts as none. The second is decided without a request.
- A 403 whose output mentions push access means the run's own account cannot ask. GitHub answers this endpoint only for accounts that can push. From then on no author is asked, and each remaining comment is judged by its own `author_association`: `OWNER`, `MEMBER` or `COLLABORATOR` count. This is looser, since an organization member may only read, and the run says so on stderr. Answers given before the 403 stand.
- Any other failure (a rate limit, a SAML denial, a reply that is no permission) leaves that author's comments out as withheld. They are counted separately from "no write access".

### Thread resolution

REST does not say whether an inline comment's thread is resolved. `forge.thread_resolution` asks once through GraphQL (`reviewThreads`, `isResolved`, each comment's `fullDatabaseId`), only when an inline comment remains after the marker filter. `fullDatabaseId` is used because the 32-bit `databaseId` cannot hold today's ids. `owner` and `name` go with `-f` so an all-digit repo name stays a string. If the read fails, every thread is unknown, and the reviewers treat it as maybe resolved. A failure costs a repeated comment, never a missed defect.

### What the reviewers see

`briefs._comments_section` turns the kept comments into one JSON line each, sanitized like the PR body. Inline threads come first, then review bodies, then the conversation. Each body is cut at 1500 characters (`COMMENT_LIMIT`, marked `[cut]`), and the section stops at 15000 characters in all (`COMMENTS_LIMIT`).

- "Left out" means a comment past the length budget. The brief says how many.
- "Withheld" means a comment whose author's write access could not be checked.

When any comment is left out, withheld or cut, the brief tells the reviewers that no defect counts as still open. Each one is checked against the code at head, because a missing comment may be the one saying the defect was fixed. When no comment is kept at all, the section is omitted. How reviewers use the section is in [review-protocol.md](review-protocol.md).

`run.json` records `pr_comments`: `fetched`, `kept`, `no_write_access`, `unchecked`, `write_check` (`permission` or `author_association`), `threads` (`read`, `error`, or `none` when there was no inline comment) and `priors_unread`.

`priors_unread` is true when the comments could not be fetched at all, or when a comment marked as pr-duet's has an author whose write check failed: either way an earlier pr-duet finding may be missing from the priors, so an open blocker would neither be carried nor kept outside a delta. The run then ignores `--since` and reviews the whole diff (`scope` reason `earlier pr-duet findings could not be read`), sets `ReviewState.priors_unread`, the review says `Not checked: pr-duet's earlier findings on this PR could not be read, ...` ([rendering.md](rendering.md)), and `run.suggest_event` does not suggest `approve`.

## Review event and the gate

`forge.EVENTS` maps `comment`, `approve` and `request-changes` to GitHub's `COMMENT`, `APPROVE` and `REQUEST_CHANGES`. `run._choose_event` picks the event after the rounds:

- Own PR: `COMMENT`.
- `--yes`: the `--event` given. On someone else's PR, `--yes` without `--event` is a usage error (unless `--dry-run`), checked before any work starts.
- Otherwise the gate. It needs a TTY; without one, and without `--yes` or `--dry-run`, the run stops up front with a usage error.

The gate prints the rendered review, then `Suggested event from the findings: <event>`, then asks `Post as [c]omment / [a]pprove / [r]equest changes / [s]kip (default: <event>):`. An empty answer takes the default. `s` skips: nothing is posted, the status is `skipped`, and the exit code is 0. End of input or an unknown answer is a usage error, with nothing posted.

The default is `--event` when given, else `run.suggest_event`. It looks only at introduced findings; pre-existing ones never count against the PR:

- Any carried open blocker (a confirmed P0 or P1 from an earlier review that settled `open` and no agreed finding repeats; [review-protocol.md](review-protocol.md#carried-open-blockers)) suggests `request-changes`.
- Any agreed blocking finding suggests `request-changes`.
- No agreed and no disputed finding suggests `approve`, unless a confirmed P0 or P1 prior was left out of the brief for length and so not checked (`ReviewState.unchecked()`), or pr-duet's earlier comments could not be read (`ReviewState.priors_unread`): then `comment`.
- Anything else suggests `comment`.

## The idempotency marker

Every review body opens with `forge.marker`: `<!-- pr-duet head=<sha> rounds=<k> agreed=<n> disputed=<m> -->`. Both styles carry it. `forge.has_marker` reads every review body on the PR and looks for `<!-- pr-duet head=<sha>`.

The check runs twice:

1. At the start of `review`, right after the author gate, before any checkout or model call. It runs for `--dry-run` too.
2. In `run._publish`, right before the post.

A match raises `AlreadyReviewed`, which exits with code 3 and posts nothing. `--force` skips both checks, and the closed-PR check too.

The second check runs under a post lock shared by every run of the user on that PR head, whatever `--out-dir` says: `~/.cache/pr-duet/locks/<host>__<owner>__<repo>__<n>__<head>.lock` (under `$XDG_CACHE_HOME` when set), held with `flock`. Two runs on one head therefore cannot both post. The lock directory must be the user's own and not writable by others, or the run refuses it.

## Dry run, then `pr-duet post`

`pr-duet review --dry-run` runs the full review, renders both styles, scans them, and prints the selected one. It never prompts and never posts. It writes `dry-run.json` in the run directory (`<root>/<host>/<owner>__<repo>/<N>/<head12>/`), holding `review` (the printed style, with its name), `styles` (both) and `blocking_only` (the same two, each rendered again with only the agreed, introduced P0 and P1 findings; every inline comment in it is byte-identical to its counterpart in `styles`, so a consumer can compare them by `(path, line, body)`) and `followups` (the same two, each rendered with only what `blocking_only` leaves out: the same inline comments as in `styles`, under the marker and ``Follow-ups: non-blocking suggestions from the review at `<sha7>`.``, plus the body-only sections for those findings; ``No follow-ups at `<sha7>`.`` when nothing was left out). A review with nothing to say, or with every finding left out, is a short note under the head marker instead of the table: "pr-duet found no issues at `<sha>`", or "No blocking findings at `<sha>`. N non-blocking suggestions were not posted." (with N = 1: "1 non-blocking suggestion was not posted.") A later run of the same head does not touch that file, so `post` always publishes what the user read.

`pr-duet post <target>` (`run._post`) publishes that saved review:

1. It parses the target, trusts the host, pins the account and reads the PR's current head.
2. Own PR: the event is `COMMENT`. Someone else's PR: `--event` is required, since `post` has no gate.
3. It loads `dry-run.json` for the current head. If the head moved since the dry run, there is no such file, and `post` stops and asks for a new dry run.
4. `--style` picks the other saved style instead of the printed one. `--blocking-only` posts the `blocking_only` variant of the chosen style; a dry run saved by an older pr-duet has none, so `post` stops with "saved no blocking-only review; run the review again". It combines with `--style` and `--force`. `--followups` posts the `followups` variant instead, the rest after a blocking-only post: run it with `--event comment` and `--force` (the head already has the blocking-only review), so it never posts a blocker thread twice or a second request for changes. It combines with `--style` and `--force`, stops the same way when the dry run saved none ("saved no follow-ups review"), and with `--blocking-only` is a usage error. `post --event comment` on a clean dry run posts the clean note. A second `post` of a head that already has a pr-duet review needs `--force`.
5. It takes the run lock, scans the saved text for secrets again, then calls `run._publish`: marker check, head check, post.
6. It records the post (event, style, `blocking_only`, `followups`, url, comments) in `dry-run.json` and rewrites `review.md` with what was posted.

## Diff line anchoring

GitHub accepts inline comments only on lines its diff shows. `diff.parse_new_side(patch)` reads the same patch the reviewers got and builds a `DiffMap`: for each file, `files` holds every new-side line in a hunk (context and added), and `added` holds the added lines alone. It also records each run of changed lines as a `diff.Change` with both sides' line numbers, which `checkout._reverts` compares across patches. It skips deleted files and binaries, takes a rename's new path, decodes C-quoted paths, and splits lines on `\n` only, as git and GitHub count them.

`diff.anchor(dm, file, line_start, line_end)` places one finding:

- Every line of the range is on the new side: the comment goes on `line_end`, with `start_line` set for a multi-line range.
- The file is in the diff but the range is not: the comment goes on the added line nearest to `line_start` (or the nearest context line when the file has no added lines). It carries a note that the finding was reported outside the diff.
- The file has no new-side lines in the diff: `None`. The finding goes into the body under `### Findings outside the diff`, where a hidden line makes it a prior on the next run ([review-protocol.md](review-protocol.md#earlier-pr-duet-findings)).

`render.render_review` anchors introduced findings only. Pre-existing findings never get an inline comment. Every comment is on side `RIGHT`.

## Posting the review

`forge.post_review` sends one `POST repos/O/R/pulls/N/reviews` through `gh api -X POST ... --input - --hostname HOST`. `forge.build_payload` builds the JSON:

```json
{
  "commit_id": "<head sha>",
  "event": "COMMENT | APPROVE | REQUEST_CHANGES",
  "body": "<rendered body>",
  "comments": [
    {"path": "...", "line": 12, "side": "RIGHT", "body": "...", "start_line": 10, "start_side": "RIGHT"}
  ]
}
```

`start_line` and `start_side` appear only for a multi-line comment. The run prints the review's `html_url` and records `event`, `style`, `url` and the comment count under `post` in `run.json`.

If GitHub rejects the inline comments with HTTP 422, `run._post_with_fallback` posts once more with the comments folded into the body (`render.fold_comments`) and no inline comments, rather than lose the run. A hidden line before each folded comment lets the next run take it as a prior ([review-protocol.md](review-protocol.md#earlier-pr-duet-findings)). Only a 422 does this. The status comes from what `gh` printed (`GhError.status`), never from the error message, which holds the command line: `pulls/1422/reviews` contains `422`.

Before anything is printed or posted, the rendered review is scanned for secrets. See [rendering.md](rendering.md) and [guards.md](guards.md).

## Head re-check before posting

The head is checked against GitHub twice:

- After the fetch, the fetched `refs/pull/N/head` must equal the head `gh pr view` reported. Otherwise the run aborts before any model runs.
- In `run._publish`, under the post lock and after the marker check, `forge.head_now` reads the head again. If it moved during the review, the run aborts with exit 1, posts nothing, and asks for a rerun on the new head.

The payload's `commit_id` also pins the review to the reviewed head.

## Exit codes

- 0: posted, printed (`--dry-run`), or skipped at the gate.
- 1: failure, nothing posted. This includes an untrusted host, a missing token, a moved head and a failed post.
- 2: usage error, such as an unparseable target, a disallowed `--event`, or no answer at the gate.
- 3: this head already has a pr-duet review; `--force` posts again.

## Tests

- `tests/test_forge.py`: target parsing, token pinning, host trust, comment reads, write checks, thread resolution, the payload.
- `tests/test_diff.py`: the new-side map and anchoring.
- `tests/test_run.py`: the gate, `suggest_event`, the marker re-check under the lock, `pr-duet post`, the 422 fallback.

Tests drive the fake `gh` in `tests/fakes/gh`, which keeps state in `gh.json` and records posts in `posted.jsonl`.
