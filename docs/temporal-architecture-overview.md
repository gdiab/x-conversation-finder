# Using Temporal for an Evidence-Gated, Human-in-the-Loop AI Workflow

*Architecture overview of `x-conversation-finder` — a Python + Temporal backend and TypeScript review app.*

---

## 1. What the App Does

`x-conversation-finder` helps a founder find relevant conversations on X where they can genuinely contribute—without becoming an automated reply bot.

Given a product brief, a set of topics/queries, and the founder's X account, the system:

1. **Continuously watches topics on X** via pay-per-use polling under a strict daily spend cap.
2. **Evaluates each candidate post** with an evidence trail:
   - Fetches the post and surrounding author thread.
   - Applies deterministic reply-fit rules and **computes confidence in code** from evidence shape (the LLM proposes features, never its own score).
   - Plans the reply (reply type, quoted target point, whether mentioning the product is even appropriate).
3. **Drafts and verifies replies against founder-authored material**:
   - Supports two draft modes behind `DRAFT_MODE`: **`assembled`** (the model picks only verbatim founder sentences and fixed phrase IDs; code assembles the text) and **`written`** (the model writes prose, and an independent claim-checker verifies every product claim against the brief).
   - Failed drafts get one feedback-steered redraft; a second failure ends cleanly as `skipped: not enough evidence`.
4. **Pauses for human review in a TypeScript web UI**:
   - The founder reviews the post, evidence trail, claim-gate results, and draft side-by-side.
   - They can **Edit** (which re-gates their text), **Nudge** (steer an LLM redraft such as *"shorter"* or *"less salesy"* and re-gate it), **Skip**, or **Approve**.
   - **The app never posts to X.** The X credential is read-only by construction. Approving means *"copy this and open X."*
5. **Confirms and follows up days later**:
   - After posting manually, the founder pastes their reply URL. The app verifies via X lookup that it is a direct reply to the target post by the watched account, sleeps for 3 days, and then checks for follow-up replies to resurface in the UI.

---

## 2. Why Temporal Fits This Domain

The domain is a natural fit for durable execution rather than stateless job queues or static DAGs:

