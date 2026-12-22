"""pr-duet's own earlier inline comments ("priors") and the thread replies under them.

A rerun on a new head must not post again what the author already answered. Each inline comment of a pr-duet
review becomes a prior with the id `G<comment id>` (a finding in the review body, outside the diff or folded there
after GitHub would not anchor it, gets `G<review id>-<n>`); the replies by people with write access travel with it
(for a body finding, their PR comments that link to its review), so the reviewers can tell a fixed finding from a
declined one. How the reviewers and the orchestrator settle a prior is in
`docs/review-protocol.md`, section "Earlier pr-duet findings"."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, field

from .forge import PRComment

RERAISE = "Raised again after the author declined it"
# A hidden line at the end of a review body: how that review settled an open prior a finding repeated, which the
# prior's own comment no longer says (render.settled_lines). The newest one wins over the comment's head. Only the
# trailer pr-duet writes counts: the run of them right after the TRAILER line (_trailer).
SETTLED = re.compile(r"^<!-- pr-duet:settled (G\d+(?:-\d+)?) level=(P[0-2]) confirmed=(yes|no) -->$")
# The hidden line that opens that trailer. No text a model, a PR or a person wrote can put it on a line of its own:
# render escapes every `<!--` in it (render._safe), so it is the boundary, not a visible heading.
TRAILER = "<!-- pr-duet:trailer -->"
# A hidden line before each finding in a review body that is a prior: one outside the diff (render._body_sections)
# and each inline comment folded in after GitHub refused its anchor (render.fold_comments): the path and line, as
# JSON. The comment runs to the next one or the body's end.
FOLDED = "<!-- pr-duet:folded "
FOLD_HEADING = "### Comments GitHub could not anchor to the diff"
OUTSIDE_HEADING = "### Findings outside the diff"
# `**P2.** claim` (facts), `**P1, unconfirmed.** claim`, `**P2, pre-existing.** claim` and, in the full style,
# `**P1, agreed by both reviewers** (found by ...). claim` / `**P1, disputed.** X holds it, Y refuted it. claim`
_HEAD = re.compile(r"\*\*(P[0-2])(?:,\s*([^*]*?))?\.?\*\*[ \t]*(.*)")
# what the full style puts between the tag and the claim
_LEAD = re.compile(r"^(?:\(found by [^)]*\)|\S+ holds it, [^.]*?)\.\s+")


@dataclass
class Prior:
    id: str  # "G<comment id>", or "G<review id>-<n>" for a comment folded into a review body
    comment_id: int
    path: str
    line: int | str | None  # "outdated" when the line is no longer in the diff, "file" for a whole-file comment
    level: str  # "P0" | "P1" | "P2" | "?"
    claim: str
    reraise: bool
    confirmed: bool
    resolved: bool | None
    url: str
    replies: list[PRComment] = field(default_factory=list)
    status: str = "open"
    reply_excerpt: str = ""
    reraised: bool = False  # another prior is a re-raise whose first line links to this one


def _reraise_rest(body: str) -> str | None:
    """What follows RERAISE on the comment's first line after the marker, or None when that line is no re-raise.
    render puts the line there; the phrase quoted deeper, in the evidence, marks nothing."""
    for line in body.splitlines():
        text = line.strip()
        if not text or (text.startswith("<!--") and text.endswith("-->")):
            continue
        return text[len(RERAISE) :] if text.startswith(RERAISE) else None
    return None


def parse_head(body: str) -> tuple[str, str, bool, bool]:
    """Level, claim, whether the comment is a re-raise, and whether the finding was confirmed (agreed, or a facts
    finding without `unconfirmed`), from the first lines of pr-duet's comment."""
    reraise = _reraise_rest(body) is not None
    for line in body.splitlines():
        m = _HEAD.search(line)
        if m:
            words = (m.group(2) or "").lower()
            confirmed = "unconfirmed" not in words and "disputed" not in words
            claim = m.group(3).strip()
            return m.group(1), _LEAD.sub("", claim, count=1).strip(), reraise, confirmed
    for line in body.splitlines():
        text = line.strip().lstrip(">").strip()
        if text and not (text.startswith("<!--") and text.endswith("-->")):
            return "?", text, reraise, False
    return "?", "", reraise, False


def _body_reraises(body: str) -> list[int]:
    """The comment ids the re-raise lines of a review body link to. A re-raise with no line to anchor to, or one
    folded into the body after GitHub refused its anchor, is rendered there as in a comment: the RERAISE line
    followed by the finding's `> [!` alert line. A RERAISE line elsewhere (quoted in evidence) marks nothing."""
    lines = body.splitlines()
    out: list[int] = []
    for i, line in enumerate(lines[:-1]):
        if line.startswith(RERAISE) and lines[i + 1].startswith("> [!"):
            out += [int(m) for m in re.findall(r"discussion_r(\d+)", line[len(RERAISE) :])]
    return out


def _folded(body: str) -> list[tuple[dict, str]]:
    """The inline comments folded into a review body: each one's path and line, and its text."""
    out: list[tuple[dict, str]] = []
    for chunk in body.split("\n" + FOLDED)[1:]:
        meta, _, text = chunk.partition(" -->\n")
        try:
            where = json.loads(meta)
        except ValueError:
            continue
        if text.startswith("`"):  # fold_comments' visible `path:line`, one line: the head is read from the comment
            text = text.partition("\n")[2]
        if isinstance(where, dict) and isinstance(where.get("path"), str) and isinstance(where.get("line"), int):
            out.append((where, text))
    return out


