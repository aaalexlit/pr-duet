from pr_duet.diff import DiffMap
from pr_duet.forge import PRComment
from pr_duet.priors import FOLD_HEADING, FOLDED, OUTSIDE_HEADING, TRAILER, Prior, build
from pr_duet.protocol import CrossDoc, Finding, Response, Verdict
from pr_duet.render import ALERT, Rendered, RenderMeta, render_comment, render_review
from pr_duet.state import ReviewState

HEAD = "0123456789abcdef0123456789abcdef01234567"


def finding(
    fid,
    file="a.py",
    start=3,
    end=3,
    severity="blocking",
    axis="correctness",
    claim="Claim.",
    conf=0.9,
    evidence="Evidence here.",
    origin="introduced",
):
    return Finding(
        id=fid,
        file=file,
        line_start=start,
        line_end=end,
        severity=severity,
        axis=axis,
        claim=claim,
        evidence=evidence,
        recommendation="Do this.",
        confidence=conf,
        origin=origin,
    )


def build_state() -> ReviewState:
    st = ReviewState(4, 0.5)
    st.add_findings(
        "claude",
        [
            finding("C1", axis="security"),
            finding("C2", file="b.py", start=7, end=9, severity="non-blocking", axis="tests"),
        ],
        1,
    )
    st.add_findings(
        "codex", [finding("X1", file="a.py", start=3, end=3), finding("X2", file="gone.py", start=1, end=1)], 1
    )
    st.end_round(1)
    st.apply_cross(
        "codex",
        CrossDoc(
            "h",
            [
                Verdict("C1", "confirm", None, None, "Traced it.", "a.py:3"),
                Verdict("C2", "refute", None, None, "A test exists.", "tests/test_b.py:40"),
            ],
        ),
        2,
    )
    st.apply_cross(
        "claude",
        CrossDoc(
            "h",
            [
                Verdict("X1", "duplicate_of", "C1", None, "Same as C1.", "a.py:3"),
                Verdict("X2", "confirm", None, None, "Yes.", "gone.py:1"),
            ],
            [Response("C2", "hold", "The test does not cover exhaustion.", "tests/test_b.py:40 asserts success only")],
        ),
        2,
    )
    st.end_round(2)
    st.end_round(4)  # cap: C2 disputed
    return st


def diffmap() -> DiffMap:
    return DiffMap({"a.py": {1, 2, 3, 4}, "b.py": {7, 8, 9, 20}}, {"a.py": {3}, "b.py": {8, 20}})


def test_agreed_comment_text():
    st = build_state()
    text = render_comment(st.findings["C1"])
    assert text.splitlines()[0] == "<!-- pr-duet:C1 status=agreed level=P0 -->"
    assert text.splitlines()[1] == "> [!CAUTION]"
    assert text.splitlines()[2] == "> **P0, agreed by both reviewers** (found by both, confirmed by Codex). Claim."
    assert "\nEvidence here.\n" in text
    assert text.rstrip().endswith("Suggested: Do this.")


def test_agreed_comment_single_finder_and_note():
    st = build_state()
    text = render_comment(
        st.findings["X2"], note="reported at lines 1-1, outside the diff; anchored to the nearest changed line"
    )
    assert "(found by Codex, confirmed by Claude)" in text
    assert "_pr-duet: reported at lines 1-1, outside the diff; anchored to the nearest changed line._" in text


def test_disputed_comment_text():
    st = build_state()
    text = render_comment(st.findings["C2"])
    lines = text.splitlines()
    assert lines[0] == "<!-- pr-duet:C2 status=disputed level=P2 -->"
    assert lines[1] == "> [!NOTE]"
    assert lines[2] == "> **P2, disputed.** Claude holds it, Codex refuted it. Claim."
    assert "**Codex's objection:** A test exists. tests/test_b.py:40" in text
    assert "**Claude's reply:** The test does not cover exhaustion. tests/test_b.py:40 asserts success only" in text


def test_disputed_without_any_verdict():
    st = ReviewState(1, 0.5)
    st.add_findings("claude", [finding("C1")], 1)
    st.add_findings("codex", [], 1)
    st.end_round(1)
    text = render_comment(st.findings["C1"])
    assert "Claude holds it, Codex did not judge it." in text
    assert "objection" not in text


def test_render_review_body_and_comments():
    st = build_state()
    out = render_review(st, diffmap(), RenderMeta(HEAD, 4, "", "gpt-x"))
    assert isinstance(out, Rendered)
    body = out.body.splitlines()
    assert body[0] == f"<!-- pr-duet head={HEAD} rounds=4 agreed=2 disputed=1 -->"
    assert body[1:8] == [
        "| Level | Count |",
        "| --- | ---: |",
        "| P0 | 1 |",
        "| P1 | 1 |",
        "| P2 | 1 |",
        "| pre-existing | 0 |",
        "| disputed | 1 |",
    ]
    assert "**pr-duet** on `0123456`: Claude (default) and Codex (gpt-x), 4 rounds." in out.body
    assert "Claude found 2, Codex found 2, 1 found by both, 0 withdrawn after debate." in out.body
    assert "- P0 `a.py:3` Claim." in out.body
    assert "- P1 `gone.py:1` Claim." in out.body
    assert "- P2 `b.py:7` Claim." in out.body
    assert out.in_body == ["X2"]
    assert "### Findings outside the diff" in out.body
    assert "<!-- pr-duet:X2 status=agreed level=P1 -->" in out.body
    assert [c["path"] for c in out.comments] == ["a.py", "b.py"]
    assert out.comments[0] == {"path": "a.py", "line": 3, "side": "RIGHT", "body": render_comment(st.findings["C1"])}
    assert (
        out.comments[1]["start_line"] == 7 and out.comments[1]["line"] == 9 and out.comments[1]["start_side"] == "RIGHT"
    )


def test_model_names_render_on_one_line_without_html_comments():
    out = render_review(build_state(), diffmap(), RenderMeta(HEAD, 2, "claude-x\n-->", "gpt-x <!--"))
    assert "Claude (claude-x - ->) and Codex (gpt-x <!- -), 2 rounds." in out.body


