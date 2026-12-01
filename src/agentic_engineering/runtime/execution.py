import os
import sqlite3
import subprocess
from collections.abc import Iterator
from contextlib import closing, contextmanager
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from pydantic import TypeAdapter

from agentic_engineering.core.approval import PatchGrant
from agentic_engineering.core.execution import (
    CandidateEvidence,
    ExecutionEvent,
    ExecutionScope,
    ExecutionState,
    replay_execution,
)
from agentic_engineering.core.feature import CandidateCommit
from agentic_engineering.core.models import GateDecision, Identifier
from agentic_engineering.runtime.approval import ApprovalStore

_IDENTIFIER = TypeAdapter[str](Identifier)
_CANDIDATE_REF = "refs/agentic/candidate"
_DELIVERY_REF = "refs/agentic/delivery"
_TERMINAL = ("applied", "blocked", "needs_review")


class _PatchRejected(ValueError):
    pass


class _BaseChanged(ValueError):
    pass


def _overlap(first: Path, second: Path) -> bool:
    return first.is_relative_to(second) or second.is_relative_to(first)


def _git(
    directory: Path,
    *args: str,
    data: bytes | None = None,
    index: Path | None = None,
    commit_at: int | None = None,
) -> bytes:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(
        LC_ALL="C",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_ATTR_NOSYSTEM="1",
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_NO_LAZY_FETCH="1",
        GIT_TERMINAL_PROMPT="0",
        GIT_OPTIONAL_LOCKS="0",
    )
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    if commit_at is not None:
        env.update(
            GIT_AUTHOR_NAME="Agentic Engineering",
            GIT_AUTHOR_EMAIL="runner@example.invalid",
            GIT_COMMITTER_NAME="Agentic Engineering",
            GIT_COMMITTER_EMAIL="runner@example.invalid",
            GIT_AUTHOR_DATE=f"@{commit_at} +0000",
            GIT_COMMITTER_DATE=f"@{commit_at} +0000",
        )
    result = subprocess.run(
        [
            "git",
            "-c",
            f"core.hooksPath={os.devnull}",
            "-c",
            "protocol.allow=never",
            "-c",
            "protocol.file.allow=always",
            "-C",
            str(directory),
            *args,
        ],
        input=data,
        capture_output=True,
        check=True,
        env=env,
        timeout=30,
    )
    return result.stdout


def _git_location(repository: Path, option: str) -> Path:
    output = _git(repository, "rev-parse", option).removesuffix(b"\n")
    return (repository / os.fsdecode(output)).resolve()


