import copy
import json
from pathlib import Path

import pytest

from pr_duet.protocol import (
    CROSS_SCHEMA,
    FINDINGS_SCHEMA,
    CrossDoc,
    DocError,
    Finding,
    FindingsDoc,
    parse_cross,
    parse_findings,
)


def load(fixtures: Path, name: str) -> dict:
    return json.loads((fixtures / name).read_text())


def test_parse_findings_round_trip(fixtures: Path):
    doc = parse_findings(load(fixtures, "findings_claude_r1.json"), "claude")
    assert isinstance(doc, FindingsDoc)
    assert doc.verdict == "needs-attention"
    assert [f.id for f in doc.findings] == ["C1", "C2", "C3"]
    assert doc.findings[0] == Finding(
        id="C1",
        file="src/app/retry.py",
        line_start=12,
        line_end=14,
        severity="blocking",
        axis="correctness",
        claim="Retry loop never sleeps between attempts.",
        evidence="retry.py:13 calls attempt() in a bare for loop; backoff is computed on line 11 and never used.",
        recommendation="Call time.sleep(backoff) after a failed attempt.",
        confidence=0.9,
    )


@pytest.mark.parametrize(
    "mutate, message",
    [
        (lambda d: d.__setitem__("schema", "other"), "schema"),
        (lambda d: d["findings"][0].__setitem__("id", "X1"), "id"),
        (lambda d: d["findings"][1].__setitem__("id", "C1"), "duplicate id"),
        (lambda d: d["findings"][0].__setitem__("severity", "high"), "severity"),
        (lambda d: d["findings"][0].__setitem__("axis", "style"), "axis"),
        (lambda d: d.__setitem__("verdict", "lgtm"), "verdict"),
        (lambda d: d["findings"][0].__setitem__("confidence", 1.5), "confidence"),
        (lambda d: d["findings"][0].__setitem__("line_end", 3), "line_end"),
        (lambda d: d["findings"][0].__setitem__("line_start", 0), "line_start"),
        (lambda d: d["findings"][0].pop("claim"), "claim"),
        (lambda d: d["findings"][0].__setitem__("file", "/etc/passwd"), "file"),
        (lambda d: d["findings"][0].pop("origin"), "origin"),
        (lambda d: d["findings"][0].__setitem__("origin", "old"), "origin"),
    ],
)
def test_parse_findings_rejects(fixtures: Path, mutate, message):
    raw = load(fixtures, "findings_claude_r1.json")
    mutate(raw)
    with pytest.raises(DocError, match=message):
        parse_findings(raw, "claude")


def cross_raw() -> dict:
    return {
        "schema": "pr-duet.cross.v2",
        "head": "abc123abc123abc123abc123abc123abc123abc1",
        "verdicts": [
            {
                "id": "C1",
                "verdict": "duplicate_of",
                "duplicate_of": "X1",
                "severity": None,
                "reason": "Same defect as X1.",
                "evidence": "retry.py:13",
            },
            {
                "id": "C2",
                "verdict": "refute",
                "duplicate_of": None,
                "severity": None,
                "reason": "A test exists.",
                "evidence": "tests/test_retry.py:40 test_exhausted",
            },
        ],
        "responses": [
            {"id": "X2", "response": "hold", "reason": "Still hard-coded.", "evidence": "config.py:5 unchanged"},
        ],
        "new_findings": [],
    }


def test_parse_cross_round_trip():
    doc = parse_cross(cross_raw(), "codex", {"C1", "C2"}, {"X2"})
    assert isinstance(doc, CrossDoc)
    assert doc.verdicts[0].duplicate_of == "X1"
    assert doc.verdicts[1].verdict == "refute"
    assert doc.responses[0].response == "hold"
    assert doc.new_findings == []


def test_parse_cross_new_findings_use_judge_prefix():
    raw = cross_raw()
    raw["new_findings"] = [
        {
            "id": "X3",
            "file": "a.py",
            "line_start": 1,
            "line_end": 1,
            "severity": "blocking",
            "axis": "correctness",
            "claim": "c",
            "evidence": "e",
            "recommendation": "r",
            "confidence": 0.6,
            "origin": "introduced",
            "repeats": None,
        }
    ]
    doc = parse_cross(raw, "codex", {"C1", "C2"}, {"X2"})
    assert doc.new_findings[0].id == "X3"
    raw["new_findings"][0]["id"] = "C9"
    with pytest.raises(DocError, match="id"):
        parse_cross(raw, "codex", {"C1", "C2"}, {"X2"})


@pytest.mark.parametrize(
    "mutate, message",
    [
        (lambda d: d["verdicts"].pop(), "missing verdict"),
        (lambda d: d["verdicts"].append(copy.deepcopy(d["verdicts"][0])), "duplicate"),
        (lambda d: d["verdicts"][0].__setitem__("id", "C7"), "unknown"),
        (lambda d: d["responses"].pop(), "missing response"),
        (lambda d: d["verdicts"][1].__setitem__("verdict", "reject"), "verdict"),
        (lambda d: d["responses"][0].__setitem__("response", "keep"), "response"),
        (lambda d: d["verdicts"][0].__setitem__("duplicate_of", None), "duplicate_of"),
        (lambda d: d["verdicts"][0].__setitem__("duplicate_of", "C2"), "duplicate_of"),
        (lambda d: d["responses"][0].__setitem__("evidence", ""), "hold"),
        (lambda d: d["verdicts"][1].update(verdict="downgrade", severity=None), "severity"),
        (lambda d: d["verdicts"][1].update(verdict="downgrade", severity="blocking", origin="old"), "origin"),
        (lambda d: d["verdicts"][0].__setitem__("id", ["C1"]), "string 'id'"),
        (lambda d: d["responses"][0].__setitem__("id", None), "string 'id'"),
    ],
)
def test_parse_cross_rejects(mutate, message):
    raw = cross_raw()
    mutate(raw)
    with pytest.raises(DocError, match=message):
        parse_cross(raw, "codex", {"C1", "C2"}, {"X2"})


