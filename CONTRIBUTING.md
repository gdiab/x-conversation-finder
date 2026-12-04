# Contributing

Thanks for contributing to `x-conversation-finder`. This repo is **public** and has a few non-obvious Temporal and compliance invariants worth knowing before making changes.

## Local Setup & Testing

See [README.md](README.md) for quick start instructions and [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md) for full details.

Quick reminders:
- Run `python -m backend.worker` and `python -m backend.api` from the **repository root** (not inside `backend/`).
- Backend and frontend tests run with fake adapters by default—no API keys needed.
- Frontend tests require **Node.js 22.22.2+** (`jsdom` 30).

Before opening a PR, run the relevant checks:

```bash
# Backend unit & Temporal replay tests
cd backend && pytest -v

# Backend Temporal integration tests (requires `temporal server start-dev`)
cd backend && pytest -v -m integration

# Frontend tests & build
cd frontend && npm test && npm run build

# Isolated fake-adapter E2E scripts (from repo root)
bash scripts/e2e-test.sh
bash scripts/e2e-full.sh
bash scripts/e2e-review-direct.sh
```

## Pull Request Workflow

- Branch off `main` and open a pull request against `main` (direct pushes to `main` are blocked by branch protection).
- Required CI checks on PRs: `test-backend`, `test-integration`, and `build-frontend` (note: push-triggered CI only runs on `main` and `cursor/**`, while PRs targeting `main` always run CI).
- Use concise conventional commit titles (e.g., `feat(review): ...`, `fix(watch): ...`, `docs: ...`, `test(...): ...`).

## Key Invariants (Don't Break These)

1. **Temporal replay compatibility**
   - `TopicWatchWorkflow` and `ReviewWorkflow` are long-lived workflows. Any change to workflow command order or activity calls must be guarded with `workflow.patched(...)`.
   - Keep recorded history fixtures in `backend/tests/fixtures/` passing under Temporal's `Replayer`, and add a new fixture + replay test when introducing a patch guard.
   - Never run two incompatible worker versions on the task queue at once (see [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md) for worker upgrades and `SPLITTER_VERSION`).

2. **Keep X post text out of Temporal Event History (Claim-Check boundary)**
   - Temporal histories are immutable, while X requires deleting stored post text when a post is removed (404).
   - Never pass raw post text, author handles, drafts, founder edits, or follow-up replies through workflow inputs, activity arguments/results, or Signal/Update arguments. Store text in SQLite (`backend/review_docs.py`) and pass only IDs, counts, slot refs, and SHA-256 digests.
   - `backend/tests/test_text_out_of_history.py` verifies zero leakage into event history and disk scrubbing on removal.

3. **Public-repo hygiene & synthetic fixtures**
   - Never commit `.env`, API keys, SQLite databases (`*.db*`), `eval-out/`, or real X posts/handles.
   - Keep all test fixtures (`backend/tests/fixtures/`, `frontend/src/test/fixtures.ts`) completely invented.
   - CI runs a secret scan in `test-backend`.

4. **Read-only X & evidence-gated drafts**
   - The app never posts to X ([ADR-0004](docs/adr/0004-founder-posts-by-hand.md)). Keep X credentials and client methods read-only.
   - Confidence is computed deterministically in code (`backend/config/confidence.py`), never asserted by the model ([ADR-0006](docs/adr/0006-evidence-claim-gate-and-baseline-eval.md)).
   - Product claims in drafts and edits must pass the claim gate (`assembled`) or written claim checker (`written`).

5. **Retry-aware budget accounting**
   - Meter every paid X or LLM call through `backend/budget.py` keyed by activity attempt, and raise non-retryable `ApplicationError`s for terminal conditions like `BudgetExceeded` or `PostRemoved`.
