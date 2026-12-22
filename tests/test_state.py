import json
from pathlib import Path

import pytest

from pr_duet.forge import PRComment
from pr_duet.priors import Prior
from pr_duet.protocol import CrossDoc, Finding, PriorStatus, Response, Verdict, parse_findings
from pr_duet.state import CrossInput, ReviewState


def finding(fid: str, **kw) -> Finding:
    base = dict(
        id=fid,
        file="a.py",
        line_start=1,
        line_end=1,
        severity="blocking",
        axis="correctness",
        claim="c",
        evidence="e",
        recommendation="r",
        confidence=0.9,
    )
    base.update(kw)
    return Finding(**base)


def verdict(fid: str, kind: str, **kw) -> Verdict:
    base = dict(id=fid, verdict=kind, duplicate_of=None, severity=None, reason="because", evidence="file:1")
    base.update(kw)
    return Verdict(**base)


def response(fid: str, kind: str, evidence: str = "rebuttal") -> Response:
    return Response(id=fid, response=kind, reason="because", evidence=evidence)


def cross(side_verdicts=(), side_responses=(), new=()) -> CrossDoc:
    return CrossDoc(head="h", verdicts=list(side_verdicts), responses=list(side_responses), new_findings=list(new))


@pytest.fixture
def state(fixtures: Path) -> ReviewState:
    st = ReviewState(max_rounds=4, min_confidence=0.5)
    for side, name in (("claude", "findings_claude_r1.json"), ("codex", "findings_codex_r1.json")):
        doc = parse_findings(json.loads((fixtures / name).read_text()), side)
        st.add_findings(side, doc.findings, 1)
    st.end_round(1)
    return st


def test_round1_assigns_ids_and_drops_below_floor(state: ReviewState):
    assert sorted(state.findings) == ["C1", "C2", "X1", "X2"]
    assert state.dropped == [{"side": "claude", "round": 1, "id": "C3", "confidence": 0.4}]
    assert all(f.status == "open" and f.awaiting == "verdict" for f in state.findings.values())
    assert state.active() and not state.done()


def test_ids_are_kept_and_only_collisions_renumber():
    # The owner keeps the ids it chose, so a drop under the floor never shifts its later ids.
    st = ReviewState(4, 0.5)
    st.add_findings("claude", [finding("C1", confidence=0.4), finding("C2"), finding("C3")], 1)
    assert list(st.findings) == ["C2", "C3"]
    assert not any("renumbered" in line for line in st.log)
    assert st.next_index["claude"] == 4
    added = st.add_findings("claude", [finding("C2"), finding("C7")], 2)
    assert [a.finding.id for a in added] == ["C4", "C7"]
    assert any("C2 renumbered to C4" in line for line in st.log)
    assert st.next_index["claude"] == 8


def test_reciprocal_duplicates_keep_one_agreed_finding():
    st = ReviewState(4, 0.5)
    st.add_findings("claude", [finding("C1")], 1)
    st.add_findings("codex", [finding("X1")], 1)
    st.end_round(1)
    st.apply_cross("claude", cross([verdict("X1", "duplicate_of", duplicate_of="C1")]), 2)
    st.apply_cross("codex", cross([verdict("C1", "duplicate_of", duplicate_of="X1")]), 2)
    c1, x1 = st.findings["C1"], st.findings["X1"]
    assert x1.status == "merged" and x1.merged_into == "C1"
    assert c1.status == "agreed" and c1.merged_into == "" and c1.found_by_both
    assert [fs.finding.id for fs in st.posted()] == ["C1"]
    assert any("reciprocal" in line for line in st.log)


def test_duplicate_of_merged_finding_retargets_to_its_root():
    st = ReviewState(4, 0.5)
    st.add_findings("claude", [finding("C1"), finding("C2")], 1)
    st.add_findings("codex", [finding("X1")], 1)
    st.end_round(1)
    st.apply_cross("claude", cross([verdict("X1", "duplicate_of", duplicate_of="C1")]), 2)
    st.apply_cross("codex", cross([verdict("C1", "confirm"), verdict("C2", "duplicate_of", duplicate_of="X1")]), 2)
    assert st.findings["C2"].status == "merged" and st.findings["C2"].merged_into == "C1"
    assert st.findings["C1"].status == "agreed" and st.findings["C1"].found_by_both
    assert any("retargeted" in line for line in st.log)


def test_inputs_after_round1(state: ReviewState):
    codex_in = state.inputs_for("codex")
    assert [f.finding.id for f in codex_in.to_judge] == ["C1", "C2"]
    assert codex_in.to_answer == []
    claude_in = state.inputs_for("claude")
    assert [f.finding.id for f in claude_in.to_judge] == ["X1", "X2"]


