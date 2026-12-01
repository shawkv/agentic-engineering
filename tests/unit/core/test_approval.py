import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from threading import Barrier

import pytest

from agentic_engineering.core.models import Spec

PATCH_SHA256 = sha256(b"Add a retry button").hexdigest()
OTHER_PATCH_SHA256 = sha256(b"Change list ordering").hexdigest()


def list_spec() -> Spec:
    return Spec(
        spec_id="sp-list",
        title="List empty state",
        goal="Explain why the list has no items",
        constraints=("Keep the populated list unchanged",),
        acceptance_criteria=("Show the empty state when the list has no items",),
        source_refs=("ticket:list-empty-state",),
    )


def pending_revision_json_from_new_process(path: Path) -> str:
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
from pathlib import Path
from agentic_engineering.runtime.approval import ApprovalStore

store = ApprovalStore(Path(sys.argv[1]))
assert store.restore_pending('run-b', 'sp-list') is None
assert store.restore_pending('run-a', 'sp-other') is None
pending = store.restore_pending('run-a', 'sp-list')
assert pending is not None
print(pending.model_dump_json())
""",
            str(path),
        ],
        capture_output=True,
        check=True,
        text=True,
        timeout=10,
    )
    return result.stdout


def test_pending_revision_survives_restart(tmp_path: Path) -> None:
    from agentic_engineering.core.approval import SpecRevision
    from agentic_engineering.runtime.approval import ApprovalStore

    path = tmp_path / "approval.sqlite"
    store = ApprovalStore(path)
    submitted = store.submit_revision("run-a", list_spec(), expected_revision=0)
    assert submitted.ref.revision == 1
    assert submitted.status == "pending"
    assert (
        SpecRevision.model_validate_json(pending_revision_json_from_new_process(path)) == submitted
    )


def test_concurrent_submissions_from_the_same_version_have_one_winner(tmp_path: Path) -> None:
    from agentic_engineering.runtime.approval import ApprovalStore

    path = tmp_path / "approval.sqlite"
    first_store, second_store = ApprovalStore(path), ApprovalStore(path)
    first = first_store.submit_revision("run-a", list_spec(), expected_revision=0)
    barrier = Barrier(2, timeout=5)

    def submit(store: ApprovalStore, title: str) -> str | None:
        spec = list_spec().model_copy(update={"title": title})
        barrier.wait()
        try:
            return store.submit_revision("run-a", spec, expected_revision=1).spec.title
        except ValueError as error:
            assert "revision conflict" in str(error).lower()
            return None

    with ThreadPoolExecutor(max_workers=2) as executor:
        first_attempt = executor.submit(submit, first_store, "First draft")
        second_attempt = executor.submit(submit, second_store, "Second draft")
        results = [attempt.result(timeout=10) for attempt in (first_attempt, second_attempt)]

    assert results.count(None) == 1
    current = first_store.restore_pending("run-a", "sp-list")
    assert current is not None
    assert current.ref.revision == 2
    assert current.spec.title in results
    assert first_store.get_revision(first.ref) == first


@pytest.mark.parametrize("expected_revision", [-1, False, 0.0])
def test_submission_requires_a_nonnegative_integer_expected_revision(
    tmp_path: Path, expected_revision: int
) -> None:
    from agentic_engineering.runtime.approval import ApprovalStore

    store = ApprovalStore(tmp_path / "approval.sqlite")
    with pytest.raises(ValueError):
        store.submit_revision("run-a", list_spec(), expected_revision=expected_revision)
    assert store.restore_pending("run-a", "sp-list") is None


def test_revision_numbers_fit_in_sqlite(tmp_path: Path) -> None:
    from agentic_engineering.core.approval import SpecRevisionRef
    from agentic_engineering.runtime.approval import ApprovalStore

    store = ApprovalStore(tmp_path / "approval.sqlite")
    largest = SpecRevisionRef(run_id="run-a", spec_id="sp-list", revision=2**63 - 1)
    assert store.get_revision(largest) is None
    with pytest.raises(ValueError, match="revision"):
        SpecRevisionRef(run_id="run-a", spec_id="sp-list", revision=2**63)


def test_changed_spec_requires_fresh_approval(tmp_path: Path) -> None:
    from agentic_engineering.core.approval import SpecRevision
    from agentic_engineering.runtime.approval import ApprovalStore

    path = tmp_path / "approval.sqlite"
    store = ApprovalStore(path)
    original = store.submit_revision("run-a", list_spec(), expected_revision=0)
    original_approval = store.approve_revision(original.ref, approved_by="engineer:original")
    assert store.restore_pending("run-a", "sp-list") is None

    new_spec = original.spec.model_copy(
        update={"acceptance_criteria": (*original.spec.acceptance_criteria, "Offer a retry button")}
    )
    revised = store.submit_revision("run-a", new_spec, expected_revision=1)
    assert SpecRevision.model_validate_json(pending_revision_json_from_new_process(path)) == revised
    assert revised.approval is None

    reopened = ApprovalStore(path)
    with pytest.raises(ValueError, match="revision conflict"):
        reopened.approve_revision(original.ref, approved_by="engineer:late")
    old = reopened.get_revision(original.ref)
    assert old is not None and old.approval == original_approval
    assert old.status == "approved"

    new_approval = reopened.approve_revision(revised.ref, approved_by="engineer:revised")
    current = reopened.get_revision(revised.ref)
    assert current is not None and current.approval == new_approval
    assert current.status == "approved"
    assert reopened.restore_pending("run-a", "sp-list") is None


def test_retrying_approval_preserves_the_original_actor_and_time(tmp_path: Path) -> None:
    from datetime import timedelta

    from agentic_engineering.runtime.approval import ApprovalStore

    store = ApprovalStore(tmp_path / "approval.sqlite")
    revision = store.submit_revision("run-a", list_spec(), expected_revision=0)
    approval = store.approve_revision(revision.ref, approved_by="engineer:first")
    assert approval.approved_at.utcoffset() == timedelta(0)
    assert store.approve_revision(revision.ref, approved_by="engineer:retry") == approval


def test_submission_rejects_specs_already_marked_approved(tmp_path: Path) -> None:
    from agentic_engineering.runtime.approval import ApprovalStore

    store = ApprovalStore(tmp_path / "approval.sqlite")
    spec = list_spec().model_copy(update={"status": "approved"})
    with pytest.raises(ValueError, match="draft"):
        store.submit_revision("run-a", spec, expected_revision=0)
    assert store.restore_pending("run-a", "sp-list") is None


def test_gate_go_does_not_approve_a_spec_and_existing_history_survives(tmp_path: Path) -> None:
    from agentic_engineering.core.models import GateDecision
    from agentic_engineering.runtime.approval import ApprovalStore
    from agentic_engineering.runtime.ledger import GateLedger

    path = tmp_path / "existing-ledger.sqlite"
    decision = GateDecision(
        gate_id="review",
        status="GO",
        required_evidence=("ev-test",),
        missing_evidence=(),
        decision_reason="Recorded evidence",
        decided_by="policy:review",
    )
    GateLedger(path).append("run-a", decision)
    store = ApprovalStore(path)
    revision = store.submit_revision("run-a", list_spec(), expected_revision=0)
    assert store.restore_pending("run-a", "sp-list") == revision
    assert revision.approval is None
    assert GateLedger(path).history("run-a") == [decision]
    assert GateLedger(path).restore("run-a") == decision


def test_approval_rejects_a_reference_with_an_invalid_revision(tmp_path: Path) -> None:
    from agentic_engineering.runtime.approval import ApprovalStore

    store = ApprovalStore(tmp_path / "approval.sqlite")
    revision = store.submit_revision("run-a", list_spec(), expected_revision=0)
    invalid_ref = revision.ref.model_copy(update={"revision": True})
    with pytest.raises(ValueError, match="valid integer"):
        store.approve_revision(invalid_ref, approved_by="engineer:review")
    assert store.restore_pending("run-a", "sp-list") == revision


def test_revision_model_requires_an_approval_for_approved_status(tmp_path: Path) -> None:
    from agentic_engineering.core.approval import SpecRevision
    from agentic_engineering.runtime.approval import ApprovalStore

    store = ApprovalStore(tmp_path / "approval.sqlite")
    revision = store.submit_revision("run-a", list_spec(), expected_revision=0)
    with pytest.raises(ValueError, match="approval"):
        SpecRevision.model_validate({**revision.model_dump(), "status": "approved"})


def test_revision_model_requires_a_draft_snapshot(tmp_path: Path) -> None:
    from agentic_engineering.core.approval import SpecRevision
    from agentic_engineering.runtime.approval import ApprovalStore

    store = ApprovalStore(tmp_path / "approval.sqlite")
    revision = store.submit_revision("run-a", list_spec(), expected_revision=0)
    approved_spec = revision.spec.model_copy(update={"status": "approved"})
    with pytest.raises(ValueError, match="draft"):
        SpecRevision.model_validate({**revision.model_dump(), "spec": approved_spec})


def test_a_grant_requires_the_current_approved_revision(tmp_path: Path) -> None:
    from agentic_engineering.runtime.approval import ApprovalStore

    store = ApprovalStore(tmp_path / "approval.sqlite")
    revision = store.submit_revision("run-a", list_spec(), expected_revision=0)
    with pytest.raises(ValueError, match="approved"):
        store.issue_grant(revision.ref, patch_sha256=PATCH_SHA256, authorized_by="engineer:release")

    store.approve_revision(revision.ref, approved_by="engineer:review")
    store.submit_revision("run-a", list_spec(), expected_revision=1)
    with pytest.raises(ValueError, match="revision conflict"):
        store.issue_grant(revision.ref, patch_sha256=PATCH_SHA256, authorized_by="engineer:release")


def test_mismatched_grant_attempts_do_not_spend_the_grant(tmp_path: Path) -> None:
    from agentic_engineering.runtime.approval import ApprovalStore

    store = ApprovalStore(tmp_path / "approval.sqlite")
    revision = store.submit_revision("run-a", list_spec(), expected_revision=0)
    other_run = store.submit_revision("run-b", list_spec(), expected_revision=0)
    other_spec = store.submit_revision(
        "run-a", list_spec().model_copy(update={"spec_id": "sp-other"}), expected_revision=0
    )
    for submitted in (revision, other_run, other_spec):
        store.approve_revision(submitted.ref, approved_by="engineer:review")
    grant = store.issue_grant(
        revision.ref, patch_sha256=PATCH_SHA256, authorized_by="engineer:release"
    )

    for other in (other_run, other_spec):
        assert not store.consume_grant(grant.grant_id, ref=other.ref, patch_sha256=PATCH_SHA256)
    assert not store.consume_grant(
        grant.grant_id, ref=revision.ref, patch_sha256=OTHER_PATCH_SHA256
    )
    assert not store.consume_grant("missing", ref=revision.ref, patch_sha256=PATCH_SHA256)
    assert store.consume_grant(grant.grant_id, ref=revision.ref, patch_sha256=PATCH_SHA256)


def test_reissuing_a_grant_preserves_its_identity_and_consumption(tmp_path: Path) -> None:
    from agentic_engineering.runtime.approval import ApprovalStore

    path = tmp_path / "approval.sqlite"
    store = ApprovalStore(path)
    revision = store.submit_revision("run-a", list_spec(), expected_revision=0)
    store.approve_revision(revision.ref, approved_by="engineer:review")
    grant = store.issue_grant(
        revision.ref, patch_sha256=PATCH_SHA256, authorized_by="engineer:first"
    )
    repeated = store.issue_grant(
        revision.ref, patch_sha256=PATCH_SHA256, authorized_by="engineer:retry"
    )
    assert repeated == grant
    assert grant.consumed_at is None
    assert store.consume_grant(grant.grant_id, ref=revision.ref, patch_sha256=PATCH_SHA256)

    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
from pathlib import Path
from agentic_engineering.core.approval import SpecRevisionRef
from agentic_engineering.runtime.approval import ApprovalStore

path, grant_id, digest = sys.argv[1:]
store = ApprovalStore(Path(path))
ref = SpecRevisionRef(run_id='run-a', spec_id='sp-list', revision=1)
grant = store.issue_grant(ref, patch_sha256=digest, authorized_by='engineer:retry')
assert grant.grant_id == grant_id
assert grant.authorized_by == 'engineer:first'
assert grant.consumed_at is not None and grant.consumed_at >= grant.issued_at
assert not store.consume_grant(grant_id, ref=ref, patch_sha256=digest)
""",
            str(path),
            grant.grant_id,
            PATCH_SHA256,
        ],
        check=True,
        timeout=10,
    )


