import sqlite3
from hashlib import sha256
from pathlib import Path

import pytest

from agentic_engineering.core.feature import AcceptanceCase, FeatureSnapshot
from agentic_engineering.runtime.approval import ApprovalStore
from agentic_engineering.runtime.execution import RestrictedExecutor
from agentic_engineering.runtime.feature import FeatureWorkflow


def sample_snapshot() -> FeatureSnapshot:
    digest = sha256(b"fixture").hexdigest()
    return FeatureSnapshot(
        change_id="list-retry",
        title="List retry",
        source_commit="a" * 40,
        source_files=(("openspec/specs/list/spec.md", digest),),
        base_commit="b" * 40,
        allowed_paths=("list_app.py",),
        test_plan_sha256=digest,
        cases=(
            AcceptanceCase(
                case_id="retry-on-empty", test_id="retry", kind="acceptance", text="Retry"
            ),
            AcceptanceCase(
                case_id="list-regression", test_id="list", kind="regression", text="List"
            ),
        ),
    )


def test_freeze_is_idempotent_and_scope_changes_require_approval(tmp_path: Path) -> None:
    repository = tmp_path / "source"
    database = tmp_path / "workflow.sqlite"
    approvals = ApprovalStore(database)
    workflow = FeatureWorkflow(RestrictedExecutor(approvals, repository, tmp_path / "candidates"))
    snapshot = sample_snapshot()
    first = workflow.freeze("run-a", snapshot, expected_revision=0)
    approvals.approve_revision(first.ref, approved_by="reviewer")
    reopened = FeatureWorkflow(
        RestrictedExecutor(ApprovalStore(database), repository, tmp_path / "candidates")
    )
    same = reopened.freeze("run-a", snapshot, expected_revision=0)
    assert same.ref == first.ref and same.status == "approved"
    wider = snapshot.model_copy(update={"allowed_paths": ("list_app.py", "ui.py")})
    second = reopened.freeze("run-a", wider, expected_revision=1)
    assert second.ref.revision == 2 and second.status == "pending"
    old_revision = approvals.get_revision(first.ref)
    assert old_revision is not None and old_revision.status == "approved"
    assert first.spec.source_refs != second.spec.source_refs


def test_freeze_rolls_back_approval_revision_if_snapshot_registration_fails(tmp_path: Path) -> None:
    database = tmp_path / "workflow.sqlite"
    repository = tmp_path / "source"
    workspace = tmp_path / "candidates"
    approvals = ApprovalStore(database)
    workflow = FeatureWorkflow(RestrictedExecutor(approvals, repository, workspace))
    snapshot = sample_snapshot()
    with sqlite3.connect(database) as conn:
        conn.execute("""
            CREATE TRIGGER interrupted_freeze BEFORE INSERT ON feature_snapshots
            BEGIN SELECT RAISE(FAIL, 'snapshot write interrupted'); END
        """)
    with pytest.raises(sqlite3.IntegrityError, match="snapshot write interrupted"):
        workflow.freeze("run-a", snapshot, expected_revision=0)
    with sqlite3.connect(database) as conn:
        assert conn.execute("SELECT COUNT(*) FROM spec_revisions").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM feature_snapshots").fetchone()[0] == 0
        conn.execute("DROP TRIGGER interrupted_freeze")
    reopened = FeatureWorkflow(RestrictedExecutor(ApprovalStore(database), repository, workspace))
    assert reopened.freeze("run-a", snapshot, expected_revision=0).ref.revision == 1
