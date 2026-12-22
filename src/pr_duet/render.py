"""Deterministic review text (docs/rendering.md). No model in the loop."""

from __future__ import annotations

import json
from dataclasses import dataclass, field

from pr_duet.diff import DiffMap, anchor
from pr_duet.forge import marker
from pr_duet.priors import FOLD_HEADING, FOLDED, OUTSIDE_HEADING, RERAISE, TRAILER, Prior
from pr_duet.state import LEVEL_ORDER, FindingState, ReviewState

ALERT = {"P0": "CAUTION", "P1": "WARNING", "P2": "NOTE"}
NAME = {"claude": "Claude", "codex": "Codex"}
# Styles (config.STYLES): full says who found each finding, who judged it, the debate, the run's models and
# rounds; facts gives the findings alone, with nothing visible that says how they were reached.
BLOCKING_LINE = "Only agreed P0 and P1 findings block merging. P2 and {word} findings are suggestions."
# under each body section of findings with no thread (priors.build takes a linking comment as the reply)
NO_THREAD_NOTE = "These have no thread: to decline one, say so in a PR comment that links this review."
PRE_EXISTING_NOTE = (
    "Already present at the base commit, on code this PR touches. This PR did not introduce them and they do not "
    "count against it."
)


@dataclass
class RenderMeta:
    head: str
    rounds: int
    claude_model: str = ""
    codex_model: str = ""
    since: str | None = None  # the delta base, when the review covered only what changed since it


@dataclass
class Rendered:
    body: str
    comments: list[dict] = field(default_factory=list)
    in_body: list[str] = field(default_factory=list)


def _verb(verdict: str) -> str:
    return {
        "refute": "refuted it",
        "downgrade": "downgraded it",
        "confirm": "confirmed it",
        "duplicate_of": "called it a duplicate",
    }[verdict]


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _safe(text: str) -> str:
    """Model or PR text for a body or comment: no `<!--` or `-->`, so it cannot add a hidden line pr-duet reads back
    (priors.TRAILER, SETTLED, FOLDED), and a line that is a section heading pr-duet looks for in an older body
    (priors.unread_folds) is indented by a space, which renders the same."""
    text = text.replace("<!--", "<!- -").replace("-->", "- ->")
    return "".join(
        f" {ln}" if ln.splitlines()[0] in (FOLD_HEADING, OUTSIDE_HEADING) else ln
        for ln in text.splitlines(keepends=True)
    )


def _path(path: str) -> str:
    """A file path for the body: a PR's file name (or a model's `file`) may hold a newline or a marker, which would
    let it add a line pr-duet reads back (priors.SETTLED, priors.FOLDED). Unprintable characters are written as
    escapes and the path is made safe like model text."""
    return _safe("".join(ch if ch.isprintable() else ch.encode("unicode_escape").decode("ascii") for ch in path))


def _folded_line(path: str, line: int) -> str:
    """The hidden line before a comment in the body that the next run takes as a prior (priors.build): its path
    and line as JSON, with `<` and `>` escaped so a path cannot end the HTML comment."""
    where = json.dumps({"path": path, "line": line}).replace("<", "\\u003c").replace(">", "\\u003e")
    return f"{FOLDED}{where} -->"


def _reraise_line(url: str) -> str:
    # priors.build finds this line by RERAISE and the `discussion_r<id>` link after it
    return f"{RERAISE}: {url}"


