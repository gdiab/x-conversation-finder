# x-conversation-finder

Given a product brief, a product URL, and a few topics, this finds X posts where the founder could join the conversation, with an evidence trail for why each fits, a draft reply verified against the founder's own material, and a review app where the founder approves, edits, skips, or steers each draft. The founder posts by hand from their own account; the product never posts. The backend is Python on Temporal (durable watches, validated updates, signals, timers); the review app is TypeScript + React.

## What's Implemented

- **Temporal workflows**: Long-lived `TopicWatch` workflows (polling with `since_id`, skipped-accounts filtering, budget-pause retry, Continue-As-New) and per-post `Review` workflows (validated updates, 48h expiry, post-confirmation follow-up timer).
- **Evidence, planning & drafting**: Computed confidence from evidence shape, full long posts (`note_tweet`) and author-thread fetching, pre-draft reply planning, two draft modes behind `DRAFT_MODE` (`assembled` and `written`), automatic product URL appending, and SSRF-guarded brief suggestions from the product page.
- **Real & fake adapters with budget controls**: Read-only X API v2 client (`HttpXClient`) and OpenAI-compatible inference/checker adapters (`PlainReplyAgent`, `PlainClaimChecker`), plus fake adapters for zero-key local runs and testing. Daily X and inference spend caps with per-attempt ledger accounting.
- **Privacy & X removal compliance**: Claim-check boundary keeping post text out of immutable Temporal event histories, target-post re-fetch on approve, and cross-account SQLite scrubbing when a post is removed.
- **TypeScript Review UI**: Review queue ordered by confidence + reach (with high-reach highlighting), collapsed and detail views styled with `@outpost/ds`, Approve / Confirm Posted / Skip / Edit / Nudge actions, Start Watch form with brief suggestions, and global skipped-accounts management.
- **Testing & CI**: Backend unit/replay/integration tests (`pytest`), frontend tests (Vitest + React Testing Library), isolated fake-adapter E2E scripts, and offline evaluation harnesses.

## Quick Start

### Prerequisites

- Python 3.11+
- Node.js 22.22.2+ (required by `jsdom` 30 for frontend tests)
- Temporal CLI

### Installation

```bash
# Install Temporal CLI
brew install temporal  # macOS
# or download from https://github.com/temporalio/cli/releases

# Install backend dependencies
pip install -r backend/requirements.txt

# Copy environment template
cp .env.example .env

# Install frontend dependencies
cd frontend
npm install
```

By default, the worker uses fake adapters (`X_CLIENT_ADAPTER=fake`, `REPLY_AGENT_ADAPTER=fake`), so you can run locally without API keys. To use real X and OpenAI APIs, set `X_CLIENT_ADAPTER=real` (with `X_BEARER_TOKEN`) and `REPLY_AGENT_ADAPTER=plain` (with `OPENAI_API_KEY`) in `.env`.

### Running Locally

Run the worker and API commands from the **repository root** so `backend.*` imports, `.env`, and the SQLite database path resolve correctly:

```bash
# Terminal 1: Start Temporal dev server (localhost:7233, Web UI at http://localhost:8233)
temporal server start-dev

# Terminal 2: Start worker (from repo root)
python -m backend.worker

# Terminal 3: Start API (from repo root, http://localhost:8000)
python -m backend.api

# Terminal 4: Start UI (http://localhost:3000)
cd frontend
npm run dev
```

Then open `http://localhost:3000` to use the review UI.

### Headless CLI, MCP Server & Agent Usage

You can start the entire headless backend (Temporal dev server if not already running, worker, and API) with a single command and drive everything from the CLI or an MCP-compatible agent:

```bash
# Install the `xcf` and `xcf-mcp` console scripts into your virtualenv (optional; `python -m backend.cli` and `python -m backend.mcp_server` also work directly)
pip install -e . --no-deps

# Start Temporal (if needed), worker, and API together in one terminal
xcf up
# or: ./scripts/run-headless.sh

# Check readiness & budget
xcf health --json
xcf budget --json

# Manage long-lived watches OR run ad-hoc one-shot search / single-post review
xcf watch list --json
xcf watch start --account founder --topic "distributed systems" --query "distributed systems reliability" \
  --product-name "Acme Relay" --product-url "https://example.com/relay" \
  --product-brief "Acme Relay delivers webhooks reliably." --json
xcf watch stop "watch:founder:distributed systems" --json

xcf search once --account founder --topic "distributed systems" --query "distributed systems reliability" \
  --product-name "Acme Relay" --product-url "https://example.com/relay" \
  --product-brief "Acme Relay delivers webhooks reliably." --json
xcf reviews start "https://x.com/<author>/status/<post_id>" --account founder --topic "distributed systems" \
  --product-name "Acme Relay" --product-url "https://example.com/relay" \
  --product-brief "Acme Relay delivers webhooks reliably." --json

# Triage pending reviews, steer drafts, and open a pre-filled X Web Intent reply composer
xcf reviews list --status pending --sort priority --limit 10 --json
xcf reviews nudge "review:founder:<post_id>" "Make it shorter" --json
xcf reviews open "review:founder:<post_id>" --copy

# After posting manually on X, approve and confirm to start the 3-day follow-up check
xcf reviews approve "review:founder:<post_id>" "https://x.com/founder/status/<reply_id>" --confirm

# Run the zero-dependency stdio MCP server (for Claude Desktop, Cursor, T3 Code, etc.)
xcf-mcp
```