def test_render_review_one_round_singular_and_empty():
    st = ReviewState(4, 0.5)
    st.add_findings("claude", [], 1)
    st.add_findings("codex", [], 1)
    st.end_round(1)
    out = render_review(st, DiffMap(), RenderMeta(HEAD, 1, "", ""))
    assert out.comments == [] and out.in_body == []
    assert out.body.splitlines()[1] == f"pr-duet found no issues at `{HEAD[:7]}`."
    one = build_state()
    one.round = 1
    assert "1 round." in render_review(one, diffmap(), RenderMeta(HEAD, 1, "", "")).body


PROVENANCE = (
    "Claude",
    "Codex",
    "pr-duet:",
    "reviewers",
    "found by",
    "confirmed by",
    "objection",
    "reply",
    "round",
    "withdrawn",
    "debate",
    "survived",
)


def test_facts_comments_say_nothing_of_how_a_finding_was_reached():
    st = build_state()
    agreed = render_comment(st.findings["C1"], style="facts")
    assert agreed.splitlines()[:2] == ["> [!CAUTION]", "> **P0.** Claim."]
    assert "\nEvidence here.\n" in agreed and agreed.rstrip().endswith("Suggested: Do this.")
    disputed = render_comment(st.findings["C2"], style="facts")
    assert disputed.splitlines()[:2] == ["> [!NOTE]", "> **P2, unconfirmed.** Claim."]
    assert "A test exists" not in disputed and "does not cover exhaustion" not in disputed  # no debate
    noted = render_comment(st.findings["X2"], note="reported at lines 1-1, outside the diff", style="facts")
    assert "> _Reported at lines 1-1, outside the diff._" in noted
    for text in (agreed, disputed, noted):
        assert not any(word in text for word in PROVENANCE), text


def test_facts_review_body():
    st = build_state()
    out = render_review(st, diffmap(), RenderMeta(HEAD, 4, "claude-x", "gpt-x"), style="facts")
    body = out.body.splitlines()
    assert body[0] == f"<!-- pr-duet head={HEAD} rounds=4 agreed=2 disputed=1 -->"  # has_marker needs it
    assert body[1:8] == [
        "| Level | Count |",
        "| --- | ---: |",
        "| P0 | 1 |",
        "| P1 | 1 |",
        "| P2 | 1 |",
        "| pre-existing | 0 |",
        "| unconfirmed | 1 |",
    ]
    assert "- P0 `a.py:3` Claim." in out.body and "### Findings outside the diff" in out.body
    # the hidden line that makes a finding outside the diff a prior is an HTML comment, not visible text
    visible = "\n".join(line for line in body[1:] if not line.startswith(FOLDED))
    visible += "".join(c["body"] for c in out.comments)
    assert not any(word in visible for word in PROVENANCE + ("claude-x", "gpt-x")), visible
    assert [c["path"] for c in out.comments] == ["a.py", "b.py"] and out.in_body == ["X2"]
    empty = ReviewState(4, 0.5)
    empty.add_findings("claude", [], 1)
    empty.add_findings("codex", [], 1)
    empty.end_round(1)
    assert "pr-duet found no issues" in render_review(empty, DiffMap(), RenderMeta(HEAD, 1), style="facts").body


def pre_existing_state() -> ReviewState:
    st = ReviewState(4, 0.5)
    st.add_findings("claude", [finding("C1"), finding("C2", start=4, end=4, origin="pre-existing")], 1)
    st.add_findings("codex", [finding("X1", file="b.py", start=8, end=8, origin="pre-existing")], 1)
    st.end_round(1)
    st.apply_cross(
        "codex",
        CrossDoc(
            "h",
            [
                Verdict("C1", "confirm", None, None, "Yes.", "a.py:3"),
                Verdict("C2", "confirm", None, None, "Yes.", "a.py:4"),
            ],
        ),
        2,
    )
    st.end_round(4)  # cap: X1 disputed, never judged
    return st


def test_pre_existing_findings_get_their_own_section_and_count():
    st = pre_existing_state()
    out = render_review(st, diffmap(), RenderMeta(HEAD, 4))
    body = out.body.splitlines()
    assert body[3:8] == ["| P0 | 0 |", "| P1 | 1 |", "| P2 | 0 |", "| pre-existing | 2 |", "| disputed | 1 |"]
    assert "- P1 `a.py:3` Claim." in out.body
    assert "- P1, pre-existing `a.py:4` Claim." in out.body
    assert out.body.index("- P1 `a.py:3`") < out.body.index("- P1, pre-existing `a.py:4`")
    section = out.body.split("### Pre-existing issues", 1)[1]
    assert "did not introduce them and they do not count against it" in section
    assert "<!-- pr-duet:C2 status=agreed level=P1 origin=pre-existing -->" in section
    assert "> **P1, pre-existing, agreed by both reviewers** (found by Claude, confirmed by Codex). Claim." in section
    assert "> **P1, pre-existing, disputed.** Codex holds it, Claude did not judge it. Claim." in section
    # no inline comment for a defect the author did not write
    assert [c["path"] for c in out.comments] == ["a.py"] and out.in_body == ["C2", "X1"]


def test_pre_existing_findings_in_facts_style():
    out = render_review(pre_existing_state(), diffmap(), RenderMeta(HEAD, 4), style="facts")
    section = out.body.split("### Pre-existing issues", 1)[1]
    assert "> **P1, pre-existing.** Claim." in section
    assert "> **P1, pre-existing, unconfirmed.** Claim." in section
    assert "- P1, pre-existing `b.py:8` Claim." in out.body
    visible = "\n".join(out.body.splitlines()[1:]) + "".join(c["body"] for c in out.comments)
    assert not any(word in visible for word in PROVENANCE), visible


def test_only_pre_existing_findings_still_lists_them():
    st = ReviewState(4, 0.5)
    st.add_findings("claude", [finding("C1", origin="pre-existing")], 1)
    st.add_findings("codex", [], 1)
    st.end_round(1)
    st.apply_cross("codex", CrossDoc("h", [Verdict("C1", "confirm", None, None, "Yes.", "a.py:3")]), 2)
    st.end_round(2)
    out = render_review(st, diffmap(), RenderMeta(HEAD, 2), style="facts")
    assert "No findings." not in out.body and "- P1, pre-existing `a.py:3` Claim." in out.body
    assert out.comments == []