def test_new_revision_invalidates_unconsumed_grants_for_the_old_revision(tmp_path: Path) -> None:
    from agentic_engineering.runtime.approval import ApprovalStore

    store = ApprovalStore(tmp_path / "approval.sqlite")
    original = store.submit_revision("run-a", list_spec(), expected_revision=0)
    store.approve_revision(original.ref, approved_by="engineer:review")
    grant = store.issue_grant(
        original.ref, patch_sha256=PATCH_SHA256, authorized_by="engineer:release"
    )

    revised = store.submit_revision("run-a", list_spec(), expected_revision=1)
    assert not store.consume_grant(grant.grant_id, ref=original.ref, patch_sha256=PATCH_SHA256)
    store.approve_revision(revised.ref, approved_by="engineer:review")
    assert not store.consume_grant(grant.grant_id, ref=original.ref, patch_sha256=PATCH_SHA256)
    assert not store.consume_grant(grant.grant_id, ref=revised.ref, patch_sha256=PATCH_SHA256)
    revised_grant = store.issue_grant(
        revised.ref, patch_sha256=PATCH_SHA256, authorized_by="engineer:release"
    )
    assert revised_grant.grant_id != grant.grant_id
    assert store.consume_grant(revised_grant.grant_id, ref=revised.ref, patch_sha256=PATCH_SHA256)


