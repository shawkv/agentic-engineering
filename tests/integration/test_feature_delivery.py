import os
import sqlite3
import subprocess
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from shutil import copytree
from threading import Barrier

import pytest

from agentic_engineering.adapters.ci import LocalFixtureCI
from agentic_engineering.core.feature import (
    AcceptanceCase,
    CandidateCommit,
    CIObservation,
    FeatureSnapshot,
)
from agentic_engineering.core.models import GateDecision
from agentic_engineering.runtime.approval import ApprovalStore
from agentic_engineering.runtime.execution import RestrictedExecutor
from agentic_engineering.runtime.feature import FeatureWorkflow

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


def git(repo: Path, *args: str) -> bytes:
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "core.hooksPath=/dev/null", *args],
        check=True,
        capture_output=True,
        timeout=20,
    ).stdout


def initialize(tmp_path: Path) -> tuple[Path, str, bytes, bytes]:
    source = tmp_path / "repository"
    copytree(FIXTURES / "openspec/list-retry", source)
    original = (FIXTURES / "list_delivery/list_app.py").read_bytes()
    app = source / "list_app.py"
    app.write_bytes(original)
    extra = source / "unrelated.txt"
    extra.write_text("Original\n")
    git(source, "init", "--quiet", "--template=")
    git(source, "add", ".")
    git(
        source,
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "--quiet",
        "-m",
        "样例基线",
    )
    base = git(source, "rev-parse", "HEAD").decode().strip()
    app.write_bytes(original.replace(b'"retry": False', b'"retry": not items'))
    good = git(source, "diff", "HEAD", "--")
    extra.write_text("Unauthorized\n")
    outside = git(source, "diff", "HEAD", "--")
    app.write_bytes(original)
    extra.write_text("Original\n")
    return source, base, good, outside


def sample_snapshot(source: Path, base: str, runner: LocalFixtureCI) -> FeatureSnapshot:
    cases = (
        AcceptanceCase(
            case_id="retry-on-empty",
            test_id="test_retry_on_empty",
            kind="acceptance",
            text="Retry from the empty list",
        ),
        AcceptanceCase(
            case_id="populated-list-regression",
            test_id="test_populated_list_regression",
            kind="regression",
            text="Show a populated list",
        ),
    )
    files = tuple(
        (p.relative_to(source).as_posix(), sha256(p.read_bytes()).hexdigest())
        for p in sorted((source / "openspec").rglob("*.md"))
    )
    return FeatureSnapshot(
        change_id="add-list-retry",
        title="List retry",
        source_commit=base,
        source_files=files,
        base_commit=base,
        allowed_paths=("list_app.py",),
        test_plan_sha256=runner.test_plan_sha256,
        cases=cases,
    )


