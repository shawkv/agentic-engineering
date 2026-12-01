import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from threading import Barrier

import pytest

from agentic_engineering.core.approval import PatchGrant
from agentic_engineering.core.models import Spec
from agentic_engineering.runtime.approval import ApprovalStore


def git(path: Path, *args: str) -> bytes:
    return subprocess.run(
        ["git", "-C", str(path), "-c", "core.hooksPath=/dev/null", *args],
        capture_output=True,
        check=True,
        timeout=10,
    ).stdout


@dataclass(frozen=True)
class Fixture:
    approvals: ApprovalStore
    repository: Path
    workspace: Path
    base: str
    patch: bytes
    grant: PatchGrant


@pytest.fixture
def example(tmp_path: Path) -> Fixture:
    repository = tmp_path / "source"
    repository.mkdir()
    git(repository, "init", "--quiet", "--template=")
    source = repository / "list.py"
    source.write_text("retry_enabled = False\n")
    (repository / "config.ini").write_text("enabled = true\n")
    git(repository, "add", "--", "list.py", "config.ini")
    git(
        repository,
        "-c",
        "user.name=Test Actor",
        "-c",
        "user.email=fixture@example.invalid",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "--quiet",
        "-m",
        "Fixture base",
    )
    base = git(repository, "rev-parse", "HEAD").decode().strip()
    source.write_text("retry_enabled = True\n")
    patch = git(repository, "diff", "--binary", "--no-ext-diff", "--no-textconv", "HEAD", "--")
    source.write_text("retry_enabled = False\n")

    approvals = ApprovalStore(tmp_path / "runtime.sqlite")
    spec = Spec(
        spec_id="sp-list",
        title="List retry",
        goal="Retry failed loads",
        acceptance_criteria=("Offer a retry button on errors",),
    )
    revision = approvals.submit_revision("run-a", spec, expected_revision=0)
    approvals.approve_revision(revision.ref, approved_by="engineer:review")
    grant = approvals.issue_grant(
        revision.ref, patch_sha256=sha256(patch).hexdigest(), authorized_by="engineer:release"
    )
    return Fixture(approvals, repository, tmp_path / "candidates", base, patch, grant)


def test_unbound_or_mismatched_patch_cannot_write(example: Fixture) -> None:
    from agentic_engineering.runtime.execution import RestrictedExecutor

    executor = RestrictedExecutor(example.approvals, example.repository, example.workspace)
    with pytest.raises(ValueError, match="scope"):
        executor.execute(example.grant.grant_id, example.patch)
    executor.bind_grant(
        example.grant.grant_id, base_commit=example.base, allowed_paths=("list.py",)
    )
    with pytest.raises(ValueError, match="digest"):
        executor.execute(example.grant.grant_id, example.patch + b"different")
    assert not example.workspace.exists()
    assert executor.history(example.grant.grant_id) == ()
    assert (
        example.approvals.issue_grant(
            example.grant.ref,
            patch_sha256=example.grant.patch_sha256,
            authorized_by="engineer:retry",
        )
        == example.grant
    )
    assert git(example.repository, "status", "--porcelain") == b""


def test_mutable_patch_buffers_are_rejected_before_consumption(example: Fixture) -> None:
    from agentic_engineering.runtime.execution import RestrictedExecutor

    executor = RestrictedExecutor(example.approvals, example.repository, example.workspace)
    executor.bind_grant(
        example.grant.grant_id, base_commit=example.base, allowed_paths=("list.py",)
    )
    with pytest.raises(TypeError, match="bytes"):
        executor.execute(example.grant.grant_id, bytearray(example.patch))
    assert executor.history(example.grant.grant_id) == ()
    assert not example.workspace.exists()


def test_exact_grant_publishes_a_candidate_and_records_actual_diff(example: Fixture) -> None:
    from agentic_engineering.runtime.execution import RestrictedExecutor

    executor = RestrictedExecutor(example.approvals, example.repository, example.workspace)
    executor.bind_grant(
        example.grant.grant_id, base_commit=example.base, allowed_paths=("list.py",)
    )
    result = executor.execute(example.grant.grant_id, example.patch)
    assert result.state == "applied"
    assert result.grant.consumed_at is not None
    assert result.evidence is not None
    assert result.evidence.changed_paths == ("list.py",)
    bundle = example.workspace / example.grant.grant_id
    assert (bundle / "candidate.diff").read_bytes() == example.patch
    assert git(bundle / "repository.git", "show", f"{result.evidence.tree}:list.py") == (
        b"retry_enabled = True\n"
    )
    assert git(example.repository, "status", "--porcelain") == b""
    assert git(example.repository, "rev-parse", "HEAD").decode().strip() == example.base
    assert executor.execute(example.grant.grant_id, example.patch) == result
    assert [entry.state for entry in executor.history(example.grant.grant_id)] == [
        "reserved",
        "prepared",
        "applied",
    ]