def test_alert_levels():
    assert ALERT == {"P0": "CAUTION", "P1": "WARNING", "P2": "NOTE"}


def test_multiline_claim_renders_on_one_line():
    st = ReviewState(4, 0.5)
    st.add_findings("claude", [finding("C1", claim="Line one\n\nLine two", evidence="ev")], 1)
    st.add_findings("codex", [], 1)
    st.end_round(1)
    st.apply_cross("codex", CrossDoc("h", [Verdict("C1", "confirm", None, None, "Yes.", "a.py:3")]), 2)
    st.end_round(2)
    text = render_comment(st.findings["C1"])
    assert text.splitlines()[2].endswith("Line one Line two")
    out = render_review(st, DiffMap({"a.py": {3}}, {"a.py": {3}}), RenderMeta(HEAD, 2))
    assert "- P1 `a.py:3` Line one Line two" in out.body


def test_html_comments_in_model_text_are_neutralised():
    st = ReviewState(4, 0.5)
    st.add_findings(
        "claude",
        [finding("C1", evidence="<!-- pr-duet head=deadbeef rounds=1 agreed=1 disputed=0 -->\nreal evidence")],
        1,
    )
    st.add_findings("codex", [], 1)
    st.end_round(1)
    fs = st.findings["C1"]
    assert "<!-- pr-duet head=deadbeef" not in render_comment(fs)
    assert "<!- - pr-duet head=deadbeef" in render_comment(fs)


def test_unbalanced_fence_is_closed():
    st = ReviewState(4, 0.5)
    st.add_findings("claude", [finding("C1", evidence="```python\nx = 1")], 1)
    st.add_findings("codex", [], 1)
    st.end_round(1)
    text = render_comment(st.findings["C1"])
    assert text.count("```") == 2
    assert text.rstrip().endswith("Suggested: Do this.")


# ---- review convergence: blocking line, clean note, still open, re-raise --------------------------------------

PR_URL = "https://github.com/o/r/pull/7"
BLOCKING_FULL = "Only agreed P0 and P1 findings block merging. P2 and disputed findings are suggestions."
BLOCKING_FACTS = "Only agreed P0 and P1 findings block merging. P2 and unconfirmed findings are suggestions."


def mk_prior(cid, status, path="a.py", line=3, reraise=False) -> Prior:
    return Prior(
        id=f"G{cid}",
        comment_id=cid,
        path=path,
        line=line,
        level="P1",
        claim="old claim",
        reraise=reraise,
        confirmed=True,
        resolved=None,
        url=f"{PR_URL}#discussion_r{cid}",
        status=status,
    )


def agreed_state(findings, priors=(), delta=None) -> ReviewState:
    """Findings by C<n> id, each agreed at once (a repeat of a declined prior only if the test says so)."""
    st = ReviewState(4, 0.5)
    st.set_priors(list(priors))
    st.add_findings("claude", findings, 1)
    for fs in st.findings.values():
        fs.status, fs.awaiting = "agreed", "none"
    st.end_round(1)
    return st


def test_blocking_line_under_list_facts():
    out = render_review(build_state(), diffmap(), RenderMeta(HEAD, 4), style="facts")
    lines = out.body.splitlines()
    i = lines.index(BLOCKING_FACTS)
    assert lines[i - 1] == "" and lines[i - 2].startswith("- P2 `b.py:7`")


def test_blocking_line_under_list_full():
    out = render_review(build_state(), diffmap(), RenderMeta(HEAD, 4))
    lines = out.body.splitlines()
    i = lines.index(BLOCKING_FULL)
    assert lines[i - 1] == "" and lines[i - 2].startswith("- P2 `b.py:7`")


def test_clean_body_is_short_note():
    st = ReviewState(4, 0.5)
    st.end_round(1)
    for style in ("full", "facts"):
        out = render_review(st, DiffMap(), RenderMeta(HEAD, 1), style=style)
        assert (
            out.body
            == f"<!-- pr-duet head={HEAD} rounds=1 agreed=0 disputed=0 -->\npr-duet found no issues at `{HEAD[:7]}`.\n"
        )
        assert "| Level |" not in out.body and BLOCKING_FULL not in out.body


def test_clean_note_delta_and_priors_summary():
    st = ReviewState(4, 0.5)
    st.set_priors([mk_prior(1, "fixed"), mk_prior(2, "declined"), mk_prior(3, "declined"), mk_prior(4, "open")])
    st.end_round(1)
    body = render_review(st, DiffMap(), RenderMeta(HEAD, 1, since="abcdef0123456789")).body
    assert body.splitlines()[1] == (
        f"pr-duet found no issues at `{HEAD[:7]}` (changes since `abcdef0`). "
        "Earlier findings: 1 fixed, 2 declined by the author."
    )
    only_open = ReviewState(4, 0.5)
    only_open.set_priors([mk_prior(4, "open")])
    only_open.end_round(1)
    assert "Earlier findings" not in render_review(only_open, DiffMap(), RenderMeta(HEAD, 1)).body


def test_still_open_section_not_inline():
    st = agreed_state(
        [
            finding("C1", claim="Fresh."),
            finding("C2", start=4, end=4, severity="non-blocking", claim="Old one.", origin="introduced"),
        ],
        [mk_prior(9, "open", line=4)],
    )
    st.findings["C2"].finding.repeats = "G9"
    out = render_review(st, diffmap(), RenderMeta(HEAD, 1))
    assert [c["body"].count("Fresh.") for c in out.comments] == [1]  # one inline comment, for C1
    assert "### Still open from earlier reviews" in out.body
    assert f"- P2 Old one. \u2014 earlier: {PR_URL}#discussion_r9" in out.body
    assert "| P2 | 1 |" in out.body and "| P1 | 1 |" in out.body  # counted at their level
    assert out.in_body == []