def render_comment(fs: FindingState, note: str = "", style: str = "full", reraise_url: str = "") -> str:
    """`reraise_url` is the declined prior this P0 repeats: its link goes on the first line (after the marker)."""
    if style == "facts":
        return _facts_comment(fs, note, reraise_url)
    f = fs.finding
    level = fs.level
    owner, judge = NAME[fs.side], NAME[fs.judge]
    claim = _safe(_one_line(f.claim))
    origin = " origin=pre-existing" if fs.pre_existing else ""
    tag = f"{level}, pre-existing" if fs.pre_existing else level
    lines = [f"<!-- pr-duet:{f.id} status={fs.status} level={level}{origin} -->"]  # run._marked needs it first
    if reraise_url:
        lines.append(_reraise_line(reraise_url))
    lines.append(f"> [!{ALERT[level]}]")
    if fs.status == "agreed":
        finder = "found by both" if fs.found_by_both else f"found by {owner}"
        lines.append(f"> **{tag}, agreed by both reviewers** ({finder}, confirmed by {judge}). {claim}")
    else:
        if fs.last_verdict is None:
            lines.append(f"> **{tag}, disputed.** {owner} holds it, {judge} did not judge it. {claim}")
        else:
            lines.append(f"> **{tag}, disputed.** {owner} holds it, {judge} {_verb(fs.last_verdict.verdict)}. {claim}")
    if note:
        lines.append(f"> _pr-duet: {_one_line(note)}._")
    evidence = _safe(f.evidence.strip())
    if evidence.count("```") % 2:
        evidence += "\n```"
    lines += ["", evidence, ""]
    if f.recommendation.strip():
        lines.append(f"Suggested: {_safe(f.recommendation.strip())}")
    if fs.status == "disputed" and fs.last_verdict is not None:
        v = fs.last_verdict
        objection = _safe(_one_line(f"{v.reason} {v.evidence}"))
        lines += ["", f"**{judge}'s objection:** {objection}".rstrip()]
        if fs.last_response is not None:
            r = fs.last_response
            reply = _safe(_one_line(f"{r.reason} {r.evidence}"))
            lines.append(f"**{owner}'s reply:** {reply}".rstrip())
    return "\n".join(lines).rstrip() + "\n"


def _facts_comment(fs: FindingState, note: str, reraise_url: str = "") -> str:
    """The claim, its evidence and the fix. A disputed finding is marked unconfirmed, without the debate."""
    f = fs.finding
    level = fs.level
    claim = _safe(_one_line(f.claim))
    tag = f"{level}, pre-existing" if fs.pre_existing else level
    tag = tag if fs.status == "agreed" else f"{tag}, unconfirmed"
    lines = [_reraise_line(reraise_url)] if reraise_url else []
    lines += [f"> [!{ALERT[level]}]", f"> **{tag}.** {claim}"]
    if note:
        note = _one_line(note)
        lines.append(f"> _{note[:1].upper()}{note[1:]}._")
    evidence = _safe(f.evidence.strip())
    if evidence.count("```") % 2:
        evidence += "\n```"
    lines += ["", evidence, ""]
    if f.recommendation.strip():
        lines.append(f"Suggested: {_safe(f.recommendation.strip())}")
    return "\n".join(lines).rstrip() + "\n"


def _reraise_url(state: ReviewState, fs: FindingState) -> str:
    """The declined prior a P0 finding repeats, or "" for any other finding."""
    p = state.priors.get(fs.finding.repeats) if fs.finding.repeats else None
    return p.url if p is not None and p.status == "declined" and fs.level == "P0" else ""


def _still_open(state: ReviewState, fs: FindingState) -> str:
    """The url of the open prior an introduced finding repeats: an earlier defect nobody fixed or answered."""
    p = state.priors.get(fs.finding.repeats) if fs.finding.repeats else None
    return p.url if p is not None and p.status == "open" and not fs.pre_existing else ""


def _not_posted(omitted: int) -> str:
    return f"{omitted} non-blocking {'suggestion was' if omitted == 1 else 'suggestions were'} not posted."


def _clean_note(state: ReviewState, meta: RenderMeta, omitted: int) -> str:
    sha = f"`{meta.head[:7]}`"
    if omitted:
        return f"No blocking findings at {sha}. {_not_posted(omitted)}"
    note = f"pr-duet found no issues at {sha}"
    if meta.since:
        note += f" (changes since `{meta.since[:7]}`)"
    note += "."
    fixed = sum(1 for p in state.priors.values() if p.status == "fixed")
    declined = sum(1 for p in state.priors.values() if p.status == "declined")
    if fixed or declined:
        note += f" Earlier findings: {fixed} fixed, {declined} declined by the author."
    return note


