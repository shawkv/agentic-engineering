import os
import subprocess
import sys
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal
from uuid import uuid4

from pydantic import TypeAdapter

from agentic_engineering.core.feature import (
    AcceptanceCase,
    CandidateCommit,
    CIObservation,
    CIReceipt,
    FeatureSnapshot,
)
from agentic_engineering.core.models import Identifier
from agentic_engineering.runtime.execution import _git

_RUNNER_ID = TypeAdapter[str](Identifier)


class LocalFixtureCI:
    """Run a trusted fixture harness separately from the approved candidate repository."""

    def __init__(self, harness: Path, *, runner_id: str = "local-fixture") -> None:
        self._harness = harness.read_bytes()
        self.runner_id = _RUNNER_ID.validate_python(runner_id)
        self.test_plan_sha256 = sha256(self._harness).hexdigest()

    @staticmethod
    def _run_case(
        harness: Path, worktree: Path, case: AcceptanceCase
    ) -> tuple[int | None, str, str]:
        try:
            result = subprocess.run(
                (sys.executable, "-I", "-B", str(harness), case.test_id, str(worktree)),
                cwd=worktree,
                env={"PATH": os.defpath, "HOME": str(harness.parent), "LC_ALL": "C"},
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=15,
            )
            return result.returncode, result.stdout, result.stderr
        except (OSError, subprocess.TimeoutExpired) as error:
            return None, "", type(error).__name__

    def run(
        self,
        repository: Path,
        snapshot: FeatureSnapshot,
        candidate: CandidateCommit,
        *,
        phase: Literal["base", "candidate"],
    ) -> tuple[CIReceipt, ...]:
        if phase not in ("base", "candidate"):
            raise ValueError("Unknown CI phase")
        if self.test_plan_sha256 != snapshot.test_plan_sha256:
            raise ValueError("The runner harness differs from the approved test plan")
        if (
            candidate.ref.spec_id != snapshot.change_id
            or candidate.base_commit != snapshot.base_commit
        ):
            raise ValueError("The candidate conflicts with the approved feature")
        commit = candidate.base_commit if phase == "base" else candidate.commit
        run_id = uuid4().hex
        snapshot_digest = snapshot.digest()
        started_at = datetime.now(UTC)
        receipts = []
        for case in snapshot.cases:
            observation = self._observe(repository, commit, case)
            status = observation.status()
            report = observation.model_dump_json()
            receipts.append(
                CIReceipt(
                    ref=candidate.ref,
                    commit=commit,
                    phase=phase,
                    case_id=case.case_id,
                    test_id=case.test_id,
                    runner_id=self.runner_id,
                    run_id=run_id,
                    started_at=started_at,
                    test_plan_sha256=self.test_plan_sha256,
                    snapshot_sha256=snapshot_digest,
                    status=status,
                    expected_failure=(
                        status == "failed" and phase == "base" and case.kind == "acceptance"
                    ),
                    report=report,
                    report_sha256=sha256(report.encode()).hexdigest(),
                )
            )
        return tuple(receipts)

    def _observe(self, repository: Path, commit: str, case: AcceptanceCase) -> CIObservation:
        with TemporaryDirectory(prefix="agentic-ci-") as folder:
            root = Path(folder).resolve()
            worktree = root / "checkout"
            harness = root / "harness.py"
            harness.write_bytes(self._harness)
            _git(
                root,
                "clone",
                "--quiet",
                "--no-checkout",
                "--local",
                "--no-hardlinks",
                "--dissociate",
                "--template=",
                "--",
                str(repository.resolve(strict=True)),
                str(worktree),
            )
            _git(worktree, "checkout", "--quiet", "--detach", commit)
            if _git(worktree, "rev-parse", "HEAD").decode().strip() != commit:
                raise ValueError("Runner checked out an unexpected commit")
            code, stdout, stderr = self._run_case(harness, worktree, case)
            return CIObservation(case=case.test_id, returncode=code, stdout=stdout, stderr=stderr)