def unread_folds(body: str) -> bool:
    """Whether a review body holds a P0 or P1 folded in, or outside the diff, written by an older pr-duet without
    the lines that make each a prior (FOLDED): that blocker cannot be checked, so nobody can say it is fixed. The
    outside-the-diff section runs to the next heading; the folded one is last."""
    lines = body.splitlines()
    if FOLDED in body:
        return False
    for heading in (FOLD_HEADING, OUTSIDE_HEADING):
        if heading not in lines:
            continue
        section = []
        for line in lines[lines.index(heading) + 1 :]:
            if heading == OUTSIDE_HEADING and line.startswith("### "):
                break
            section.append(line)
        if any((m := _HEAD.search(line)) and m.group(1) in ("P0", "P1") for line in section):
            return True
    return False


def _trailer(body: str) -> list[str]:
    """The hidden lines render puts at the end of a review body (SETTLED): the run of them right after the last
    TRAILER line, blank lines skipped, whatever follows (a section folded in after a 422). One elsewhere in the
    body, or a body without TRAILER, marks nothing."""
    lines = body.splitlines()
    if TRAILER not in lines:
        return []
    out: list[str] = []
    for line in lines[len(lines) - lines[::-1].index(TRAILER) :]:
        if not line.strip():
            continue
        if not SETTLED.match(line):
            break
        out.append(line)
    return out


def build(
    own_inline: list[PRComment],
    replies: list[PRComment],
    pr_url: str,
    own_bodies: Sequence[PRComment | str] = (),
) -> list[Prior]:
    """A prior per own inline comment, in the order given, with the replies of its thread by `created_at`, then one
    per finding in a review body behind a FOLDED line (`G<review id>-<n>`), which has no thread: its replies are the
    conversation comments and review bodies in `replies` that link to that review (`#pullrequestreview-<id>`), the
    only way an author can answer it. `own_bodies`: pr-duet's own earlier reviews, oldest first, for the re-raises
    posted there, the folded comments, and how each review settled the priors its findings repeated (SETTLED). A
    bare body string gives no folded priors: they need the review's id."""
    out = []
    by_id = {c.id: c for c in own_inline}
    reraised: set[int] = set()
    for c in own_inline:
        first = _reraise_rest(c.body) or ""  # a body may end exactly at the marker
        reraised.update(int(m) for m in re.findall(r"discussion_r(\d+)", first) if int(m) in by_id and int(m) != c.id)
    bodies = [r if isinstance(r, str) else r.body for r in own_bodies]
    for body in bodies:
        reraised.update(n for n in _body_reraises(body) if n in by_id)
    for c in own_inline:
        level, claim, reraise, confirmed = parse_head(c.body)
        line = "file" if c.file_level else c.line if c.line is not None else "outdated"
        thread = sorted((r for r in replies if r.thread == c.id), key=lambda r: (r.created_at, r.id))
        out.append(
            Prior(
                id=f"G{c.id}",
                comment_id=c.id,
                path=c.path,
                line=line,
                level=level,
                claim=claim,
                reraise=reraise,
                confirmed=confirmed,
                resolved=c.resolved,
                url=f"{pr_url}#discussion_r{c.id}",
                replies=thread,
                reraised=c.id in reraised,
            )
        )
    for r in own_bodies:
        if isinstance(r, str) or not r.id:
            continue
        link = re.compile(rf"pullrequestreview-{r.id}(?!\d)")
        answers = sorted(
            (c for c in replies if c.kind != "inline" and link.search(c.body)), key=lambda c: (c.created_at, c.id)
        )
        for n, (where, text) in enumerate(_folded(r.body), 1):
            level, claim, reraise, confirmed = parse_head(text)
            out.append(
                Prior(
                    id=f"G{r.id}-{n}",
                    comment_id=r.id,
                    path=where["path"],
                    line=where["line"],
                    level=level,
                    claim=claim,
                    reraise=reraise,
                    confirmed=confirmed,
                    resolved=None,
                    url=f"{pr_url}#pullrequestreview-{r.id}",
                    replies=list(answers),
                )
            )
    settled: dict[str, tuple[str, bool]] = {}
    for body in bodies:  # oldest first: the newest review's line wins
        for line in _trailer(body):
            m = SETTLED.match(line)
            if m:
                settled[m.group(1)] = (m.group(2), m.group(3) == "yes")
    for p in out:
        if p.id in settled:
            p.level, p.confirmed = settled[p.id]
    return out


def record(p: Prior, carried: bool = False) -> dict:
    """What run.json keeps of a prior; its status and reply excerpt are filled in when the reviewers settle it.
    `carried`: an open blocker that still blocks though no finding repeats it (ReviewState.carried)."""
    return {
        "id": p.id,
        "path": p.path,
        "line": p.line,
        "level": p.level,
        "confirmed": p.confirmed,
        "claim": p.claim,
        "url": p.url,
        "status": p.status,
        "reply_excerpt": p.reply_excerpt,
        "carried": carried,
    }
