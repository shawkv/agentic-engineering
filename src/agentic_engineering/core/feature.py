import json
from hashlib import sha256
from typing import Literal, Self

from pydantic import AwareDatetime, StrictInt, field_validator, model_validator

from agentic_engineering.core.approval import PatchDigest, SpecApproval, SpecRevisionRef
from agentic_engineering.core.execution import ExecutionScope, GitObjectId
from agentic_engineering.core.models import GateDecision, Identifier, ProtocolModel, Spec, Text


class AcceptanceCase(ProtocolModel):
    case_id: Identifier
    test_id: Identifier
    kind: Literal["acceptance", "regression"]
    text: Text
    selector: tuple[Text, Text, Text] | None = None


class FeatureSnapshot(ProtocolModel):
    policy_version: Literal[1] = 1
    change_id: Identifier
    title: Text
    source_commit: GitObjectId
    source_files: tuple[tuple[Text, PatchDigest], ...]
    base_commit: GitObjectId
    allowed_paths: tuple[str, ...]
    test_plan_sha256: PatchDigest
    cases: tuple[AcceptanceCase, ...]

    @field_validator("allowed_paths")
    @classmethod
    def validate_paths(cls, paths: tuple[str, ...]) -> tuple[str, ...]:
        return ExecutionScope.validate_paths(paths)

    @field_validator("source_files")
    @classmethod
    def validate_sources(cls, files: tuple[tuple[str, str], ...]) -> tuple[tuple[str, str], ...]:
        if not files or len({path for path, _ in files}) != len(files):
            raise ValueError("Source files must be present and unique")
        return tuple(sorted(files))

    @field_validator("cases")
    @classmethod
    def validate_cases(cls, cases: tuple[AcceptanceCase, ...]) -> tuple[AcceptanceCase, ...]:
        if {case.kind for case in cases} != {"acceptance", "regression"}:
            raise ValueError("A feature requires acceptance and regression cases")
        if len({case.case_id for case in cases}) != len(cases):
            raise ValueError("Acceptance case IDs must be unique")
        return tuple(sorted(cases, key=lambda case: case.case_id))

    def digest(self) -> str:
        canonical = json.dumps(self.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
        return sha256(canonical.encode()).hexdigest()

    def to_spec(self) -> Spec:
        return Spec(
            spec_id=self.change_id,
            title=self.title,
            goal=self.title,
            constraints=self.allowed_paths,
            acceptance_criteria=tuple(f"{case.case_id}: {case.text}" for case in self.cases),
            source_refs=(f"git:{self.source_commit}", f"feature-snapshot:sha256:{self.digest()}"),
        )


class CandidateCommit(ProtocolModel):
    ref: SpecRevisionRef
    grant_id: Identifier
    commit: GitObjectId
    tree: GitObjectId
    base_commit: GitObjectId
    diff_sha256: PatchDigest
    patch_sha256: PatchDigest
    changed_paths: tuple[str, ...]


class CIObservation(ProtocolModel):
    case: Identifier
    returncode: StrictInt | None
    stdout: str
    stderr: str

    def status(self) -> Literal["passed", "failed", "unverified"]:
        if self.returncode == 0 and self.stdout.strip() == f"PASS {self.case}":
            return "passed"
        if self.returncode == 10 and self.stdout.strip() == f"ASSERTION {self.case}":
            return "failed"
        return "unverified"


class CIReceipt(ProtocolModel):
    ref: SpecRevisionRef
    commit: GitObjectId
    phase: Literal["base", "candidate"]
    case_id: Identifier
    test_id: Identifier
    runner_id: Identifier
    run_id: Identifier
    started_at: AwareDatetime
    test_plan_sha256: PatchDigest
    snapshot_sha256: PatchDigest
    status: Literal["passed", "failed", "unverified"]
    expected_failure: bool = False
    report: str
    report_sha256: PatchDigest

    @model_validator(mode="after")
    def check_report(self) -> Self:
        if sha256(self.report.encode()).hexdigest() != self.report_sha256:
            raise ValueError("Report digest does not match its contents")
        observation = CIObservation.model_validate_json(self.report)
        if self.test_id != observation.case or self.status != observation.status():
            raise ValueError("CI receipt does not match the observed test or result")
        if self.expected_failure and (self.status != "failed" or self.phase != "base"):
            raise ValueError("Only a failed baseline assertion can be expected")
        return self


class ReviewPacket(ProtocolModel):
    ref: SpecRevisionRef
    snapshot: FeatureSnapshot
    approval: SpecApproval | None = None
    candidate: CandidateCommit | None = None
    receipts: tuple[CIReceipt, ...] = ()
    decision: GateDecision