def _unchecked_note(state: ReviewState) -> str:
    """Names the earlier confirmed blockers the brief left out for length, and says so when pr-duet's earlier
    findings could not be read at all: nobody checked whether they are fixed."""
    notes = []
    if state.priors_unread:
        notes.append(
            "Not checked: pr-duet's earlier findings on this PR could not be read, so an earlier blocker may still "
            "be open."
        )
    left = state.unchecked()
    if left:
        urls = ", ".join(p.url for p in left)
        what = "finding was" if len(left) == 1 else "findings were"
        notes.append(
            f"Not checked: {len(left)} earlier P0 or P1 {what} left out of the reviewers' brief for length: {urls}"
        )
    return "\n\n".join(notes)


def _shown_level(fs: FindingState, carried: Prior | None) -> str:
    """A repeat of a carried blocker is shown and counted at the more severe of its level and the blocker's: a
    disputed repeat leaves the earlier confirmed blocker standing."""
    if carried is None:
        return fs.level
    return min(fs.level, carried.level, key=lambda level: LEVEL_ORDER.get(level, LEVEL_ORDER["P2"]))


def _blocking(fs: FindingState) -> bool:
    """What the blocking-only variant keeps: agreed, introduced P0 and P1."""
    return fs.status == "agreed" and not fs.pre_existing and fs.level in ("P0", "P1")


def _repeats_blocker(fs: FindingState, blockers: dict[str, Prior]) -> bool:
    """A repeat of a carried open blocker (one that did not end agreed, or the blocker would not be carried): the
    blocking-only variant lists the blocker itself, so the follow-ups leave the repeat out and nothing counts it as
    left out."""
    return not fs.pre_existing and (fs.finding.repeats or "") in blockers


def _place(
    state: ReviewState, dm: DiffMap, style: str, introduced: list[FindingState]
) -> tuple[list[dict], list[FindingState], list[tuple[FindingState, str]]]:
    """Each introduced finding's place: an inline comment, the body (no line to anchor to), or the still-open list.
    Every variant places a finding the same way, so its comment is the same bytes in each."""
    comments: list[dict] = []
    in_body: list[FindingState] = []
    still_open: list[tuple[FindingState, str]] = []
    for fs in introduced:
        url = _still_open(state, fs)
        if url:  # already raised and unanswered: listed once in the body, not commented on again
            still_open.append((fs, url))
            continue
        a = anchor(dm, fs.finding.file, fs.finding.line_start, fs.finding.line_end)
        if a is None:
            in_body.append(fs)
            continue
        body = render_comment(fs, a.note, style, _reraise_url(state, fs))
        comment = {"path": a.path, "line": a.line, "side": "RIGHT", "body": body}
        if a.start_line is not None:
            comment["start_line"] = a.start_line
            comment["start_side"] = "RIGHT"
        comments.append(comment)
    return comments, in_body, still_open


def _body_sections(
    state: ReviewState,
    style: str,
    still_open: list[tuple[FindingState, str]],
    carried: list[Prior],
    in_body: list[FindingState],
    pre_existing: list[FindingState],
) -> list[str]:
    """The sections under the list: still open from earlier reviews, findings outside the diff, pre-existing."""
    lines: list[str] = []
    if still_open or carried:
        word = "unconfirmed" if style == "facts" else "disputed"
        blockers = {p.id: p for p in state.carried()}
        lines += ["", "### Still open from earlier reviews", ""]
        for fs, url in still_open:
            claim = _safe(_one_line(fs.finding.claim))
            blocker = blockers.get(fs.finding.repeats or "")
            if blocker is not None:  # the repeat did not end agreed: the earlier confirmed blocker stands
                lines.append(
                    f"- {_shown_level(fs, blocker)} {claim} \u2014 earlier: {url}. Confirmed earlier and still "
                    f"blocking; this review's repeat of it is {word}."
                )
            else:
                tag = fs.level if fs.status == "agreed" else f"{fs.level}, {word}"
                lines.append(f"- {tag} {claim} \u2014 earlier: {url}")
        lines += [f"- {p.level} {_safe(_one_line(p.claim))} \u2014 earlier: {p.url}" for p in carried]
    if in_body:
        lines += ["", OUTSIDE_HEADING, "", NO_THREAD_NOTE, ""]
        for fs in in_body:
            note = "no changed line in this file to anchor to"
            # the hidden line makes it a prior on the next run, as a folded comment is: it has no thread either
            lines += [_folded_line(fs.finding.file, fs.finding.line_start)]
            lines += [render_comment(fs, note, style, _reraise_url(state, fs)), ""]
    if pre_existing:
        lines += ["", "### Pre-existing issues", "", PRE_EXISTING_NOTE, ""]
        for fs in pre_existing:
            # a permitted P0 re-raise links its prior here too, or the next run would not know it was raised again
            lines += [render_comment(fs, style=style, reraise_url=_reraise_url(state, fs)), ""]
    return lines