def test_confirm_agrees(state: ReviewState):
    state.apply_cross("codex", cross([verdict("C1", "confirm"), verdict("C2", "confirm")]), 2)
    c1 = state.findings["C1"]
    assert c1.status == "agreed" and c1.agreed_by == "codex" and c1.agreed_round == 2
    assert c1.awaiting == "none"


def test_refute_then_withdraw(state: ReviewState):
    state.apply_cross("codex", cross([verdict("C1", "refute"), verdict("C2", "confirm")]), 2)
    c1 = state.findings["C1"]
    assert c1.status == "pending" and c1.awaiting == "response"
    assert [f.finding.id for f in state.inputs_for("claude").to_answer] == ["C1"]
    state.apply_cross(
        "claude", cross([verdict("X1", "confirm"), verdict("X2", "confirm")], [response("C1", "withdraw")]), 2
    )
    assert c1.status == "withdrawn"


def test_hold_reopens_for_rejudge_then_confirm(state: ReviewState):
    state.apply_cross("codex", cross([verdict("C1", "refute"), verdict("C2", "confirm")]), 2)
    state.apply_cross(
        "claude", cross([verdict("X1", "confirm"), verdict("X2", "confirm")], [response("C1", "hold")]), 3
    )
    c1 = state.findings["C1"]
    assert c1.status == "open" and c1.awaiting == "verdict"
    assert [f.finding.id for f in state.inputs_for("codex").to_judge] == ["C1"]
    state.apply_cross("codex", cross([verdict("C1", "duplicate_of", duplicate_of="X1")]), 4)
    assert c1.status == "agreed"  # duplicate_of on a held finding is recorded as confirm
    assert any("held" in line for line in state.log)


def test_downgrade_accept_takes_new_severity(state: ReviewState):
    state.apply_cross(
        "codex", cross([verdict("C1", "downgrade", severity="non-blocking"), verdict("C2", "confirm")]), 2
    )
    state.apply_cross(
        "claude", cross([verdict("X1", "confirm"), verdict("X2", "confirm")], [response("C1", "accept_downgrade")]), 2
    )
    c1 = state.findings["C1"]
    assert c1.status == "agreed" and c1.finding.severity == "non-blocking" and c1.original_severity == "blocking"


def test_downgrade_same_severity_is_confirm(state: ReviewState):
    state.apply_cross("codex", cross([verdict("C1", "downgrade", severity="blocking"), verdict("C2", "confirm")]), 2)
    assert state.findings["C1"].status == "agreed"


def test_downgrade_to_a_higher_severity_is_confirm(state: ReviewState):
    # C2 is non-blocking: a "downgrade" to blocking would make it blocking once the owner accepted it
    state.apply_cross("codex", cross([verdict("C1", "confirm"), verdict("C2", "downgrade", severity="blocking")]), 2)
    c2 = state.findings["C2"]
    assert c2.status == "agreed" and c2.awaiting == "none" and c2.finding.severity == "non-blocking"
    assert c2.last_verdict.verdict == "confirm" and c2.last_verdict.severity is None
    assert any("C2 to a higher severity, recorded as confirm" in line for line in state.log)


def test_downgrade_to_pre_existing_keeps_severity_and_moves_origin(state: ReviewState):
    # same severity, but the judge says the defect is already at base: a real downgrade, not a confirm
    state.apply_cross(
        "codex",
        cross([verdict("C1", "downgrade", severity="blocking", origin="pre-existing"), verdict("C2", "confirm")]),
        2,
    )
    c1 = state.findings["C1"]
    assert c1.status == "pending" and c1.last_verdict.origin == "pre-existing"
    state.apply_cross(
        "claude", cross([verdict("X1", "confirm"), verdict("X2", "confirm")], [response("C1", "accept_downgrade")]), 3
    )
    assert c1.status == "agreed" and c1.pre_existing and c1.finding.severity == "blocking"
    assert c1.original_origin == "introduced"


def test_downgrade_raising_severity_with_origin_change_keeps_severity():
    st = ReviewState(4, 0.5)
    st.add_findings("claude", [finding("C1", severity="non-blocking")], 1)
    st.end_round(1)
    st.apply_cross("codex", cross([verdict("C1", "downgrade", severity="blocking", origin="pre-existing")]), 2)
    c1 = st.findings["C1"]
    assert c1.status == "pending"
    assert c1.last_verdict.severity == "non-blocking" and c1.last_verdict.origin == "pre-existing"


