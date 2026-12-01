"""Import test-bound scenarios from the OpenSpec tree of a fixed Git commit."""

import json
import os
import re
import subprocess
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal
from unicodedata import normalize

from agentic_engineering.core.feature import AcceptanceCase, FeatureSnapshot

_VERSION = "2.2.0"
_OBJECT_ID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_CHANGE_ID = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_CASE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_TIMEOUT_SECONDS = 30


class OpenSpecImportError(ValueError):
    """The source or the CLI result could not be imported safely."""


@dataclass(frozen=True)
class CaseBinding:
    case_id: str
    capability: str
    requirement: str
    scenario: str
    test_id: str
    kind: Literal["acceptance", "regression"]


@dataclass(frozen=True)
class ImportedCase:
    binding: CaseBinding
    text: str


@dataclass(frozen=True)
class ImportedChange:
    source_commit: str
    change_id: str
    title: str
    source_files: tuple[tuple[str, str], ...]
    cases: tuple[ImportedCase, ...]

    def to_snapshot(
        self, *, base_commit: str, allowed_paths: tuple[str, ...], test_plan_sha256: str
    ) -> FeatureSnapshot:
        return FeatureSnapshot(
            change_id=self.change_id,
            title=self.title,
            source_commit=self.source_commit,
            source_files=self.source_files,
            base_commit=base_commit,
            allowed_paths=allowed_paths,
            test_plan_sha256=test_plan_sha256,
            cases=tuple(
                AcceptanceCase(
                    case_id=case.binding.case_id,
                    test_id=case.binding.test_id,
                    kind=case.binding.kind,
                    text=case.text,
                    selector=(
                        case.binding.capability,
                        case.binding.requirement,
                        case.binding.scenario,
                    ),
                )
                for case in self.cases
            ),
        )


class OpenSpecImporter:
    def __init__(self, cli: Path) -> None:
        self._cli = cli.resolve()

    def load(
        self,
        repository: Path,
        source_commit: str,
        change_id: str,
        bindings: tuple[CaseBinding, ...],
    ) -> ImportedChange:
        if not _OBJECT_ID.fullmatch(source_commit):
            raise OpenSpecImportError("Expected a full Git source commit ID")
        if not _CHANGE_ID.fullmatch(change_id) or change_id == "archive":
            raise OpenSpecImportError("Invalid OpenSpec change ID")
        repository = repository.resolve()
        if _git(repository, "rev-parse", "--show-prefix").strip():
            raise OpenSpecImportError("Expected the root directory of the Git source repository")
        if _git(repository, "cat-file", "-t", source_commit).strip() != b"commit":
            raise OpenSpecImportError("Git source commit ID does not identify a commit object")
        temporary_root = Path(
            os.environ.get("TMPDIR") or os.environ.get("TEMP") or os.environ.get("TMP") or "/tmp"
        ).resolve()
        if not temporary_root.is_dir():
            raise OpenSpecImportError("OpenSpec temporary directory does not exist")
        if any(path.samefile(repository) for path in (temporary_root, *temporary_root.parents)):
            raise OpenSpecImportError("OpenSpec temporary directory overlaps the Git source")

        with TemporaryDirectory(prefix="agentic-openspec-", dir=temporary_root) as directory:
            root = Path(directory) / "snapshot"
            root.mkdir()
            source_files = _export_sources(repository, source_commit, root)
            change_path = f"openspec/changes/{change_id}"
            if f"{change_path}/proposal.md" not in source_files:
                raise OpenSpecImportError(f"Missing OpenSpec proposal for {change_id}")

            home = root.parent / "home"
            home.mkdir()
            env = {
                "PATH": os.environ.get("PATH", os.defpath),
                "LC_ALL": "C",
                "HOME": str(home),
                "XDG_CONFIG_HOME": str(home / "config"),
                "XDG_CACHE_HOME": str(home / "cache"),
                "XDG_DATA_HOME": str(home / "data"),
                "OPENSPEC_TELEMETRY": "0",
                "NO_COLOR": "1",
            }
            version = _run([str(self._cli), "--version"], root, env, "OpenSpec version")
            if version.strip() != _VERSION.encode():
                raise OpenSpecImportError(f"Expected OpenSpec {_VERSION}")
            validate = self._json_command(
                root,
                env,
                "validate",
                change_id,
                "--type",
                "change",
                "--strict",
                "--json",
                "--no-interactive",
            )
            _check_validation(validate, change_id)
            shown = self._json_command(
                root,
                env,
                "show",
                change_id,
                "--type",
                "change",
                "--json",
                "--deltas-only",
                "--no-interactive",
            )
            if shown.get("id") != change_id:
                raise OpenSpecImportError("OpenSpec show returned a different change ID")
            title = _text(shown.get("title"), "title")
            scenarios = _read_scenarios(shown, change_path, source_files)
            cases = _bind_cases(scenarios, bindings)
            return ImportedChange(
                source_commit, change_id, title, tuple(sorted(source_files.items())), cases
            )

    def _json_command(
        self, root: Path, env: dict[str, str], action: str, *args: str
    ) -> dict[str, object]:
        operation = f"OpenSpec {action}"
        output = _run([str(self._cli), action, *args], root, env, operation)
        try:
            decoded = json.loads(
                output.decode("utf-8"),
                object_pairs_hook=_unique_json_keys,
                parse_constant=_reject_non_json_constant,
            )
        except ValueError as exc:
            raise OpenSpecImportError(f"{operation} returned invalid JSON") from exc
        document = _object(decoded, "document")
        reported = _object(document.get("root"), "root")
        if (
            reported.get("path") != str(root)
            or reported.get("source") != "nearest"
            or "store_id" in reported
        ):
            raise OpenSpecImportError(f"{operation} used a different snapshot root")
        return document