def settled_lines(state: ReviewState) -> list[str]:
    """Hidden lines, one per open prior a posted finding repeats, saying how this review settled it. The repeat
    gets no inline comment of its own (it is listed as still open, held back as a follow-up, or pre-existing), so
    without them the next run would read the prior's level and confirmation from its first comment alone: a P1
    first posted unconfirmed and confirmed by a later review would stop blocking, and one the reviewers agreed down
    to P2 or pre-existing would block again. A disputed repeat of a confirmed blocker leaves the blocker standing, at
    its own level: a disputed P0 repeat of a P1 blocker is shown as P0 here but stays a confirmed P1.
    priors.build reads them back (priors.SETTLED)."""
    blockers = {p.id: p for p in state.carried()}
    settled: dict[str, tuple[str, bool]] = {}
    for fs in state.posted():
        p = state.priors.get(fs.finding.repeats or "")
        if p is None or p.status != "open":
            continue
        blocker = blockers.get(p.id)
        if blocker is not None:  # the blocker's own level: a disputed escalation of it was not agreed
            level, confirmed = blocker.level, True
        else:  # a pre-existing defect does not count against the PR: no longer a confirmed blocker of it
            level, confirmed = fs.level, fs.status == "agreed" and not fs.pre_existing
        rank = (confirmed, -LEVEL_ORDER[level])
        if p.id not in settled or rank > (settled[p.id][1], -LEVEL_ORDER[settled[p.id][0]]):
            settled[p.id] = (level, confirmed)
    return [
        f"<!-- pr-duet:settled {pid} level={level} confirmed={'yes' if confirmed else 'no'} -->"
        for pid, (level, confirmed) in settled.items()
    ]


def _render_followups(
    state: ReviewState, dm: DiffMap, meta: RenderMeta, style: str, followups: list[FindingState]
) -> Rendered:
    """What the blocking-only variant left out, to post after it: the same inline comments as the full variant,
    under a short heading and the body-only sections. No table and no blocking line: none of it blocks."""
    n_agreed = sum(1 for fs in followups if fs.status == "agreed")
    head_marker = marker(meta.head, meta.rounds, n_agreed, len(followups) - n_agreed)
    sha = f"`{meta.head[:7]}`"
    if not followups:
        return Rendered(f"{head_marker}\nNo follow-ups at {sha}.\n")
    introduced = [fs for fs in followups if not fs.pre_existing]
    pre_existing = [fs for fs in followups if fs.pre_existing]
    comments, in_body, still_open = _place(state, dm, style, introduced)
    lines = [head_marker, f"Follow-ups: non-blocking suggestions from the review at {sha}."]
    lines += _body_sections(state, style, still_open, [], in_body, pre_existing)
    ids = [fs.finding.id for fs in in_body + pre_existing]
    return Rendered("\n".join(lines).rstrip() + "\n", comments, ids)