def test_candidate_does_not_keep_borrowed_git_objects(example: Fixture, tmp_path: Path) -> None:
    from agentic_engineering.runtime.execution import RestrictedExecutor

    borrower = tmp_path / "borrower"
    git(tmp_path, "clone", "--quiet", "--shared", "--", str(example.repository), str(borrower))
    assert (borrower / ".git" / "objects" / "info" / "alternates").is_file()
    executor = RestrictedExecutor(example.approvals, borrower, example.workspace)
    executor.bind_grant(
        example.grant.grant_id, base_commit=example.base, allowed_paths=("list.py",)
    )
    result = executor.execute(example.grant.grant_id, example.patch)
    assert result.state == "applied"
    repository = example.workspace / example.grant.grant_id / "repository.git"
    assert not (repository / "objects" / "info" / "alternates").exists()
    example.repository.rename(tmp_path / "retired-source")
    assert git(repository, "show", f"{example.base}:list.py") == b"retry_enabled = False\n"


def test_scope_cannot_be_widened_after_binding(example: Fixture) -> None:
    from agentic_engineering.runtime.execution import RestrictedExecutor

    executor = RestrictedExecutor(example.approvals, example.repository, example.workspace)
    executor.bind_grant(
        example.grant.grant_id, base_commit=example.base, allowed_paths=("config.ini",)
    )
    with pytest.raises(ValueError, match="scope"):
        executor.bind_grant(
            example.grant.grant_id, base_commit=example.base, allowed_paths=("list.py",)
        )
    result = executor.execute(example.grant.grant_id, example.patch)
    assert result.state == "blocked"
    assert result.evidence is not None and result.evidence.changed_paths == ("list.py",)
    assert not (example.workspace / example.grant.grant_id).exists()
    assert git(example.repository, "status", "--porcelain") == b""


def test_changed_base_is_rejected_before_consumption(example: Fixture) -> None:
    from agentic_engineering.runtime.execution import RestrictedExecutor

    executor = RestrictedExecutor(example.approvals, example.repository, example.workspace)
    executor.bind_grant(
        example.grant.grant_id, base_commit=example.base, allowed_paths=("list.py",)
    )
    git(
        example.repository,
        "-c",
        "user.name=Test Actor",
        "-c",
        "user.email=fixture@example.invalid",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "--quiet",
        "--allow-empty",
        "-m",
        "Advance base",
    )
    with pytest.raises(ValueError, match="base"):
        executor.execute(example.grant.grant_id, example.patch)
    assert executor.history(example.grant.grant_id) == ()
    assert not example.workspace.exists()
    assert example.approvals.consume_grant(
        example.grant.grant_id, ref=example.grant.ref, patch_sha256=example.grant.patch_sha256
    )


def test_redirected_workspace_is_rejected_before_consumption(example: Fixture) -> None:
    from agentic_engineering.runtime.execution import RestrictedExecutor

    executor = RestrictedExecutor(example.approvals, example.repository, example.workspace)
    executor.bind_grant(
        example.grant.grant_id, base_commit=example.base, allowed_paths=("list.py",)
    )
    example.workspace.symlink_to(example.repository, target_is_directory=True)
    with pytest.raises(ValueError, match="workspace"):
        executor.execute(example.grant.grant_id, example.patch)
    assert executor.history(example.grant.grant_id) == ()
    assert git(example.repository, "status", "--porcelain") == b""
    assert example.approvals.consume_grant(
        example.grant.grant_id, ref=example.grant.ref, patch_sha256=example.grant.patch_sha256
    )


@pytest.mark.parametrize("metadata_name", ["source-metadata.git", "source-metadata.git "])
def test_candidate_workspace_cannot_overlap_external_source_metadata(
    example: Fixture, tmp_path: Path, metadata_name: str
) -> None:
    from agentic_engineering.runtime.execution import RestrictedExecutor

    repository = tmp_path / "separate"
    metadata = tmp_path / metadata_name
    git(
        tmp_path,
        "clone",
        "--quiet",
        "--separate-git-dir",
        str(metadata),
        "--",
        str(example.repository),
        str(repository),
    )
    workspace = metadata / "candidates"
    executor = RestrictedExecutor(example.approvals, repository, workspace)
    with pytest.raises(ValueError, match="metadata"):
        executor.bind_grant(
            example.grant.grant_id, base_commit=example.base, allowed_paths=("list.py",)
        )
    assert not workspace.exists()