def test_concurrent_consumers_cannot_spend_a_grant_twice(tmp_path: Path) -> None:
    from agentic_engineering.runtime.approval import ApprovalStore

    path = tmp_path / "approval.sqlite"
    first_store, second_store = ApprovalStore(path), ApprovalStore(path)
    revision = first_store.submit_revision("run-a", list_spec(), expected_revision=0)
    first_store.approve_revision(revision.ref, approved_by="engineer:review")
    grant = first_store.issue_grant(
        revision.ref, patch_sha256=PATCH_SHA256, authorized_by="engineer:release"
    )
    barrier = Barrier(2, timeout=5)

    def consume(store: ApprovalStore) -> bool:
        barrier.wait()
        return store.consume_grant(grant.grant_id, ref=revision.ref, patch_sha256=PATCH_SHA256)

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = [executor.submit(consume, store) for store in (first_store, second_store)]
        assert sorted(result.result(timeout=10) for result in results) == [False, True]


def test_database_failure_leaves_the_grant_unconsumed(tmp_path: Path) -> None:
    from agentic_engineering.runtime.approval import ApprovalStore

    path = tmp_path / "approval.sqlite"
    store = ApprovalStore(path)
    revision = store.submit_revision("run-a", list_spec(), expected_revision=0)
    store.approve_revision(revision.ref, approved_by="engineer:review")
    grant = store.issue_grant(
        revision.ref, patch_sha256=PATCH_SHA256, authorized_by="engineer:release"
    )
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("""CREATE TRIGGER fail_consume AFTER UPDATE OF consumed_at ON patch_grants
            BEGIN SELECT RAISE(FAIL, 'test write failed'); END""")

    with pytest.raises(sqlite3.DatabaseError, match="test write failed"):
        store.consume_grant(grant.grant_id, ref=revision.ref, patch_sha256=PATCH_SHA256)
    assert (
        store.issue_grant(revision.ref, patch_sha256=PATCH_SHA256, authorized_by="engineer:release")
        == grant
    )
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("DROP TRIGGER fail_consume")
    assert store.consume_grant(grant.grant_id, ref=revision.ref, patch_sha256=PATCH_SHA256)
    assert not store.consume_grant(grant.grant_id, ref=revision.ref, patch_sha256=PATCH_SHA256)