- **Long-lived, stateful entities** spanning hours to days (topic watchers that run indefinitely; per-post reviews that live for up to ~7 days across human waits and follow-up timers).
- **Interactive human-in-the-loop concurrency** (a user editing, nudging, approving, or double-clicking while LLM/X activities are in flight).
- **Unreliable, metered external APIs** (X API rate limits/404s + paid LLM inference requiring strict per-attempt budget accounting).
- **Hard compliance constraints** (X's removal duty requires deleting stored post text if a post returns 404—which creates an interesting tension with immutable workflow histories).

Keeping the LLM behind a plain activity port (`ReplyAgentPort` / `ClaimCheckerPort`) lets Temporal own durability, concurrency, timers, and state transitions, while the LLM stays stateless and swappable.

---

## 3. Architecture at a Glance

```mermaid
flowchart TD
    UI["Review UI (TypeScript)"] <-->|"HTTP / JSON"| API["FastAPI (backend/api.py)"]
    API <-->|"gRPC: Start / Update / Signal / Query"| TS["Temporal Server\n(queue: x-conversation-finder)"]
    TS --> W["Python Worker (backend/worker.py)\nWorkflows + Injected Activities"]

    subgraph TW ["TopicWatch Workflow — id: watch:{account}:{topic}"]
        TW1["1. search_recent (since_id)\nstores posts in SQLite, returns IDs"] --> TW2["2. Filter seen_post_ids\n& fan out child Reviews"]
        TW2 --> TW3["3. wait_condition(stop, 3h)\n(pauses on BudgetExceeded)"]
        TW3 -->|"Loops up to 100x"| TW1
        TW3 -->|"After 100 iterations"| TW4["4. continue_as_new()\ncarries since_id + seen IDs"]
    end

    W --> TW
    TW2 -->|"start_child_workflow (ABANDON)\ndeduped by Workflow ID"| R1

    subgraph RW ["Review Workflow — id: review:{account}:{post_id}"]
        R1["Phase A: AI Pipeline (Activities)\nresearch_post → fetch_author_thread → plan_reply\n→ draft_reply + claim_gate / written_check"]
        R1 -->|"low confidence / gate fail / 404"| RSkip["store_card (skipped)"]
        R1 -->|"store_card (pending)"| R2["Phase B: Human Pause\nwait_condition(approved | skipped, 48h)\nValidated Updates: edit · nudge · approve\nSignal: skip · Query: get_card"]
        R2 -->|"48h timeout"| RExp["update_card (expired)"]
        R2 -->|"approve() verified"| R3["Phase C: Post-Publish\nwait_condition(confirm_posted, 48h)\n→ asyncio.sleep(3 days) → check_followup"]
    end

    subgraph DATA ["Claim-Check Data Boundary"]
        H["Temporal Event History (Immutable)\nIDs, SHA-256 digests, counts, slot refs only"]
        DB["SQLite (Mutable / Redactable)\nX post text, drafts, edits, follow-up replies\n404 → redact + secure_delete + WAL checkpoint"]
    end

    RW -.-> H
    W -.-> DB
```

---

## 4. Notable Temporal Patterns in the Codebase

### A. Two-Tier Entity Pattern + Free Deduplication
- **`TopicWatch`** (`backend/workflows/topic_watch.py`, ID `watch:{account}:{topic}`) runs a durable polling loop using `workflow.wait_condition(lambda: self.stop_requested, timeout=...)` so a `stop` signal wakes it immediately mid-sleep. If the daily X spend cap is hit (`BudgetExceeded`, non-retryable `ApplicationError`), it logs and sleeps until the next poll instead of failing the watcher. After 100 iterations, it calls `workflow.continue_as_new(...)` carrying only `since_id` and the last 1,000 seen post IDs.
- **`Review`** (`backend/workflows/review.py`, ID `review:{account}:{post_id}`) is spawned with `ParentClosePolicy.ABANDON` so stopping or restarting a watch never terminates active reviews. Because the workflow ID is deterministic per `(account, post_id)`, **Temporal itself deduplicates posts discovered by overlapping topic watches** via `WorkflowAlreadyStartedError`.

### B. Interactive Human-in-the-Loop via Validated `@workflow.update`s
Instead of fire-and-forget Signals, user-facing mutations (`approve`, `edit`, `nudge`, `confirm_posted`) are Temporal **Updates** paired with `@update.validator` functions (`skip` and `stop` remain Signals; `get_card` is a Query):

- **Typed rejections before history mutation:** Validators raise non-retryable `ApplicationError`s with structured error types (`NotReady`, `Busy`, `DraftChanged`, `PostAnywayRequired`, `PostRemoved`, `InvalidState`, `InvalidRequest`) that FastAPI translates directly to HTTP status codes and UI prompts—no string parsing.
- **Concurrency control across `await` boundaries:** Because `edit`, `nudge`, and `approve` (which re-fetches the target post on X before approving) all await activities, in-flight counters (`_edit_in_flight_count`, `_nudge_in_flight_count`, `_approve_in_flight_count`) let validators reject conflicting actions while another mutation is running.
- **Optimistic concurrency & stale-write prevention:** `approve` accepts an `expected_draft` SHA-256 digest so the founder can never accidentally approve a draft that changed underneath them. Concurrent edits use a monotonic `_edit_seq` passed to `update_card` so a slow earlier write cannot overwrite a newer one.
- **Per-handler idempotency:** Every Signal and Update tracks `client_request_id` in its own dedupe set—and explicitly discards the ID on exception so a failed attempt (e.g., an invalid reply URL or failed nudge gate) re-executes cleanly on retry.
- **Deadline race handling:** If the 48h review timeout fires while an `approve` re-fetch is mid-flight, `_wait_for_decision` drains `_approve_in_flight_count == 0` before checking whether the decision won at the deadline—preventing Temporal from abandoning a 404 redaction mid-run.

### C. Claim-Check ("Text-Out-of-History") for Deletion Compliance
X's API rules require deleting stored post text when a post is removed (404 on re-fetch). Because Temporal's Event History is immutable, putting X post text—or LLM drafts that quote it—into workflow inputs, activity payloads, or Update arguments would permanently retain deleted user content.

To solve this, `TopicWatch` and `Review` run in a **text-free Claim-Check mode**:
- `search_recent` writes posts to SQLite and returns only `post_id`s to `TopicWatch`.
- `Review` receives `post=None, post_id=...`. Every activity (`research_post`, `plan_reply`, `draft_reply`, `claim_gate`, `check_written_draft`, `check_followup`) reads and writes text via named SQLite slots (`backend/review_docs.py`) and returns compact summary dataclasses (`ResearchSummary`, `DraftSummary`, `GateSummary`, `PostLookup`) containing only IDs, booleans, counts, and SHA-256 digests.
- For `edit` and `nudge`, FastAPI stores the user's text in SQLite *first* and passes only a `text_ref = {"slot", "sha256"}` into the Temporal Update.
- An automated test (`backend/tests/test_text_out_of_history.py`) injects a unique synthetic marker into the post, author handle, drafts, edits, nudges, and follow-up replies, runs the full workflow, **base64-decodes every payload in the fetched Temporal Event History**, and asserts zero occurrences—plus verifies SQLite `secure_delete` + WAL checkpoint leaves zero trace on disk after a 404.

### D. Replay Discipline & Time-Skipping Tests
- **10 `workflow.patched()` guards** (9 in `ReviewWorkflow`, 1 in `TopicWatchWorkflow`) preserve replay compatibility across schema and behavior evolutions (adding the reply-plan step, author-thread fetch, target re-fetch on approve, direct-reply validation, pausing on budget exhaustion, etc.).
- **22 recorded JSON workflow history fixtures** (`backend/tests/fixtures/`) spanning previous `main` commits are replayed in CI via Temporal's `Replayer`.
- Full multi-day workflows (48h expiry, 3-day follow-up sleep, 100-iteration Continue-As-New) execute in milliseconds using `WorkflowEnvironment.start_time_skipping()` across a 1,000+ test suite with fake adapters injected in `backend/worker.py`.

### E. Retry-Aware Spend Accounting
Activities separate transient network/provider errors (retried by Temporal) from terminal business errors (`BudgetExceeded`, `PostRemoved`, non-retryable `ApplicationError`s). In `backend/budget.py`, atomic SQLite spend reservations key on `activity.info().attempt`: if a worker crashes after sending a paid X/LLM request and Temporal retries the activity, attempt 2 creates a fresh reservation rather than silently reusing attempt 1's, preventing runaway spend under at-least-once execution.

---

## 5. Why Temporal Over Alternatives (For This Use Case)

- **vs. Cron + DB state machine:** Avoids hand-rolling sweeper jobs, lease locks, expiry columns, and retry queues across a 5-day lifecycle. Everything lives in one readable async function.
- **vs. Task queues (Celery / BullMQ / SQS):** Queues handle stateless retries well, not single-owner stateful actors with validated concurrent RPCs (`Update`) and multi-day timers.
- **vs. DAG orchestrators / Step Functions:** Poor fit for unbounded entity loops (`TopicWatch` + Continue-As-New) and interactive human steering loops; Python + `pytest` time-skipping beats YAML/ASL state machines for local dev velocity.
- **vs. AI agent frameworks (LangGraph, etc.):** Great for short graphs, not battle-tested distributed execution engines for multi-day timers, workflow-ID deduplication, validated concurrent Updates, and replay-tested deploys.

---

## 6. Current Limitations & Questions for a Temporal Insider

This is currently a single-worker, SQLite-backed MVP—not a high-throughput cluster—so the interesting parts are correctness and modeling rather than scale. A few genuine tradeoffs we ran into where a Temporal insider's perspective would be super valuable:

1. **`workflow.patched()` sprawl vs. Worker Versioning:** `backend/workflows/review.py` has grown to ~2,400 lines largely because it carries 9 `workflow.patched()` guards plus dual code paths for legacy (pre-text-free) vs. text-free histories. Would you move to Worker Versioning / Build IDs at this stage so old workflows drain on old workers and new code stays clean?
2. **Claim-Check vs. Payload Codec (crypto-shredding):** For X's deletion requirement, we kept all post text out of history via Claim-Check instead of per-post encrypted payloads with key deletion. In practice, which pattern do you see teams happier with long-term?
3. **`TopicWatch` loop + Continue-As-New vs. Temporal Schedules:** We kept the explicit sleep loop + Continue-As-New partly because `since_id` and `seen_post_ids` carry cleanly across iterations (and it handles `BudgetExceeded` pauses inline). Would you switch this to a Schedule backed by external cursor storage in production?
4. **Small Python SDK ergonomics we hit along the way:**
   - Raising a plain `ValueError` inside an Update handler body (vs. validator) retries the workflow task indefinitely instead of rejecting the Update—so we standardized on non-retryable `ApplicationError`.
   - `str`-Enums serialized awkwardly across the activity boundary (decoding as char lists), so activity payloads use plain string literals.