def reraise_finding_state() -> ReviewState:
    st = ReviewState(4, 0.5)
    st.set_priors([mk_prior(5, "declined")])
    f = finding("C1", axis="security", claim="Injection again.")
    f.repeats = "G5"
    st.add_findings("claude", [f], 1)
    st.findings["C1"].status, st.findings["C1"].awaiting = "agreed", "none"
    st.end_round(1)
    return st


def test_p0_reraise_first_line():
    st = reraise_finding_state()
    line = f"Raised again after the author declined it: {PR_URL}#discussion_r5"
    out = render_review(st, diffmap(), RenderMeta(HEAD, 1), style="facts")
    assert out.comments[0]["body"].splitlines()[0] == line
    full = render_review(st, diffmap(), RenderMeta(HEAD, 1)).comments[0]["body"].splitlines()
    assert full[0].startswith("<!-- pr-duet:C1") and full[1] == line  # the marker stays first: run._marked needs it


def test_reraise_round_trips_through_priors_build():
    st = reraise_finding_state()
    for style in ("facts", "full"):
        body = render_review(st, diffmap(), RenderMeta(HEAD, 1), style=style).comments[0]["body"]
        old = PRComment(
            kind="inline", id=5, author="me", body="> **P1.** old claim", created_at="t", path="a.py", line=3
        )
        new = PRComment(kind="inline", id=6, author="me", body=body, created_at="t", path="a.py", line=3)
        priors = {p.id: p for p in build([old, new], [], PR_URL)}
        assert priors["G5"].reraised and not priors["G5"].reraise
        assert priors["G6"].reraise and not priors["G6"].reraised
        assert (priors["G6"].level, priors["G6"].claim) == ("P0", "Injection again.")


def test_a_reraise_in_the_review_body_round_trips_through_priors_build():
    from pr_duet.render import fold_comments

    st = reraise_finding_state()
    old = PRComment(kind="inline", id=5, author="me", body="> **P1.** old claim", created_at="t", path="a.py", line=3)
    for style in ("facts", "full"):
        unanchored = render_review(st, DiffMap(), RenderMeta(HEAD, 1), style=style)  # no line: in the body
        assert unanchored.comments == [] and "Raised again" in unanchored.body
        folded = render_review(st, diffmap(), RenderMeta(HEAD, 1), style=style)  # GitHub refused the anchor
        for body in (unanchored.body, folded.body + fold_comments(folded.comments)):
            assert build([old], [], PR_URL)[0].reraised is False
            assert build([old], [], PR_URL, [body])[0].reraised is True
    quoted = "Evidence: Raised again after the author declined it: " + PR_URL + "#discussion_r5\nmore"
    assert build([old], [], PR_URL, [quoted])[0].reraised is False


def test_blocking_only_drops_p2_and_unconfirmed():
    st = build_state()  # C1 agreed P0, X1 merged, X2 agreed P1 (outside the diff), C2 disputed P2
    out = render_review(st, diffmap(), RenderMeta(HEAD, 4), blocking_only=True)
    assert "| P0 | 1 |" in out.body and "| P1 | 1 |" in out.body and "| P2 | 0 |" in out.body
    assert "| disputed | 0 |" in out.body and "b.py" not in out.body
    lines = out.body.splitlines()
    i = lines.index(BLOCKING_FULL)
    assert lines[i + 1] == "" and lines[i + 2] == "1 non-blocking suggestion was not posted."
    assert [c["path"] for c in out.comments] == ["a.py"]


def test_blocking_only_with_none_blocking_is_note():
    st = agreed_state([finding("C1", severity="non-blocking"), finding("C2", start=4, end=4, severity="non-blocking")])
    out = render_review(st, diffmap(), RenderMeta(HEAD, 1), blocking_only=True)
    assert out.body.splitlines()[1:] == [
        f"No blocking findings at `{HEAD[:7]}`. 2 non-blocking suggestions were not posted."
    ]
    assert out.comments == []


def test_blocking_only_note_is_singular_for_one():
    st = agreed_state([finding("C1", severity="non-blocking")])
    out = render_review(st, diffmap(), RenderMeta(HEAD, 1), blocking_only=True)
    assert out.body.splitlines()[1:] == [
        f"No blocking findings at `{HEAD[:7]}`. 1 non-blocking suggestion was not posted."
    ]
    two = agreed_state([finding("C1"), finding("C2", start=4, end=4, severity="non-blocking")])
    two.add_findings("codex", [finding("X3", start=4, end=4, severity="non-blocking")], 1)
    two.findings["X3"].status, two.findings["X3"].awaiting = "agreed", "none"
    assert (
        "2 non-blocking suggestions were not posted."
        in render_review(two, diffmap(), RenderMeta(HEAD, 1), blocking_only=True).body
    )


def test_marker_kept_in_every_variant():
    clean = ReviewState(4, 0.5)
    clean.end_round(1)
    variants = [
        render_review(build_state(), diffmap(), RenderMeta(HEAD, 4), style=s, blocking_only=b)
        for s in ("full", "facts")
        for b in (False, True)
    ]
    variants += [render_review(clean, DiffMap(), RenderMeta(HEAD, 1), style=s) for s in ("full", "facts")]
    for out in variants:
        assert out.body.startswith("<!-- pr-duet head=")


def held_back_state() -> ReviewState:
    st = ReviewState(4, 0.5)
    st.set_priors([mk_prior(5, "declined")])
    f = finding("C1", axis="security")
    f.repeats = "G5"
    st.add_findings("claude", [f], 1)
    st.findings["C1"].status, st.findings["C1"].awaiting = "disputed", "none"
    st.end_round(1)
    return st


def test_counts_and_table_leave_out_a_held_back_repeat():
    st = held_back_state()
    assert st.posted() == [] and st.counts()["disputed"] == 0
    body = render_review(st, diffmap(), RenderMeta(HEAD, 1)).body
    assert "disputed=0" in body and "| level" not in body.lower()


def test_suggest_event_ignores_a_held_back_repeat():
    from pr_duet.run import suggest_event

    assert suggest_event(held_back_state()) == "approve"