def _run(args: list[str], cwd: Path, env: dict[str, str], operation: str) -> bytes:
    try:
        result = subprocess.run(
            args,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=False,
            timeout=_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        raise OpenSpecImportError(f"{operation} timed out") from exc
    except OSError as exc:
        raise OpenSpecImportError(f"{operation} could not start: {exc}") from exc
    if result.returncode != 0:
        diagnostic = (result.stderr.strip() or result.stdout.strip())[:600].decode(
            "utf-8", errors="replace"
        )
        raise OpenSpecImportError(f"{operation} failed (exit {result.returncode}): {diagnostic}")
    return result.stdout


def _git(repository: Path, *args: str) -> bytes:
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "LC_ALL": "C",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_TERMINAL_PROMPT": "0",
    }
    return _run(
        ["git", "-c", "protocol.allow=never", *args], repository, env, "Read Git source commit"
    )


def _export_sources(repository: Path, source_commit: str, root: Path) -> dict[str, str]:
    tree = _git(repository, "ls-tree", "-rz", "--full-tree", source_commit, "--", "openspec")
    files: dict[str, str] = {}
    names: dict[str, str] = {}
    for entry in tree.split(b"\0"):
        if not entry:
            continue
        header, raw_path = entry.split(b"\t", 1)
        mode, kind, object_id = header.split()
        try:
            path = raw_path.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise OpenSpecImportError("Git source path is not valid UTF-8") from exc
        if kind != b"blob" or mode not in {b"100644", b"100755"}:
            raise OpenSpecImportError(f"OpenSpec source has a non-regular Git entry: {path}")
        parts = path.split("/")
        if (
            parts[0] != "openspec"
            or len(parts) < 2
            or any(
                part.casefold() in {"", ".", "..", ".git"}
                or "\\" in part
                or ":" in part
                or part.endswith((".", " "))
                for part in parts
            )
        ):
            raise OpenSpecImportError(f"Unsafe OpenSpec source path: {path}")
        for end in range(1, len(parts) + 1):
            prefix = "/".join(parts[:end])
            normalized = normalize("NFD", prefix).casefold()
            if names.setdefault(normalized, prefix) != prefix:
                raise OpenSpecImportError(f"Ambiguous OpenSpec source path: {path}")

        data = _git(repository, "cat-file", "blob", object_id.decode("ascii"))
        target = root.joinpath(*parts)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as exported:
                exported.write(data)
        except OSError as exc:
            raise OpenSpecImportError(f"Could not export OpenSpec source file: {path}") from exc
        files[path] = sha256(data).hexdigest()
    return files


def _unique_json_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise OpenSpecImportError("Duplicate OpenSpec JSON key")
    return result


def _reject_non_json_constant(value: str) -> None:
    raise OpenSpecImportError(f"Invalid JSON constant: {value}")


