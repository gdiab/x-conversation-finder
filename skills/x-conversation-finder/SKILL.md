---
name: x-conversation-finder
description: Find relevant X posts, manage topic watches, inspect evidence-gated reply drafts, nudge or edit drafts through the claim gate, and hand off pre-filled X Web Intent reply links using the headless `xcf` CLI.
---

# X Conversation Finder (Headless Agent Skill)

Use the `xcf` CLI (or `python -m backend.cli` from the repository root) to find relevant conversations on X and prepare verified reply drafts without using the web UI.

Always pass `--json` when calling `xcf` programmatically so responses and errors are structured JSON.

## Non-Negotiable Safety Rules (ADR-0004 & ADR-0006)

1. **Never auto-post or silently approve.** This tool is read-only on X by design. Do **not** call `xcf reviews approve` or `--post-anyway` unless the user explicitly asks you to record an approval for a specific review and provides (or confirms) the posted URL.
2. **Respect the claim gate.** Every product claim in a draft must pass the claim gate (`assembled` or `written`). Use `xcf reviews nudge` or `xcf reviews edit` to refine drafts, and surface any gate failures clearly to the user.
3. **Never leak removed posts.** If an endpoint returns `post_removed` or a card shows `post.text_removed: true`, stop acting on that card and omit its post/draft text.
4. **Watch the daily spend cap.** Check `xcf budget --json` before starting new watches or running many nudges.

## Prerequisites & Health Check

Verify the local API, Temporal server, and SQLite database are ready first:

```bash
xcf health --json
```

- Exit `0`: ready (`"status": "ok"`).
- Exit `1`: degraded (`temporal_connected: false` or `database_ok: false`).
- Exit `2`: API unreachable at `$XCF_API_URL` (default `http://127.0.0.1:8000`). Ask the user to start the headless stack with `xcf up` (or `./scripts/run-headless.sh`), which runs Temporal, worker, and API together.

If running via MCP instead of shell CLI, start the zero-dependency stdio MCP server with `xcf-mcp` (or `python -m backend.mcp_server`). All `xcf_*` tools mirror the CLI below; `xcf_approve_review` and `xcf_confirm_posted` are disabled unless `--allow-approve` / `XCF_MCP_ALLOW_APPROVE=true` is explicitly enabled.

## Core Agent Workflow

### 1. Manage Topic Watches

```bash
# List running and recently failed watches
xcf watch list --json

# Inspect a single watch
xcf watch show "watch:<account>:<topic>" --json

# Start a new topic watch
xcf watch start \
  --account "<handle>" \
  --topic "<topic>" \
  --query "<x search query>" \
  --product-name "<Product Name>" \
  --product-url "https://example.com" \
  --product-brief "<founder-authored product brief>" \
  --alias "<optional alias>" \
  --key-feature "<optional short feature term>" \
  --related-link "https://example.com/blog/post <optional one-line note on what it covers>" \
  --json

# Stop a running watch (required before changing a watch's brief or product settings)
xcf watch stop "watch:<account>:<topic>" --json
```

For ad-hoc discovery without leaving a 3-hour polling watch running:

```bash
# One-shot search that fans out deduplicated Review workflows and exits
xcf search once \
  --account "<handle>" \
  --topic "<topic>" \
  --query "<x search query>" \
  --product-name "<Product Name>" \
  --product-url "https://example.com" \
  --product-brief "<founder-authored product brief>" \
  --max-results 10 \
  --json

# Start an on-demand review for one specific X post URL or numeric post ID
xcf reviews start "https://x.com/<author>/status/<post_id>" \
  --account "<handle>" \
  --topic "<topic>" \
  --product-name "<Product Name>" \
  --product-url "https://example.com" \
  --product-brief "<founder-authored product brief>" \
  --json
```

Related links (`--related-link`, repeatable, at most 8): a draft that names the product ends with the one whose note fits the post, instead of the product URL.

Tip: Use `xcf brief suggest <product_url> --json` to propose founder-checkable brief additions from a product page (check `xcf brief cost --json` first if needed).

### 2. Find Pending Posts & Curate Drafts

List pending reviews ordered by queue priority (confidence + reach) in compact mode:

```bash
xcf reviews list --status pending --sort priority --limit 10 --json
```

Useful filters: `--account <handle>`, `--topic <substring>`, `--min-confidence 0.7`, `--offset <n>`, `--full` (for complete evidence/thread details).

Inspect a specific card in full (including author thread, reply plan, and claim-gate checks):

```bash
xcf reviews show "review:<account>:<post_id>" --json
```

### 3. Refine or Triage Drafts

```bash
# Ask the drafter to revise a draft and re-run the claim gate
xcf reviews nudge "review:<account>:<post_id>" "Make it shorter and less salesy" --json

# Directly edit a draft (re-runs the claim gate)
xcf reviews edit "review:<account>:<post_id>" "New draft text here" --json

# Skip an irrelevant candidate
xcf reviews skip "review:<account>:<post_id>" "Off-topic announcement" --json
```

### 4. Hand Off Verified Drafts to the User

For each recommended post, fetch the verified draft and pre-filled X Web Intent URL:

```bash
xcf reviews open "review:<account>:<post_id>" --no-browser --json
```

Present a concise shortlist to the user containing:
- Target post author, summary/text, and `post_url`
- Confidence & reach highlight + why it fits
- Verified `draft_text` (and claim-gate status)
- Pre-filled 1-click `reply_intent_url` (`https://x.com/intent/post?in_reply_to=...&text=...`)

If the user posts a reply on X and gives you their posted reply URL, record it to start the 3-day follow-up check:

```bash
xcf reviews approve "review:<account>:<post_id>" "<posted_reply_url>" --confirm --json
```

### 5. Skip Noisy Accounts

```bash
xcf skipped list --json
xcf skipped add "@noisy_bot" --json
xcf skipped remove "noisy_bot" --json
```

## Handling Error Codes

When `xcf` exits with code `1`, stderr contains JSON `{"status_code", "code", "detail", ...}`:

- `not_ready` / `busy` (`409`): workflow is still preparing or processing another mutation — retry after a short pause.
- `draft_changed` (`409`): draft changed since last read — re-fetch with `reviews show` or `reviews open`.
- `post_removed` (`409`): target post was deleted on X — drop it from recommendations.
- `post_anyway_required` (`409`): edited text failed the claim gate (lists `failing_sentences`) — nudge/edit to fix or show the failing sentences to the user before ever using `--post-anyway`.
- `rejected` (`422`): redraft failed the claim gate or reply URL was not a direct reply to the target post.
- `budget_exceeded` (`429`): daily spend cap reached — report `xcf budget --json` and stop making paid calls.