def render_review(
    state: ReviewState,
    dm: DiffMap,
    meta: RenderMeta,
    style: str = "full",
    blocking_only: bool = False,
    followups: bool = False,
) -> Rendered:
    """The review in `style`. `blocking_only`: only what blocks, with a line saying the rest was left out.
    `followups`: only that rest (docs/rendering.md). The two are exclusive."""
    if blocking_only and followups:
        raise ValueError("blocking_only and followups are exclusive")
    posted = state.posted()
    # the trailer the next run reads (priors._trailer): TRAILER, then the lines. A 422 fold may follow it.
    trailer = settled_lines(state)
    settled = "".join(f"\n{line}" for line in [TRAILER, *trailer]) if trailer else ""
    # earlier confirmed blockers still open: they block in every variant. One a listed introduced finding repeats
    # (a disputed repeat) is listed by that finding, not twice, at the blocker's level or higher.
    blockers = {p.id: p for p in state.carried()}
    left_out = [fs for fs in posted if not _blocking(fs) and not _repeats_blocker(fs, blockers)]
    if followups:
        return _render_followups(state, dm, meta, style, left_out)
    omitted = 0
    if blocking_only:  # a review that only says what blocks: agreed, introduced P0 and P1
        posted = [fs for fs in posted if _blocking(fs)]
        omitted = len(left_out)
    listed = {fs.finding.repeats for fs in posted if fs.finding.repeats and not fs.pre_existing}
    carried = [p for p in blockers.values() if p.id not in listed]
    n_agreed = sum(1 for fs in posted if fs.status == "agreed")
    n_disputed = len(posted) - n_agreed
    head_marker = marker(meta.head, meta.rounds, n_agreed, n_disputed)
    if not posted and not carried:
        unchecked = _unchecked_note(state)
        body = f"{head_marker}\n{_clean_note(state, meta, omitted)}\n" + (f"\n{unchecked}\n" if unchecked else "")
        return Rendered(body + (f"{settled}\n" if settled else ""))
    counts = state.counts()
    introduced = [fs for fs in posted if not fs.pre_existing]
    pre_existing = [fs for fs in posted if fs.pre_existing]
    # P0 to P2 count what this PR did; a defect already at base is counted, listed and explained apart from them
    by_level = {"P0": 0, "P1": 0, "P2": 0}
    for fs in introduced:
        by_level[_shown_level(fs, blockers.get(fs.finding.repeats or ""))] += 1
    for p in carried:
        by_level[p.level] += 1
    comments, in_body, still_open = _place(state, dm, style, introduced)

    facts = style == "facts"
    rounds_word = "round" if meta.rounds == 1 else "rounds"
    open_ids = {fs.finding.id for fs, _ in still_open}
    # the marker stays in both styles: has_marker finds an earlier review of the head by it, and it never renders
    lines = [
        head_marker,
        "| Level | Count |",
        "| --- | ---: |",
        f"| P0 | {by_level['P0']} |",
        f"| P1 | {by_level['P1']} |",
        f"| P2 | {by_level['P2']} |",
        f"| pre-existing | {len(pre_existing)} |",
        f"| {'unconfirmed' if facts else 'disputed'} | {n_disputed} |",
        "",
    ]
    if not facts:
        lines += [
            f"**pr-duet** on `{meta.head[:7]}`: Claude ({_safe(_one_line(meta.claude_model)) or 'default'}) and "
            f"Codex ({_safe(_one_line(meta.codex_model)) or 'default'}), {meta.rounds} {rounds_word}.",
            f"Claude found {counts['found_claude']}, Codex found {counts['found_codex']}, "
            f"{counts['found_by_both']} found by both, {counts['withdrawn']} withdrawn after debate.",
            "",
        ]
    lines += [
        f"- {fs.level}{', pre-existing' if fs.pre_existing else ''} `{_path(fs.finding.file)}:{fs.finding.line_start}` "
        f"{_safe(_one_line(fs.finding.claim))}"
        for fs in introduced + pre_existing
        if fs.finding.id not in open_ids
    ]
    lines += ["", BLOCKING_LINE.format(word="unconfirmed" if facts else "disputed")]
    if _unchecked_note(state):
        lines += ["", _unchecked_note(state)]
    if omitted:
        lines += ["", _not_posted(omitted)]
    lines += _body_sections(state, style, still_open, carried, in_body, pre_existing)
    ids = [fs.finding.id for fs in in_body + pre_existing]
    return Rendered("\n".join(lines).rstrip() + "\n" + (f"{settled}\n" if settled else ""), comments, ids)


def fold_comments(comments: list[dict]) -> str:
    """The inline comments as a body section, for a review GitHub would not anchor (422 on a comment line). A hidden
    line before each gives its path and line, so the next run takes it as a prior like an inline comment
    (priors.build). The visible path is escaped (`_path`) so a file name cannot add a line."""
    lines = ["", FOLD_HEADING, "", NO_THREAD_NOTE, ""]
    for c in comments:
        lines += [_folded_line(c["path"], c["line"]), f"`{_path(c['path'])}:{c['line']}`", "", c["body"], ""]
    return "\n".join(lines)