@pytest.mark.parametrize("mode", ["pass", "missing", "outside", "revised", "old-ci"])
def test_feature_delivery_acceptance_matrix(tmp_path: Path, mode: str) -> None:
    source, base, good, outside = initialize(tmp_path)
    runner = LocalFixtureCI(FIXTURES / "list_delivery/harness.py")
    snapshot = sample_snapshot(source, base, runner)
    workspace = tmp_path / "candidates"
    database = tmp_path / "workflow.sqlite"
    approvals = ApprovalStore(database)
    workflow = FeatureWorkflow(RestrictedExecutor(approvals, source, workspace))
    revision = workflow.freeze("run-a", snapshot, expected_revision=0)
    approvals.approve_revision(revision.ref, approved_by="reviewer")
    patch = outside if mode == "outside" else good
    grant = workflow.authorize_patch(revision.ref, patch, authorized_by="reviewer")
    candidate = workflow.build_candidate(grant.grant_id, patch)
    if mode == "outside":
        assert isinstance(candidate, GateDecision)
        assert candidate.status == "NO_GO" and "unrelated.txt" in candidate.decision_reason
        return

    assert isinstance(candidate, CandidateCommit)
    repository = workflow.candidate_repository(candidate)
    assert git(repository, "show", "-s", "--format=%T %P", candidate.commit).decode().split() == [
        candidate.tree,
        base,
    ]
    reopened = FeatureWorkflow(RestrictedExecutor(ApprovalStore(database), source, workspace))
    assert reopened.build_candidate(grant.grant_id, patch) == candidate
    assert git(source, "status", "--porcelain") == b""
    assert git(source, "rev-parse", "HEAD").decode().strip() == base

    if mode == "old-ci":
        old_candidate = candidate
        old_receipts = runner.run(repository, snapshot, candidate, phase="candidate")
        new_patch = patch.replace(b"not items", b"not bool(items)")
        grant = reopened.authorize_patch(revision.ref, new_patch, authorized_by="reviewer")
        candidate = reopened.build_candidate(grant.grant_id, new_patch)
        assert isinstance(candidate, CandidateCommit) and candidate.commit != old_candidate.commit
        assert (
            "no longer current"
            in reopened.review(revision.ref, old_candidate.grant_id).decision.decision_reason
        )
        repository = reopened.candidate_repository(candidate)
        for receipt in old_receipts:
            with pytest.raises(ValueError, match="CI commit mismatch") as rejected:
                reopened.record_receipt(grant.grant_id, receipt)
            assert candidate.commit in str(rejected.value) and old_candidate.commit in str(
                rejected.value
            )

    for receipt in runner.run(repository, snapshot, candidate, phase="base"):
        reopened.record_receipt(grant.grant_id, receipt)
    candidate_receipts = (
        () if mode == "old-ci" else runner.run(repository, snapshot, candidate, phase="candidate")
    )
    for receipt in candidate_receipts:
        if mode == "missing" and receipt.case_id == "populated-list-regression":
            continue
        reopened.record_receipt(grant.grant_id, receipt)
        reopened.record_receipt(grant.grant_id, receipt)
    if mode == "revised":
        newer = reopened.freeze(
            "run-a", snapshot.model_copy(update={"title": "Revised retry"}), expected_revision=1
        )
        assert newer.status == "pending"
    review = reopened.review(revision.ref, grant.grant_id)
    if mode == "pass":
        assert review.decision.status == "GO"
        assert review.approval is not None and review.approval.approved_by == "reviewer"
        assert review.candidate == candidate
        assert len(review.receipts) == 4
        assert any(r.case_id == "retry-on-empty" and r.expected_failure for r in review.receipts)
        assert {r.commit for r in review.receipts} == {base, candidate.commit}
        receipt = review.receipts[0]
        false_result = receipt.model_copy(update={"status": "failed"})
        with pytest.raises(ValueError, match="observed test or result"):
            reopened.record_receipt(grant.grant_id, false_result)
        report = (
            CIObservation.model_validate_json(receipt.report)
            .model_copy(update={"stderr": "other observation"})
            .model_dump_json()
        )
        changed = receipt.model_copy(
            update={
                "report": report,
                "report_sha256": sha256(report.encode()).hexdigest(),
            }
        )
        with pytest.raises(ValueError, match="Conflicting duplicate"):
            reopened.record_receipt(grant.grant_id, changed)
        impostor = snapshot.model_copy(
            update={
                "cases": tuple(
                    case.model_copy(update={"test_id": "test_retry_on_empty"})
                    if case.kind == "regression"
                    else case
                    for case in snapshot.cases
                )
            }
        )
        wrong_test = next(
            result
            for result in runner.run(repository, impostor, candidate, phase="candidate")
            if result.case_id == "populated-list-regression"
        )
        assert wrong_test.status == "passed"
        with pytest.raises(ValueError, match="snapshot digest"):
            reopened.record_receipt(grant.grant_id, wrong_test)
        with pytest.raises(ValueError, match="approved case binding"):
            reopened.record_receipt(
                grant.grant_id, wrong_test.model_copy(update={"snapshot_sha256": snapshot.digest()})
            )
        unchanged_blob = git(repository, "rev-parse", f"{base}:unrelated.txt").decode().strip()
        blob = repository / "objects" / unchanged_blob[:2] / unchanged_blob[2:]
        saved_blob = tmp_path / "saved-test-blob"
        blob.rename(saved_blob)
        try:
            incomplete = reopened.review(revision.ref, grant.grant_id)
            assert incomplete.decision.status == "NO_GO"
            assert "current-candidate" in incomplete.decision.missing_evidence
        finally:
            saved_blob.rename(blob)
        (repository.parent / "candidate.diff").write_bytes(b"Changed after CI")
        damaged = reopened.review(revision.ref, grant.grant_id)
        assert damaged.decision.status == "NO_GO"
        assert "current-candidate" in damaged.decision.missing_evidence
    else:
        assert review.decision.status == "NO_GO"
        expected = {
            "missing": "populated-list-regression",
            "revised": "Spec revision",
            "old-ci": "candidate/",
        }
        assert expected[mode] in review.decision.decision_reason


