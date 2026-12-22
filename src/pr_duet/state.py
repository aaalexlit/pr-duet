"""Finding lifecycle (docs/review-protocol.md, Finding lifecycle): the orchestrator's deterministic state machine."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import asdict, dataclass, field

from pr_duet.priors import Prior
from pr_duet.priors import record as prior_record
from pr_duet.protocol import ORIGINS, OTHER, PREFIX, SEVERITIES, CrossDoc, Finding, PriorStatus, Response, Verdict

TERMINAL = ("agreed", "merged", "withdrawn", "disputed")
LEVEL_ORDER = {"P0": 0, "P1": 1, "P2": 2}
OVERLAP = 3  # lines either side of a declined prior's line within which an unlinked finding may be a re-raise
EXCERPT = 300


def level_of(f: Finding) -> str:
    if f.severity == "blocking":
        return "P0" if f.axis == "security" else "P1"
    return "P2"


@dataclass
class FindingState:
    finding: Finding
    side: str
    round_found: int
    original_severity: str
    original_origin: str = "introduced"
    status: str = "open"  # open | pending | agreed | merged | withdrawn | disputed
    awaiting: str = "verdict"  # verdict | response | none
    last_verdict: Verdict | None = None
    last_verdict_round: int = 0
    last_response: Response | None = None
    last_response_round: int = 0
    agreed_round: int = 0
    agreed_by: str = ""
    found_by_both: bool = False
    merged_into: str = ""
    # a declined prior this P1 sits near with `repeats` null: the judge is asked whether it is that same defect
    near_declined: str = ""
    # the other priors the findings merged into this one repeat: the same defect, so they settle with it
    repeats_also: list[str] = field(default_factory=list)

    @property
    def judge(self) -> str:
        return OTHER[self.side]

    @property
    def level(self) -> str:
        return level_of(self.finding)

    @property
    def pre_existing(self) -> bool:
        return self.finding.origin == "pre-existing"

    @property
    def repeated(self) -> set[str]:
        """Every prior this finding repeats: its own `repeats` and those of the findings merged into it."""
        return {pid for pid in (self.finding.repeats, *self.repeats_also) if pid}


@dataclass
class CrossInput:
    to_judge: list[FindingState] = field(default_factory=list)
    to_answer: list[FindingState] = field(default_factory=list)

    def empty(self) -> bool:
        return not self.to_judge and not self.to_answer


class ReviewState:
    def __init__(self, max_rounds: int, min_confidence: float) -> None:
        self.max_rounds = max_rounds
        self.min_confidence = min_confidence
        self.findings: dict[str, FindingState] = {}
        self.round = 0
        self.next_index = {"claude": 1, "codex": 1}
        self.dropped: list[dict] = []
        self.log: list[str] = []
        self.priors: dict[str, Prior] = {}
        self.shown: set[str] = set()  # the priors the round-1 brief listed: only these were settled by the reviewers
        self.settled = False  # settle_priors ran: `shown` says which priors the brief listed
        self.said: dict[str, dict[str, str]] = {}  # per prior, the status each reviewer returned in round 1
        # pr-duet's earlier comments could not be read (a failed fetch or write check): an earlier blocker may be
        # open though no prior says so
        self.priors_unread = False

    # ---- priors ----------------------------------------------------------
    def set_priors(self, priors: list[Prior]) -> None:
        self.priors = {p.id: p for p in priors}

    def settle_priors(self, docs: dict[str, list[PriorStatus]], shown: Iterable[str] | None = None) -> None:
        """Declined if either reviewer says so and a writer replied; fixed if both say so; else open.
        `shown` names the priors the brief listed (briefs.shown_priors); None: all of them."""
        self.shown = set(self.priors) if shown is None else set(shown) & set(self.priors)
        self.settled = True
        for p in self.priors.values():
            self.said[p.id] = {side: s.status for side, statuses in docs.items() for s in statuses if s.id == p.id}
            said = [s.status for statuses in docs.values() for s in statuses if s.id == p.id]
            if "declined" in said and not p.replies:
                self.log.append(f"prior {p.id}: declined without a writer reply, kept open")
                p.status = "open"
            elif "declined" in said:
                p.status = "declined"
            elif len(docs) > 0 and all(
                any(s.id == p.id and s.status == "fixed" for s in statuses) for statuses in docs.values()
            ):
                p.status = "fixed"
            else:
                p.status = "open"
            if p.replies:
                p.reply_excerpt = " ".join(p.replies[-1].body.split())[:EXCERPT]

    def carried(self) -> list[Prior]:
        """Carried open blockers: confirmed P0 and P1 priors the brief showed, that settled open and that no
        agreed finding repeats. Each still blocks, though no reviewer reported it again this run. A disputed repeat
        replaces nothing: the reviewers did not settle it, so the earlier confirmed blocker stands. A withdrawn
        repeat settles the prior when the other reviewer said `fixed`: the one that called it open conceded."""
        posted = self.posted()
        repeated = {pid for fs in posted if fs.status == "agreed" for pid in fs.repeated}
        disputed = {pid for fs in posted if fs.status == "disputed" for pid in fs.repeated}
        conceded = {
            pid
            for fs in self.findings.values()
            if fs.status == "withdrawn"
            for pid in fs.repeated
            if self.said.get(pid, {}).get(fs.judge) == "fixed"
        } - disputed
        return [
            p
            for p in self.priors.values()
            if p.id in self.shown
            and p.status == "open"
            and p.confirmed
            and p.level in ("P0", "P1")
            and p.id not in repeated
            and p.id not in conceded
        ]

    def unchecked(self) -> list[Prior]:
        """Confirmed P0 and P1 priors the brief left out for length: no reviewer checked them, so whether each is
        still open is unknown. They are not carried, but the review says so and does not suggest approve."""
        if not self.settled:
            return []
        return [p for p in self.priors.values() if p.id not in self.shown and p.confirmed and p.level in ("P0", "P1")]

    def _declined(self, pid: str | None) -> Prior | None:
        p = self.priors.get(pid) if pid else None
        return p if p is not None and p.status == "declined" else None

    def _drop(self, side: str, round_no: int, f: Finding, reason: str) -> None:
        self.dropped.append({"side": side, "round": round_no, "id": f.id, "reason": reason})
        self.log.append(f"round {round_no}: {side} {f.id} dropped, {reason}")

    def _reraise_reason(self, f: Finding) -> str | None:
        level = level_of(f)
        p = self._declined(f.repeats)
        if p is not None and (level != "P0" or p.reraise or p.reraised):
            return "declined by author"
        return None

    def _near_declined(self, f: Finding) -> Prior | None:
        """A declined prior an unlinked, non-P0 finding sits within OVERLAP lines of, in the same file, at no lower
        a level: maybe a re-raise whose `repeats` the model forgot, maybe another defect on a neighbouring line.
        Proximity alone cannot tell, so the finding goes to the judge with the prior named (`near_declined`)."""
        level = level_of(f)
        if f.repeats is not None or level == "P0":
            return None
        for d in self.priors.values():
            if d.status != "declined" or not isinstance(d.line, int) or d.path != f.file:
                continue
            if LEVEL_ORDER[level] < LEVEL_ORDER.get(d.level, LEVEL_ORDER["P2"]):
                continue  # more severe than the declined prior: another defect, not a re-raise missing its link
            if f.line_start <= d.line + OVERLAP and f.line_end >= d.line - OVERLAP:
                return d
        return None

    # ---- adding findings -------------------------------------------------
    def add_findings(self, side: str, findings: list[Finding], round_no: int) -> list[FindingState]:
        added: list[FindingState] = []
        for f in findings:
            if f.confidence < self.min_confidence:
                self.dropped.append({"side": side, "round": round_no, "id": f.id, "confidence": f.confidence})
                self.log.append(
                    f"round {round_no}: {side} {f.id} dropped, confidence {f.confidence} < {self.min_confidence}"
                )
                continue
            if f.repeats is not None and f.repeats not in self.priors:
                self.log.append(f"round {round_no}: {side} {f.id} repeats unknown prior {f.repeats}, cleared")
                f.repeats = None
            reason = self._reraise_reason(f)
            if reason is not None:
                self._drop(side, round_no, f, reason)
                continue
            # Keep the id the model chose: it is the name the model's later duplicate_of verdicts use.
            # Only a collision with an existing finding renumbers, to the next free index.
            new_id = f.id
            if new_id in self.findings:
                n = self.next_index[side]
                while f"{PREFIX[side]}{n}" in self.findings:
                    n += 1
                new_id = f"{PREFIX[side]}{n}"
                self.log.append(f"round {round_no}: {side} finding {f.id} renumbered to {new_id}")
                f.id = new_id
            self.next_index[side] = max(self.next_index[side], int(new_id[len(PREFIX[side]) :]) + 1)
            fs = FindingState(
                finding=f, side=side, round_found=round_no, original_severity=f.severity, original_origin=f.origin
            )
            near = self._near_declined(f)
            if near is not None:
                fs.near_declined = near.id
                self.log.append(f"round {round_no}: {side} {new_id} is near declined {near.id}, the judge checks it")
            self.findings[new_id] = fs
            added.append(fs)
        return added

    # ---- round inputs ----------------------------------------------------
    def inputs_for(self, side: str) -> CrossInput:
        to_judge = [
            fs for fs in self.findings.values() if fs.side != side and fs.status == "open" and fs.awaiting == "verdict"
        ]
        to_answer = [
            fs
            for fs in self.findings.values()
            if fs.side == side and fs.status == "pending" and fs.awaiting == "response"
        ]
        return CrossInput(to_judge, to_answer)

    # ---- applying a cross document ---------------------------------------
    def apply_cross(self, side: str, doc: CrossDoc, round_no: int) -> None:
        # A side first answers the verdicts on its own findings, then judges the other side's.
        for r in doc.responses:
            self._apply_response(side, r, round_no)
        for v in doc.verdicts:
            self._apply_verdict(side, v, round_no)
        if doc.new_findings:
            if round_no == 2:
                self.add_findings(side, doc.new_findings, round_no)
            else:
                ids = ", ".join(f.id for f in doc.new_findings)
                self.log.append(f"round {round_no}: {side} new_findings dropped (allowed in round 2 only): {ids}")

    def _apply_verdict(self, side: str, v: Verdict, round_no: int) -> None:
        fs = self.findings[v.id]
        kind, severity, origin = v.verdict, v.severity, v.origin
        held = fs.last_response is not None and fs.last_response.response == "hold"
        if kind == "refute" and not v.evidence.strip():
            self.log.append(f"round {round_no}: {side} refuted {v.id} without evidence, recorded as downgrade")
            kind, severity, origin = "downgrade", "non-blocking", None
        if kind == "downgrade" and origin is not None and ORIGINS.index(origin) < ORIGINS.index(fs.finding.origin):
            # Same rule as severity below: calling a pre-existing finding introduced, if the owner accepted it,
            # would let it suggest request-changes although neither side reported it as this PR's defect.
            self.log.append(f"round {round_no}: {side} reclassified pre-existing {v.id} as introduced, ignored")
            origin = None
        if kind == "downgrade" and origin == fs.finding.origin:
            origin = None
        if kind == "downgrade" and SEVERITIES.index(severity) < SEVERITIES.index(fs.finding.severity):
            # A downgrade proposes a lower severity. One that raises it, if the owner accepted it, would make a
            # finding blocking (and suggest request-changes) that neither side reported as blocking.
            if origin is None:
                self.log.append(f"round {round_no}: {side} downgraded {v.id} to a higher severity, recorded as confirm")
                kind, severity = "confirm", None
            else:
                self.log.append(f"round {round_no}: {side} downgraded {v.id} to a higher severity, kept its severity")
                severity = fs.finding.severity
        if kind == "downgrade" and severity == fs.finding.severity and origin is None:
            self.log.append(f"round {round_no}: {side} downgraded {v.id} to its current severity, recorded as confirm")
            kind, severity = "confirm", None
        if kind == "duplicate_of" and held:
            self.log.append(f"round {round_no}: {side} marked held finding {v.id} duplicate_of, recorded as confirm")
            kind = "confirm"
        if kind == "duplicate_of" and v.duplicate_of not in self.findings:
            # parse_cross rejects unknown ids when given own_ids; this is the defensive fallback.
            self.log.append(
                f"round {round_no}: {side} marked {v.id} duplicate_of unknown id {v.duplicate_of}, recorded as confirm"
            )
            kind = "confirm"
        duplicate_of, found_by_both = v.duplicate_of, False
        if kind == "duplicate_of":
            # Follow merges to the surviving finding. When the chain leads back to this finding, both sides
            # reported the same defect and each called the other's the duplicate: one agreed finding stays.
            root = self._merge_root(duplicate_of)
            if root == v.id:
                self.log.append(
                    f"round {round_no}: {side} marked {v.id} duplicate_of {duplicate_of}, which is merged "
                    f"into it (reciprocal duplicates); recorded as confirm"
                )
                kind, found_by_both = "confirm", True
            elif self._declined(fs.finding.repeats) is not None and not self._keeps_reraise(fs, self.findings[root]):
                # Only a P0 may repeat a declined prior, and it is posted with a link to it. Merged away, the P0 and
                # the link would be lost, or the link would hold back a survivor that never repeated the prior.
                self.log.append(
                    f"round {round_no}: {side} marked {v.id} duplicate_of {duplicate_of}, but it repeats declined "
                    f"{fs.finding.repeats}; recorded as confirm"
                )
                kind, found_by_both = "confirm", True
            elif root != duplicate_of:
                self.log.append(
                    f"round {round_no}: {v.id} duplicate_of {duplicate_of} retargeted to its survivor {root}"
                )
                duplicate_of = root
        v = Verdict(
            id=v.id,
            verdict=kind,
            duplicate_of=duplicate_of if kind == "duplicate_of" else None,
            severity=severity,
            reason=v.reason,
            evidence=v.evidence,
            origin=origin if kind == "downgrade" else None,
        )
        fs.last_verdict, fs.last_verdict_round = v, round_no
        if kind == "confirm":
            fs.status, fs.awaiting, fs.agreed_by, fs.agreed_round = "agreed", "none", side, round_no
            fs.found_by_both = fs.found_by_both or found_by_both
        elif kind in ("refute", "downgrade"):
            fs.status, fs.awaiting = "pending", "response"
        else:  # duplicate_of
            fs.status, fs.awaiting, fs.merged_into = "merged", "none", v.duplicate_of or ""
            survivor = self.findings[fs.merged_into]
            survivor.found_by_both = True
            # the same defect: the links to the earlier findings it repeats must not go with the merged one
            for pid in sorted(fs.repeated - survivor.repeated):
                if survivor.finding.repeats is None:
                    survivor.finding.repeats = pid
                else:
                    survivor.repeats_also.append(pid)
                self.log.append(f"round {round_no}: {survivor.finding.id} repeats {pid}, from {v.id}")
            if survivor.status in ("withdrawn", "merged", "disputed"):
                self.log.append(
                    f"round {round_no}: {v.id} merged into {survivor.finding.id}, which is {survivor.status}"
                )

    @staticmethod
    def _keeps_reraise(fs: FindingState, survivor: FindingState) -> bool:
        """The survivor is itself a live P0 repeat of the same declined prior: merging `fs` into it loses nothing."""
        return (
            survivor.finding.repeats == fs.finding.repeats
            and survivor.level == "P0"
            and survivor.status in ("open", "agreed")
        )

    def _merge_root(self, fid: str) -> str:
        seen: set[str] = set()
        while fid not in seen:
            seen.add(fid)
            fs = self.findings.get(fid)
            if fs is None or fs.status != "merged" or not fs.merged_into:
                break
            fid = fs.merged_into
        return fid

    def _apply_response(self, side: str, r: Response, round_no: int) -> None:
        fs = self.findings[r.id]
        kind = r.response
        last = fs.last_verdict
        if kind == "accept_downgrade" and (last is None or last.verdict != "downgrade"):
            self.log.append(
                f"round {round_no}: {side} accepted a downgrade on {r.id} that was refuted, recorded as withdraw"
            )
            kind = "withdraw"
        r = Response(id=r.id, response=kind, reason=r.reason, evidence=r.evidence)
        fs.last_response, fs.last_response_round = r, round_no
        if kind == "hold":
            fs.status, fs.awaiting = "open", "verdict"
        elif kind == "withdraw":
            fs.status, fs.awaiting = "withdrawn", "none"
        else:  # accept_downgrade
            fs.finding.severity = last.severity or fs.finding.severity
            fs.finding.origin = last.origin or fs.finding.origin
            fs.status, fs.awaiting = "agreed", "none"
            fs.agreed_by, fs.agreed_round = fs.judge, round_no

    # ---- rounds ----------------------------------------------------------
    def end_round(self, round_no: int) -> None:
        self.round = round_no
        if round_no >= self.max_rounds:
            for fs in self.findings.values():
                if fs.status in ("open", "pending"):
                    fs.status, fs.awaiting = "disputed", "none"
                    self.log.append(f"round {round_no}: {fs.finding.id} disputed at the cap")

    def active(self) -> bool:
        return any(fs.status in ("open", "pending") for fs in self.findings.values())

    def done(self) -> bool:
        return self.round >= self.max_rounds or not self.active()

    # ---- results ---------------------------------------------------------
    def posted(self) -> list[FindingState]:
        out = [fs for fs in self.findings.values() if fs.status in ("agreed", "disputed") and not self._held_back(fs)]
        return sorted(
            out, key=lambda fs: (LEVEL_ORDER[fs.level], fs.finding.file, fs.finding.line_start, fs.finding.id)
        )

    def _held_back(self, fs: FindingState) -> bool:
        """A repeat of a declined prior is posted only as an agreed P0: a downgrade or a dispute leaves it out."""
        return self._declined(fs.finding.repeats) is not None and not (fs.status == "agreed" and fs.level == "P0")

    def counts(self) -> dict[str, int]:
        c = {s: 0 for s in ("agreed", "disputed", "merged", "withdrawn", "open", "pending")}
        for fs in self.findings.values():
            if fs.status in ("agreed", "disputed") and self._held_back(fs):
                continue  # counted only what posted() lists
            c[fs.status] += 1
        c["found_claude"] = sum(1 for fs in self.findings.values() if fs.side == "claude")
        c["found_codex"] = sum(1 for fs in self.findings.values() if fs.side == "codex")
        c["found_by_both"] = sum(1 for fs in self.findings.values() if fs.found_by_both)
        return c

    def prior_records(self) -> list[dict]:
        carried = {p.id for p in self.carried()}
        return [prior_record(p, p.id in carried) for p in self.priors.values()]

    def to_dict(self) -> dict:
        return {
            "round": self.round,
            "max_rounds": self.max_rounds,
            "min_confidence": self.min_confidence,
            # held_back: a finding posted() leaves out although it settled agreed or disputed (a consumer of
            # run.json mirrors posted() by it)
            "findings": {
                fid: {**asdict(fs), "held_back": fs.status in ("agreed", "disputed") and self._held_back(fs)}
                for fid, fs in self.findings.items()
            },
            "dropped": list(self.dropped),
            "priors": self.prior_records(),
            "log": list(self.log),
        }
