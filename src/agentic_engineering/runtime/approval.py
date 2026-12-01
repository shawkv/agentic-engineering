import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated
from uuid import uuid4

from pydantic import Field, TypeAdapter

from agentic_engineering.core.approval import (
    MAX_REVISION,
    PatchDigest,
    PatchGrant,
    SpecApproval,
    SpecRevision,
    SpecRevisionRef,
)
from agentic_engineering.core.models import Identifier, Spec, Text

_IDENTIFIER = TypeAdapter[str](Identifier)
_ExpectedRevision = Annotated[int, Field(strict=True, ge=0, le=MAX_REVISION)]
_EXPECTED_REVISION = TypeAdapter[int](_ExpectedRevision)
_PATCH_DIGEST = TypeAdapter[str](PatchDigest)
_ACTOR = TypeAdapter[str](Text)
_REVISION_SELECT = """SELECT r.run_id, r.spec_id, r.revision, r.spec_json, a.approved_by, a.approved_at
FROM spec_revisions AS r LEFT JOIN spec_approvals AS a USING (run_id, spec_id, revision)"""


class ApprovalStore:
    """Persist spec approvals and patch grants supplied by a trusted caller."""

    def __init__(self, path: Path) -> None:
        self.path = path
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("""CREATE TABLE IF NOT EXISTS spec_revisions (
                run_id TEXT NOT NULL,
                spec_id TEXT NOT NULL,
                revision INTEGER NOT NULL CHECK (revision > 0),
                spec_json TEXT NOT NULL,
                PRIMARY KEY (run_id, spec_id, revision)
            )""")
            conn.execute("""CREATE TABLE IF NOT EXISTS spec_approvals (
                run_id TEXT NOT NULL,
                spec_id TEXT NOT NULL,
                revision INTEGER NOT NULL,
                approved_by TEXT NOT NULL,
                approved_at TEXT NOT NULL,
                PRIMARY KEY (run_id, spec_id, revision),
                FOREIGN KEY (run_id, spec_id, revision)
                    REFERENCES spec_revisions(run_id, spec_id, revision)
            )""")
            conn.execute("""CREATE TABLE IF NOT EXISTS patch_grants (
                grant_id TEXT NOT NULL PRIMARY KEY,
                run_id TEXT NOT NULL,
                spec_id TEXT NOT NULL,
                revision INTEGER NOT NULL,
                patch_sha256 TEXT NOT NULL,
                authorized_by TEXT NOT NULL,
                issued_at TEXT NOT NULL,
                consumed_at TEXT,
                UNIQUE (run_id, spec_id, revision, patch_sha256),
                FOREIGN KEY (run_id, spec_id, revision)
                    REFERENCES spec_approvals(run_id, spec_id, revision)
            )""")

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            yield conn

    @staticmethod
    def _latest_revision(conn: sqlite3.Connection, run_id: str, spec_id: str) -> int:
        row = conn.execute(
            """SELECT COALESCE(MAX(revision), 0) FROM spec_revisions
            WHERE run_id = ? AND spec_id = ?""",
            (run_id, spec_id),
        ).fetchone()
        return int(row[0])

    def _require_current(self, conn: sqlite3.Connection, ref: SpecRevisionRef) -> None:
        latest = self._latest_revision(conn, ref.run_id, ref.spec_id)
        if ref.revision != latest:
            raise ValueError(f"Spec revision conflict: requested {ref.revision}, current {latest}")

    @staticmethod
    def _approval_from_row(ref: SpecRevisionRef, row: sqlite3.Row) -> SpecApproval:
        return SpecApproval(ref=ref, approved_by=row["approved_by"], approved_at=row["approved_at"])

    def _get_approval(self, conn: sqlite3.Connection, ref: SpecRevisionRef) -> SpecApproval | None:
        row = conn.execute(
            """SELECT approved_by, approved_at FROM spec_approvals
            WHERE run_id = ? AND spec_id = ? AND revision = ?""",
            (ref.run_id, ref.spec_id, ref.revision),
        ).fetchone()
        return self._approval_from_row(ref, row) if row is not None else None

    def _revision_from_row(self, row: sqlite3.Row) -> SpecRevision:
        ref = SpecRevisionRef(
            run_id=row["run_id"], spec_id=row["spec_id"], revision=row["revision"]
        )
        approval = self._approval_from_row(ref, row) if row["approved_at"] is not None else None
        return SpecRevision(
            ref=ref,
            spec=Spec.model_validate_json(row["spec_json"]),
            status="approved" if approval is not None else "pending",
            approval=approval,
        )

    def submit_revision(self, run_id: str, spec: Spec, *, expected_revision: int) -> SpecRevision:
        """Append a snapshot if the caller's expected revision is still current."""
        run_id = _IDENTIFIER.validate_python(run_id)
        expected = _EXPECTED_REVISION.validate_python(expected_revision)
        snapshot = Spec.model_validate_json(spec.model_dump_json())
        if snapshot.status != "draft":
            raise ValueError("Only draft specs can be submitted for approval")
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            ref = self._submit_in_transaction(conn, run_id, snapshot, expected)
        return SpecRevision(ref=ref, spec=snapshot, status="pending")

    def _submit_in_transaction(
        self, conn: sqlite3.Connection, run_id: str, draft: Spec, expected: int
    ) -> SpecRevisionRef:
        latest = self._latest_revision(conn, run_id, draft.spec_id)
        if latest != expected:
            raise ValueError(f"Revision conflict: expected {expected}, current {latest}")
        ref = SpecRevisionRef(run_id=run_id, spec_id=draft.spec_id, revision=latest + 1)
        conn.execute(
            """INSERT INTO spec_revisions(run_id, spec_id, revision, spec_json)
            VALUES (?, ?, ?, ?)""",
            (ref.run_id, ref.spec_id, ref.revision, draft.model_dump_json()),
        )
        return ref

    def get_revision(self, ref: SpecRevisionRef) -> SpecRevision | None:
        """Read a revision and any approval recorded for it, including historical revisions."""
        ref = SpecRevisionRef.model_validate(ref)
        with self._connect() as conn:
            row = conn.execute(
                _REVISION_SELECT + " WHERE r.run_id = ? AND r.spec_id = ? AND r.revision = ?",
                (ref.run_id, ref.spec_id, ref.revision),
            ).fetchone()
        return self._revision_from_row(row) if row is not None else None

    def restore_pending(self, run_id: str, spec_id: str) -> SpecRevision | None:
        """Restore the latest revision when it is waiting for approval."""
        with self._connect() as conn:
            row = conn.execute(
                _REVISION_SELECT + " WHERE r.run_id = ? AND r.spec_id = ?"
                " ORDER BY r.revision DESC LIMIT 1",
                (_IDENTIFIER.validate_python(run_id), _IDENTIFIER.validate_python(spec_id)),
            ).fetchone()
        if row is None or row["approved_at"] is not None:
            return None
        return self._revision_from_row(row)

    def approve_revision(self, ref: SpecRevisionRef, *, approved_by: str) -> SpecApproval:
        """Record explicit approval of the current revision on behalf of the supplied actor."""
        approval = SpecApproval(ref=ref, approved_by=approved_by, approved_at=datetime.now(UTC))
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._require_current(conn, approval.ref)
            existing = self._get_approval(conn, approval.ref)
            if existing is not None:
                return existing
            conn.execute(
                """INSERT INTO spec_approvals(run_id, spec_id, revision, approved_by, approved_at)
                VALUES (?, ?, ?, ?, ?)""",
                (
                    approval.ref.run_id,
                    approval.ref.spec_id,
                    approval.ref.revision,
                    approval.approved_by,
                    approval.approved_at.isoformat(),
                ),
            )
        return approval

    def issue_grant(
        self, ref: SpecRevisionRef, *, patch_sha256: str, authorized_by: str
    ) -> PatchGrant:
        """Record one grant for an approved revision and patch, returning it on retries."""
        ref = SpecRevisionRef.model_validate(ref)
        digest = _PATCH_DIGEST.validate_python(patch_sha256)
        actor = _ACTOR.validate_python(authorized_by)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._require_current(conn, ref)
            if self._get_approval(conn, ref) is None:
                raise ValueError("A patch grant requires an approved spec revision")
            row = conn.execute(
                """SELECT grant_id, authorized_by, issued_at, consumed_at FROM patch_grants
                WHERE run_id = ? AND spec_id = ? AND revision = ? AND patch_sha256 = ?""",
                (ref.run_id, ref.spec_id, ref.revision, digest),
            ).fetchone()
            if row is not None:
                return self._grant_from_row(ref, digest, row)

            grant = PatchGrant(
                grant_id=uuid4().hex,
                ref=ref,
                patch_sha256=digest,
                authorized_by=actor,
                issued_at=datetime.now(UTC),
            )
            conn.execute(
                """INSERT INTO patch_grants(
                    grant_id, run_id, spec_id, revision, patch_sha256, authorized_by, issued_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    grant.grant_id,
                    ref.run_id,
                    ref.spec_id,
                    ref.revision,
                    digest,
                    actor,
                    grant.issued_at.isoformat(),
                ),
            )
        return grant

    @staticmethod
    def _grant_from_row(ref: SpecRevisionRef, digest: str, row: sqlite3.Row) -> PatchGrant:
        return PatchGrant(
            grant_id=row["grant_id"],
            ref=ref,
            patch_sha256=digest,
            authorized_by=row["authorized_by"],
            issued_at=row["issued_at"],
            consumed_at=row["consumed_at"],
        )

    def _get_grant(self, conn: sqlite3.Connection, grant_id: str) -> PatchGrant | None:
        row = conn.execute(
            """SELECT grant_id, run_id, spec_id, revision, patch_sha256,
                      authorized_by, issued_at, consumed_at
            FROM patch_grants WHERE grant_id = ?""",
            (grant_id,),
        ).fetchone()
        if row is None:
            return None
        ref = SpecRevisionRef(
            run_id=row["run_id"], spec_id=row["spec_id"], revision=row["revision"]
        )
        return self._grant_from_row(ref, row["patch_sha256"], row)

    def _has_current_approval(self, conn: sqlite3.Connection, ref: SpecRevisionRef) -> bool:
        return (
            ref.revision == self._latest_revision(conn, ref.run_id, ref.spec_id)
            and self._get_approval(conn, ref) is not None
        )

    def _consume_in_transaction(
        self, conn: sqlite3.Connection, grant_id: str, ref: SpecRevisionRef, digest: str
    ) -> bool:
        if not self._has_current_approval(conn, ref):
            return False
        cursor = conn.execute(
            """UPDATE patch_grants SET consumed_at = ?
            WHERE grant_id = ? AND run_id = ? AND spec_id = ? AND revision = ?
                AND patch_sha256 = ? AND consumed_at IS NULL""",
            (
                datetime.now(UTC).isoformat(),
                grant_id,
                ref.run_id,
                ref.spec_id,
                ref.revision,
                digest,
            ),
        )
        return cursor.rowcount == 1

    def consume_grant(self, grant_id: str, *, ref: SpecRevisionRef, patch_sha256: str) -> bool:
        """Consume a grant at most once while its version and patch are still eligible."""
        grant_id = _IDENTIFIER.validate_python(grant_id)
        ref = SpecRevisionRef.model_validate(ref)
        digest = _PATCH_DIGEST.validate_python(patch_sha256)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            return self._consume_in_transaction(conn, grant_id, ref, digest)
