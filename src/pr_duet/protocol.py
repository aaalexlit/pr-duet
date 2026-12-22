"""pr-duet.findings.v2 and pr-duet.cross.v2: schemas, dataclasses, strict parsing."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from typing import Any

SIDES = ("claude", "codex")
PREFIX = {"claude": "C", "codex": "X"}
OTHER = {"claude": "codex", "codex": "claude"}
SEVERITIES = ("blocking", "non-blocking")
ORIGINS = ("introduced", "pre-existing")  # ordered like SEVERITIES: a downgrade moves right, never left
AXES = ("correctness", "security", "spec", "standards", "tests", "docs")
DOC_VERDICTS = ("approve", "needs-attention")
VERDICTS = ("confirm", "refute", "downgrade", "duplicate_of")
RESPONSES = ("hold", "withdraw", "accept_downgrade")
PRIOR_STATUSES = ("fixed", "declined", "open")
FINDINGS_SCHEMA_NAME = "pr-duet.findings.v2"
CROSS_SCHEMA_NAME = "pr-duet.cross.v2"

_ID_RE = re.compile(r"^[CX]\d+$")
_PRIOR_ID_RE = re.compile(r"^G\d+(?:-\d+)?$")  # G<comment id>, or G<review id>-<n> (priors.build)


class DocError(ValueError):
    """A reviewer document failed validation. The message names the field."""


@dataclass
class Finding:
    id: str
    file: str
    line_start: int
    line_end: int
    severity: str
    axis: str
    claim: str
    evidence: str
    recommendation: str
    confidence: float
    origin: str = "introduced"
    repeats: str | None = None  # id of an earlier posted finding (G<comment id>) this one re-raises


@dataclass
class Verdict:
    id: str
    verdict: str
    duplicate_of: str | None
    severity: str | None
    reason: str
    evidence: str
    origin: str | None = None


@dataclass
class Response:
    id: str
    response: str
    reason: str
    evidence: str


@dataclass
class PriorStatus:
    id: str
    status: str
    reason: str


@dataclass
class FindingsDoc:
    head: str
    verdict: str
    summary: str
    findings: list[Finding] = field(default_factory=list)
    priors: list[PriorStatus] = field(default_factory=list)


@dataclass
class CrossDoc:
    head: str
    verdicts: list[Verdict] = field(default_factory=list)
    responses: list[Response] = field(default_factory=list)
    new_findings: list[Finding] = field(default_factory=list)


_FINDING_ITEM = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "id": {"type": "string"},
        "file": {"type": "string"},
        "line_start": {"type": "integer"},
        "line_end": {"type": "integer"},
        "severity": {"type": "string", "enum": list(SEVERITIES)},
        "axis": {"type": "string", "enum": list(AXES)},
        "claim": {"type": "string"},
        "evidence": {"type": "string"},
        "recommendation": {"type": "string"},
        "confidence": {"type": "number"},
        "origin": {"type": "string", "enum": list(ORIGINS)},
        "repeats": {"type": ["string", "null"]},
    },
    "required": [
        "id",
        "file",
        "line_start",
        "line_end",
        "severity",
        "axis",
        "claim",
        "evidence",
        "recommendation",
        "confidence",
        "origin",
        "repeats",
    ],
}

FINDINGS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "schema": {"type": "string", "enum": [FINDINGS_SCHEMA_NAME]},
        "head": {"type": "string"},
        "verdict": {"type": "string", "enum": list(DOC_VERDICTS)},
        "summary": {"type": "string"},
        "findings": {"type": "array", "items": _FINDING_ITEM},
        "priors": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "id": {"type": "string"},
                    "status": {"type": "string", "enum": list(PRIOR_STATUSES)},
                    "reason": {"type": "string"},
                },
                "required": ["id", "status", "reason"],
            },
        },
    },
    "required": ["schema", "head", "verdict", "summary", "findings", "priors"],
}

CROSS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "schema": {"type": "string", "enum": [CROSS_SCHEMA_NAME]},
        "head": {"type": "string"},
        "verdicts": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "id": {"type": "string"},
                    "verdict": {"type": "string", "enum": list(VERDICTS)},
                    "duplicate_of": {"type": ["string", "null"]},
                    "severity": {"type": ["string", "null"]},
                    "origin": {"type": ["string", "null"]},
                    "reason": {"type": "string"},
                    "evidence": {"type": "string"},
                },
                "required": ["id", "verdict", "duplicate_of", "severity", "origin", "reason", "evidence"],
            },
        },
        "responses": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "id": {"type": "string"},
                    "response": {"type": "string", "enum": list(RESPONSES)},
                    "reason": {"type": "string"},
                    "evidence": {"type": "string"},
                },
                "required": ["id", "response", "reason", "evidence"],
            },
        },
        "new_findings": {"type": "array", "items": _FINDING_ITEM},
    },
    "required": ["schema", "head", "verdicts", "responses", "new_findings"],
}


def _str(obj: dict, key: str, where: str, allow_empty: bool = False) -> str:
    value = obj.get(key)
    if not isinstance(value, str) or (not allow_empty and not value.strip()):
        raise DocError(f"{where}: '{key}' must be a non-empty string")
    return value


def _enum(obj: dict, key: str, allowed: tuple[str, ...], where: str) -> str:
    value = obj.get(key)
    if value not in allowed:
        raise DocError(f"{where}: '{key}' must be one of {allowed}, got {value!r}")
    return value


def _repeats(obj: dict, where: str) -> str | None:
    if "repeats" not in obj:
        raise DocError(f"{where}: 'repeats' is required (a G<n> id or null)")
    value = obj["repeats"]
    if value is not None and (not isinstance(value, str) or not _PRIOR_ID_RE.match(value)):
        raise DocError(f"{where}: 'repeats' must be a G<n> id or null, got {value!r}")
    return value


def _finding(obj: Any, side: str, where: str) -> Finding:
    if not isinstance(obj, dict):
        raise DocError(f"{where}: finding must be an object")
    fid = _str(obj, "id", where)
    if not _ID_RE.match(fid) or not fid.startswith(PREFIX[side]):
        raise DocError(f"{where}: id {fid!r} must look like {PREFIX[side]}<n>")
    file = _str(obj, "file", where)
    if file.startswith("/") or ".." in file.split("/"):
        raise DocError(f"{where}: 'file' must be a path relative to the repo root, got {file!r}")
    line_start, line_end = obj.get("line_start"), obj.get("line_end")
    if not isinstance(line_start, int) or isinstance(line_start, bool) or line_start < 1:
        raise DocError(f"{where}: 'line_start' must be an integer >= 1")
    if not isinstance(line_end, int) or isinstance(line_end, bool) or line_end < line_start:
        raise DocError(f"{where}: 'line_end' must be an integer >= line_start")
    confidence = obj.get("confidence")
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)) or not 0 <= confidence <= 1:
        raise DocError(f"{where}: 'confidence' must be a number between 0 and 1")
    return Finding(
        id=fid,
        file=file,
        line_start=line_start,
        line_end=line_end,
        severity=_enum(obj, "severity", SEVERITIES, where),
        axis=_enum(obj, "axis", AXES, where),
        claim=_str(obj, "claim", where),
        evidence=_str(obj, "evidence", where),
        recommendation=_str(obj, "recommendation", where, allow_empty=True),
        confidence=float(confidence),
        origin=_enum(obj, "origin", ORIGINS, where),
        repeats=_repeats(obj, where),
    )


def _findings_list(items: Any, side: str, where: str) -> list[Finding]:
    if not isinstance(items, list):
        raise DocError(f"{where} must be a list")
    out: list[Finding] = []
    seen: set[str] = set()
    for i, item in enumerate(items):
        f = _finding(item, side, f"{where}[{i}]")
        if f.id in seen:
            raise DocError(f"{where}[{i}]: duplicate id {f.id}")
        seen.add(f.id)
        out.append(f)
    return out


def _priors(items: Any, prior_ids: frozenset[str]) -> list[PriorStatus]:
    if not isinstance(items, list):
        raise DocError("'priors' must be a list")
    try:
        _exact_ids(items, set(prior_ids), "priors")
    except DocError as e:
        raise DocError(f"priors: {e}") from None
    return [
        PriorStatus(
            id=item["id"],
            status=_enum(item, "status", PRIOR_STATUSES, f"priors[{i}]"),
            reason=_str(item, "reason", f"priors[{i}]", allow_empty=True),
        )
        for i, item in enumerate(items)
    ]


def parse_findings(raw: Any, side: str, prior_ids: frozenset[str] = frozenset()) -> FindingsDoc:
    """Validate a findings document. `priors` must hold exactly `prior_ids`, each once."""
    if not isinstance(raw, dict):
        raise DocError("document must be a JSON object")
    if raw.get("schema") != FINDINGS_SCHEMA_NAME:
        raise DocError(f"'schema' must be {FINDINGS_SCHEMA_NAME}")
    return FindingsDoc(
        head=_str(raw, "head", "document", allow_empty=True),
        verdict=_enum(raw, "verdict", DOC_VERDICTS, "document"),
        summary=_str(raw, "summary", "document", allow_empty=True),
        findings=_findings_list(raw.get("findings"), side, "findings"),
        priors=_priors(raw.get("priors"), prior_ids),
    )


def _exact_ids(items: list[dict], expected: set[str], what: str) -> None:
    if not all(isinstance(item, dict) for item in items):
        raise DocError(f"every entry in {what} must be an object")
    ids = [item.get("id") for item in items]
    if not all(isinstance(fid, str) for fid in ids):
        raise DocError(f"every entry in {what} must have a string 'id'")
    for fid in ids:
        if fid not in expected:
            raise DocError(f"unknown id in {what}: {fid!r}")
    if len(ids) != len(set(ids)):
        raise DocError(f"duplicate id in {what}")
    missing = expected - set(ids)
    if missing:
        raise DocError(f"missing {what[:-1]} for {', '.join(sorted(missing))}")


def parse_cross(
    raw: Any,
    side: str,
    verdict_ids: set[str],
    response_ids: set[str],
    *,
    own_ids: set[str] | None = None,
    prior_ids: frozenset[str] = frozenset(),
) -> CrossDoc:
    """Validate a cross document. With `own_ids`, a duplicate_of must name one of them.

    `prior_ids` is accepted for symmetry with parse_findings; `new_findings[*].repeats` is only
    shape-checked, so an id outside it passes through for state.py to clear.

    See docs/review-protocol.md, Document shapes and validation.
    """
    if not isinstance(raw, dict):
        raise DocError("document must be a JSON object")
    if raw.get("schema") != CROSS_SCHEMA_NAME:
        raise DocError(f"'schema' must be {CROSS_SCHEMA_NAME}")
    verdicts_raw, responses_raw = raw.get("verdicts"), raw.get("responses")
    if not isinstance(verdicts_raw, list) or not isinstance(responses_raw, list):
        raise DocError("'verdicts' and 'responses' must be lists")
    _exact_ids(verdicts_raw, verdict_ids, "verdicts")
    _exact_ids(responses_raw, response_ids, "responses")
    verdicts: list[Verdict] = []
    for i, v in enumerate(verdicts_raw):
        where = f"verdicts[{i}]"
        kind = _enum(v, "verdict", VERDICTS, where)
        dup = v.get("duplicate_of")
        sev = v.get("severity")
        if kind == "duplicate_of":
            if not isinstance(dup, str) or not _ID_RE.match(dup) or not dup.startswith(PREFIX[side]):
                raise DocError(f"{where}: 'duplicate_of' must name one of your own ids ({PREFIX[side]}<n>)")
            if own_ids is not None and dup not in own_ids:
                raise DocError(f"{where}: 'duplicate_of' names an unknown finding {dup!r}")
        else:
            dup = None
        origin = v.get("origin")
        if kind == "downgrade":
            if sev not in SEVERITIES:
                raise DocError(f"{where}: 'severity' is required for a downgrade")
            if origin is not None and origin not in ORIGINS:
                raise DocError(f"{where}: 'origin' must be one of {ORIGINS} or null, got {origin!r}")
        else:
            sev, origin = None, None
        verdicts.append(
            Verdict(
                id=v["id"],
                verdict=kind,
                duplicate_of=dup,
                severity=sev,
                reason=_str(v, "reason", where),
                evidence=_str(v, "evidence", where, allow_empty=True),
                origin=origin,
            )
        )
    responses: list[Response] = []
    for i, r in enumerate(responses_raw):
        where = f"responses[{i}]"
        kind = _enum(r, "response", RESPONSES, where)
        evidence = _str(r, "evidence", where, allow_empty=True)
        if kind == "hold" and not evidence.strip():
            raise DocError(f"{where}: a hold needs rebuttal evidence")
        responses.append(Response(id=r["id"], response=kind, reason=_str(r, "reason", where), evidence=evidence))
    return CrossDoc(
        head=_str(raw, "head", "document", allow_empty=True),
        verdicts=verdicts,
        responses=responses,
        new_findings=_findings_list(raw.get("new_findings", []), side, "new_findings"),
    )


def finding_to_dict(f: Finding) -> dict[str, Any]:
    return asdict(f)
