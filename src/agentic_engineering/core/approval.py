from typing import Annotated, Literal, Self

from pydantic import AwareDatetime, ConfigDict, Field, StringConstraints, model_validator

from agentic_engineering.core.models import Identifier, ProtocolModel, Spec, Text

PatchDigest = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
MAX_REVISION = 2**63 - 1


class SpecRevisionRef(ProtocolModel):
    model_config = ConfigDict(revalidate_instances="always")

    run_id: Identifier
    spec_id: Identifier
    revision: Annotated[int, Field(strict=True, gt=0, le=MAX_REVISION)]


class SpecApproval(ProtocolModel):
    ref: SpecRevisionRef
    approved_by: Text
    approved_at: AwareDatetime


class SpecRevision(ProtocolModel):
    ref: SpecRevisionRef
    spec: Spec
    status: Literal["pending", "approved"]
    approval: SpecApproval | None = None

    @model_validator(mode="after")
    def check_approval(self) -> Self:
        if self.spec.status != "draft":
            raise ValueError("Revision snapshots must contain a draft spec")
        if self.spec.spec_id != self.ref.spec_id:
            raise ValueError("Spec ID must match the revision reference")
        if (self.status == "approved") != (self.approval is not None):
            raise ValueError("Revision status must agree with its approval record")
        if self.approval is not None and self.approval.ref != self.ref:
            raise ValueError("Approval must reference this revision")
        return self


class PatchGrant(ProtocolModel):
    grant_id: Identifier
    ref: SpecRevisionRef
    patch_sha256: PatchDigest
    authorized_by: Text
    issued_at: AwareDatetime
    consumed_at: AwareDatetime | None = None
