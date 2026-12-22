"""pr-duet's own earlier inline comments ("priors") and the thread replies under them.

A rerun on a new head must not post again what the author already answered. Each inline comment of a pr-duet
review becomes a prior with the id `G<comment id>`; the replies by people with write access travel with it, so the
reviewers can tell a fixed finding from a declined one. How the reviewers and the orchestrator settle a prior is in
`docs/review-protocol.md`, section "Earlier pr-duet findings"."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .forge import PRComment

RERAISE = "Raised again after the author declined it"
# `**P2.** claim` (facts), `**P1, unconfirmed.** claim`, `**P2, pre-existing.** claim` and, in the full style,
# `**P1, agreed by both reviewers** (found by ...). claim` / `**P1, disputed.** X holds it, Y refuted it. claim`
_HEAD = re.compile(r"\*\*(P[0-2])(?:,\s*([^*]*?))?\.?\*\*[ \t]*(.*)")
# what the full style puts between the tag and the claim
_LEAD = re.compile(r"^(?:\(found by [^)]*\)|\S+ holds it, [^.]*?)\.\s+")


@dataclass
class Prior:
    id: str  # "G<comment id>"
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


def build(
    own_inline: list[PRComment], replies: list[PRComment], pr_url: str, own_bodies: list[str] | tuple = ()
) -> list[Prior]:
    """A prior per own inline comment, in the order given, with the replies of its thread by `created_at`.
    `own_bodies`: the bodies of pr-duet's own earlier reviews, for the re-raises posted there."""
    out = []
    by_id = {c.id: c for c in own_inline}
    reraised: set[int] = set()
    for c in own_inline:
        first = _reraise_rest(c.body) or ""  # a body may end exactly at the marker
        reraised.update(int(m) for m in re.findall(r"discussion_r(\d+)", first) if int(m) in by_id and int(m) != c.id)
    for body in own_bodies:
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
