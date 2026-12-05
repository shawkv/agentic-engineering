# M2 contributor replay

Use a checkout that contains the M2/OpenSpec delivery pilot. The replay uses a fixture for a list with an empty-state retry action and a populated-list regression case. It exercises the delivery gate locally.

## Prepare the checkout

Run from the repository root with Python 3.11 or newer, `uv`, Git, and Node.js 22.20.0 or newer. The versioned npm prefix keeps the pinned CLI outside the checkout and available to a later shell or session.

```sh
uv sync --locked --extra dev
openspec_tools="${XDG_CACHE_HOME:-$HOME/.cache}/agentic-engineering/openspec-2.2.0"
mkdir -p "$openspec_tools"
npm install --prefix "$openspec_tools" --ignore-scripts @fission-ai/openspec@2.2.0
export AGENTIC_OPENSPEC="$openspec_tools/node_modules/.bin/openspec"
"$AGENTIC_OPENSPEC" --version
```

Expect OpenSpec `2.2.0`. Export `AGENTIC_OPENSPEC` again when resuming in a new shell. If the cached executable is missing, repeat this setup before rerunning the tests.

## Run the replay

```sh
uv run --locked pytest -q \
  tests/integration/test_feature_delivery.py::test_real_openspec_scenarios_can_drive_the_pilot \
  tests/integration/test_feature_delivery.py::test_feature_delivery_acceptance_matrix \
  tests/integration/test_feature_delivery.py::test_candidate_registration_recovers_after_interruption
```

Expect **7 passed**. A skipped OpenSpec test means the CLI path was missing from the test environment. Export the absolute path to the installed binary, check `"$AGENTIC_OPENSPEC" --version`, and rerun.

The real OpenSpec test imports `add-list-retry`, binds its two scenarios to the fixture tests, freezes and approves the spec, and checks for `GO` after recording baseline and candidate receipts. The acceptance matrix runs five cases. To rerun one case, append its bracketed ID to the matrix selector and quote the whole node ID, for example:

```sh
uv run --locked pytest -q \
  'tests/integration/test_feature_delivery.py::test_feature_delivery_acceptance_matrix[missing]'
```

| Matrix ID | Expected gate decision | What the test checks |
| --- | --- | --- |
| `[pass]` | `GO` at review | Four receipts tie the retry acceptance and populated-list regression to the baseline and candidate commits. The baseline retry failure is expected. The test then invalidates stored candidate evidence and checks that review returns `NO_GO`. |
| `[missing]` | `NO_GO` at review | The candidate receipt for `populated-list-regression` is absent. The decision reason names the case. |
| `[outside]` | `NO_GO` during candidate build | The patch touches `unrelated.txt` outside the approved paths. The decision reason names the file. |
| `[revised]` | `NO_GO` at review | A newer spec revision is pending approval. The old revision's decision reason contains `Spec revision`. |
| `[old-ci]` | `NO_GO` at review | The old candidate is no longer current. Its receipts are rejected with `CI commit mismatch` for the replacement grant. Review of the replacement reports missing candidate evidence, with `candidate/` in the decision reason. |

A pytest pass for a negative case confirms the asserted `NO_GO` and the corresponding reason. If a case fails, use the assertion traceback and rerun its node ID with `-vv` to see which check failed.

## Verify candidate registration recovery

The recovery test interrupts candidate registration after the executor persists the commit. It confirms that the registry row is absent, removes the test's injected SQLite failure, and reopens the workflow against the same database and workspace. The test builds a newer candidate, then retries the original grant with the same patch. That retry returns the original commit. The current-candidate check rejects access to its candidate repository and keeps the newer candidate available.

This checks runtime recovery using persisted workflow state. Cross-agent handoff is a separate contributor procedure for transferring task progress and next steps between sessions.