def _object(value: object, field: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise OpenSpecImportError(f"Invalid OpenSpec {field}; expected an object")
    return value


def _text(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise OpenSpecImportError(f"Invalid OpenSpec {field}; expected nonempty text")
    return value


def _check_validation(document: dict[str, object], change_id: str) -> None:
    items = document.get("items")
    if document.get("version") != "1.0" or not isinstance(items, list) or len(items) != 1:
        raise OpenSpecImportError("OpenSpec validate returned an unexpected report")
    item = _object(items[0], "validation item")
    issues = item.get("issues")
    if (
        item.get("id") != change_id
        or item.get("type") != "change"
        or item.get("valid") is not True
        or not isinstance(issues, list)
    ):
        raise OpenSpecImportError(f"OpenSpec validate rejected {change_id}")
    if issues:
        # In 2.2.0, strict validation still marks skipped headers and archive
        # conflicts as INFO. Import only a change with a clean report.
        detail = _object(issues[0], "validation issue")
        diagnostic = _text(detail.get("message"), "validation issue message")
        raise OpenSpecImportError(f"OpenSpec validate rejected {change_id}: {diagnostic}")


def _read_scenarios(
    document: dict[str, object], change_path: str, source_files: dict[str, str]
) -> dict[tuple[str, str, str], str]:
    deltas, count = document.get("deltas"), document.get("deltaCount")
    if not isinstance(deltas, list) or not deltas or type(count) is not int or count != len(deltas):
        raise OpenSpecImportError("Invalid OpenSpec delta count")
    scenarios: dict[tuple[str, str, str], str] = {}
    requirements: set[tuple[str, str]] = set()
    for value in deltas:
        delta = _object(value, "delta")
        operation = _text(delta.get("operation"), "delta operation")
        if operation not in {"ADDED", "MODIFIED"}:
            raise OpenSpecImportError(f"Unsupported OpenSpec operation: {operation}")
        capability = _text(delta.get("spec"), "delta capability")
        if f"{change_path}/specs/{capability}/spec.md" not in source_files:
            raise OpenSpecImportError(f"OpenSpec capability has no delta source file: {capability}")
        requirement = _object(delta.get("requirement"), "requirement")
        if delta.get("requirements") != [requirement]:
            raise OpenSpecImportError("OpenSpec requirement fields disagree")
        name = _text(requirement.get("name"), "requirement name")
        _text(requirement.get("text"), "requirement text")
        requirement_selector = (capability, name)
        if requirement_selector in requirements:
            raise OpenSpecImportError(f"Duplicate requirement in {capability}: {name}")
        requirements.add(requirement_selector)
        entries = requirement.get("scenarios")
        if not isinstance(entries, list) or not entries:
            raise OpenSpecImportError(f"OpenSpec requirement has no scenarios: {name}")
        for entry in entries:
            scenario = _object(entry, "scenario")
            label = _text(scenario.get("name"), "scenario name")
            selector = (capability, name, label)
            if selector in scenarios:
                raise OpenSpecImportError(f"Duplicate scenario in {capability} / {name}: {label}")
            scenarios[selector] = _text(scenario.get("rawText"), "scenario rawText")
    return scenarios


def _bind_cases(
    scenarios: dict[tuple[str, str, str], str], bindings: tuple[CaseBinding, ...]
) -> tuple[ImportedCase, ...]:
    case_ids: set[str] = set()
    test_ids: set[str] = set()
    mapped: set[tuple[str, str, str]] = set()
    cases = []
    for binding in bindings:
        if not _CASE_ID.fullmatch(binding.case_id):
            raise OpenSpecImportError(f"Invalid case ID: {binding.case_id}")
        _text(binding.test_id, "test ID in case binding")
        if binding.kind not in {"acceptance", "regression"}:
            raise OpenSpecImportError(f"Invalid case kind: {binding.kind}")
        selector = (binding.capability, binding.requirement, binding.scenario)
        if binding.case_id in case_ids:
            raise OpenSpecImportError(f"Duplicate case ID: {binding.case_id}")
        if binding.test_id in test_ids:
            raise OpenSpecImportError(f"Duplicate test ID: {binding.test_id}")
        if selector in mapped:
            raise OpenSpecImportError(f"Duplicate case selector: {' / '.join(selector)}")
        if selector not in scenarios:
            raise OpenSpecImportError(f"Case binding has no OpenSpec scenario: {binding.case_id}")
        case_ids.add(binding.case_id)
        test_ids.add(binding.test_id)
        mapped.add(selector)
        cases.append(ImportedCase(binding, scenarios[selector]))
    missing = sorted(scenarios.keys() - mapped)
    if missing:
        labels = ", ".join(" / ".join(selector) for selector in missing)
        raise OpenSpecImportError(f"Unmapped OpenSpec scenario(s): {labels}")
    return tuple(sorted(cases, key=lambda case: case.binding.case_id))