def test_reclassifying_pre_existing_as_introduced_is_ignored():
    # the mirror of a severity raise: it would let a finding neither side called this PR's defect block the PR
    st = ReviewState(4, 0.5)
    st.add_findings("claude", [finding("C1", origin="pre-existing")], 1)
    st.end_round(1)
    st.apply_cross("codex", cross([verdict("C1", "downgrade", severity="blocking", origin="introduced")]), 2)
    c1 = st.findings["C1"]
    assert c1.status == "agreed" and c1.pre_existing
    assert any("C1 as introduced, ignored" in line for line in st.log)


def test_downgrade_origin_matching_current_is_no_change():
    st = ReviewState(4, 0.5)
    st.add_findings("claude", [finding("C1", origin="pre-existing")], 1)
    st.end_round(1)
    st.apply_cross("codex", cross([verdict("C1", "downgrade", severity="blocking", origin="pre-existing")]), 2)
    assert st.findings["C1"].status == "agreed"


def test_refute_without_evidence_is_downgrade(state: ReviewState):
    state.apply_cross("codex", cross([verdict("C1", "refute", evidence=""), verdict("C2", "confirm")]), 2)
    c1 = state.findings["C1"]
    assert (
        c1.status == "pending" and c1.last_verdict.verdict == "downgrade" and c1.last_verdict.severity == "non-blocking"
    )
    # C2 is already non-blocking: a bare refute of it collapses to confirm
    st2 = ReviewState(4, 0.5)
    st2.add_findings("claude", [finding("C1", severity="non-blocking")], 1)
    st2.add_findings("codex", [finding("X1")], 1)
    st2.end_round(1)
    st2.apply_cross("codex", cross([verdict("C1", "refute", evidence="")]), 2)
    assert st2.findings["C1"].status == "agreed"


def test_accept_downgrade_to_a_refute_is_withdraw(state: ReviewState):
    state.apply_cross("codex", cross([verdict("C1", "refute"), verdict("C2", "confirm")]), 2)
    state.apply_cross(
        "claude", cross([verdict("X1", "confirm"), verdict("X2", "confirm")], [response("C1", "accept_downgrade")]), 2
    )
    assert state.findings["C1"].status == "withdrawn"


def test_duplicate_merges_and_marks_survivor(state: ReviewState):
    state.apply_cross("codex", cross([verdict("C1", "duplicate_of", duplicate_of="X1"), verdict("C2", "confirm")]), 2)
    c1, x1 = state.findings["C1"], state.findings["X1"]
    assert c1.status == "merged" and c1.merged_into == "X1" and c1.awaiting == "none"
    assert x1.found_by_both is True and x1.status == "open"


def test_duplicate_of_closed_survivor_still_merges():
    st = ReviewState(4, 0.5)
    st.add_findings("claude", [finding("C1")], 1)
    st.add_findings("codex", [finding("X1")], 1)
    st.end_round(1)
    st.apply_cross("claude", cross([verdict("X1", "refute")]), 2)
    st.apply_cross("codex", cross([verdict("C1", "duplicate_of", duplicate_of="X1")], [response("X1", "withdraw")]), 2)
    assert st.findings["C1"].status == "merged"
    assert st.findings["X1"].status == "withdrawn"
    assert st.posted() == []
    assert any("merged into X1, which is withdrawn" in line for line in st.log)


def test_duplicate_of_unknown_survivor_is_confirm():
    st = ReviewState(4, 0.5)
    st.add_findings("claude", [finding("C1")], 1)
    st.add_findings("codex", [finding("X1")], 1)
    st.end_round(1)
    st.apply_cross("codex", cross([verdict("C1", "duplicate_of", duplicate_of="X9")]), 2)
    assert st.findings["C1"].status == "agreed" and st.findings["C1"].merged_into == ""
    assert st.findings["C1"].last_verdict.verdict == "confirm" and not st.findings["X1"].found_by_both
    assert any("X9" in line and "unknown" in line for line in st.log)


def test_new_findings_round2_only(state: ReviewState):
    state.apply_cross(
        "codex",
        cross(
            [verdict("C1", "confirm"), verdict("C2", "confirm")],
            new=[finding("X3", confidence=0.6), finding("X4", confidence=0.2)],
        ),
        2,
    )
    assert "X3" in state.findings and "X4" not in state.findings
    state.apply_cross(
        "claude",
        cross([verdict("X1", "confirm"), verdict("X2", "confirm"), verdict("X3", "confirm")], new=[finding("C3")]),
        3,
    )
    assert "C3" not in state.findings
    assert any("round 3" in line and "dropped" in line for line in state.log)


