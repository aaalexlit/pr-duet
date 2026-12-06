"""Deterministic review text (docs/rendering.md). No model in the loop."""

from __future__ import annotations

from dataclasses import dataclass, field

from pr_duet.diff import DiffMap, anchor
from pr_duet.forge import marker
from pr_duet.state import FindingState, ReviewState

ALERT = {"P0": "CAUTION", "P1": "WARNING", "P2": "NOTE"}
NAME = {"claude": "Claude", "codex": "Codex"}
# Styles (config.STYLES): full says who found each finding, who judged it, the debate, the run's models and
# rounds; facts gives the findings alone, with nothing visible that says how they were reached.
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
    return text.replace("<!--", "<!- -").replace("-->", "- ->")


def render_comment(fs: FindingState, note: str = "", style: str = "full") -> str:
    if style == "facts":
        return _facts_comment(fs, note)
    f = fs.finding
    level = fs.level
    owner, judge = NAME[fs.side], NAME[fs.judge]
    claim = _safe(_one_line(f.claim))
    origin = " origin=pre-existing" if fs.pre_existing else ""
    tag = f"{level}, pre-existing" if fs.pre_existing else level
    lines = [f"<!-- pr-duet:{f.id} status={fs.status} level={level}{origin} -->", f"> [!{ALERT[level]}]"]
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


def _facts_comment(fs: FindingState, note: str) -> str:
    """The claim, its evidence and the fix. A disputed finding is marked unconfirmed, without the debate."""
    f = fs.finding
    level = fs.level
    claim = _safe(_one_line(f.claim))
    tag = f"{level}, pre-existing" if fs.pre_existing else level
    tag = tag if fs.status == "agreed" else f"{tag}, unconfirmed"
    lines = [f"> [!{ALERT[level]}]", f"> **{tag}.** {claim}"]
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


def render_review(state: ReviewState, dm: DiffMap, meta: RenderMeta, style: str = "full") -> Rendered:
    posted = state.posted()
    counts = state.counts()
    introduced = [fs for fs in posted if not fs.pre_existing]
    pre_existing = [fs for fs in posted if fs.pre_existing]
    # P0 to P2 count what this PR did; a defect already at base is counted, listed and explained apart from them
    by_level = {"P0": 0, "P1": 0, "P2": 0}
    for fs in introduced:
        by_level[fs.level] += 1
    comments: list[dict] = []
    in_body: list[FindingState] = []
    for fs in introduced:
        a = anchor(dm, fs.finding.file, fs.finding.line_start, fs.finding.line_end)
        if a is None:
            in_body.append(fs)
            continue
        comment = {"path": a.path, "line": a.line, "side": "RIGHT", "body": render_comment(fs, a.note, style)}
        if a.start_line is not None:
            comment["start_line"] = a.start_line
            comment["start_side"] = "RIGHT"
        comments.append(comment)

    facts = style == "facts"
    rounds_word = "round" if meta.rounds == 1 else "rounds"
    # the marker stays in both styles: has_marker finds an earlier review of the head by it, and it never renders
    lines = [
        marker(meta.head, meta.rounds, counts["agreed"], counts["disputed"]),
        "| Level | Count |",
        "| --- | ---: |",
        f"| P0 | {by_level['P0']} |",
        f"| P1 | {by_level['P1']} |",
        f"| P2 | {by_level['P2']} |",
        f"| pre-existing | {len(pre_existing)} |",
        f"| {'unconfirmed' if facts else 'disputed'} | {counts['disputed']} |",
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
    if posted:
        lines += [
            f"- {fs.level}{', pre-existing' if fs.pre_existing else ''} `{fs.finding.file}:{fs.finding.line_start}` "
            f"{_safe(_one_line(fs.finding.claim))}"
            for fs in introduced + pre_existing
        ]
    else:
        lines.append("No findings." if facts else "No findings survived the review.")
    if in_body:
        lines += ["", "### Findings outside the diff", ""]
        for fs in in_body:
            lines += [render_comment(fs, "no changed line in this file to anchor to", style), ""]
    if pre_existing:
        lines += ["", "### Pre-existing issues", "", PRE_EXISTING_NOTE, ""]
        for fs in pre_existing:
            lines += [render_comment(fs, style=style), ""]
    ids = [fs.finding.id for fs in in_body + pre_existing]
    return Rendered("\n".join(lines).rstrip() + "\n", comments, ids)


def fold_comments(comments: list[dict]) -> str:
    """The inline comments as a body section, for a review GitHub would not anchor (422 on a comment line)."""
    lines = ["", "### Comments GitHub could not anchor to the diff", ""]
    for c in comments:
        lines += [f"`{c['path']}:{c['line']}`", "", c["body"], ""]
    return "\n".join(lines)