By default, `xcf-mcp` omits `xcf_approve_review` and `xcf_confirm_posted` to preserve [ADR-0004](docs/adr/0004-founder-posts-by-hand.md); pass `--allow-approve` (or set `XCF_MCP_ALLOW_APPROVE=true`) to opt in.

An agent skill for Claude Code, Codex, Antigravity, and other CLI agents lives at [skills/x-conversation-finder/SKILL.md](skills/x-conversation-finder/SKILL.md).

## Architecture

See [Temporal Architecture Overview](docs/temporal-architecture-overview.md) for the full diagram and durable-execution patterns.

### Workflows

- **TopicWatch** (`watch:{account}:{topic}`): Long-lived workflow (one per topic) that polls X search on an interval, tracks `since_id`, filters globally skipped accounts, fans out deduplicated `Review` workflows, pauses cleanly when daily budgets are hit, accepts a `stop` signal, and uses Continue-As-New.
- **Review** (`review:{account}:{post_id}`): One per post. Runs research → author thread fetch → reply plan → draft + claim check, then pauses up to 48h with validated updates (`approve`, `edit`, `nudge`), signal (`skip`), and query (`get_card`). After approval, waits up to 48h for `confirm_posted` (verifying a direct reply by the watched account), sleeps 3 days, and runs `check_followup`.

### Evidence, Confidence & Draft Modes

Per ADR-0006:
- Confidence is **computed in code from evidence shape**, never asserted by the model.
- Reach is computed separately from post engagement and author followers for queue ordering and highlighting without affecting confidence or eligibility.
- Every product claim must be supported by founder material (claim gate); "not enough evidence" is a valid skip reason.
- Two draft modes behind `DRAFT_MODE` (2026-11-24 amendment): `assembled` (default; fixed phrases plus at most one verbatim brief sentence) and `written` (the model writes free text, and its product claims are checked against the brief by code and an independent checker call). See [Development Guide](docs/DEVELOPMENT.md), "Draft modes".

### The Founder Posts by Hand (ADR-0004)

The system never posts to X; X credentials are read-only by design. Approve means:
1. Approve the draft in the UI (the backend re-fetches the target post first to verify it has not been removed)
2. Copy the draft and post it manually on X
3. Paste the posted reply URL back to confirm (`confirm_posted`), starting the 3-day follow-up check

## Testing

### Backend Unit & Replay Tests

```bash
cd backend
pytest -v
```

Runs the unit and Temporal replay test suite with fake adapters (no API keys or running Temporal server needed).

### Temporal Integration Tests

With `temporal server start-dev` running:

```bash
cd backend
pytest -v -m integration
```

### Frontend Tests

```bash
cd frontend
npm test
```

Runs Vitest + React Testing Library tests against mocked API responses (requires Node.js 22.22.2+).

### End-to-End Scripts

From the repository root (each script starts and stops its own isolated Temporal server, worker, API, and SQLite database using fake adapters):

```bash
bash scripts/e2e-test.sh
bash scripts/e2e-full.sh
bash scripts/e2e-review-direct.sh
```

Offline evaluation harnesses (`scripts/redraft_harness.py` and `scripts/research_harness.py`) are also documented in [Development Guide](docs/DEVELOPMENT.md).

## Documentation

- [Temporal Architecture Overview](docs/temporal-architecture-overview.md) - Workflow diagram and durable-execution patterns
- [Development Guide](docs/DEVELOPMENT.md) - Detailed setup, draft modes, budget accounting, and feature specs
- [Contributing](CONTRIBUTING.md) - PR workflow and codebase invariants
- [ADRs](docs/adr/README.md) - Architecture decisions (0001–0006 and amendments)
- [Proposal](docs/proposal.md) - Original vision

## Security

This repo is **PUBLIC**. Never commit:
- API keys or `.env` files
- Real X data or handles from real posts
- Credentials of any kind

Use `.env.example` as a template and keep secrets in `.env` (gitignored).

## What's Next

- Blind live comparison of `assembled` vs `written` drafts on stored evidence (ADR-0006 switch criterion 3)
- Agent Kit adapter behind `ReplyAgentPort` (ADR-0003)
- Persistent multi-user database (SQLite → Postgres)
