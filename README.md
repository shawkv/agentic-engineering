# Agentic Engineering Platform

English · [简体中文](README.zh-CN.md)

**A framework in development for teams that want AI to write code without letting it approve its own work.** Engineers define the expected behavior and acceptable risk. A coding agent proposes a change. The framework is being built to decide, from test results and explicit approvals, whether that change can move forward.

**Available in this checkout:** [typed models](src/agentic_engineering/core/models.py), packaged [JSON Schemas](schemas/), and a [SQLite ledger](src/agentic_engineering/runtime/ledger.py) for gate decision history and recovery. The [approval store](src/agentic_engineering/runtime/approval.py) restores pending spec revisions and issues single-use grants tied to an approved revision and patch digest. The [restricted executor](src/agentic_engineering/runtime/execution.py) applies approved patches to an isolated Git index, captures the resulting tree and diff, and supports recovery and [offline replay](src/agentic_engineering/core/execution.py).

## Where the approach comes from

This platform turns the author's experience delivering features and fixing defects in `agent-hub` into reusable engineering standards for teams using AI. Its `story-gate` workflow traced requirements back to their sources and established an agreed feature baseline. Its `bugfix-gate` workflow checked root-cause evidence, audited the actual diff and verified that existing behavior still worked.

The design draws on OpenSpec for managing changes to specifications and on Superpowers for planning, test-driven development and verification. Engineers define expected behavior, acceptance cases and scope in a spec. The intended workflow takes that approved baseline through implementation and review, with each requirement linked to the change and its regression results.

For example, an engineer approves an empty-state message for a list. A later request adds a retry button. The M2 pilot freezes the new interaction and acceptance case in a revised spec and requires a new scope approval. The earlier approval stays attached to the original revision.

## What a gate is for

Suppose an agent changes a list screen to show an empty state. The empty-list test passes, but there is no result for a list **with** items. The feature workflow blocks review and reports the missing regression check.

| Planned workflow | What the engineer specifies | What a reviewer should receive |
| --- | --- | --- |
| Feature development | Observable behavior, acceptance cases and scope | Each requirement linked to the actual change and its verification |
| Bug repair | Original symptom, expected behavior and paths that must not change | Root-cause evidence, a check of the original failure and regression results |

The design separates model suggestions from permission to act. A recorded approval should apply to a particular change, not grant permanent write access. Offline replay is planned so contributors can inspect both an approved run and a correctly blocked one without credentials.

## System architecture

The diagram shows the target design. **OpenSpec is the single entry point for specifications**, acceptance scenarios, and implementation tasks. Agentic Engineering coordinates feature and bugfix workflows. After a human approves the spec revision and scope, a coding agent uses TDD in a sandbox to produce a candidate patch.

The restricted executor checks the spec revision, patch digest, base commit, and approved paths. The M2 pilot creates a candidate commit in an isolated repository. A local runner checks out the baseline and candidate separately, and the delivery gate verifies the evidence before allowing human review. Project-specific tools connect to the public core through adapters.

![Enterprise coding delivery architecture with OpenSpec, approvals, TDD, CI gates, and the implemented foundation](docs/diagrams/architecture.en.svg)

## How a task moves through the platform (planned)

![From task to review](docs/diagrams/workflow.en.svg)

## Development roadmap

| Milestone | Acceptance test |
| --- | --- |
| M1.1 · Human approval and resume **(implemented)** | Recover the pending spec revision after restart. Adding a retry button requires approval of the revised scope. A patch execution grant is tied to a revision and digest and can be consumed once. |
| M1.2 · Permissions and offline replay **(implemented)** | Reject unauthorized patches, verify candidates after an interruption, and reproduce gate decisions from the same events offline. |
| M2 · Feature workflow **(pilot implemented)** | Send a correct patch to review. Block missing regression results, out-of-scope diffs, stale approvals, and evidence from older candidate commits. |
| M3 · Bugfix workflow **(next)** | Show the original failure, a passing check after the fix, and a passing control case. Include root-cause and verification evidence in the review packet. |
| M4 · CLI and evaluation | A new contributor can run, inspect, resume and replay both an allowed and a blocked case. Report raw counts for incorrect decisions and human interventions. |
| M5 · Private extensions | Connect knowledge and tools through public interfaces without modifying the core or exposing private artifacts. |

## Try the current checkout

Run from the repository root with Python 3.11+, `uv`, and Git.

```sh
uv sync --locked --extra dev
uv run pytest -q
```

The tests cover [revision approval and competing grant consumers](tests/unit/core/test_approval.py), plus [patch scope, interruption recovery, and offline replay](tests/unit/core/test_execution.py). A trusted caller binds the base and allowed paths using `bind_grant`. The `execute` method takes a grant ID and patch bytes and saves the candidate Git tree and `candidate.diff` in a separate directory. Enterprise identity integrations are planned for a later milestone. See [Contributing](CONTRIBUTING.md) and [the public/private boundary](docs/architecture/public-private-boundary.md).

The full pilot requires Node.js 22.20.0 or newer. Install OpenSpec in a temporary directory and run the real CLI contract and delivery tests.

```sh
openspec_tools="$(mktemp -d)"
npm install --prefix "$openspec_tools" --ignore-scripts @fission-ai/openspec@2.2.0
AGENTIC_OPENSPEC="$openspec_tools/node_modules/.bin/openspec" \
  uv run --locked pytest -q tests/integration/test_openspec_contract.py tests/integration/test_feature_delivery.py
```

A trusted caller converts `OpenSpecImporter.load()` into a feature snapshot, then uses `FeatureWorkflow` to freeze it, authorize a patch, and build the candidate. Runner receipts bind the spec revision, exact commit, test case, and report digest. The pilot runner is for trusted synthetic fixtures. Hosted CI, an execution sandbox for untrusted workloads, and team identity are later integrations. [End-to-end example](tests/integration/test_feature_delivery.py) · [M2 implementation plan](docs/superpowers/plans/2026-11-26-m2-openspec-delivery.md) · [Contributor replay guide](docs/m2-contributor-replay.md)

[Security](SECURITY.md) · [MIT license](LICENSE)