def test_failed_reservation_leaves_the_grant_available(example: Fixture) -> None:
    from agentic_engineering.runtime.execution import RestrictedExecutor

    executor = RestrictedExecutor(example.approvals, example.repository, example.workspace)
    executor.bind_grant(
        example.grant.grant_id, base_commit=example.base, allowed_paths=("list.py",)
    )
    with closing(sqlite3.connect(example.approvals.path)) as conn, conn:
        conn.execute("""CREATE TRIGGER fail_reservation AFTER INSERT ON execution_events
            BEGIN SELECT RAISE(FAIL, 'test reservation failed'); END""")

    with pytest.raises(sqlite3.DatabaseError, match="test reservation failed"):
        executor.execute(example.grant.grant_id, example.patch)
    assert executor.history(example.grant.grant_id) == ()
    assert not (example.workspace / example.grant.grant_id).exists()
    assert (
        example.approvals.issue_grant(
            example.grant.ref,
            patch_sha256=example.grant.patch_sha256,
            authorized_by="engineer:retry",
        )
        == example.grant
    )

    with closing(sqlite3.connect(example.approvals.path)) as conn, conn:
        conn.execute("DROP TRIGGER fail_reservation")
    assert executor.execute(example.grant.grant_id, example.patch).state == "applied"


def test_base_changes_during_candidate_preflight_without_consuming_grant(
    example: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agentic_engineering.runtime import execution

    executor = execution.RestrictedExecutor(
        example.approvals, example.repository, example.workspace
    )
    executor.bind_grant(
        example.grant.grant_id, base_commit=example.base, allowed_paths=("list.py",)
    )
    run_git = execution._git

    def advance_after_clone(path, *args, **kwargs):
        result = run_git(path, *args, **kwargs)
        if args[0] == "clone":
            git(
                example.repository,
                "-c",
                "user.name=Test Actor",
                "-c",
                "user.email=fixture@example.invalid",
                "-c",
                "commit.gpgsign=false",
                "commit",
                "--quiet",
                "--allow-empty",
                "-m",
                "Advance base",
            )
        return result

    monkeypatch.setattr(execution, "_git", advance_after_clone)
    with pytest.raises(ValueError, match="base"):
        executor.execute(example.grant.grant_id, example.patch)
    assert executor.history(example.grant.grant_id) == ()
    assert not (example.workspace / example.grant.grant_id).exists()
    assert (
        example.approvals.issue_grant(
            example.grant.ref,
            patch_sha256=example.grant.patch_sha256,
            authorized_by="engineer:retry",
        )
        == example.grant
    )


def interrupt_execution(example: Fixture, implementation: str) -> None:
    from agentic_engineering.runtime.execution import RestrictedExecutor

    executor = RestrictedExecutor(example.approvals, example.repository, example.workspace)
    executor.bind_grant(
        example.grant.grant_id, base_commit=example.base, allowed_paths=("list.py",)
    )
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import os
import sys
from pathlib import Path
from agentic_engineering.runtime.approval import ApprovalStore
from agentic_engineering.runtime.execution import RestrictedExecutor
"""
            + implementation
            + """
database, repo, work, grant = sys.argv[1:]
Interrupt(ApprovalStore(Path(database)), Path(repo), Path(work)).execute(grant, sys.stdin.buffer.read())
""",
            str(example.approvals.path),
            str(example.repository),
            str(example.workspace),
            example.grant.grant_id,
        ],
        check=False,
        input=example.patch,
        capture_output=True,
        timeout=15,
    )
    assert result.returncode == 73, result.stderr.decode()


_INTERRUPT_AFTER_RESERVATION = """
class Interrupt(RestrictedExecutor):
    def _stage(self, *args):
        os._exit(73)
"""


def test_resume_after_the_process_exits_with_a_reserved_grant(example: Fixture) -> None:
    from agentic_engineering.runtime.execution import RestrictedExecutor

    interrupt_execution(example, _INTERRUPT_AFTER_RESERVATION)
    executor = RestrictedExecutor(example.approvals, example.repository, example.workspace)
    (reserved,) = executor.history(example.grant.grant_id)
    assert reserved.state == "reserved"
    result = executor.execute(example.grant.grant_id, example.patch)
    assert result.state == "applied"
    assert result.grant.consumed_at == reserved.grant.consumed_at


def test_resume_records_a_block_when_the_source_advanced_after_reservation(
    example: Fixture,
) -> None:
    from agentic_engineering.runtime.execution import RestrictedExecutor

    interrupt_execution(example, _INTERRUPT_AFTER_RESERVATION)
    git(
        example.repository,
        "-c",
        "user.name=Test Actor",
        "-c",
        "user.email=fixture@example.invalid",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "--quiet",
        "--allow-empty",
        "-m",
        "Advance base",
    )
    executor = RestrictedExecutor(example.approvals, example.repository, example.workspace)
    result = executor.execute(example.grant.grant_id, example.patch)
    assert result.state == "blocked"
    assert "base" in executor.decision(example.grant.grant_id).decision_reason
    assert executor.execute(example.grant.grant_id, example.patch) == result
    assert not (example.workspace / example.grant.grant_id).exists()


_INTERRUPT_AFTER_PUBLISH = """
class Interrupt(RestrictedExecutor):
    def _transition(self, conn, event, state, **changes):
        if state == 'applied':
            os._exit(73)
        return super()._transition(conn, event, state, **changes)
"""


def test_resume_recovers_a_published_candidate_without_staging_again(
    example: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agentic_engineering.runtime.execution import RestrictedExecutor

    interrupt_execution(example, _INTERRUPT_AFTER_PUBLISH)
    executor = RestrictedExecutor(example.approvals, example.repository, example.workspace)
    _, prepared = executor.history(example.grant.grant_id)
    assert prepared.state == "prepared"

    def do_not_stage(*args: object) -> None:
        raise AssertionError(
            "A published candidate must be verified without applying the patch again"
        )

    monkeypatch.setattr(executor, "_stage", do_not_stage)
    result = executor.execute(example.grant.grant_id, example.patch)
    assert result.state == "applied"
    assert result.evidence == prepared.evidence
    assert [event.state for event in executor.history(example.grant.grant_id)] == [
        "reserved",
        "prepared",
        "applied",
    ]


def test_resume_pauses_when_the_published_candidate_diff_was_changed(example: Fixture) -> None:
    from agentic_engineering.runtime.execution import RestrictedExecutor

    interrupt_execution(example, _INTERRUPT_AFTER_PUBLISH)
    path = example.workspace / example.grant.grant_id / "candidate.diff"
    path.write_bytes(b"unexpected artifact")
    executor = RestrictedExecutor(example.approvals, example.repository, example.workspace)
    result = executor.execute(example.grant.grant_id, example.patch)
    assert result.state == "needs_review"
    assert path.read_bytes() == b"unexpected artifact"


def test_resume_rejects_candidate_repository_indirection(example: Fixture, tmp_path: Path) -> None:
    from agentic_engineering.runtime.execution import RestrictedExecutor

    interrupt_execution(example, _INTERRUPT_AFTER_PUBLISH)
    location = example.workspace / example.grant.grant_id / "repository.git"
    external = location.rename(tmp_path / "moved.git")
    location.mkdir()
    (location / ".git").write_text(f"gitdir: {external}\n")
    executor = RestrictedExecutor(example.approvals, example.repository, example.workspace)
    assert executor.execute(example.grant.grant_id, example.patch).state == "needs_review"


@pytest.mark.parametrize("indirection", ["common-dir", "alternates"])
def test_resume_rejects_bare_candidates_relying_on_external_git_metadata(
    example: Fixture, tmp_path: Path, indirection: str
) -> None:
    from agentic_engineering.runtime.execution import RestrictedExecutor

    interrupt_execution(example, _INTERRUPT_AFTER_PUBLISH)
    location = example.workspace / example.grant.grant_id / "repository.git"
    if indirection == "common-dir":
        external = location.rename(tmp_path / "moved.git")
        location.mkdir()
        (location / "HEAD").write_bytes((external / "HEAD").read_bytes())
        (location / "commondir").write_text(f"{external}\n")
    else:
        (location / "objects/info/alternates").write_text(
            f"{example.repository / '.git/objects'}\n"
        )
    assert git(location, "rev-parse", "--is-bare-repository").strip() == b"true"
    executor = RestrictedExecutor(example.approvals, example.repository, example.workspace)
    assert executor.execute(example.grant.grant_id, example.patch).state == "needs_review"


def test_concurrent_execution_returns_one_candidate_history(example: Fixture) -> None:
    from agentic_engineering.runtime.execution import RestrictedExecutor

    executor = RestrictedExecutor(example.approvals, example.repository, example.workspace)
    executor.bind_grant(
        example.grant.grant_id, base_commit=example.base, allowed_paths=("list.py",)
    )
    barrier = Barrier(2, timeout=5)

    def execute() -> object:
        barrier.wait()
        return executor.execute(example.grant.grant_id, example.patch)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(execute) for _ in range(2)]
        first, second = (future.result(timeout=15) for future in futures)
    assert first == second
    assert [event.state for event in executor.history(example.grant.grant_id)] == [
        "reserved",
        "prepared",
        "applied",
    ]


def test_spec_revised_during_preparation_blocks_publication(
    example: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agentic_engineering.runtime.execution import RestrictedExecutor

    executor = RestrictedExecutor(example.approvals, example.repository, example.workspace)
    executor.bind_grant(
        example.grant.grant_id, base_commit=example.base, allowed_paths=("list.py",)
    )
    stage = executor._stage

    def stage_with_revision(*args):
        result = stage(*args)
        current = example.approvals.get_revision(example.grant.ref)
        assert current is not None
        revised = current.spec.model_copy(update={"title": "Revised retry"})
        example.approvals.submit_revision("run-a", revised, expected_revision=1)
        return result

    monkeypatch.setattr(executor, "_stage", stage_with_revision)
    result = executor.execute(example.grant.grant_id, example.patch)
    assert result.state == "blocked" and not result.revision_current
    assert not (example.workspace / example.grant.grant_id).exists()


@pytest.mark.parametrize(("allowed", "expected"), [("list.py", "GO"), ("config.ini", "NO_GO")])
def test_replay_recomputes_the_online_decision_without_git_or_sqlite(
    example: Fixture, monkeypatch: pytest.MonkeyPatch, allowed: str, expected: str
) -> None:
    from agentic_engineering.core.execution import ExecutionEvent, replay_execution
    from agentic_engineering.runtime.execution import RestrictedExecutor

    executor = RestrictedExecutor(example.approvals, example.repository, example.workspace)
    executor.bind_grant(example.grant.grant_id, base_commit=example.base, allowed_paths=(allowed,))
    executor.execute(example.grant.grant_id, example.patch)
    online = executor.decision(example.grant.grant_id)
    history = tuple(
        ExecutionEvent.model_validate_json(event.model_dump_json())
        for event in executor.history(example.grant.grant_id)
    )
    assert online.status == expected
    if expected == "NO_GO":
        assert "list.py" in online.decision_reason

    def unexpected_io(*args: object, **kwargs: object) -> None:
        raise AssertionError("Offline replay cannot access Git or SQLite")

    db_before = example.approvals.path.read_bytes()
    candidate_dir = example.workspace / example.grant.grant_id
    diff_before = (
        (candidate_dir / "candidate.diff").read_bytes() if candidate_dir.exists() else None
    )
    monkeypatch.setattr(subprocess, "run", unexpected_io)
    monkeypatch.setattr(sqlite3, "connect", unexpected_io)
    assert replay_execution(history) == online
    assert replay_execution(history) == online
    assert example.approvals.path.read_bytes() == db_before
    if diff_before is not None:
        assert (candidate_dir / "candidate.diff").read_bytes() == diff_before


def test_replay_rejects_an_applied_result_without_matching_prepared_evidence(
    example: Fixture,
) -> None:
    from agentic_engineering.core.execution import replay_execution
    from agentic_engineering.runtime.execution import RestrictedExecutor

    executor = RestrictedExecutor(example.approvals, example.repository, example.workspace)
    executor.bind_grant(
        example.grant.grant_id, base_commit=example.base, allowed_paths=("list.py",)
    )
    executor.execute(example.grant.grant_id, example.patch)
    reserved, prepared, applied = executor.history(example.grant.grant_id)
    with pytest.raises(ValueError, match="transition"):
        replay_execution((reserved, applied))
    assert applied.evidence is not None
    changed = applied.evidence.model_copy(update={"diff_sha256": "a" * 64})
    with pytest.raises(ValueError, match="evidence"):
        replay_execution((reserved, prepared, applied.model_copy(update={"evidence": changed})))
