"""Deterministic review text (docs/rendering.md). No model in the loop."""

from __future__ import annotations

from dataclasses import dataclass, field
from textwrap import indent

from pr_duet.diff import DiffMap, anchor
from pr_duet.forge import marker
from pr_duet.priors import RERAISE, Prior
from pr_duet.protocol import Finding
from pr_duet.state import LEVEL_ORDER, FindingState, ReviewState

ALERT = {"P0": "CAUTION", "P1": "WARNING", "P2": "NOTE"}
NAME = {"claude": "Claude", "codex": "Codex"}
# Styles (config.STYLES): full says who found each finding, who judged it, the debate, the run's models and
# rounds; facts gives the findings alone, with nothing visible that says how they were reached.
BLOCKING_LINE = "Only agreed P0 and P1 findings block merging. P2 and {word} findings are suggestions."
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
    """Model or PR text for a body or comment: no `<!--` or `-->`, so it cannot add a hidden line or a marker."""
    return text.replace("<!--", "<!- -").replace("-->", "- ->")


def _path(path: str) -> str:
    """A file path for the body: a PR's file name (or a model's `file`) may hold a newline or a marker, which would
    let it add a line of its own. Unprintable characters are written as escapes and the path is made safe like model
    text."""
    return _safe("".join(ch if ch.isprintable() else ch.encode("unicode_escape").decode("ascii") for ch in path))


def _detail(f: Finding) -> list[str]:
    """The evidence, with a code fence it left open closed, and the suggested fix."""
    evidence = _safe(f.evidence.strip())
    if evidence.count("```") % 2:
        evidence += "\n```"
    lines = ["", evidence, ""]
    if f.recommendation.strip():
        lines.append(f"Suggested: {_safe(f.recommendation.strip())}")
    return lines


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
    lines += _detail(f)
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
    lines += _detail(f)
    return "\n".join(lines).rstrip() + "\n"


def _reraise_url(state: ReviewState, fs: FindingState) -> str:
    """The declined prior a P0 finding repeats, or "" for any other finding."""
    p = state.priors.get(fs.finding.repeats) if fs.finding.repeats else None
    return p.url if p is not None and p.status == "declined" and fs.level == "P0" else ""


def _still_open(state: ReviewState, fs: FindingState) -> str:
    """The url of the open prior an introduced finding repeats: an earlier defect nobody fixed or answered."""
    p = state.priors.get(fs.finding.repeats) if fs.finding.repeats else None
    return p.url if p is not None and p.status == "open" and not fs.pre_existing else ""


def _newly_blocking(state: ReviewState, fs: FindingState) -> bool:
    """A blocking repeat whose open priors do not record a confirmed blocker. The next run knows an earlier finding
    only by its inline comment, so this one needs a comment of its own to go on blocking (ReviewState.carried)."""
    priors = [state.priors[pid] for pid in fs.repeated if pid in state.priors]
    recorded = any(p.status == "open" and p.confirmed and p.level in ("P0", "P1") for p in priors)
    return _blocking(fs) and not recorded


def _not_posted(omitted: int) -> str:
    return f"{omitted} non-blocking {'suggestion was' if omitted == 1 else 'suggestions were'} not posted."


def _clean_note(state: ReviewState, meta: RenderMeta, omitted: int) -> str:
    sha = f"`{meta.head[:7]}`"
    if omitted:
        return f"No blocking findings at {sha}. {_not_posted(omitted)}"
    note = f"pr-duet found no issues at {sha}."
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
        a = anchor(dm, fs.finding.file, fs.finding.line_start, fs.finding.line_end)
        if url and (a is None or not _newly_blocking(state, fs)):
            still_open.append((fs, url))  # already raised and unanswered: listed in the body, not commented on again
            continue
        if a is None:
            in_body.append(fs)
            continue
        notes = [a.note, f"raised earlier in {url} and still open" if url else ""]
        body = render_comment(fs, "; ".join(n for n in notes if n), style, _reraise_url(state, fs))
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
            f = fs.finding
            claim = f"`{_path(f.file)}:{f.line_start}` {_safe(_one_line(f.claim))}"
            blocker = blockers.get(fs.finding.repeats or "")
            if blocker is not None:  # the repeat did not end agreed: the earlier confirmed blocker stands
                lines.append(
                    f"- {_shown_level(fs, blocker)} {claim} \u2014 earlier: {url}. Confirmed earlier and still "
                    f"blocking; this review's repeat of it is {word}."
                )
            else:
                tag = fs.level if fs.status == "agreed" else f"{fs.level}, {word}"
                lines.append(f"- {tag} {claim} \u2014 earlier: {url}")
            lines.append(indent("\n".join(_detail(f)).rstrip(), "  "))  # indented: it stays in the list item
        for p in carried:  # no evidence of this run: it is in the linked comment
            place = f"{_path(p.path)}:{p.line}" if isinstance(p.line, int) else _path(p.path)
            lines.append(f"- {p.level} `{place}` {_safe(_one_line(p.claim))} \u2014 earlier: {p.url}")
    if in_body:
        lines += ["", "### Findings outside the diff", ""]
        for fs in in_body:
            note = "no changed line in this file to anchor to"
            lines += [render_comment(fs, note, style, _reraise_url(state, fs)), ""]
    if pre_existing:
        lines += ["", "### Pre-existing issues", "", PRE_EXISTING_NOTE, ""]
        for fs in pre_existing:
            lines += [render_comment(fs, style=style, reraise_url=_reraise_url(state, fs)), ""]
    return lines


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
        return Rendered(body)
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
    return Rendered("\n".join(lines).rstrip() + "\n", comments, ids)


def fold_comments(comments: list[dict]) -> str:
    """The inline comments as a body section, for a review GitHub would not anchor (422 on a comment line). The path
    is escaped (`_path`) so a file name cannot add a line."""
    lines = ["", "### Comments GitHub could not anchor to the diff", ""]
    for c in comments:
        lines += [f"`{_path(c['path'])}:{c['line']}`", "", c["body"], ""]
    return "\n".join(lines)
