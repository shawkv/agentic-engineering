from collections.abc import Sequence
from itertools import pairwise
from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import StringConstraints, field_validator, model_validator

from agentic_engineering.core.approval import PatchDigest, PatchGrant, SpecApproval
from agentic_engineering.core.models import GateDecision, ProtocolModel, Text

GitObjectId = Annotated[str, StringConstraints(pattern=r"^(?:[a-f0-9]{40}|[a-f0-9]{64})$")]
ExecutionState = Literal["reserved", "prepared", "applied", "blocked", "needs_review"]


class ExecutionScope(ProtocolModel):
    repository: Path
    workspace: Path
    base_commit: GitObjectId
    allowed_paths: tuple[str, ...]

    @field_validator("allowed_paths")
    @classmethod
    def validate_paths(cls, paths: tuple[str, ...]) -> tuple[str, ...]:
        if not paths:
            raise ValueError("An execution scope requires allowed paths")
        for path in paths:
            parts = path.split("/")
            if (
                "\\" in path
                or any(ord(char) < 32 for char in path)
                or any(part.casefold() in ("", ".", "..", ".git") for part in parts)
            ):
                raise ValueError("Allowed paths must be exact repository-relative file paths")
        return tuple(sorted(set(paths)))


class CandidateEvidence(ProtocolModel):
    tree: GitObjectId
    diff_sha256: PatchDigest
    changed_paths: tuple[str, ...]


class ExecutionEvent(ProtocolModel):
    policy_version: Literal[1] = 1
    grant: PatchGrant
    approval: SpecApproval
    scope: ExecutionScope
    state: ExecutionState
    revision_current: bool = True
    evidence: CandidateEvidence | None = None
    reason: Text | None = None

    @model_validator(mode="after")
    def validate_records(self) -> Self:
        if self.grant.consumed_at is None or self.grant.ref != self.approval.ref:
            raise ValueError("Execution must reference a consumed grant and its revision approval")
        if self.state in ("prepared", "applied") and self.evidence is None:
            raise ValueError("Prepared and applied executions require candidate evidence")
        return self


_EXECUTION_TRANSITIONS: dict[ExecutionState, tuple[ExecutionState, ...]] = {
    "reserved": ("prepared", "blocked", "needs_review"),
    "prepared": ("applied", "blocked", "needs_review"),
}
_REQUIRED_EVIDENCE = ("current-approval", "in-scope-diff", "published-candidate")


def replay_execution(events: Sequence[ExecutionEvent]) -> GateDecision:
    """Recompute the execution gate from its recorded inputs without any external access."""
    if not events or events[0].state != "reserved":
        raise ValueError("An execution history must start with a reservation")

    reservation = events[0]
    for previous, current in pairwise(events):
        if (current.grant, current.approval, current.scope, current.policy_version) != (
            reservation.grant,
            reservation.approval,
            reservation.scope,
            reservation.policy_version,
        ):
            raise ValueError("Execution basis changed within the event history")
        if current.state not in _EXECUTION_TRANSITIONS.get(previous.state, ()):
            raise ValueError(f"Invalid execution transition: {previous.state} to {current.state}")
        if current.state == "applied" and current.evidence != previous.evidence:
            raise ValueError("Applied candidate evidence does not match prepared evidence")

    final = events[-1]
    paths = set(final.evidence.changed_paths) if final.evidence else set()
    outside = sorted(paths.difference(final.scope.allowed_paths))
    missing: list[str] = []
    if not final.revision_current:
        missing.append("current-approval")
    if not paths or outside:
        missing.append("in-scope-diff")
    if final.state != "applied" or final.evidence is None:
        missing.append("published-candidate")

    if not missing:
        reason = "The approved patch was published within scope"
    elif not final.revision_current:
        reason = "The spec revision is no longer current"
    elif outside:
        reason = f"Paths outside approved scope: {', '.join(outside)}"
    else:
        reason = final.reason or "Awaiting verified candidate publication"

    return GateDecision(
        gate_id="patch-execution",
        status="NO_GO" if missing else "GO",
        required_evidence=_REQUIRED_EVIDENCE,
        missing_evidence=tuple(missing),
        decision_reason=reason,
        decided_by=f"policy:patch-execution-v{final.policy_version}",
    )