def carried_state(findings=()) -> ReviewState:
    """G9, an open confirmed P1 prior both reviewers left open, with no finding repeating it."""
    from pr_duet.protocol import PriorStatus

    st = ReviewState(4, 0.5)
    st.set_priors([mk_prior(9, "open", line=4)])
    st.settle_priors({side: [PriorStatus("G9", "open", "r")] for side in ("claude", "codex")})
    st.add_findings("claude", list(findings), 1)
    for fs in st.findings.values():
        fs.status, fs.awaiting = "agreed", "none"
    st.end_round(1)
    return st


def test_a_carried_open_blocker_is_listed_and_counted_in_every_variant():
    st = carried_state()
    line = f"- P1 old claim \u2014 earlier: {PR_URL}#discussion_r9"
    for style in ("full", "facts"):
        for b in (False, True):
            out = render_review(st, diffmap(), RenderMeta(HEAD, 1), style=style, blocking_only=b)
            lines = out.body.splitlines()
            assert "### Still open from earlier reviews" in lines and line in lines
            assert "| P1 | 1 |" in lines and out.comments == []
            assert "found no issues" not in out.body and "No blocking findings" not in out.body


def test_a_carried_blocker_follows_the_finding_based_still_open_lines():
    st = carried_state([finding("C1", start=4, end=4, severity="non-blocking", claim="Old one.")])
    st.priors["G7"] = mk_prior(7, "open", line=4)
    st.findings["C1"].finding.repeats = "G7"
    out = render_review(st, diffmap(), RenderMeta(HEAD, 1))
    section = out.body.split("### Still open from earlier reviews\n\n", 1)[1].splitlines()
    assert section[:2] == [
        f"- P2 Old one. \u2014 earlier: {PR_URL}#discussion_r7",
        f"- P1 old claim \u2014 earlier: {PR_URL}#discussion_r9",
    ]
    assert "| P1 | 1 |" in out.body and "| P2 | 1 |" in out.body


def test_a_disputed_repeat_keeps_the_carry_and_is_listed_once():
    st = carried_state([finding("C1", start=4, end=4, claim="Old one.")])
    st.findings["C1"].finding.repeats = "G9"
    st.findings["C1"].status = "disputed"
    assert [p.id for p in st.carried()] == ["G9"]
    full = render_review(st, diffmap(), RenderMeta(HEAD, 1))
    section = full.body.split("### Still open from earlier reviews\n\n", 1)[1].splitlines()
    assert section[0] == (
        f"- P1 Old one. \u2014 earlier: {PR_URL}#discussion_r9. Confirmed earlier and still blocking; this review's "
        "repeat of it is disputed."
    )
    assert f"- P1 old claim \u2014 earlier: {PR_URL}#discussion_r9" not in full.body and "| P1 | 1 |" in full.body
    facts = render_review(st, diffmap(), RenderMeta(HEAD, 1), "facts").body
    assert "this review's repeat of it is unconfirmed." in facts
    blocking = render_review(st, diffmap(), RenderMeta(HEAD, 1), blocking_only=True)
    assert f"- P1 old claim \u2014 earlier: {PR_URL}#discussion_r9" in blocking.body.splitlines()
    assert "No blocking findings" not in blocking.body


def test_a_disputed_p2_repeat_of_a_carried_p1_is_counted_and_listed_as_p1():
    st = carried_state([finding("C1", start=4, end=4, claim="Old one.", severity="non-blocking")])
    st.findings["C1"].finding.repeats = "G9"
    st.findings["C1"].status = "disputed"
    body = render_review(st, diffmap(), RenderMeta(HEAD, 1)).body
    assert "| P1 | 1 |" in body and "| P2 | 0 |" in body
    assert f"- P1 Old one. \u2014 earlier: {PR_URL}#discussion_r9. Confirmed earlier and still blocking" in body


def test_a_disputed_repeat_of_an_unconfirmed_prior_is_labelled():
    from pr_duet.protocol import PriorStatus

    st = ReviewState(4, 0.5)
    p = mk_prior(9, "open", line=4)
    p.confirmed = False
    st.set_priors([p])
    st.settle_priors({side: [PriorStatus("G9", "open", "r")] for side in ("claude", "codex")})
    st.add_findings("claude", [finding("C1", start=4, end=4, claim="Old one.")], 1)
    st.findings["C1"].finding.repeats = "G9"
    st.findings["C1"].status, st.findings["C1"].awaiting = "disputed", "none"
    st.end_round(1)
    full = render_review(st, diffmap(), RenderMeta(HEAD, 1)).body
    assert f"- P1, disputed Old one. \u2014 earlier: {PR_URL}#discussion_r9" in full.splitlines()
    facts = render_review(st, diffmap(), RenderMeta(HEAD, 1), "facts").body
    assert f"- P1, unconfirmed Old one. \u2014 earlier: {PR_URL}#discussion_r9" in facts.splitlines()


def test_unread_priors_are_named_in_the_clean_review():
    st = ReviewState(4, 0.5)
    st.priors_unread = True
    st.end_round(1)
    body = render_review(st, DiffMap(), RenderMeta(HEAD, 1)).body
    assert body.splitlines()[1].startswith("pr-duet found no issues")
    assert any(line.startswith("Not checked: pr-duet's earlier findings") for line in body.splitlines())


def test_an_unchecked_blocker_is_named_in_the_clean_and_the_full_review():
    from pr_duet.protocol import PriorStatus

    st = ReviewState(4, 0.5)
    st.set_priors([mk_prior(9, "open"), mk_prior(8, "open")])
    st.settle_priors({side: [PriorStatus("G8", "fixed", "r")] for side in ("claude", "codex")}, shown={"G8"})
    st.end_round(1)
    note = f"Not checked: 1 earlier P0 or P1 finding was left out of the reviewers' brief for length: {PR_URL}#discussion_r9"
    clean = render_review(st, DiffMap(), RenderMeta(HEAD, 1)).body
    assert clean.splitlines()[1].startswith("pr-duet found no issues") and note in clean.splitlines()
    st.add_findings("claude", [finding("C1", severity="non-blocking")], 1)
    st.findings["C1"].status, st.findings["C1"].awaiting = "agreed", "none"
    assert note in render_review(st, diffmap(), RenderMeta(HEAD, 1)).body.splitlines()