class RestrictedExecutor:
    """Apply grant-bound patches to isolated Git candidates without updating the source repo."""

    def __init__(self, approvals: ApprovalStore, repository: Path, workspace: Path) -> None:
        self.approvals = approvals
        self.repository = repository.resolve()
        self.workspace = workspace.resolve()
        if _overlap(self.workspace, self.repository):
            raise ValueError("The candidate workspace must be separate from the source repository")
        with approvals._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("""CREATE TABLE IF NOT EXISTS execution_scopes (
                grant_id TEXT NOT NULL PRIMARY KEY REFERENCES patch_grants(grant_id),
                scope_json TEXT NOT NULL
            )""")
            conn.execute("""CREATE TABLE IF NOT EXISTS execution_events (
                sequence INTEGER PRIMARY KEY,
                grant_id TEXT NOT NULL REFERENCES execution_scopes(grant_id),
                event_json TEXT NOT NULL
            )""")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS execution_run ON execution_events(grant_id, sequence)"
            )

    @staticmethod
    def _scope(conn: sqlite3.Connection, grant_id: str) -> ExecutionScope | None:
        row = conn.execute(
            "SELECT scope_json FROM execution_scopes WHERE grant_id = ?", (grant_id,)
        ).fetchone()
        return ExecutionScope.model_validate_json(row[0]) if row is not None else None

    @staticmethod
    def _latest(conn: sqlite3.Connection, grant_id: str) -> ExecutionEvent | None:
        row = conn.execute(
            "SELECT event_json FROM execution_events WHERE grant_id = ? ORDER BY sequence DESC LIMIT 1",
            (grant_id,),
        ).fetchone()
        return ExecutionEvent.model_validate_json(row[0]) if row is not None else None

    @staticmethod
    def _append(conn: sqlite3.Connection, event: ExecutionEvent) -> ExecutionEvent:
        conn.execute(
            "INSERT INTO execution_events(grant_id, event_json) VALUES (?, ?)",
            (event.grant.grant_id, event.model_dump_json()),
        )
        return event

    def _transition(
        self,
        conn: sqlite3.Connection,
        event: ExecutionEvent,
        state: ExecutionState,
        **changes: object,
    ) -> ExecutionEvent:
        updated = ExecutionEvent.model_validate({**event.model_dump(), **changes, "state": state})
        return self._append(conn, updated)

    def bind_grant(
        self, grant_id: str, *, base_commit: str, allowed_paths: tuple[str, ...]
    ) -> ExecutionScope:
        """Fix a grant's repository, baseline and scope through a trusted integration."""
        grant_id = _IDENTIFIER.validate_python(grant_id)
        scope = ExecutionScope(
            repository=self.repository,
            workspace=self.workspace,
            base_commit=base_commit,
            allowed_paths=allowed_paths,
        )
        self._check_source_layout()
        with self.approvals._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = self._scope(conn, grant_id)
            if existing is not None:
                if existing != scope:
                    raise ValueError("A grant's execution scope cannot be changed")
                return existing
            grant = self.approvals._get_grant(conn, grant_id)
            if (
                grant is None
                or grant.consumed_at is not None
                or not self.approvals._has_current_approval(conn, grant.ref)
            ):
                raise ValueError("Binding a scope requires a current unconsumed patch grant")
            conn.execute(
                "INSERT INTO execution_scopes(grant_id, scope_json) VALUES (?, ?)",
                (grant_id, scope.model_dump_json()),
            )
        return scope

    def history(self, grant_id: str) -> tuple[ExecutionEvent, ...]:
        grant_id = _IDENTIFIER.validate_python(grant_id)
        with self.approvals._connect() as conn:
            rows = conn.execute(
                "SELECT event_json FROM execution_events WHERE grant_id = ? ORDER BY sequence",
                (grant_id,),
            )
            return tuple(ExecutionEvent.model_validate_json(row[0]) for row in rows)

    def decision(self, grant_id: str) -> GateDecision:
        """Evaluate the execution gate against a snapshot of its event history."""
        return replay_execution(self.history(grant_id))

    def _execution_inputs(
        self, grant_id: str, digest: str
    ) -> tuple[ExecutionScope, PatchGrant, ExecutionEvent | None]:
        with self.approvals._connect() as conn:
            scope = self._scope(conn, grant_id)
            grant = self.approvals._get_grant(conn, grant_id)
            existing = self._latest(conn, grant_id)
            if scope is None or grant is None:
                raise ValueError("The patch grant has no bound execution scope")
            if (scope.repository, scope.workspace) != (self.repository, self.workspace):
                raise ValueError("The executor does not match the bound execution scope")
            if grant.patch_sha256 != digest:
                raise ValueError("The patch digest does not match the grant")
            if existing is None and (
                grant.consumed_at is not None
                or not self.approvals._has_current_approval(conn, grant.ref)
            ):
                raise ValueError("The patch grant is stale or already consumed")
        return scope, grant, existing

    def _reserve(self, scope: ExecutionScope, grant: PatchGrant) -> ExecutionEvent:
        grant_id = grant.grant_id
        with self.approvals._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = self._latest(conn, grant_id)
            if existing is not None:
                return existing
            if not self.approvals._consume_in_transaction(
                conn, grant_id, grant.ref, grant.patch_sha256
            ):
                raise ValueError("The patch grant is stale or already consumed")
            approval = self.approvals._get_approval(conn, grant.ref)
            consumed = self.approvals._get_grant(conn, grant_id)
            if approval is None or consumed is None:
                raise RuntimeError("A reserved execution is missing its approval or grant")
            return self._append(
                conn,
                ExecutionEvent(
                    grant=consumed,
                    approval=approval,
                    scope=scope,
                    state="reserved",
                ),
            )

    @staticmethod
    def _inspect(repository: Path, base_commit: str, tree: str) -> tuple[CandidateEvidence, bytes]:
        names = _git(
            repository,
            "diff-tree",
            "-r",
            "-z",
            "--no-renames",
            "--name-only",
            base_commit,
            tree,
            "--",
        )
        # Escapes make unsupported filename bytes visible and cannot match an allowed path.
        paths = tuple(
            sorted(path.decode("utf-8", "backslashreplace") for path in names.split(b"\0") if path)
        )
        diff = _git(
            repository,
            "diff",
            "--binary",
            "--no-renames",
            "--no-ext-diff",
            "--no-textconv",
            base_commit,
            tree,
            "--",
        )
        return CandidateEvidence(
            tree=tree, diff_sha256=sha256(diff).hexdigest(), changed_paths=paths
        ), diff

    @staticmethod
    def _head_matches(repository: Path, base_commit: str) -> bool:
        return _git(repository, "rev-parse", "--verify", "HEAD").decode().strip() == base_commit

    def _prepare_base(self, stage: Path, scope: ExecutionScope) -> None:
        bundle = stage / "candidate"
        bundle.mkdir()
        repository = bundle / "repository.git"
        _git(
            self.repository,
            "clone",
            "--quiet",
            "--bare",
            "--local",
            "--no-hardlinks",
            "--dissociate",
            "--template=",
            "--",
            str(self.repository),
            str(repository),
        )
        if not self._head_matches(repository, scope.base_commit):
            raise _BaseChanged("The isolated repository does not match the approved base commit")
        _git(repository, "read-tree", scope.base_commit, index=stage / "index")
        if not self._head_matches(self.repository, scope.base_commit):
            raise _BaseChanged("The source HEAD changed from the approved base commit")

    def _stage(
        self, stage: Path, scope: ExecutionScope, patch: bytes
    ) -> tuple[Path, CandidateEvidence]:
        bundle = stage / "candidate"
        repository = bundle / "repository.git"
        index = stage / "index"
        try:
            _git(
                repository, "apply", "--cached", "--whitespace=nowarn", "-", data=patch, index=index
            )
        except subprocess.CalledProcessError as error:
            raise _PatchRejected("Git could not apply the patch to the approved base") from error
        tree = _git(repository, "write-tree", index=index).decode().strip()
        evidence, diff = self._inspect(repository, scope.base_commit, tree)
        _git(repository, "update-ref", _CANDIDATE_REF, tree)
        (bundle / "candidate.diff").write_bytes(diff)
        return bundle, evidence

    @contextmanager
    def _execution_lock(self, grant_id: str) -> Iterator[None]:
        # SQLite releases this per-grant lock even if a worker exits abruptly.
        lock_path = self.workspace / f".{grant_id}.lock.sqlite"
        if lock_path.is_symlink():
            raise ValueError("The candidate execution lock is a symbolic link")
        with closing(sqlite3.connect(lock_path, timeout=30)) as lock, lock:
            lock.execute("BEGIN EXCLUSIVE")
            yield

    def _check_bound_paths(self) -> None:
        if self.workspace.resolve() != self.workspace or (
            self.workspace.exists() and not self.workspace.is_dir()
        ):
            raise ValueError("The candidate workspace no longer matches its bound location")
        if self.repository.resolve() != self.repository:
            raise ValueError("The source repository no longer matches its bound location")

    def _check_source_layout(self) -> None:
        if _git_location(self.repository, "--show-toplevel") != self.repository:
            raise ValueError("The source repository path must be its working tree root")
        for option in ("--absolute-git-dir", "--git-common-dir"):
            if _overlap(_git_location(self.repository, option), self.workspace):
                raise ValueError("The candidate workspace overlaps source Git metadata")

    def _publish(self, event: ExecutionEvent, bundle: Path | None) -> ExecutionEvent:
        base_matches = bundle is None or self._head_matches(
            self.repository, event.scope.base_commit
        )
        with self.approvals._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._check_bound_paths()
            if not self.approvals._has_current_approval(conn, event.grant.ref):
                return self._transition(
                    conn,
                    event,
                    "blocked",
                    revision_current=False,
                    reason="The spec revision changed before publication",
                )
            if not base_matches:
                return self._transition(
                    conn,
                    event,
                    "blocked",
                    reason="The source HEAD changed from the approved base commit",
                )
            if bundle is not None:
                destination = self.workspace / event.grant.grant_id
                if destination.exists() or destination.is_symlink():
                    return self._transition(
                        conn,
                        event,
                        "needs_review",
                        reason="A candidate already occupies the destination",
                    )
                os.rename(bundle, destination)
            return self._transition(conn, event, "applied")

    def _verify_candidate(self, event: ExecutionEvent, candidate: Path) -> bool:
        repository = candidate / "repository.git"
        diff_file = candidate / "candidate.diff"
        verified = False
        if (
            candidate.is_dir()
            and not candidate.is_symlink()
            and repository.is_dir()
            and not repository.is_symlink()
            and diff_file.is_file()
            and not diff_file.is_symlink()
        ):
            try:
                metadata = _git_location(repository, "--absolute-git-dir")
                common = _git_location(repository, "--git-common-dir")
                bare = _git(repository, "rev-parse", "--is-bare-repository").strip() == b"true"
                alternates = repository / "objects/info/alternates"
                if (
                    metadata == common == repository
                    and bare
                    and not alternates.exists()
                    and not alternates.is_symlink()
                ):
                    tree = _git(repository, "rev-parse", "--verify", f"{_CANDIDATE_REF}^{{tree}}")
                    evidence, diff = self._inspect(
                        repository, event.scope.base_commit, tree.decode().strip()
                    )
                    verified = evidence == event.evidence and diff_file.read_bytes() == diff
            except (OSError, subprocess.SubprocessError, ValueError):
                pass
        return verified

    def _recover_candidate(self, event: ExecutionEvent, candidate: Path) -> ExecutionEvent:
        if event.state == "prepared" and self._verify_candidate(event, candidate):
            return self._publish(event, None)
        with self.approvals._connect() as conn:
            return self._transition(
                conn,
                event,
                "needs_review",
                reason="Published candidate does not match the execution record",
            )

    def _verified_delivery_repository(
        self, conn: sqlite3.Connection, candidate: CandidateCommit
    ) -> Path | None:
        event = self._latest(conn, candidate.grant_id)
        if event is None or event.state != "applied" or event.evidence is None:
            return None
        evidence = event.evidence
        if (
            (event.scope.repository, event.scope.workspace) != (self.repository, self.workspace)
            or candidate.ref != event.grant.ref
            or candidate.base_commit != event.scope.base_commit
            or candidate.patch_sha256 != event.grant.patch_sha256
            or (candidate.tree, candidate.diff_sha256, candidate.changed_paths)
            != (evidence.tree, evidence.diff_sha256, evidence.changed_paths)
        ):
            return None
        bundle = self.workspace / candidate.grant_id
        repository = bundle / "repository.git"
        try:
            self._check_bound_paths()
            if not self._verify_candidate(event, bundle):
                return None
            if not self._head_matches(self.repository, candidate.base_commit):
                return None
            oid = _git(repository, "rev-parse", "--verify", _DELIVERY_REF).decode().strip()
            header = _git(repository, "show", "-s", "--format=%T %P", oid).decode().split()
            if oid != candidate.commit or header != [candidate.tree, candidate.base_commit]:
                return None
            objects = _git(
                repository,
                "rev-list",
                "--objects",
                "--no-object-names",
                "--missing=print",
                f"{oid}^{{tree}}",
                f"{candidate.base_commit}^{{tree}}",
            )
        except (OSError, subprocess.SubprocessError, ValueError):
            return None
        return None if any(line.startswith(b"?") for line in objects.splitlines()) else repository

    def candidate_commit(self, grant_id: str) -> CandidateCommit:
        """Register an exact, deterministic commit in an already authorized candidate bundle."""
        grant_id = _IDENTIFIER.validate_python(grant_id)
        self._check_bound_paths()
        history = self.history(grant_id)
        if replay_execution(history).status != "GO":
            raise ValueError("The execution did not yield a verified candidate")
        event = history[-1]
        evidence = event.evidence
        consumed_at = event.grant.consumed_at
        if evidence is None or consumed_at is None:
            raise ValueError("The published candidate is missing execution evidence")
        if (event.scope.repository, event.scope.workspace) != (self.repository, self.workspace):
            raise ValueError("The executor does not match the bound execution scope")
        bundle = self.workspace / grant_id
        repository = bundle / "repository.git"
        with self._execution_lock(grant_id):
            if not self._verify_candidate(event, bundle):
                raise ValueError("Published candidate does not match the execution record")
            if not self._head_matches(self.repository, event.scope.base_commit):
                raise ValueError("The source HEAD changed from the approved base commit")
            with self.approvals._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                if not self.approvals._has_current_approval(conn, event.grant.ref):
                    raise ValueError("Candidate spec revision is no longer current and approved")
                commit = (
                    _git(
                        repository,
                        "commit-tree",
                        evidence.tree,
                        "-p",
                        event.scope.base_commit,
                        "--no-gpg-sign",
                        "-m",
                        "生成需求验收候选提交",
                        commit_at=int(consumed_at.timestamp()),
                    )
                    .decode()
                    .strip()
                )
                old = (
                    _git(repository, "for-each-ref", "--format=%(objectname)", _DELIVERY_REF)
                    .decode()
                    .strip()
                )
                if old and old != commit:
                    raise ValueError(
                        "Published commit reference differs from the verified candidate"
                    )
                if not old:
                    _git(repository, "update-ref", _DELIVERY_REF, commit, "0" * len(commit))
                header = _git(repository, "show", "-s", "--format=%T %P", commit).decode().split()
                if header != [evidence.tree, event.scope.base_commit]:
                    raise ValueError("Candidate commit tree or parent does not match the execution")
            return CandidateCommit(
                ref=event.grant.ref,
                grant_id=grant_id,
                commit=commit,
                tree=evidence.tree,
                base_commit=event.scope.base_commit,
                diff_sha256=evidence.diff_sha256,
                patch_sha256=event.grant.patch_sha256,
                changed_paths=evidence.changed_paths,
            )

    def execute(self, grant_id: str, patch: bytes) -> ExecutionEvent:
        """Apply exactly the granted patch and return the durable execution result."""
        if not isinstance(patch, bytes):
            raise TypeError("The patch must be immutable bytes")
        grant_id = _IDENTIFIER.validate_python(grant_id)
        self._check_bound_paths()
        scope, grant, existing = self._execution_inputs(grant_id, sha256(patch).hexdigest())
        if existing is not None and existing.state in _TERMINAL:
            return existing
        if self.repository.is_dir():
            self._check_source_layout()
        if existing is None and not self._head_matches(self.repository, scope.base_commit):
            raise ValueError("The source HEAD does not match the approved base commit")
        self.workspace.mkdir(mode=0o700, parents=True, exist_ok=True)
        with self._execution_lock(grant_id):
            self._check_bound_paths()
            with self.approvals._connect() as conn:
                latest = self._latest(conn, grant_id)
            if latest is not None and latest.state in _TERMINAL:
                return latest
            destination = self.workspace / grant_id
            if destination.exists() or destination.is_symlink():
                if latest is None:
                    raise ValueError("An untracked candidate occupies the grant destination")
                return self._recover_candidate(latest, destination)
            return self._prepare_and_publish(scope, grant, latest, patch)

    def _prepare_and_publish(
        self, scope: ExecutionScope, grant: PatchGrant, event: ExecutionEvent | None, patch: bytes
    ) -> ExecutionEvent:
        with TemporaryDirectory(prefix="prepare-", dir=self.workspace) as folder:
            stage = Path(folder)
            try:
                self._prepare_base(stage, scope)
            except _BaseChanged as error:
                if event is None:
                    raise
                with self.approvals._connect() as conn:
                    return self._transition(conn, event, "blocked", reason=str(error))
            if event is None:
                event = self._reserve(scope, grant)
            try:
                bundle, evidence = self._stage(stage, scope, patch)
            except (_PatchRejected, UnicodeError):
                with self.approvals._connect() as conn:
                    return self._transition(
                        conn, event, "blocked", reason="Git could not stage the patch"
                    )
            with self.approvals._connect() as conn:
                if not evidence.changed_paths or set(evidence.changed_paths) - set(
                    event.scope.allowed_paths
                ):
                    return self._transition(
                        conn,
                        event,
                        "blocked",
                        evidence=evidence,
                        reason="The patch is empty or changes paths outside the scope",
                    )
                if event.state == "prepared":
                    if evidence != event.evidence:
                        return self._transition(
                            conn,
                            event,
                            "needs_review",
                            reason="Restaged patch does not match recorded evidence",
                        )
                    prepared = event
                else:
                    prepared = self._transition(conn, event, "prepared", evidence=evidence)
            return self._publish(prepared, bundle)
