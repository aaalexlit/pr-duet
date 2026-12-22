# Rendering

This page covers how pr-duet turns the final finding states into the review body and inline comments. Read it before you change review text, a template, a count, a comment style or an HTML marker. Where the comments land on the diff and how the review is posted is in [github.md](github.md).

## No model in the loop

`render.render_review(state, dm, meta, style, blocking_only, followups)` in `src/pr_duet/render.py` is a pure function of the final `ReviewState`, the diff map (`diff.DiffMap`) and `RenderMeta` (head, rounds, each side's model, and `since`, the delta base when the review covered only what changed). No model writes or summarizes any part of the review. It returns a `Rendered` with the `body`, the inline `comments` (payload entries with `path`, `line`, `side`, `body`), and `in_body`, the ids of findings rendered in the body instead of inline.

`run._review` renders both styles on every run and stores them in `run.json` under `styles` (and in `dry-run.json` for a dry run), and each style again as the `blocking_only` and `followups` variants. It prints or posts only the selected one. `review.md` holds the selected style as one text: the body, then each inline comment after a `---` line and its `` `path:line` `` (`run._preview`).

The model names are every distinct model each CLI reported during the run, joined with commas. They fall back to the configured model, then to `default`.

## Levels and alerts

`FindingState.level` in `src/pr_duet/state.py` derives the level from the finding's severity and axis. `render.ALERT` maps it to a GitHub alert.

| Level | Rule | Alert |
| --- | --- | --- |
| P0 | blocking, security axis | `[!CAUTION]` |
| P1 | blocking, any other axis | `[!WARNING]` |
| P2 | non-blocking | `[!NOTE]` |

`ReviewState.posted()` orders findings by level, then file, then start line, then id.

## What is posted

Only `agreed` and `disputed` findings are posted (`ReviewState.posted()`). `withdrawn` and `merged` findings are never posted; they stay in `run.json`. No finding is still `open` or `pending` at render time: the round cap turns any that remain into `disputed` (`ReviewState.end_round`). The finding lifecycle is in [review-protocol.md](review-protocol.md).

## Pre-existing findings

A finding with `origin` `pre-existing` was already at the base commit, on code the PR touches. It is rendered differently in both styles:

- It keeps its level and alert, and its tag reads `<level>, pre-existing`.
- It counts in its own `pre-existing` table row, not in P0 to P2. Those rows count only what the PR introduced.
- It gets no inline comment. The body lists it after the introduced findings and renders it in full under `### Pre-existing issues`, after `render.PRE_EXISTING_NOTE`, which says these were already at base and do not count against the PR.
- In the `full` style its marker adds `origin=pre-existing`.

It also never counts toward the suggested event (see [github.md](github.md)).

## Comment styles

`config.STYLES` holds two styles, `full` and `facts`. The style is `--style` when given, else `style_own` (default `full`) on a PR by one of `self_logins`, else `style_others` (default `facts`). `pr-duet post --style` publishes the other style the dry run saved.

| | `full` | `facts` |
| --- | --- | --- |
| Review marker in the body | yes | yes |
| Per-finding HTML marker | yes | no |
| Who found and who judged each finding | yes | no |
| Objection and reply on a disputed finding | yes | no |
| Models, rounds and found/withdrawn counts line | yes | no |
| Name for a disputed finding | `disputed` | `unconfirmed` |

`facts` shows nothing on the rendered page about how a finding was reached. The review marker is an HTML comment, so it does not render, but it is still in the raw body and the API: it carries the head, the round count and the agreed and disputed counts.

## Body layout

The `full` body:

```
<!-- pr-duet head=<sha> rounds=<k> agreed=<n> disputed=<m> -->
| Level | Count |
| --- | ---: |
| P0 | <a> |
| P1 | <b> |
| P2 | <c> |
| pre-existing | <p> |
| disputed | <m> |

**pr-duet** on `<sha7>`: Claude (<models>) and Codex (<models>), <k> round(s).
Claude found <x>, Codex found <y>, <z> found by both, <w> withdrawn after debate.

- <level> `<path>:<line_start>` <claim>
- <level>, pre-existing `<path>:<line_start>` <claim>

### Findings outside the diff        (only when a finding has no anchor)

### Pre-existing issues               (only when there is one)
```

- P0 to P2 count introduced findings. The marker's `agreed` and `disputed`, and the `disputed` row, count all findings, pre-existing included (`ReviewState.counts()`).
- "Claude found" and "Codex found" count every finding each side raised, withdrawn and merged ones included.
- `round` is singular when `k` is 1.
- The `facts` body drops the two summary lines and names the last row `unconfirmed`.
- Under the list, after a blank line, comes the blocking line: `Only agreed P0 and P1 findings block merging. P2 and unconfirmed findings are suggestions.` (`facts`; `full` says `disputed`).
- The table counts, and the marker's `agreed` and `disputed`, count what `ReviewState.posted()` lists. A repeat of a declined prior that `posted()` holds back is in neither. `run.suggest_event` uses the same set.
- With nothing to post, the body is the marker and one note, with no table and no blocking line: ``pr-duet found no issues at `<sha7>`.`` plus ``(changes since `<since7>`)`` when `meta.since` is set, plus `Earlier findings: N fixed, M declined by the author.` when any prior is fixed or declined. When pr-duet's earlier comments could not be read (`ReviewState.priors_unread`), a paragraph follows: `Not checked: pr-duet's earlier findings on this PR could not be read, so an earlier blocker may still be open.` When the brief left out a confirmed P0 or P1 prior for length (`ReviewState.unchecked()`), another follows: `Not checked: N earlier P0 or P1 findings were left out of the reviewers' brief for length: <urls>`. A review with a table has the same paragraphs after the blocking line.
- `blocking_only` posts only agreed, introduced P0 and P1 findings: table and list for those, the blocking line, then `N non-blocking suggestions were not posted.` (N is the other posted findings; with N = 1 it reads `1 non-blocking suggestion was not posted.`). With none blocking the body is the marker and ``No blocking findings at `<sha7>`. N non-blocking suggestions were not posted.``, singular in the same way.
- `followups` is the complement of `blocking_only`: the posted findings it leaves out. Its body is the marker, ``Follow-ups: non-blocking suggestions from the review at `<sha7>`.`` and the body-only sections for those findings (still open, outside the diff, pre-existing); no table, list or blocking line. Its inline comments are byte-identical to the full variant's (`render._place` places a finding the same way in every variant). With nothing left out the body is the marker and ``No follow-ups at `<sha7>`.``. A carried open blocker is never in it, nor a finding that repeats one (a disputed repeat): the `blocking_only` variant lists the blocker itself, and its not-posted count leaves the repeat out. `blocking_only` and `followups` together raise `ValueError`.
- A finding whose `repeats` names an `open` prior gets no inline comment. It is listed under `### Still open from earlier reviews` as `- <level> <claim> — earlier: <prior url>` and counted at its level. A disputed one reads `- <level>, disputed <claim> — earlier: <prior url>` (`unconfirmed` in the facts style). When the prior it repeats is a carried open blocker, the line and the count take the more severe of the two levels, and the line ends `. Confirmed earlier and still blocking; this review's repeat of it is disputed.` (`unconfirmed` in the facts style): the disputed repeat leaves the blocker standing. Each carried open blocker (`ReviewState.carried()`, [review-protocol.md](review-protocol.md#carried-open-blockers)) follows those lines in the same format, built from the prior's level, claim and url, and is counted at its level too, unless a finding the variant lists repeats it (a disputed repeat): then that finding's line stands for it, once. It is listed in both styles and in the `blocking_only` variant, and a review with one is never the clean note.
- A P0 that repeats a declined prior opens with `Raised again after the author declined it: <prior url>`: the first line of a `facts` comment, the line after the marker in a `full` one. `priors.build` finds it by that text and the `discussion_r<id>` link, to mark the earlier prior `reraised`. Both `priors.parse_head` (the prior's own `reraise`) and `priors.build` read only the comment's first line after the marker: the phrase quoted deeper, in the evidence, marks nothing. A re-raise rendered in the review body (no line to anchor to, or folded after a 422) is found there too: `priors.build` reads the bodies of pr-duet's own trusted reviews for a line that starts with the phrase and is followed by the finding's `> [!` alert line.
- `### Findings outside the diff` holds each finding `diff.anchor` could not place, rendered as its inline comment would be, with the note `no changed line in this file to anchor to`, after a hidden `<!-- pr-duet:folded {"path": ..., "line": ...} -->` line (its file and `line_start`), which `priors.build` reads back as a prior. The section opens with `render.NO_THREAD_NOTE`: such a finding has no thread, so the author declines it in a PR comment that links the review.
- If GitHub rejects the inline comments with 422, `render.fold_comments` appends `### Comments GitHub could not anchor to the diff`, with each comment under its `` `path:line` `` and a hidden `<!-- pr-duet:folded {"path": ..., "line": ...} -->` line before that (`<` and `>` escaped), which `priors.build` reads back as a prior. It opens with the same `NO_THREAD_NOTE`.
- Model and PR text in a body or comment goes through `render._safe`: every `<!--` and `-->` is broken up, so it cannot add a hidden line pr-duet reads back, and a line that is exactly one of the two section headings above is indented by a space, so `priors.unread_folds` does not take a quoted heading for a section of an older body.
- A pre-existing P0 that repeats a declined prior opens with the same `Raised again` line in `### Pre-existing issues`, so the next run knows the prior was raised again.
- Every variant but `followups` ends with a hidden `<!-- pr-duet:trailer -->` line and then a hidden `<!-- pr-duet:settled G<n> level=<level> confirmed=yes|no -->` line per open prior a posted finding repeats (neither when there is none); a 422 fold is appended after them, and `priors.build` reads them only right after the trailer line (`render.settled_lines`, [review-protocol.md](review-protocol.md#carried-open-blockers)).

## Inline comment templates

An agreed finding in the `full` style:

```
<!-- pr-duet:<id> status=agreed level=<level> -->
> [!<alert>]
> **<tag>, agreed by both reviewers** (found by <finder>, confirmed by <judge>). <claim>
> _pr-duet: <anchor note>._

<evidence>

Suggested: <recommendation>
```

`<finder>` reads `found by both` when both sides raised it. The note line appears only when `diff.anchor` moved the comment to a nearby line. The `Suggested:` line appears only when there is a recommendation.

A disputed finding in the `full` style:

```
<!-- pr-duet:<id> status=disputed level=<level> -->
> [!<alert>]
> **<tag>, disputed.** <owner> holds it, <judge> <verb>. <claim>

<evidence>

Suggested: <recommendation>

**<judge>'s objection:** <verdict reason> <verdict evidence>
**<owner>'s reply:** <response reason> <response evidence>
```

`<verb>` comes from the judge's last verdict: `refuted it`, `downgraded it`, `confirmed it` or `called it a duplicate`. With no verdict at all it reads `did not judge it`, and the objection and reply lines are left out. The reply line appears only when the owner answered.

Any finding in the `facts` style:

```
> [!<alert>]
> **<tag>.** <claim>
> _<Anchor note>._

<evidence>

Suggested: <recommendation>
```

The tag is the level, plus `, pre-existing` for a pre-existing finding and `, unconfirmed` for a disputed one.

Model text is made safe before it goes in (`render._safe`, `render._one_line`). The claim, the objection, the reply and the model names are folded onto one line. `<!--` and `-->` in model text become `<!- -` and `- ->`, so a reviewer cannot open or close a marker or hide text. A file path (the model's `file`, or a PR's file name in a fold) goes through `render._path`: the same, with newlines and other unprintable characters written as escapes, so a file name cannot add a hidden line that the next run reads back. Evidence with an odd number of ```` ``` ```` fences gets a closing fence.

## HTML markers

- The review marker, `forge.marker`, opens every body in both styles. `forge.has_marker` finds an earlier review of the same head by it, which drives the exit-3 idempotency check.
- The finding marker, `<!-- pr-duet:<id> status=<status> level=<level>[ origin=pre-existing] -->`, opens every `full` inline comment and every `full` comment in the body.

`run._marked` treats a comment whose body starts with either marker as pr-duet's own and keeps it out of the reviewers' context. A `facts` inline comment has no marker and is known by the marked review it was posted with. Both checks look only at the start of the body, so the markers must stay the very first characters. If you change a marker's format, update `forge.has_marker`, `run._marked` and their tests in the same change.

## Secret scan before posting

Before printing or posting, `run._review` scans the rendered text of both styles with `scans.scan_secrets`, and `pr-duet post` scans the saved text again; any hit aborts with nothing posted (see [guards.md](guards.md)).

## Tests

`tests/test_render.py` covers the templates, both styles, pre-existing findings, alert levels and the text-safety rules. Change those tests together with any template, and keep the samples on this page in step with what `render.py` produces.