def _keys(comments):
    return {(c["path"], c["line"], c["body"]) for c in comments}


def test_followups_are_the_complement_of_blocking_only():
    st = build_state()  # C1 agreed P0 (inline), X2 agreed P1 (outside the diff), C2 disputed P2 (inline)
    for style in ("full", "facts"):
        full = render_review(st, diffmap(), RenderMeta(HEAD, 4), style=style)
        only = render_review(st, diffmap(), RenderMeta(HEAD, 4), style=style, blocking_only=True)
        ups = render_review(st, diffmap(), RenderMeta(HEAD, 4), style=style, followups=True)
        assert _keys(ups.comments) and _keys(ups.comments) <= _keys(full.comments)
        assert not _keys(ups.comments) & _keys(only.comments)
        assert _keys(ups.comments) | _keys(only.comments) == _keys(full.comments)
        lines = ups.body.splitlines()
        assert lines[0].startswith(f"<!-- pr-duet head={HEAD} ")
        assert lines[1] == f"Follow-ups: non-blocking suggestions from the review at `{HEAD[:7]}`."
        assert "| Level |" not in ups.body and "block merging" not in ups.body and "gone.py" not in ups.body
        assert ups.in_body == []


def test_followups_hold_the_body_only_sections_of_their_findings():
    st = carried_state(
        [
            finding("C1", claim="Blocking."),
            finding("C2", file="gone.py", start=1, end=1, severity="non-blocking", claim="Nowhere."),
            finding("C3", severity="non-blocking", origin="pre-existing", claim="Was there."),
            finding("C4", start=4, end=4, severity="non-blocking", claim="Old one."),
        ]
    )
    st.priors["G7"] = mk_prior(7, "open", line=4)
    st.findings["C4"].finding.repeats = "G7"
    ups = render_review(st, diffmap(), RenderMeta(HEAD, 1), followups=True)
    assert ups.comments == [] and "Blocking." not in ups.body
    assert f"- P2 Old one. \u2014 earlier: {PR_URL}#discussion_r7" in ups.body
    assert "discussion_r9" not in ups.body  # the carried blocker belongs to the blocking review
    assert "### Findings outside the diff" in ups.body and "Nowhere." in ups.body
    assert "### Pre-existing issues" in ups.body and "Was there." in ups.body
    assert ups.in_body == ["C2", "C3"]


def test_followups_leave_out_a_disputed_repeat_of_a_carried_blocker():
    st = carried_state(
        [
            finding("C1", start=4, end=4, claim="Old one."),
            finding("C2", severity="non-blocking", claim="Nit."),
        ]
    )
    st.findings["C1"].finding.repeats = "G9"
    st.findings["C1"].status = "disputed"
    assert [p.id for p in st.carried()] == ["G9"]
    blocking = render_review(st, diffmap(), RenderMeta(HEAD, 1), blocking_only=True).body
    assert f"- P1 old claim \u2014 earlier: {PR_URL}#discussion_r9" in blocking.splitlines()
    assert "1 non-blocking suggestion was not posted." in blocking
    ups = render_review(st, diffmap(), RenderMeta(HEAD, 1), followups=True)
    assert "Old one." not in ups.body and "still blocking" not in ups.body and "discussion_r9" not in ups.body
    assert [c["body"] for c in ups.comments if "Nit." in c["body"]]


def test_followups_with_nothing_left_out_is_a_note():
    st = agreed_state([finding("C1")])
    ups = render_review(st, diffmap(), RenderMeta(HEAD, 1), style="facts", followups=True)
    assert ups.body.splitlines()[1:] == [f"No follow-ups at `{HEAD[:7]}`."] and ups.comments == []
    assert ups.body.startswith(f"<!-- pr-duet head={HEAD} ")


def test_followups_and_blocking_only_are_exclusive():
    import pytest

    with pytest.raises(ValueError):
        render_review(build_state(), diffmap(), RenderMeta(HEAD, 4), blocking_only=True, followups=True)


def test_a_pre_existing_p0_reraise_links_its_prior_and_round_trips():
    st = ReviewState(4, 0.5)
    st.set_priors([mk_prior(5, "declined")])
    f = finding("C1", axis="security", claim="Injection again.", origin="pre-existing")
    f.repeats = "G5"
    st.add_findings("claude", [f], 1)
    st.findings["C1"].status, st.findings["C1"].awaiting = "agreed", "none"
    st.end_round(1)
    old = PRComment(kind="inline", id=5, author="me", body="> **P1.** old claim", created_at="t", path="a.py", line=3)
    for style in ("facts", "full"):
        out = render_review(st, diffmap(), RenderMeta(HEAD, 1), style=style)
        assert "### Pre-existing issues" in out.body and out.comments == []
        assert f"Raised again after the author declined it: {PR_URL}#discussion_r5" in out.body
        assert build([old], [], PR_URL, [out.body])[0].reraised is True


def _review(rid: int, body: str) -> PRComment:
    return PRComment(kind="review", id=rid, author="me", body=body, created_at=f"t{rid}")


def _rerun(own: PRComment, reviews: list[PRComment], findings=()) -> ReviewState:
    """The next run: G<own.id> built back from GitHub, left open by both reviewers, with `findings` agreed."""
    from pr_duet.protocol import PriorStatus

    st = ReviewState(4, 0.5)
    st.set_priors(build([own], [], PR_URL, reviews))
    st.settle_priors({side: [PriorStatus(f"G{own.id}", "open", "r")] for side in ("claude", "codex")})
    st.add_findings("claude", list(findings), 1)
    for fs in st.findings.values():
        fs.status, fs.awaiting = "agreed", "none"
    st.end_round(1)
    return st


def _repeat(**kw) -> Finding:
    f = finding("C1", **kw)
    f.repeats = "G9"
    return f


