import os
import shutil
import subprocess
import sys
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import pytest

from agentic_engineering.adapters.openspec import CaseBinding, OpenSpecImporter, OpenSpecImportError

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "openspec" / "list-retry"
CHANGE_ID = "add-list-retry"
CHANGE = Path("openspec/changes") / CHANGE_ID
DELTA = CHANGE / "specs/item-list/spec.md"
BASE = Path("openspec/specs/item-list/spec.md")


def git(repository, *args, input=None):
    return subprocess.run(
        ["git", "-C", str(repository), *args],
        input=input,
        capture_output=True,
        check=True,
        text=True,
    ).stdout.strip()


def snapshot(repository):
    git(repository, "add", "--all")
    tree = git(repository, "write-tree")
    return git(
        repository,
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.test",
        "commit-tree",
        tree,
        input="合成规格样例\n",
    )


@pytest.fixture
def repository(tmp_path):
    repo = tmp_path / "source"
    shutil.copytree(FIXTURE, repo)
    git(repo, "init", "--quiet")
    return repo


@pytest.fixture
def bindings():
    return (
        CaseBinding(
            "retry-on-empty",
            "item-list",
            "List display",
            "Retry from the empty list",
            "test_retry_on_empty",
            "acceptance",
        ),
        CaseBinding(
            "populated-list-regression",
            "item-list",
            "List display",
            "Show a populated list",
            "test_populated_list_regression",
            "regression",
        ),
    )


@pytest.fixture
def real_cli():
    cli = os.environ.get("AGENTIC_OPENSPEC")
    if not cli:
        pytest.skip("Set AGENTIC_OPENSPEC to the executable for OpenSpec 2.2.0")
    return Path(cli)


def test_openspec_import_maps_required_scenarios(repository, bindings, real_cli):
    (repository / "outside-openspec.txt").write_text("unrelated", encoding="utf-8")
    commit = snapshot(repository)
    (repository / DELTA).write_text("Uncommitted edit", encoding="utf-8")
    before = git(repository, "status", "--porcelain")

    imported = OpenSpecImporter(real_cli).load(repository, commit, CHANGE_ID, bindings)

    assert imported.source_commit == commit
    assert imported.change_id == CHANGE_ID
    assert imported.title == "Retry an empty item list"
    assert imported.source_files == tuple(
        (path.relative_to(FIXTURE).as_posix(), sha256(path.read_bytes()).hexdigest())
        for path in sorted(FIXTURE.rglob("*.md"))
    )
    mapped = {case.binding.case_id: case for case in imported.cases}
    assert {case.binding for case in mapped.values()} == set(bindings)
    assert mapped["retry-on-empty"].text == (
        "- **WHEN** the service returns no items and the user selects Retry\n"
        "- **THEN** the application requests the list again and displays any returned items"
    )
    assert mapped["populated-list-regression"].text == (
        "- **WHEN** the service returns one or more items\n"
        "- **THEN** the application displays the items in the order returned"
    )
    assert git(repository, "status", "--porcelain") == before


def test_real_openspec_rejects_unsupported_operation(repository, bindings, real_cli):
    (repository / DELTA).write_text(
        "## REMOVED Requirements\n\n### Requirement: List display\n\n"
        "**Reason**: The service no longer returns this list.\n"
        "**Migration**: Use the consolidated item view.\n",
        encoding="utf-8",
    )
    commit = snapshot(repository)

    with pytest.raises(OpenSpecImportError, match="Unsupported OpenSpec operation: REMOVED"):
        OpenSpecImporter(real_cli).load(repository, commit, CHANGE_ID, bindings)


def test_real_openspec_rejects_invalid_change(repository, bindings, real_cli):
    (repository / DELTA).write_text("## Unrecognized operation\n", encoding="utf-8")
    commit = snapshot(repository)

    with pytest.raises(OpenSpecImportError, match="OpenSpec validate"):
        OpenSpecImporter(real_cli).load(repository, commit, CHANGE_ID, bindings)


def test_real_openspec_accepts_added_requirement(repository, bindings, real_cli):
    delta = repository / DELTA
    delta.write_text(
        delta.read_text(encoding="utf-8")
        .replace("MODIFIED", "ADDED")
        .replace("Requirement: List display", "Requirement: List retrieval"),
        encoding="utf-8",
    )
    commit = snapshot(repository)
    updated = tuple(replace(binding, requirement="List retrieval") for binding in bindings)
    imported = OpenSpecImporter(real_cli).load(repository, commit, CHANGE_ID, updated)

    assert {case.binding for case in imported.cases} == set(updated)


def test_real_openspec_rejects_archive_conflict_reported_as_info(repository, bindings, real_cli):
    delta = repository / DELTA
    delta.write_text(
        delta.read_text(encoding="utf-8").replace("MODIFIED", "ADDED"), encoding="utf-8"
    )
    commit = snapshot(repository)

    with pytest.raises(OpenSpecImportError, match="Archive would refuse this delta"):
        OpenSpecImporter(real_cli).load(repository, commit, CHANGE_ID, bindings)