def test_parse_cross_origin_only_on_a_downgrade():
    raw = cross_raw()
    raw["verdicts"][1].update(verdict="downgrade", severity="blocking", origin="pre-existing")
    raw["verdicts"][0]["origin"] = "pre-existing"  # on a duplicate_of it means nothing and is dropped
    doc = parse_cross(raw, "codex", {"C1", "C2"}, {"X2"})
    assert doc.verdicts[1].origin == "pre-existing"
    assert doc.verdicts[0].origin is None


def test_parse_cross_rejects_duplicate_of_unknown_own_id():
    raw = cross_raw()
    raw["verdicts"][0]["duplicate_of"] = "X9"
    with pytest.raises(DocError, match="unknown finding"):
        parse_cross(raw, "codex", {"C1", "C2"}, {"X2"}, own_ids={"X1", "X2"})
    doc = parse_cross(raw, "codex", {"C1", "C2"}, {"X2"}, own_ids={"X1", "X2", "X9"})
    assert doc.verdicts[0].duplicate_of == "X9"
    assert parse_cross(raw, "codex", {"C1", "C2"}, {"X2"}).verdicts[0].duplicate_of == "X9"  # no own_ids: not checked


def test_schemas_are_strict_objects():
    for schema in (FINDINGS_SCHEMA, CROSS_SCHEMA):
        assert schema["type"] == "object"
        assert schema["additionalProperties"] is False
        assert set(schema["required"]) == set(schema["properties"])
    item = FINDINGS_SCHEMA["properties"]["findings"]["items"]
    assert set(item["required"]) == set(item["properties"])


def v2_raw(fixtures: Path) -> dict:
    raw = load(fixtures, "findings_claude_r1.json")
    raw["priors"] = [{"id": "G11", "status": "declined", "reason": "r"}]
    raw["findings"][0]["repeats"] = "G11"
    return raw


def test_findings_v2_parses_priors_and_repeats(fixtures: Path):
    doc = parse_findings(v2_raw(fixtures), "claude", prior_ids=frozenset({"G11"}))
    assert doc.priors[0].status == "declined"
    assert doc.priors[0].reason == "r"
    assert doc.findings[0].repeats == "G11"
    assert doc.findings[1].repeats is None


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d["priors"].clear(),
        lambda d: d["priors"][0].__setitem__("id", "G12"),
        lambda d: d["priors"].append(dict(d["priors"][0])),
    ],
    ids=["missing", "unknown", "repeated"],
)
def test_priors_must_match_given_ids(fixtures: Path, mutate):
    raw = v2_raw(fixtures)
    mutate(raw)
    with pytest.raises(DocError, match="priors"):
        parse_findings(raw, "claude", prior_ids=frozenset({"G11"}))


def test_prior_status_enum(fixtures: Path):
    raw = v2_raw(fixtures)
    raw["priors"][0]["status"] = "maybe"
    with pytest.raises(DocError, match="status"):
        parse_findings(raw, "claude", prior_ids=frozenset({"G11"}))


def test_unknown_repeats_is_kept_for_state(fixtures: Path):
    raw = v2_raw(fixtures)
    raw["findings"][0]["repeats"] = "G99"
    doc = parse_findings(raw, "claude", prior_ids=frozenset({"G11"}))
    assert doc.findings[0].repeats == "G99"


@pytest.mark.parametrize("bad", ["C1", "g11", "G", "G1x", 11])
def test_repeats_must_be_g_id_or_null(fixtures: Path, bad):
    raw = v2_raw(fixtures)
    raw["findings"][0]["repeats"] = bad
    with pytest.raises(DocError, match="repeats"):
        parse_findings(raw, "claude", prior_ids=frozenset({"G11"}))


def test_missing_repeats_key_is_rejected(fixtures: Path):
    raw = v2_raw(fixtures)
    del raw["findings"][1]["repeats"]
    with pytest.raises(DocError, match="repeats"):
        parse_findings(raw, "claude", prior_ids=frozenset({"G11"}))


def test_no_priors_given_empty_list_ok(fixtures: Path):
    doc = parse_findings(load(fixtures, "findings_claude_r1.json"), "claude")
    assert doc.priors == []


def test_parse_cross_validates_new_finding_repeats():
    raw = cross_raw()
    item = {
        "id": "X3", "file": "a.py", "line_start": 1, "line_end": 1, "severity": "blocking", "axis": "correctness",
        "claim": "c", "evidence": "e", "recommendation": "r", "confidence": 0.6, "origin": "introduced",
        "repeats": "G7",
    }  # fmt: skip
    raw["new_findings"] = [item]
    doc = parse_cross(raw, "codex", {"C1", "C2"}, {"X2"}, prior_ids=frozenset({"G7"}))
    assert doc.new_findings[0].repeats == "G7"
    item["repeats"] = "C1"
    with pytest.raises(DocError, match="repeats"):
        parse_cross(raw, "codex", {"C1", "C2"}, {"X2"}, prior_ids=frozenset({"G7"}))


def test_repeats_takes_a_folded_prior_id(fixtures: Path):
    raw = v2_raw(fixtures)
    raw["priors"] = [{"id": "G44-1", "status": "open", "reason": "r"}]
    raw["findings"][0]["repeats"] = "G44-1"
    doc = parse_findings(raw, "claude", prior_ids=frozenset({"G44-1"}))
    assert doc.findings[0].repeats == "G44-1" and doc.priors[0].id == "G44-1"