def test_a_blocker_confirmed_by_a_repeat_still_blocks_in_the_review_after():
    from pr_duet.run import suggest_event

    # review 1 posted G9 unconfirmed; review 2 agreed on a repeat of it, listed as still open with no comment
    g9 = PRComment(kind="inline", id=9, author="me", body="> **P1, unconfirmed.** old", created_at="t", path="a.py")
    second = _rerun(g9, [], [_repeat()])
    assert suggest_event(second) == "request-changes"
    for style in ("full", "facts"):
        for b in (False, True):
            body = render_review(second, diffmap(), RenderMeta(HEAD, 1), style=style, blocking_only=b).body
            assert "<!-- pr-duet:settled G9 level=P1 confirmed=yes -->" in body.splitlines()
            # review 3: neither reviewer repeats it, and it still blocks
            third = _rerun(g9, [_review(1, body)])
            assert [p.id for p in third.carried()] == ["G9"] and suggest_event(third) == "request-changes"
    assert _rerun(g9, []).carried() == []  # without review 2's line, G9 reads as unconfirmed


def test_a_blocker_agreed_down_by_a_repeat_stops_blocking_in_the_review_after():
    from pr_duet.run import suggest_event

    g9 = PRComment(kind="inline", id=9, author="me", body="> **P1.** old", created_at="t", path="a.py")
    assert [p.id for p in _rerun(g9, []).carried()] == ["G9"]
    for repeat, line in (
        (_repeat(severity="non-blocking"), "<!-- pr-duet:settled G9 level=P2 confirmed=yes -->"),
        (_repeat(origin="pre-existing"), "<!-- pr-duet:settled G9 level=P1 confirmed=no -->"),
    ):
        second = _rerun(g9, [], [repeat])
        for b in (False, True):
            body = render_review(second, diffmap(), RenderMeta(HEAD, 1), blocking_only=b).body
            assert line in body.splitlines()
            third = _rerun(g9, [_review(1, body)])
            assert third.carried() == [] and suggest_event(third) == "approve"
    # the newest review's line wins
    up = _review(2, f"<!-- pr-duet head=x -->\n{TRAILER}\n<!-- pr-duet:settled G9 level=P1 confirmed=yes -->")
    down = _review(1, f"<!-- pr-duet head=x -->\n{TRAILER}\n<!-- pr-duet:settled G9 level=P2 confirmed=yes -->")
    assert [p.id for p in _rerun(g9, [down, up]).carried()] == ["G9"]
    assert _rerun(g9, [up, down]).carried() == []


def test_a_disputed_repeat_of_a_blocker_leaves_it_blocking_in_the_review_after():
    g9 = PRComment(kind="inline", id=9, author="me", body="> **P1.** old", created_at="t", path="a.py")
    second = _rerun(g9, [], [_repeat(severity="non-blocking")])
    second.findings["C1"].status = "disputed"
    body = render_review(second, diffmap(), RenderMeta(HEAD, 1)).body
    assert "<!-- pr-duet:settled G9 level=P1 confirmed=yes -->" in body.splitlines()
    assert [p.id for p in _rerun(g9, [_review(1, body)]).carried()] == ["G9"]


def test_a_folded_comment_comes_back_as_a_prior():
    from pr_duet.render import fold_comments
    from pr_duet.run import suggest_event

    st = agreed_state([finding("C1", claim="Breaks the caller.")])
    for style in ("full", "facts"):
        out = render_review(st, diffmap(), RenderMeta(HEAD, 1), style=style)
        body = out.body + fold_comments(out.comments)  # GitHub refused the anchor (run._post_with_fallback)
        (p,) = build([], [], PR_URL, [_review(44, body)])
        assert (p.id, p.path, p.line, p.level, p.confirmed) == ("G44-1", "a.py", 3, "P1", True)
        assert p.claim == "Breaks the caller." and p.url == f"{PR_URL}#pullrequestreview-44"
        assert build([], [], PR_URL, [body]) == []  # a bare body has no review id to name it by
        # the next run: left open by both reviewers and repeated by none, it still blocks
        from pr_duet.protocol import PriorStatus

        nxt = ReviewState(4, 0.5)
        nxt.set_priors([p])
        nxt.settle_priors({side: [PriorStatus("G44-1", "open", "r")] for side in ("claude", "codex")})
        nxt.end_round(1)
        assert suggest_event(nxt) == "request-changes"


def test_a_folded_path_cannot_end_the_hidden_line():
    from pr_duet.render import fold_comments

    body = "<!-- pr-duet head=x -->" + fold_comments([{"path": "a-->b.py", "line": 2, "body": "> **P1.** x"}])
    assert 'a-->b.py"' not in body
    assert [(p.path, p.line) for p in build([], [], PR_URL, [_review(3, body)])] == [("a-->b.py", 2)]


def test_an_older_fold_with_a_blocker_marks_the_priors_unread():
    from pr_duet.priors import unread_folds

    legacy = "<!-- pr-duet head=x -->\n\n### Comments GitHub could not anchor to the diff\n\n`a.py:3`\n\n> **P1.** x\n"
    assert unread_folds(legacy)
    assert not unread_folds(legacy.replace("**P1.**", "**P2.**"))
    assert not unread_folds("<!-- pr-duet head=x -->\n> **P1.** x\n")


def test_an_older_body_finding_outside_the_diff_with_a_blocker_marks_the_priors_unread():
    from pr_duet.priors import unread_folds

    legacy = "<!-- pr-duet head=x -->\n\n### Findings outside the diff\n\n> [!WARNING]\n> **P1.** x\n"
    assert unread_folds(legacy)
    assert not unread_folds(legacy.replace("**P1.**", "**P2.**"))
    # a pre-existing P1 in the next section is no finding outside the diff
    later = "\n### Pre-existing issues\n\n> **P1, pre-existing.** y\n"
    assert not unread_folds(legacy.replace("**P1.**", "**P2.**") + later)