def fake_cli(tmp_path, *, version="2.2.0", valid=True, change=None, show_error=None):
    scenarios = [
        {"name": "Retry from the empty list", "rawText": "retry text"},
        {"name": "Show a populated list", "rawText": "regression text"},
    ]
    requirement = {"name": "List display", "text": "Requirement text", "scenarios": scenarios}
    delta = {
        "spec": "item-list",
        "operation": "MODIFIED",
        "requirement": requirement,
        "requirements": [requirement],
    }
    shown = {
        "id": CHANGE_ID,
        "title": "Retry an empty item list",
        "deltaCount": 1,
        "deltas": [delta],
    }
    if change is not None:
        change(shown, delta, scenarios)
    cli = tmp_path / "openspec"
    cli.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "args = sys.argv[1:]\n"
        "root = {'path': os.getcwd(), 'source': 'nearest'}\n"
        "if args == ['--version']:\n"
        f"    print({version!r})\n"
        f"elif args == ['validate', {CHANGE_ID!r}, '--type', 'change', '--strict', '--json', "
        "'--no-interactive']:\n"
        f"    item = {{'id': {CHANGE_ID!r}, 'type': 'change', 'valid': {valid!r}, 'issues': []}}\n"
        "    print(json.dumps({'version': '1.0', 'items': [item], 'root': root}))\n"
        f"elif args == ['show', {CHANGE_ID!r}, '--type', 'change', '--json', '--deltas-only', "
        "'--no-interactive']:\n"
        f"    document = {shown!r}\n"
        "    document.setdefault('root', root)\n"
        f"    print({show_error!r} or json.dumps(document))\n"
        "else:\n"
        "    sys.exit(2)\n",
        encoding="utf-8",
    )
    cli.chmod(0o700)
    return cli


def test_openspec_rejects_incomplete_bindings(repository, bindings, tmp_path):
    with pytest.raises(
        OpenSpecImportError, match="Unmapped OpenSpec scenario.*Show a populated list"
    ):
        OpenSpecImporter(fake_cli(tmp_path)).load(
            repository, snapshot(repository), CHANGE_ID, bindings[:1]
        )


@pytest.mark.parametrize(
    ("change", "error"),
    [
        (lambda doc, delta, scenarios: doc.update(id="other-change"), "change ID"),
        (lambda doc, delta, scenarios: doc.update(root={"path": "/elsewhere"}), "snapshot root"),
        (lambda doc, delta, scenarios: doc.update(deltaCount=True), "delta count"),
        (lambda doc, delta, scenarios: delta.update(spec="unknown"), "source file"),
        (lambda doc, delta, scenarios: scenarios.append(scenarios[0].copy()), "Duplicate scenario"),
        (
            lambda doc, delta, scenarios: doc.update(deltaCount=2, deltas=[delta, delta]),
            "Duplicate requirement",
        ),
        (lambda doc, delta, scenarios: scenarios[0].update(rawText=5), "scenario rawText"),
    ],
)
def test_openspec_rejects_inconsistent_show_output(repository, bindings, tmp_path, change, error):
    with pytest.raises(OpenSpecImportError, match=error):
        OpenSpecImporter(fake_cli(tmp_path, change=change)).load(
            repository, snapshot(repository), CHANGE_ID, bindings
        )


@pytest.mark.parametrize(
    ("options", "error"),
    [
        ({"version": "2.2.1"}, "Expected OpenSpec 2.2.0"),
        ({"valid": False}, "OpenSpec validate rejected"),
        ({"show_error": "called the wrong command"}, "OpenSpec show returned invalid JSON"),
        ({"show_error": '{"id": 1, "id": 2}'}, "OpenSpec show returned invalid JSON"),
        ({"show_error": '{"unexpected": NaN}'}, "OpenSpec show returned invalid JSON"),
    ],
)
def test_openspec_rejects_bad_cli_output(repository, bindings, tmp_path, options, error):
    with pytest.raises(OpenSpecImportError, match=error):
        OpenSpecImporter(fake_cli(tmp_path, **options)).load(
            repository, snapshot(repository), CHANGE_ID, bindings
        )


def test_openspec_rejects_committed_symlink(repository, bindings, tmp_path):
    (repository / CHANGE / "design.md").symlink_to(BASE)
    commit = snapshot(repository)

    with pytest.raises(OpenSpecImportError, match="non-regular Git entry"):
        OpenSpecImporter(fake_cli(tmp_path)).load(repository, commit, CHANGE_ID, bindings)


def test_openspec_rejects_temporary_directory_inside_source(
    repository, bindings, tmp_path, monkeypatch
):
    monkeypatch.setenv("TMPDIR", str(repository))
    commit = snapshot(repository)

    with pytest.raises(OpenSpecImportError, match="temporary directory overlaps"):
        OpenSpecImporter(fake_cli(tmp_path)).load(repository, commit, CHANGE_ID, bindings)


@pytest.mark.parametrize("source", ["HEAD", "a" * 39, "a" * 40])
def test_openspec_rejects_missing_or_mutable_source(repository, bindings, tmp_path, source):
    with pytest.raises(OpenSpecImportError, match="source commit"):
        OpenSpecImporter(fake_cli(tmp_path)).load(repository, source, CHANGE_ID, bindings)


@pytest.mark.parametrize(
    ("changes", "error"),
    [
        ({"case_id": "retry-on-empty"}, "Duplicate case ID"),
        ({"scenario": "Retry from the empty list"}, "Duplicate case selector"),
        ({"test_id": "test_retry_on_empty"}, "Duplicate test ID"),
        ({"scenario": "Unknown scenario"}, "Case binding has no OpenSpec scenario"),
    ],
)
def test_openspec_rejects_ambiguous_or_stale_bindings(
    repository, bindings, tmp_path, changes, error
):
    supplied = (bindings[0], replace(bindings[1], **changes))
    with pytest.raises(OpenSpecImportError, match=error):
        OpenSpecImporter(fake_cli(tmp_path)).load(
            repository, snapshot(repository), CHANGE_ID, supplied
        )