def test_cap_marks_disputed(state: ReviewState):
    state.apply_cross("codex", cross([verdict("C1", "refute"), verdict("C2", "confirm")]), 2)
    state.apply_cross("claude", cross([verdict("X1", "confirm"), verdict("X2", "refute")]), 2)
    state.end_round(2)
    state.apply_cross("claude", cross([], [response("C1", "hold")]), 3)
    state.apply_cross("codex", cross([], [response("X2", "hold")]), 3)
    state.end_round(3)
    assert state.active() and not state.done()
    state.apply_cross("codex", cross([verdict("C1", "refute")]), 4)
    state.apply_cross("claude", cross([verdict("X2", "confirm")]), 4)
    state.end_round(4)
    assert state.done()
    c1 = state.findings["C1"]
    assert c1.status == "disputed" and c1.last_verdict.verdict == "refute" and c1.last_response.response == "hold"
    assert state.findings["X2"].status == "agreed"


def test_stops_when_nothing_moves(state: ReviewState):
    state.apply_cross("codex", cross([verdict("C1", "confirm"), verdict("C2", "confirm")]), 2)
    state.apply_cross("claude", cross([verdict("X1", "confirm"), verdict("X2", "confirm")]), 2)
    state.end_round(2)
    assert state.done() and state.round == 2
    assert state.inputs_for("claude") == CrossInput([], []) and state.inputs_for("codex") == CrossInput([], [])


def test_posted_order_and_counts(state: ReviewState):
    state.apply_cross("codex", cross([verdict("C1", "confirm"), verdict("C2", "confirm")]), 2)
    state.apply_cross("claude", cross([verdict("X1", "duplicate_of", duplicate_of="C1"), verdict("X2", "confirm")]), 2)
    state.end_round(2)
    assert [f.finding.id for f in state.posted()] == ["X2", "C1", "C2"]  # P0 security first, then P1, then P2
    assert state.counts() == {
        "agreed": 3,
        "disputed": 0,
        "merged": 1,
        "withdrawn": 0,
        "open": 0,
        "pending": 0,
        "found_claude": 2,
        "found_codex": 2,
        "found_by_both": 1,
    }


def test_to_dict_round_trips_json(state: ReviewState):
    text = json.dumps(state.to_dict())
    data = json.loads(text)
    assert data["round"] == 1 and set(data["findings"]) == {"C1", "C2", "X1", "X2"}
    assert data["findings"]["C1"]["finding"]["claim"].startswith("Retry loop")


# ---- priors: settling and re-raises -----------------------------------------------------------------------


def reply(body="By design.", rid=2):
    return PRComment(kind="inline", id=rid, author="me", body=body, created_at="2026-01-01T00:00:00Z", thread=1)


def prior(pid="G1", line=50, path="f.py", reraise=False, replies=True, level="P2", **kw) -> Prior:
    return Prior(
        id=pid,
        comment_id=int(pid[1:]),
        path=path,
        line=line,
        level=level,
        claim="old claim",
        reraise=reraise,
        confirmed=True,
        resolved=None,
        url="u",
        replies=[reply()] if replies is True else (replies or []),
        **kw,
    )


def ps(pid, status):
    return PriorStatus(id=pid, status=status, reason="r")


def with_priors(*priors: Prior) -> ReviewState:
    st = ReviewState(4, 0.5)
    st.set_priors(list(priors))
    return st


def declined_state(**kw) -> ReviewState:
    st = with_priors(prior(**kw))
    st.settle_priors({"claude": [ps("G1", "declined")], "codex": [ps("G1", "open")]})
    return st


def test_declined_needs_a_writer_reply():
    st = with_priors(prior(replies=False))
    st.settle_priors({"claude": [ps("G1", "declined")], "codex": [ps("G1", "open")]})
    assert st.priors["G1"].status == "open"
    assert "prior G1: declined without a writer reply, kept open" in st.log


def test_either_side_declined_wins():
    for claude, codex in (("declined", "open"), ("open", "declined"), ("fixed", "declined")):
        st = with_priors(prior())
        st.settle_priors({"claude": [ps("G1", claude)], "codex": [ps("G1", codex)]})
        assert st.priors["G1"].status == "declined", (claude, codex)


def test_fixed_needs_both_sides():
    st = with_priors(prior(), prior("G2"))
    st.settle_priors({"claude": [ps("G1", "fixed"), ps("G2", "fixed")], "codex": [ps("G1", "fixed"), ps("G2", "open")]})
    assert st.priors["G1"].status == "fixed" and st.priors["G2"].status == "open"