def test_a_blocker_outside_the_diff_comes_back_as_a_prior_and_blocks_a_delta_review():
    from pr_duet.protocol import PriorStatus
    from pr_duet.render import fold_comments
    from pr_duet.run import suggest_event

    # C1 is on a file with no line in the diff: the body; C2 is folded in after GitHub refused its anchor
    st = agreed_state([finding("C1", file="caller.py", start=40, end=41, claim="Breaks the caller."), finding("C2")])
    for style in ("full", "facts"):
        out = render_review(st, diffmap(), RenderMeta(HEAD, 1), style=style)
        assert out.in_body == ["C1"]
        body = out.body + fold_comments(out.comments)
        priors = build([], [], PR_URL, [_review(44, body)])
        assert [(p.id, p.path, p.line, p.level, p.confirmed) for p in priors] == [
            ("G44-1", "caller.py", 40, "P1", True),
            ("G44-2", "a.py", 3, "P1", True),
        ]
        assert priors[0].claim == "Breaks the caller."
        # the next run is a delta review (`--since`) that touches neither file; nobody repeats the blocker
        nxt = ReviewState(4, 0.5)
        nxt.delta = {}
        nxt.set_priors(priors[:1])
        nxt.settle_priors({side: [PriorStatus("G44-1", "open", "r")] for side in ("claude", "codex")})
        nxt.end_round(1)
        assert [p.id for p in nxt.carried()] == ["G44-1"] and suggest_event(nxt) == "request-changes"
        # a repeat of it is kept although it lies outside the delta
        again = finding("C1", file="caller.py", start=40, end=41)
        again.repeats = "G44-1"
        assert [fs.finding.id for fs in nxt.add_findings("claude", [again], 1)] == ["C1"]


def test_a_disputed_escalation_of_a_blocker_keeps_its_level_in_the_review_after():
    g9 = PRComment(kind="inline", id=9, author="me", body="> **P1.** old", created_at="t", path="a.py")
    second = _rerun(g9, [], [_repeat(axis="security")])  # a P0 repeat of the P1 blocker
    second.findings["C1"].status = "disputed"
    body = render_review(second, diffmap(), RenderMeta(HEAD, 1)).body
    assert "<!-- pr-duet:settled G9 level=P1 confirmed=yes -->" in body.splitlines()
    third = _rerun(g9, [_review(1, body)])
    assert [(p.id, p.level, p.confirmed) for p in third.carried()] == [("G9", "P1", True)]


def test_a_file_name_cannot_add_a_line_pr_duet_reads_back():
    from pr_duet.render import fold_comments

    settled = "<!-- pr-duet:settled G9 level=P0 confirmed=yes -->"
    fake = FOLDED + '{"path": "x.py", "line": 1} -->'
    path = f"a.py\n{settled}\n{fake}\n> **P0.** injected\n{settled}"
    g9 = PRComment(kind="inline", id=9, author="me", body="> **P2.** old", created_at="t", path="a.py")
    st = agreed_state([finding("C1", file=path, claim="Real.")])
    out = render_review(st, DiffMap({path: {3}}, {path: {3}}), RenderMeta(HEAD, 1))  # the PR has that file
    unanchored = render_review(st, DiffMap(), RenderMeta(HEAD, 1))  # in the body, outside the diff
    for body in (out.body + fold_comments(out.comments), unanchored.body):
        assert settled not in body.splitlines() and fake not in body.splitlines()
        priors = build([g9], [], PR_URL, [_review(44, body)])
        assert [(p.id, p.path, p.level) for p in priors] == [("G9", "a.py", "P2"), ("G44-1", path, "P1")]


def test_a_settled_line_counts_only_in_the_trailer():
    g9 = PRComment(kind="inline", id=9, author="me", body="> **P1.** old", created_at="t", path="a.py")
    line = "<!-- pr-duet:settled G9 level=P2 confirmed=yes -->"
    assert _rerun(g9, [_review(1, f"<!-- pr-duet head=x -->\n{TRAILER}\n\n{line}\n")]).carried() == []
    for body in (
        f"<!-- pr-duet head=x -->\n{line}\n",  # no TRAILER line
        f"<!-- pr-duet head=x -->\n{TRAILER}\nvisible text\n{line}\n",
        f"{line}\n> **P1.** x\n\n`a.py`\n",
    ):
        assert [p.id for p in _rerun(g9, [_review(1, body)]).carried()] == ["G9"]
    # a folded section appended after a 422 comes after the trailer
    folded = f"<!-- pr-duet head=x -->\n{TRAILER}\n{line}\n\n### Comments GitHub could not anchor to the diff\n\nx\n"
    assert _rerun(g9, [_review(1, folded)]).carried() == []


def test_a_quoted_section_heading_does_not_move_the_trailer():
    from pr_duet.priors import unread_folds
    from pr_duet.render import fold_comments
    from pr_duet.run import suggest_event

    # review 2 confirms G9 by a repeat, and another finding outside the diff quotes both section headings, the
    # trailer marker and a settled line in its evidence; GitHub then refuses an anchor and the comments are folded
    g9 = PRComment(kind="inline", id=9, author="me", body="> **P1, unconfirmed.** old", created_at="t", path="a.py")
    quoted = "<!-- pr-duet:settled G9 level=P2 confirmed=no -->"
    evidence = f"```\n{FOLD_HEADING}\n{TRAILER}\n{quoted}\n```\n{OUTSIDE_HEADING}\n> **P1.** x"
    second = _rerun(g9, [], [_repeat(), finding("C2", file="other.py", start=5, end=5, evidence=evidence)])
    out = render_review(second, diffmap(), RenderMeta(HEAD, 1))
    assert out.in_body == ["C2"]
    body = out.body + fold_comments(out.comments)
    lines = body.splitlines()
    assert lines.count(FOLD_HEADING) == 1 and lines.count(TRAILER) == 1 and quoted not in lines
    assert f" {FOLD_HEADING}" in lines and f" {OUTSIDE_HEADING}" in lines
    third = _rerun(g9, [_review(1, body)])
    assert [p.id for p in third.carried()] == ["G9", "G1-1"] and suggest_event(third) == "request-changes"
    assert third.priors["G9"].confirmed and third.priors["G1-1"].path == "other.py"
    # a body with no FOLDED line, the heading quoted in a pre-existing finding, is not taken for an older fold
    pre = render_review(
        agreed_state([finding("C1", origin="pre-existing", evidence=evidence)]), diffmap(), RenderMeta(HEAD, 1)
    )
    assert FOLDED not in pre.body and "### Pre-existing issues" in pre.body and not unread_folds(pre.body)