def test_real_openspec_scenarios_can_drive_the_pilot(tmp_path: Path) -> None:
    cli = os.environ.get("AGENTIC_OPENSPEC")
    if not cli:
        pytest.skip("Set AGENTIC_OPENSPEC to the pinned OpenSpec 2.2.0 binary")
    from agentic_engineering.adapters.openspec import CaseBinding, OpenSpecImporter

    source, base, patch, _ = initialize(tmp_path)
    runner = LocalFixtureCI(FIXTURES / "list_delivery/harness.py")
    bindings = (
        CaseBinding(
            case_id="retry-on-empty",
            capability="item-list",
            requirement="List display",
            scenario="Retry from the empty list",
            test_id="test_retry_on_empty",
            kind="acceptance",
        ),
        CaseBinding(
            case_id="populated-list-regression",
            capability="item-list",
            requirement="List display",
            scenario="Show a populated list",
            test_id="test_populated_list_regression",
            kind="regression",
        ),
    )
    imported = OpenSpecImporter(Path(cli)).load(source, base, "add-list-retry", bindings)
    approvals = ApprovalStore(tmp_path / "delivery.sqlite")
    workspace = tmp_path / "delivery"
    workflow = FeatureWorkflow(RestrictedExecutor(approvals, source, workspace))
    snapshot = imported.to_snapshot(
        base_commit=base,
        allowed_paths=("list_app.py",),
        test_plan_sha256=runner.test_plan_sha256,
    )
    assert all(case.selector is not None for case in snapshot.cases)
    spec = workflow.freeze("run-openspec", snapshot, expected_revision=0)
    approvals.approve_revision(spec.ref, approved_by="reviewer")
    grant = workflow.authorize_patch(spec.ref, patch, authorized_by="reviewer")
    candidate = workflow.build_candidate(grant.grant_id, patch)
    assert isinstance(candidate, CandidateCommit)
    repository = workflow.candidate_repository(candidate)
    for phase in ("base", "candidate"):
        for receipt in runner.run(repository, snapshot, candidate, phase=phase):
            workflow.record_receipt(grant.grant_id, receipt)
    assert workflow.review(spec.ref, grant.grant_id).decision.status == "GO"


def test_candidate_registration_recovers_after_interruption(tmp_path: Path) -> None:
    source, base, patch, _ = initialize(tmp_path)
    runner = LocalFixtureCI(FIXTURES / "list_delivery/harness.py")
    database = tmp_path / "delivery.sqlite"
    workspace = tmp_path / "delivery"
    approvals = ApprovalStore(database)
    executor = RestrictedExecutor(approvals, source, workspace)
    workflow = FeatureWorkflow(executor)
    snapshot = sample_snapshot(source, base, runner)
    spec = workflow.freeze("run-a", snapshot, expected_revision=0)
    approvals.approve_revision(spec.ref, approved_by="reviewer")
    grant = workflow.authorize_patch(spec.ref, patch, authorized_by="reviewer")
    with sqlite3.connect(database) as conn:
        conn.execute("""
            CREATE TRIGGER interrupted_registration BEFORE INSERT ON feature_candidates
            BEGIN SELECT RAISE(FAIL, 'candidate registration interrupted'); END
        """)
    with pytest.raises(sqlite3.IntegrityError, match="candidate registration interrupted"):
        workflow.build_candidate(grant.grant_id, patch)
    original = executor.candidate_commit(grant.grant_id)
    with sqlite3.connect(database) as conn:
        assert conn.execute("SELECT COUNT(*) FROM feature_candidates").fetchone()[0] == 0
        conn.execute("DROP TRIGGER interrupted_registration")
    reopened = FeatureWorkflow(RestrictedExecutor(ApprovalStore(database), source, workspace))
    new_patch = patch.replace(b"not items", b"not bool(items)")
    newer_grant = reopened.authorize_patch(spec.ref, new_patch, authorized_by="reviewer")
    newer_candidate = reopened.build_candidate(newer_grant.grant_id, new_patch)
    assert isinstance(newer_candidate, CandidateCommit)
    assert reopened.build_candidate(grant.grant_id, patch) == original
    with pytest.raises(ValueError, match="no longer current"):
        reopened.candidate_repository(original)
    assert reopened.candidate_repository(newer_candidate).is_dir()