def test_settle_keeps_the_last_reply_as_one_line_excerpt():
    p = prior(replies=[reply("first", 2), reply("line one\n" + "x" * 400, 3)])
    st = with_priors(p)
    st.settle_priors({"claude": [ps("G1", "declined")], "codex": [ps("G1", "declined")]})
    ex = st.priors["G1"].reply_excerpt
    assert "\n" not in ex and ex.startswith("line one x") and len(ex) == 300


def test_p2_repeating_declined_is_dropped():
    st = declined_state()
    added = st.add_findings("codex", [finding("X1", severity="non-blocking", repeats="G1")], 1)
    assert added == [] and "X1" not in st.findings
    assert st.dropped[0]["reason"] == "declined by author" and st.dropped[0]["id"] == "X1"
    assert any("declined by author" in line for line in st.log)


def test_p0_repeating_declined_is_kept_once():
    st = declined_state(reraise=False)
    added = st.add_findings("codex", [finding("X1", axis="security", repeats="G1")], 1)
    assert [fs.finding.id for fs in added] == ["X1"] and st.dropped == []


def test_p0_repeating_a_reraise_is_dropped():
    st = declined_state(reraise=True)
    added = st.add_findings("codex", [finding("X1", axis="security", repeats="G1")], 1)
    assert added == [] and st.dropped[0]["reason"] == "declined by author"


def test_disputed_p0_repeat_of_declined_not_posted():
    st = declined_state()
    st.add_findings("codex", [finding("X1", axis="security", repeats="G1")], 1)
    st.findings["X1"].status = "disputed"
    assert st.posted() == []
    st.findings["X1"].status = "agreed"
    assert [fs.finding.id for fs in st.posted()] == ["X1"]


def test_unrelated_disputed_finding_still_posted():
    st = declined_state()
    st.add_findings("codex", [finding("X1", axis="security")], 1)
    st.findings["X1"].status = "disputed"
    assert [fs.finding.id for fs in st.posted()] == ["X1"]


def test_overlap_backstop_sends_an_unlinked_p2_to_the_judge():
    # proximity alone does not make it a re-raise: an unrelated P2 on a neighbouring line must not be dropped
    st = declined_state(line=50)
    added = st.add_findings(
        "codex", [finding("X1", file="f.py", line_start=52, line_end=60, severity="non-blocking")], 1
    )
    assert [fs.finding.id for fs in added] == ["X1"] and st.dropped == []
    assert added[0].near_declined == "G1" and any("near declined G1" in line for line in st.log)


def test_overlap_backstop_spares_a_finding_more_severe_than_the_declined_prior():
    st = declined_state(line=20)  # a declined P2
    added = st.add_findings("codex", [finding("X1", file="f.py", line_start=21, line_end=21)], 1)
    assert [fs.finding.id for fs in added] == ["X1"] and st.dropped == []


def test_overlap_backstop_keeps_an_unlinked_p1_near_a_declined_p1_for_the_judge():
    # a P1 on a neighbouring line may be another defect: it goes to the judge with the declined prior named
    st = with_priors(prior(level="P1"))
    st.settle_priors({"claude": [ps("G1", "declined")], "codex": [ps("G1", "open")]})
    added = st.add_findings("codex", [finding("X1", file="f.py", line_start=51, line_end=51)], 1)
    assert [fs.finding.id for fs in added] == ["X1"] and st.dropped == []
    assert added[0].near_declined == "G1" and any("near declined G1" in line for line in st.log)


def test_overlap_backstop_window_is_three_lines():
    st = declined_state(line=50)
    near = finding("X1", file="f.py", line_start=40, line_end=47, severity="non-blocking")
    far = finding("X2", file="f.py", line_start=40, line_end=46, severity="non-blocking")
    assert [fs.near_declined for fs in st.add_findings("codex", [near], 1)] == ["G1"]
    assert [fs.near_declined for fs in st.add_findings("codex", [far], 1)] == [""]


def test_overlap_backstop_spares_p0():
    st = declined_state(line=50)
    added = st.add_findings("codex", [finding("X1", file="f.py", line_start=52, line_end=60, axis="security")], 1)
    assert [fs.finding.id for fs in added] == ["X1"]


def test_overlap_backstop_ignores_outdated_prior():
    st = declined_state(line="outdated")
    added = st.add_findings("codex", [finding("X1", file="f.py", line_start=50, severity="non-blocking")], 1)
    assert [fs.finding.id for fs in added] == ["X1"]


def test_overlap_backstop_ignores_whole_file_prior():
    st = declined_state(line="file")
    added = st.add_findings("codex", [finding("X1", file="f.py", line_start=50, severity="non-blocking")], 1)
    assert [fs.finding.id for fs in added] == ["X1"]


