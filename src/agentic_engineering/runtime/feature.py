import sqlite3
from hashlib import sha256
from pathlib import Path

from pydantic import TypeAdapter

from agentic_engineering.core.approval import PatchGrant, SpecRevision, SpecRevisionRef
from agentic_engineering.core.feature import (
    CandidateCommit,
    CIReceipt,
    FeatureSnapshot,
    ReviewPacket,
)
from agentic_engineering.core.models import GateDecision, Identifier, Spec
from agentic_engineering.runtime.approval import _EXPECTED_REVISION
from agentic_engineering.runtime.execution import RestrictedExecutor

_ID = TypeAdapter[str](Identifier)


class FeatureWorkflow:
    """Trusted feature control plane. Expose only patch submission to a coding agent."""

    def __init__(self, executor: RestrictedExecutor, *, runner_id: str = "local-fixture") -> None:
        self.executor = executor
        self.approvals = executor.approvals
        self.runner_id = _ID.validate_python(runner_id)
        with self.approvals._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("""CREATE TABLE IF NOT EXISTS feature_snapshots (
                run_id TEXT NOT NULL, spec_id TEXT NOT NULL, revision INTEGER NOT NULL,
                digest TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(run_id, spec_id, revision),
                FOREIGN KEY(run_id, spec_id, revision) REFERENCES spec_revisions(run_id, spec_id, revision)
            )""")
            conn.execute("""CREATE TABLE IF NOT EXISTS feature_candidates (
                grant_id TEXT PRIMARY KEY NOT NULL REFERENCES patch_grants(grant_id),
                run_id TEXT NOT NULL, spec_id TEXT NOT NULL, revision INTEGER NOT NULL, payload TEXT NOT NULL,
                FOREIGN KEY(run_id, spec_id, revision) REFERENCES feature_snapshots(run_id, spec_id, revision)
            )""")
            conn.execute("""CREATE INDEX IF NOT EXISTS latest_feature_candidate
                ON feature_candidates(run_id, spec_id, revision)""")
            conn.execute("""CREATE TABLE IF NOT EXISTS feature_receipts (
                sequence INTEGER PRIMARY KEY,
                grant_id TEXT NOT NULL REFERENCES feature_candidates(grant_id),
                phase TEXT NOT NULL, case_id TEXT NOT NULL, run_id TEXT NOT NULL,
                payload TEXT NOT NULL, UNIQUE(grant_id, phase, case_id, run_id)
            )""")
            conn.execute("""CREATE TABLE IF NOT EXISTS feature_reviews (
                digest TEXT PRIMARY KEY, payload TEXT NOT NULL
            )""")

    @staticmethod
    def _snapshot(conn: sqlite3.Connection, ref: SpecRevisionRef) -> FeatureSnapshot:
        row = conn.execute(
            """SELECT s.digest, s.payload, r.spec_json FROM feature_snapshots AS s
            JOIN spec_revisions AS r USING (run_id, spec_id, revision)
            WHERE run_id=? AND spec_id=? AND revision=?""",
            (ref.run_id, ref.spec_id, ref.revision),
        ).fetchone()
        if row is None:
            raise ValueError("No frozen feature snapshot for the requested revision")
        snapshot = FeatureSnapshot.model_validate_json(row["payload"])
        if (
            snapshot.digest() != row["digest"]
            or snapshot.change_id != ref.spec_id
            or snapshot.to_spec() != Spec.model_validate_json(row["spec_json"])
        ):
            raise ValueError("Stored feature snapshot has changed")
        return snapshot

    def freeze(
        self, run_id: str, snapshot: FeatureSnapshot, *, expected_revision: int
    ) -> SpecRevision:
        run_id = _ID.validate_python(run_id)
        expected_revision = _EXPECTED_REVISION.validate_python(expected_revision)
        snapshot = FeatureSnapshot.model_validate_json(snapshot.model_dump_json())
        spec = snapshot.to_spec()
        digest = snapshot.digest()
        with self.approvals._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            latest = self.approvals._latest_revision(conn, run_id, spec.spec_id)
            row = conn.execute(
                "SELECT digest FROM feature_snapshots WHERE run_id=? AND spec_id=? AND revision=?",
                (run_id, spec.spec_id, latest),
            ).fetchone()
            if row is not None and row["digest"] == digest:
                ref = SpecRevisionRef(run_id=run_id, spec_id=spec.spec_id, revision=latest)
                self._snapshot(conn, ref)
            else:
                ref = self.approvals._submit_in_transaction(conn, run_id, spec, expected_revision)
                conn.execute(
                    "INSERT INTO feature_snapshots VALUES (?, ?, ?, ?, ?)",
                    (run_id, ref.spec_id, ref.revision, digest, snapshot.model_dump_json()),
                )
        revision = self.approvals.get_revision(ref)
        if revision is None or revision.spec != spec:
            raise ValueError("Revision no longer matches its feature snapshot")
        return revision

    def authorize_patch(
        self, ref: SpecRevisionRef, patch: bytes, *, authorized_by: str
    ) -> PatchGrant:
        if not isinstance(patch, bytes):
            raise TypeError("The patch must be immutable bytes")
        with self.approvals._connect() as conn:
            snapshot = self._snapshot(conn, ref)
        grant = self.approvals.issue_grant(
            ref, patch_sha256=sha256(patch).hexdigest(), authorized_by=authorized_by
        )
        self.executor.bind_grant(
            grant.grant_id, base_commit=snapshot.base_commit, allowed_paths=snapshot.allowed_paths
        )
        return grant

    def build_candidate(self, grant_id: str, patch: bytes) -> CandidateCommit | GateDecision:
        grant_id = _ID.validate_python(grant_id)
        with self.approvals._connect() as conn:
            grant = self.approvals._get_grant(conn, grant_id)
            scope = self.executor._scope(conn, grant_id)
            if grant is None or scope is None:
                raise ValueError("The feature grant has no approved scope")
            snapshot = self._snapshot(conn, grant.ref)
            if (scope.base_commit, scope.allowed_paths) != (
                snapshot.base_commit,
                snapshot.allowed_paths,
            ):
                raise ValueError("The grant does not match its frozen feature scope")
        self.executor.execute(grant_id, patch)
        decision = self.executor.decision(grant_id)
        if decision.status == "NO_GO":
            return decision
        candidate = self.executor.candidate_commit(grant_id)
        with self.approvals._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self.approvals._require_current(conn, candidate.ref)
            existing = self._candidate(conn, grant_id)
            if existing is not None:
                if existing != candidate:
                    raise ValueError("The recovered candidate differs from its registration")
                return existing
            conn.execute(
                "INSERT INTO feature_candidates(grant_id,run_id,spec_id,revision,payload) VALUES(?,?,?,?,?)",
                (
                    grant_id,
                    candidate.ref.run_id,
                    candidate.ref.spec_id,
                    candidate.ref.revision,
                    candidate.model_dump_json(),
                ),
            )
        return candidate

    @staticmethod
    def _candidate(conn: sqlite3.Connection, grant_id: str) -> CandidateCommit | None:
        row = conn.execute(
            "SELECT payload FROM feature_candidates WHERE grant_id=?", (grant_id,)
        ).fetchone()
        return CandidateCommit.model_validate_json(row["payload"]) if row is not None else None

    def candidate_repository(self, candidate: CandidateCommit) -> Path:
        """Return the verified isolated repository for trusted CI handoff."""
        with self.approvals._connect() as conn:
            conn.execute("BEGIN")
            if self._candidate(conn, candidate.grant_id) != candidate:
                raise ValueError("Candidate is not registered")
            self.approvals._require_current(conn, candidate.ref)
            if self._latest_candidate(conn, candidate.ref) != candidate.grant_id:
                raise ValueError("The candidate is no longer current")
            repository = self.executor._verified_delivery_repository(conn, candidate)
            if repository is None:
                raise ValueError("The published candidate or approved base could not be verified")
            return repository

    @staticmethod
    def _latest_candidate(conn: sqlite3.Connection, ref: SpecRevisionRef) -> str | None:
        row = conn.execute(
            """SELECT candidate.grant_id FROM feature_candidates AS candidate
            JOIN patch_grants AS grant ON grant.grant_id = candidate.grant_id
            WHERE candidate.run_id=? AND candidate.spec_id=? AND candidate.revision=?
            ORDER BY grant.rowid DESC LIMIT 1""",
            (ref.run_id, ref.spec_id, ref.revision),
        ).fetchone()
        return str(row["grant_id"]) if row is not None else None

    def record_receipt(self, grant_id: str, receipt: CIReceipt) -> None:
        """Record an observed test result supplied by the configured trusted runner."""
        receipt = CIReceipt.model_validate_json(receipt.model_dump_json())
        if receipt.runner_id != self.runner_id:
            raise ValueError("CI runner is not registered")
        with self.approvals._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            candidate = self._candidate(conn, grant_id)
            if candidate is None or receipt.ref != candidate.ref:
                raise ValueError("Receipt does not match a registered candidate revision")
            snapshot = self._snapshot(conn, receipt.ref)
            commit = snapshot.base_commit if receipt.phase == "base" else candidate.commit
            if receipt.commit != commit:
                raise ValueError(
                    f"CI commit mismatch: expected {commit}, received {receipt.commit}"
                )
            if receipt.test_plan_sha256 != snapshot.test_plan_sha256:
                raise ValueError("CI test plan digest does not match the approval")
            if receipt.snapshot_sha256 != snapshot.digest():
                raise ValueError("CI snapshot digest does not match the approval")
            case = next((case for case in snapshot.cases if case.case_id == receipt.case_id), None)
            if case is None or receipt.test_id != case.test_id:
                raise ValueError("CI test does not match the approved case binding")
            expected_failure = (
                receipt.status == "failed" and receipt.phase == "base" and case.kind == "acceptance"
            )
            if receipt.expected_failure != expected_failure:
                raise ValueError("CI assertion classification does not match the approved case")
            row = conn.execute(
                """SELECT payload FROM feature_receipts
                WHERE grant_id=? AND phase=? AND case_id=? AND run_id=?""",
                (grant_id, receipt.phase, receipt.case_id, receipt.run_id),
            ).fetchone()
            if row is not None:
                if CIReceipt.model_validate_json(row["payload"]) != receipt:
                    raise ValueError("Conflicting duplicate CI receipt")
                return
            conn.execute(
                """INSERT INTO feature_receipts (grant_id,phase,case_id,run_id,payload)
                VALUES (?,?,?,?,?)""",
                (
                    grant_id,
                    receipt.phase,
                    receipt.case_id,
                    receipt.run_id,
                    receipt.model_dump_json(),
                ),
            )

    def review(self, ref: SpecRevisionRef, grant_id: str) -> ReviewPacket:
        with self.approvals._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            snapshot = self._snapshot(conn, ref)
            candidate = self._candidate(conn, grant_id)
            if candidate is not None and candidate.ref != ref:
                raise ValueError("The candidate belongs to a different revision")
            approval = self.approvals._get_approval(conn, ref)
            current = self.approvals._has_current_approval(conn, ref)
            active_candidate = (
                candidate is not None and self._latest_candidate(conn, ref) == grant_id
            )
            intact = (
                candidate is not None
                and active_candidate
                and self.executor._verified_delivery_repository(conn, candidate) is not None
            )
            rows = conn.execute(
                "SELECT payload FROM feature_receipts WHERE grant_id=? ORDER BY sequence",
                (grant_id,),
            )
            receipts = tuple(CIReceipt.model_validate_json(row["payload"]) for row in rows)
            checks = {
                (receipt.phase, receipt.case_id): receipt
                for receipt in sorted(receipts, key=lambda item: (item.started_at, item.run_id))
                if receipt.runner_id == self.runner_id
            }
            required = ["current-approval", "current-candidate"]
            missing = ([] if current else ["current-approval"]) + (
                [] if intact else ["current-candidate"]
            )
            failed: list[str] = []
            for phase in ("base", "candidate"):
                for index, case in enumerate(snapshot.cases, start=1):
                    evidence_id = f"{phase}-{index}"
                    required.append(evidence_id)
                    receipt = checks.get((phase, case.case_id))
                    if receipt is None or receipt.status == "unverified":
                        missing.append(evidence_id)
                        failed.append(f"{phase}/{case.case_id}: missing or unverified")
                    elif phase == "base" and case.kind == "acceptance":
                        if receipt.status != "failed" or not receipt.expected_failure:
                            failed.append(
                                f"{phase}/{case.case_id}: expected assertion failure absent"
                            )
                    elif receipt.status != "passed":
                        failed.append(f"{phase}/{case.case_id}: failed")
            reasons = [] if current else ["Spec revision is no longer current and approved"]
            if not active_candidate:
                reasons.append("Candidate is missing or no longer current")
            elif not intact:
                reasons.append("The published candidate or approved base could not be verified")
            reasons.extend(failed)
            decision = GateDecision(
                gate_id="feature-review",
                status="NO_GO" if reasons else "GO",
                required_evidence=tuple(required),
                missing_evidence=tuple(missing),
                decision_reason=". ".join(reasons) or "Ready for human review",
                decided_by="policy:feature-review-v1",
            )
            packet = ReviewPacket(
                ref=ref,
                snapshot=snapshot,
                approval=approval,
                candidate=candidate,
                receipts=receipts,
                decision=decision,
            )
            payload = packet.model_dump_json()
            conn.execute(
                "INSERT OR IGNORE INTO feature_reviews VALUES (?,?)",
                (sha256(payload.encode()).hexdigest(), payload),
            )
            return packet