def test_ci_retries_and_revision_race_preserve_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source, base, patch, _ = initialize(tmp_path)
    runner = LocalFixtureCI(FIXTURES / "list_delivery/harness.py")
    approvals = ApprovalStore(tmp_path / "delivery.sqlite")
    workspace = tmp_path / "delivery"
    workflow = FeatureWorkflow(RestrictedExecutor(approvals, source, workspace))
    snapshot = sample_snapshot(source, base, runner)
    spec = workflow.freeze("run-a", snapshot, expected_revision=0)
    approvals.approve_revision(spec.ref, approved_by="reviewer")
    grant = workflow.authorize_patch(spec.ref, patch, authorized_by="reviewer")
    candidate = workflow.build_candidate(grant.grant_id, patch)
    assert isinstance(candidate, CandidateCommit)
    repository = workflow.candidate_repository(candidate)
    for receipt in runner.run(repository, snapshot, candidate, phase="base"):
        workflow.record_receipt(grant.grant_id, receipt)

    with monkeypatch.context() as patcher:
        real_run = subprocess.run

        def run_with_timeout(args, **kwargs):
            if "-I" in args:
                raise subprocess.TimeoutExpired(args, kwargs["timeout"])
            return real_run(args, **kwargs)

        patcher.setattr(subprocess, "run", run_with_timeout)
        timed_out = runner.run(repository, snapshot, candidate, phase="candidate")
        delayed_timeout = runner.run(repository, snapshot, candidate, phase="candidate")
    for receipt in timed_out:
        assert receipt.status == "unverified" and "TimeoutExpired" in receipt.report
        workflow.record_receipt(grant.grant_id, receipt)
    assert workflow.review(spec.ref, grant.grant_id).decision.status == "NO_GO"

    for receipt in runner.run(repository, snapshot, candidate, phase="candidate"):
        workflow.record_receipt(grant.grant_id, receipt)
    ready = workflow.review(spec.ref, grant.grant_id)
    assert ready.decision.status == "GO" and len(ready.receipts) == 6
    for receipt in delayed_timeout:
        workflow.record_receipt(grant.grant_id, receipt)
    still_ready = workflow.review(spec.ref, grant.grant_id)
    assert still_ready.decision.status == "GO" and len(still_ready.receipts) == 8

    late_receipts = runner.run(repository, snapshot, candidate, phase="candidate")
    start = Barrier(2, timeout=10)

    def record_late_attempt() -> None:
        start.wait()
        for receipt in late_receipts:
            workflow.record_receipt(grant.grant_id, receipt)

    with ThreadPoolExecutor(max_workers=1) as pool:
        attempt = pool.submit(record_late_attempt)
        start.wait()
        updated = workflow.freeze(
            "run-a", snapshot.model_copy(update={"title": "New title"}), expected_revision=1
        )
        attempt.result(timeout=10)
    assert updated.status == "pending"
    blocked = workflow.review(spec.ref, grant.grant_id)
    assert blocked.decision.status == "NO_GO" and len(blocked.receipts) == 10
    assert "current-approval" in blocked.decision.missing_evidence