def test_overlap_backstop_other_file_kept():
    st = declined_state(line=50)
    added = st.add_findings("codex", [finding("X1", file="g.py", line_start=50, severity="non-blocking")], 1)
    assert [fs.finding.id for fs in added] == ["X1"]


def test_overlap_backstop_only_for_declined_priors():
    st = with_priors(prior())
    st.settle_priors({"claude": [ps("G1", "open")], "codex": [ps("G1", "open")]})
    added = st.add_findings("codex", [finding("X1", file="f.py", line_start=50, severity="non-blocking")], 1)
    assert [fs.finding.id for fs in added] == ["X1"]


def test_unknown_repeats_cleared_and_logged():
    st = declined_state()
    added = st.add_findings("codex", [finding("X1", file="g.py", severity="non-blocking", repeats="G99")], 1)
    assert [fs.finding.id for fs in added] == ["X1"] and added[0].finding.repeats is None
    assert any("G99" in line and "unknown" in line for line in st.log)


def test_repeating_an_open_prior_is_kept():
    st = with_priors(prior())
    st.settle_priors({"claude": [ps("G1", "open")], "codex": [ps("G1", "open")]})
    added = st.add_findings("codex", [finding("X1", severity="non-blocking", repeats="G1")], 1)
    assert [fs.finding.id for fs in added] == ["X1"]


def test_to_dict_has_priors_and_dropped_reason():
    st = declined_state()
    st.add_findings("codex", [finding("X1", severity="non-blocking", repeats="G1")], 1)
    d = st.to_dict()
    assert (
        d["priors"][0]["id"] == "G1"
        and d["priors"][0]["status"] == "declined"
        and d["dropped"][0]["reason"] == "declined by author"
    )


def test_downgraded_p0_repeat_of_declined_not_posted():
    st = declined_state()
    st.add_findings("codex", [finding("X1", axis="security", repeats="G1")], 1)
    st.end_round(1)
    st.apply_cross("claude", cross([verdict("X1", "downgrade", severity="non-blocking")]), 2)
    st.apply_cross("codex", cross(side_responses=[response("X1", "accept_downgrade")]), 3)
    assert st.findings["X1"].status == "agreed" and st.findings["X1"].level == "P2"
    assert st.posted() == []


def test_p0_repeat_of_an_already_reraised_prior_is_dropped():
    st = with_priors(prior("G1"), prior("G2", reraise=True))
    st.priors["G1"].reraised = True
    st.settle_priors(
        {"claude": [ps("G1", "declined"), ps("G2", "open")], "codex": [ps("G1", "open"), ps("G2", "open")]}
    )
    added = st.add_findings("codex", [finding("X1", axis="security", repeats="G1")], 1)
    assert added == [] and st.dropped[0]["reason"] == "declined by author"


def test_prior_missing_from_both_docs_settles_open():
    st = with_priors(prior("G1"), prior("G2"))
    st.settle_priors({"claude": [ps("G1", "declined")], "codex": [ps("G1", "declined")]})
    assert st.priors["G1"].status == "declined" and st.priors["G2"].status == "open"


def test_to_dict_marks_held_back_findings():
    st = declined_state()
    st.add_findings("codex", [finding("X1", axis="security", repeats="G1"), finding("X2", file="g.py")], 1)
    for fs in st.findings.values():
        fs.status, fs.awaiting = "disputed", "none"
    findings = st.to_dict()["findings"]
    assert findings["X1"]["held_back"] is True and findings["X2"]["held_back"] is False
    assert [fs.finding.id for fs in st.posted()] == ["X2"]


# ---- carried open blockers (docs/review-protocol.md, Carried open blockers) ------------------------------------


def blocker(pid="G1", level="P1", confirmed=True) -> Prior:
    p = prior(pid, path="a.py", line=5, replies=False)
    p.level, p.confirmed = level, confirmed
    return p


def settled(*priors: Prior, status="open", shown=None) -> ReviewState:
    st = with_priors(*priors)
    docs = {side: [ps(p.id, status) for p in priors] for side in ("claude", "codex")}
    st.settle_priors(docs, shown=shown)
    return st


def test_an_open_confirmed_p1_prior_without_a_repeat_is_carried():
    st = settled(blocker("G1"), blocker("G2", level="P0"))
    assert [p.id for p in st.carried()] == ["G1", "G2"]
    assert [(p["id"], p["carried"]) for p in st.to_dict()["priors"]] == [("G1", True), ("G2", True)]


