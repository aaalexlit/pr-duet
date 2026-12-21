import pytest

from pr_duet.forge import PRComment
from pr_duet.priors import build, parse_head
from pr_duet.protocol import Finding, Verdict
from pr_duet.render import render_comment
from pr_duet.state import FindingState


def test_parse_head_facts_p2():
    body = "> [!NOTE]\n> **P2.** Slack reports IPs…\n\nevidence"
    assert parse_head(body) == ("P2", "Slack reports IPs…", False, True)


def test_parse_head_unconfirmed_p1():
    assert parse_head("> [!WARNING]\n> **P1, unconfirmed.** Retry never stops.") == (
        "P1",
        "Retry never stops.",
        False,
        False,
    )


def test_parse_head_preexisting():
    assert parse_head("> [!NOTE]\n> **P2, pre-existing.** Old bug.") == ("P2", "Old bug.", False, True)


def test_parse_head_full_style_with_marker():
    body = (
        "<!-- pr-duet:C1 status=disputed level=P1 -->\n> [!WARNING]\n"
        "> **P1, disputed.** Claude holds it, Codex refuted it. The loop never ends.\n\nevidence"
    )
    assert parse_head(body) == ("P1", "The loop never ends.", False, False)
    agreed = (
        "<!-- pr-duet:C2 status=agreed level=P2 -->\n> [!NOTE]\n"
        "> **P2, agreed by both reviewers** (found by Claude, confirmed by Codex). Wrong key.\n"
    )
    assert parse_head(agreed) == ("P2", "Wrong key.", False, True)


def test_parse_head_reraise_flag():
    body = "Raised again after the author declined it: https://x/y#discussion_r5\n\n> **P0.** Token leaks."
    assert parse_head(body) == ("P0", "Token leaks.", True, True)


def test_parse_head_unparseable():
    assert parse_head("\n> some free text\nmore") == ("?", "some free text", False, False)
    assert parse_head("") == ("?", "", False, False)


@pytest.mark.parametrize("status,verdict", [("agreed", None), ("disputed", "refute"), ("disputed", None)])
def test_parse_head_reads_what_render_writes(status, verdict):
    f = Finding(
        id="C1",
        severity="blocking",
        axis="correctness",
        file="a.py",
        line_start=1,
        line_end=1,
        claim="Loop  never\nends.",
        evidence="e",
        recommendation="r",
        confidence=0.9,
    )
    fs = FindingState(finding=f, side="claude", round_found=1, original_severity="blocking", status=status)
    if verdict:
        fs.last_verdict = Verdict(id="C1", verdict=verdict, duplicate_of=None, severity=None, reason="no", evidence="x")
    for style in ("full", "facts"):
        level, claim, reraise, confirmed = parse_head(render_comment(fs, style=style))
        assert (level, claim, reraise) == ("P1", "Loop never ends.", False)
        assert confirmed == (status == "agreed")


def _c(id, thread=None, created_at="2026-12-01T00:00:00Z", body="x", author="lead", **kw):
    kw.setdefault("line", 3)
    return PRComment("inline", id, author, body, created_at, path="a.py", thread=thread or id, **kw)


def test_build_attaches_thread_replies_in_order():
    own = [
        _c(10, author="me", body="> **P2.** First.", resolved=True),
        _c(20, author="me", line=None, body="> **P1, unconfirmed.** Second."),
    ]
    other = _c(21, thread=20, created_at="2026-12-01T00:00:00Z")
    replies = [
        _c(12, thread=10, created_at="2026-12-03T00:00:00Z", body="later"),
        _c(11, thread=10, created_at="2026-12-02T00:00:00Z", body="earlier"),
        other,
    ]
    priors = build(own, replies, "https://github.com/o/r/pull/7")
    assert [p.id for p in priors] == ["G10", "G20"]
    assert [r.body for r in priors[0].replies] == ["earlier", "later"]
    assert priors[0].comment_id == 10 and priors[0].level == "P2" and priors[0].claim == "First."
    assert priors[0].resolved is True and priors[0].status == "open" and priors[0].reply_excerpt == ""
    assert priors[0].url == "https://github.com/o/r/pull/7#discussion_r10"
    assert priors[1].line == "outdated" and priors[1].level == "P1" and priors[1].confirmed is False
    assert [r.id for r in priors[1].replies] == [21]


def test_build_marks_a_prior_that_a_reraise_links_to():
    def c(cid, body, path="a.py"):
        return PRComment(kind="inline", id=cid, author="me", body=body, created_at="t", path=path, line=3)

    url = "https://github.com/o/r/pull/7"
    g1 = c(1, "> **P1.** Old.")
    g2 = c(2, f"Raised again after the author declined it: {url}#discussion_r1\n\n> **P0.** Old again.")
    other = c(3, "> **P2.** Unrelated.")
    priors = {p.id: p for p in build([g1, g2, other], [], url)}
    assert priors["G1"].reraised and not priors["G2"].reraised and not priors["G3"].reraised
    assert priors["G2"].reraise


def test_build_survives_a_body_that_ends_at_the_reraise_marker():
    body = "Raised again after the author declined it"
    c = PRComment(kind="inline", id=1, author="me", body=body, created_at="t", path="a.py", line=3)
    assert [p.reraise for p in build([c], [], "https://github.com/o/r/pull/7")] == [True]


def test_parse_head_reraise_only_from_the_first_line():
    quoted = (
        "> [!CAUTION]\n> **P0.** Token leaks.\n\nThe old comment said: Raised again after the author declined it: x"
    )
    assert parse_head(quoted) == ("P0", "Token leaks.", False, True)
    marked = "<!-- pr-duet:C1 status=agreed level=P0 -->\nRaised again after the author declined it: x\n> **P0.** T."
    assert parse_head(marked)[2] is True


def test_build_ignores_a_reraise_phrase_quoted_in_the_evidence():
    url = "https://github.com/o/r/pull/7"
    g1 = PRComment(kind="inline", id=1, author="me", body="> **P1.** Old.", created_at="t", path="a.py", line=3)
    body = f"> **P1.** New.\n\nSee: Raised again after the author declined it: {url}#discussion_r1"
    g2 = PRComment(kind="inline", id=2, author="me", body=body, created_at="t", path="a.py", line=3)
    priors = {p.id: p for p in build([g1, g2], [], url)}
    assert not priors["G2"].reraise and not priors["G1"].reraised
