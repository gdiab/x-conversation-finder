# Changelog

All notable changes to `x-conversation-finder` will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- **Related links (issue #65)**: a watch can list up to 8 related links, each with a one-line note. The reply plan picks the one that fits a post, and a draft that names the product ends with it instead of the Product URL (Start Watch form, API, `xcf --related-link`, MCP `related_links`).

### Changed
- **Founder voice in drafts (issue #67)**: with a brief sentence such as "We build <product>.", the product sentence reads "In <product>, which we build, <feature>.", on the topic of the picked related link; the first sentence adds a point instead of judging the post; a draft gets its link only when a product-claim sentence names the product or uses "we".

## [0.1.0] - 2026-12-05

First single-user, headless + UI release of `x-conversation-finder`.

### Added
- **Durable Temporal workflows**:
  - `TopicWatch` workflow (`watch:{account}:{topic}`) with `since_id` tracking, global skipped-accounts filtering, daily budget pause/resume, transient search error retries and warnings, `stop` signal, and Continue-As-New.
  - `Review` workflow (`review:{account}:{post_id}`) with full long-post (`note_tweet`) + author-thread fetching, deterministic evidence-computed confidence, pre-draft reply planning, claim-gated drafting (`assembled` and `written` modes behind `DRAFT_MODE`), validated Temporal Updates (`approve`, `edit`, `nudge`, `confirm_posted`), 48h expiry, and 3-day follow-up check.
- **Claim-Check & X removal compliance**:
  - Post text, author handles, drafts, founder edits, and follow-up replies stay out of immutable Temporal Event Histories via SQLite working slots (`backend/review_docs.py`).
  - Target-post re-fetch on approve and cross-account redaction + SQLite `secure_delete` + WAL checkpoint when a post is removed.
- **Headless API, CLI, Runner & MCP Server**:
  - `GET /api/health` readiness endpoint (SQLite + Temporal + active adapters).
  - `GET /api/watches/{workflow_id}` and `POST /api/watches/{workflow_id}/stop` (supporting percent-encoded topics with punctuation).
  - `GET /api/reviews` filtering (`status`, `account`, `topic`, `min_confidence`), sorting (`priority`, `newest`, `confidence`), pagination (`offset`, `limit`, `X-Total-Count`), `compact=true` mode, and `ETag`/`304`.
  - `GET /api/reviews/{workflow_id}/reply-intent` returning the verified draft and a pre-filled X Web Intent reply URL (`https://x.com/intent/post?in_reply_to=...&text=...`).
  - `POST /api/reviews/start` (on-demand single-post review) and `POST /api/search/once` (one-shot search + review fan-out without starting a persistent watch), both budget-metered and text-out-of-history compliant.
  - `xcf` headless CLI (`backend/cli.py`, console script via `pyproject.toml`) with `--json`, deterministic exit codes, and `xcf reviews open` for 1-click manual posting.
  - `xcf up` / `scripts/run-headless.sh` single-command local supervisor for Temporal, worker, and API with health-wait and clean shutdown.
  - Zero-dependency stdio MCP server (`xcf-mcp` / `python -m backend.mcp_server`) with ADR-0004 gating (`xcf_approve_review` and `xcf_confirm_posted` disabled unless `--allow-approve` / `XCF_MCP_ALLOW_APPROVE=true`).
  - Agent skill documentation at `skills/x-conversation-finder/SKILL.md`.
- **Review Web UI (TypeScript + React)**:
  - Queue ordered by confidence + reach with high-reach highlighting, collapsed cards with detail view styled with `@outpost/ds`, Approve / Confirm Posted / Skip / Edit / Nudge actions, 1-click `Reply on X →` Web Intent link, Start Watch form with SSRF-guarded brief suggestions, and global skipped-accounts management.
- **Real & fake adapters with spend controls**:
  - Read-only X API v2 client (`HttpXClient`) and OpenAI-compatible adapters (`PlainReplyAgent`, `PlainClaimChecker`, `PlainBriefSuggester`), plus zero-key fake adapters for local runs and testing.
  - Retry-aware daily X and inference spend caps with Decimal precision (`backend/budget.py`).