def test_an_unconfirmed_or_p2_open_prior_is_not_carried():
    st = settled(blocker("G1", confirmed=False), blocker("G2", level="P2"), blocker("G3", level="?"))
    assert st.carried() == [] and not any(p["carried"] for p in st.to_dict()["priors"])


def test_a_fixed_or_declined_prior_is_not_carried():
    assert settled(blocker(), status="fixed").carried() == []
    declined = blocker()
    declined.replies = [reply()]
    assert settled(declined, status="declined").carried() == []


def test_a_prior_left_out_of_the_brief_is_not_carried():
    st = settled(blocker("G1"), blocker("G2"), shown={"G2"})
    assert [p.id for p in st.carried()] == ["G2"]


def test_an_unsettled_prior_is_not_carried():
    assert with_priors(blocker()).carried() == []


def test_an_agreed_repeat_replaces_the_carry_and_a_withdrawn_or_disputed_one_does_not():
    st = settled(blocker())
    st.add_findings("codex", [finding("X1", file="a.py", line_start=5, line_end=5, repeats="G1")], 1)
    st.findings["X1"].status = "withdrawn"  # both said open: the other reviewer never called it fixed
    assert [p.id for p in st.carried()] == ["G1"]
    st.findings["X1"].status = "agreed"
    assert st.carried() == []
    st.findings["X1"].status = "disputed"  # not settled this run: the earlier confirmed blocker stands
    assert [p.id for p in st.carried()] == ["G1"]


def test_a_withdrawn_repeat_settles_the_carry_when_the_other_reviewer_said_fixed():
    # codex alone called G1 open and repeated it; claude said fixed and refuted the repeat; codex withdrew it
    st = with_priors(blocker())
    st.settle_priors({"claude": [ps("G1", "fixed")], "codex": [ps("G1", "open")]})
    st.add_findings("codex", [finding("X1", file="a.py", line_start=5, line_end=5, repeats="G1")], 1)
    st.findings["X1"].status = "withdrawn"
    assert st.carried() == []
    st.findings["X1"].status = "disputed"  # not conceded: the earlier confirmed blocker stands
    assert [p.id for p in st.carried()] == ["G1"]


def test_a_confirmed_blocker_left_out_of_the_brief_is_unchecked():
    st = settled(blocker("G1"), blocker("G2"), blocker("G3", level="P2"), blocker("G4", confirmed=False), shown={"G2"})
    assert [p.id for p in st.unchecked()] == ["G1"]
    assert with_priors(blocker()).unchecked() == []  # nothing settled yet: nothing known to be left out


def test_a_merged_repeat_passes_its_link_to_the_survivor():
    st = settled(blocker())
    st.add_findings("claude", [finding("C1", file="a.py", line_start=5, line_end=5, repeats="G1")], 1)
    st.add_findings("codex", [finding("X1", file="a.py", line_start=5, line_end=5)], 1)
    st.end_round(1)
    st.apply_cross("codex", cross([verdict("C1", "duplicate_of", duplicate_of="X1")]), 2)
    st.apply_cross("claude", cross([verdict("X1", "confirm")]), 2)
    assert st.findings["X1"].finding.repeats == "G1"
    assert st.carried() == []


def test_a_merged_repeat_does_not_overwrite_the_survivors_link():
    st = settled(blocker("G1"), blocker("G2"))
    st.add_findings("claude", [finding("C1", repeats="G2")], 1)
    st.add_findings("codex", [finding("X1", repeats="G1")], 1)
    st.end_round(1)
    st.apply_cross("codex", cross([verdict("C1", "duplicate_of", duplicate_of="X1")]), 2)
    assert st.findings["X1"].finding.repeats == "G1"
    assert st.findings["X1"].repeats_also == ["G2"] and st.findings["X1"].repeated == {"G1", "G2"}


def test_a_merged_repeat_agreed_down_to_p2_settles_every_prior_it_repeats():
    # both reviewers repeat a P1 blocker, each under another prior id, and agree the defect is a P2: neither prior
    # stays carried
    st = settled(blocker("G1"), blocker("G2"))
    st.add_findings("claude", [finding("C1", repeats="G2")], 1)
    st.add_findings("codex", [finding("X1", repeats="G1", severity="non-blocking")], 1)
    st.end_round(1)
    st.apply_cross("codex", cross([verdict("C1", "duplicate_of", duplicate_of="X1")]), 2)
    st.apply_cross("claude", cross([verdict("X1", "confirm")]), 2)
    assert st.findings["X1"].status == "agreed" and st.findings["X1"].level == "P2"
    assert st.carried() == []


@pytest.mark.parametrize("survivor", [{}, {"severity": "non-blocking"}, {"axis": "security"}, {"repeats": "G2"}])
def test_a_repeat_of_a_declined_prior_is_not_merged_away(survivor):
    # the judge calls the P0 a duplicate of its own finding: the P0 stays, and its declined prior stays its own
    st = with_priors(prior("G1"), prior("G2", replies=False))
    st.settle_priors({"claude": [ps("G1", "declined"), ps("G2", "open")]})
    st.add_findings("codex", [finding("X1", axis="security", repeats="G1")], 1)
    st.add_findings("claude", [finding("C1", **survivor)], 1)
    st.end_round(1)
    st.apply_cross("claude", cross([verdict("X1", "duplicate_of", duplicate_of="C1")]), 2)
    st.apply_cross("codex", cross([verdict("C1", "confirm")]), 2)
    x1, c1 = st.findings["X1"], st.findings["C1"]
    assert (x1.status, x1.level, x1.repeated, x1.found_by_both) == ("agreed", "P0", {"G1"}, True)
    assert "G1" not in c1.repeated
    assert {fs.finding.id for fs in st.posted()} == {"X1", "C1"}


@pytest.mark.parametrize("claude_first", [True, False])
def test_a_finding_merged_into_a_p0_repeat_of_a_declined_prior_posts_the_p0_once(claude_first):
    # the other direction, with the P0 confirmed or called a duplicate in return
    for back in (verdict("X1", "confirm"), verdict("X1", "duplicate_of", duplicate_of="C1")):
        st = with_priors(prior("G1"))
        st.settle_priors({"claude": [ps("G1", "declined")]})
        st.add_findings("codex", [finding("X1", axis="security", repeats="G1")], 1)
        st.add_findings("claude", [finding("C1")], 1)
        st.end_round(1)
        docs = [("claude", cross([back])), ("codex", cross([verdict("C1", "duplicate_of", duplicate_of="X1")]))]
        for side, doc in docs if claude_first else reversed(docs):
            st.apply_cross(side, doc, 2)
        assert [(fs.finding.id, fs.level, fs.status) for fs in st.posted()] == [("X1", "P0", "agreed")]
        assert st.findings["C1"].merged_into == "X1"


@pytest.mark.parametrize("claude_first", [True, False])
@pytest.mark.parametrize("closed_by", ["downgrade", "refute"])
def test_a_p0_repeat_survives_the_loss_of_the_p0_repeat_it_was_called_a_duplicate_of(closed_by, claude_first):
    st = with_priors(prior("G1"))
    st.settle_priors({"claude": [ps("G1", "declined")]})
    st.add_findings("claude", [finding("C1", axis="security", repeats="G1")], 1)
    st.add_findings("codex", [finding("X1", axis="security", repeats="G1")], 1)
    st.end_round(1)
    closing = {"severity": "non-blocking"} if closed_by == "downgrade" else {}
    docs = [
        ("claude", cross([verdict("X1", "duplicate_of", duplicate_of="C1")])),
        ("codex", cross([verdict("C1", closed_by, **closing)])),
    ]
    for side, doc in docs if claude_first else reversed(docs):
        st.apply_cross(side, doc, 2)
    answer = "accept_downgrade" if closed_by == "downgrade" else "withdraw"
    st.apply_cross("claude", cross(side_responses=[response("C1", answer)]), 3)
    assert st.findings["C1"].status == ("agreed" if closed_by == "downgrade" else "withdrawn")
    assert [(fs.finding.id, fs.level, fs.status) for fs in st.posted()] == [("X1", "P0", "agreed")]


@pytest.mark.parametrize("claude_first", [True, False])
@pytest.mark.parametrize("reciprocal", [True, False])
def test_two_p0_repeats_of_one_declined_prior_are_both_posted(claude_first, reciprocal):
    st = with_priors(prior("G1"))
    st.settle_priors({"claude": [ps("G1", "declined")]})
    st.add_findings("claude", [finding("C1", axis="security", repeats="G1")], 1)
    st.add_findings("codex", [finding("X1", axis="security", repeats="G1")], 1)
    st.end_round(1)
    back = verdict("C1", "duplicate_of", duplicate_of="X1") if reciprocal else verdict("C1", "confirm")
    docs = [("claude", cross([verdict("X1", "duplicate_of", duplicate_of="C1")])), ("codex", cross([back]))]
    for side, doc in docs if claude_first else reversed(docs):
        st.apply_cross(side, doc, 2)
    assert sorted((fs.finding.id, fs.level, fs.status) for fs in st.posted()) == [
        ("C1", "P0", "agreed"),
        ("X1", "P0", "agreed"),
    ]
