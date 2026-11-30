"""Tests for SQLite indexing, concurrency, budget precision, review_docs batching/pruning,
and unified card/draft serialization.
"""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import fields
from datetime import datetime, timezone
import logging
import threading
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine, event, func, text

import backend.database as database
from backend.activities.claim_gate_activity import SentenceGateResult as GateSentenceGateResult
from backend.activities.store_activities import (
    GetCardInput,
    StoreCardInput,
    UpdateCardInput,
    _card_dict,
    _card_to_db,
    _get_card_sync,
    _post_removal_recorded,
    _store_card_sync,
    _update_card_sync,
    get_stored_card,
)
from backend.budget import (
    get_today_budget,
    reconcile_inference_tokens,
    reconcile_x_reads,
    release_inference_reservation,
    release_x_reservation,
    reserve_inference_budget,
    reserve_x_budget,
    set_kill_switch,
)
from backend.config import Settings, get_settings
from backend.database import (
    ReviewCardDB,
    ReviewDocDB,
    StoredPostDB,
    _migrate_add_review_card_indexes,
    db_session,
    get_db,
    get_engine,
    get_session_factory,
)
from backend.models import (
    Author,
    Claim,
    ClaimGateResult,
    Draft,
    Evidence,
    FounderMaterial,
    Post,
    ReplyFit,
    ReplyPlan,
    ReviewCard,
    Segment,
    SentenceGateResult,
)
from backend.models.review import draft_to_dict, evidence_to_dict
from backend.models.written import (
    BriefSentence,
    DRAFT_MODE_WRITTEN,
    DrafterHint,
    SentenceCheck,
    TriggerHit,
    VERDICT_SUPPORTED,
    WrittenDraftInfo,
)
from backend.review_docs import (
    EVIDENCE_SLOT,
    RUN_SLOT,
    prune_review_docs,
    save_doc,
    store_posts,
)
from backend.skipped_accounts import (
    MAX_SKIPPED_ACCOUNTS,
    add_skipped_accounts,
    get_skipped_accounts,
    remove_skipped_accounts,
    set_skipped_accounts,
)


def _make_post(post_id: str = "p1", username: str = "alice_dev", text_value: str = "Hello world") -> Post:
    return Post(
        id=post_id,
        text=text_value,
        author=Author(
            id=f"u_{post_id}",
            username=username,
            name="Alice",
            followers_count=25000,
            verified=True,
        ),
        created_at=datetime.now(timezone.utc).isoformat(),
        like_count=40,
        reply_count=12,
        repost_count=5,
        quote_count=2,
        conversation_id=post_id,
        reply_settings="everyone",
    )


def _make_rich_card(workflow_id: str = "review:test:rich", post_id: str = "p1") -> ReviewCard:
    post = _make_post(post_id=post_id)
    claim_seg = Segment(
        kind="claim",
        text="Our product provides automatic failover.",
        source_passage_id="pass_1",
        sentence_index=0,
        phrase_id=None,
    )
    non_claim_seg = Segment(
        kind="non_claim",
        text="Great question.",
        source_passage_id=None,
        sentence_index=None,
        phrase_id="greeting_1",
    )
    legacy_claim = Claim(
        text="Automatic failover",
        cited_passage_ids=["pass_1"],
        quoted_spans=["automatic failover"],
    )
    gate = ClaimGateResult(
        passed=True,
        segments=[non_claim_seg, claim_seg],
        failed_sentences=[("Bad sentence.", "Not supported")],
        reasoning="Verified against brief.",
        draft_text="Great question. Our product provides automatic failover.",
        claims=[legacy_claim],
        failed_claims=[(legacy_claim, "legacy reason")],
    )
    draft = Draft(
        text="Great question. Our product provides automatic failover.",
        segments=[non_claim_seg, claim_seg],
        claim_gate=gate,
        steers_applied=["keep it short"],
        token_count=42,
        model_used="gpt-4o-mini",
        input_tokens=30,
        output_tokens=12,
        plan_conformance_failures=["minor note"],
        mode=DRAFT_MODE_WRITTEN,
        sentence_checks=[
            SentenceCheck(
                sentence="Our product provides automatic failover.",
                passed=True,
                kind="claim",
                reason="",
                kept_segment=False,
                triggers=[TriggerHit(trigger="product_name", match="Our product")],
                checker_flagged=True,
                verdict=VERDICT_SUPPORTED,
                supporting=[BriefSentence(id="b1", text="Automatic failover.", context="Key features")],
            )
        ],
        written=WrittenDraftInfo(
            product_name="Acme",
            product_aliases=["AcmeDB"],
            feature_terms=["failover"],
            brief_sentence_count=3,
            splitter_version=2,
            trigger_rules_version="v1",
            drafter_hints=[DrafterHint(sentence="Our product provides automatic failover.", brief_sentence_ids=["b1"])],
            checker_called=True,
            checker_model="gpt-4o-mini",
            checker_input_tokens=100,
            checker_output_tokens=20,
        ),
    )
    evidence = Evidence(
        post_id=post_id,
        matched_topic="reliability",
        why_it_fits="Directly asks about reliability.",
        confidence_score=0.85,
        confidence_inputs={"lookup_succeeded": 1.0, "replies_open": 1.0},
        founder_materials=[
            FounderMaterial(
                source="product_brief",
                passage="Our product provides automatic failover.",
                relevance="Matches question",
                passage_id="pass_1",
            )
        ],
        draft=draft,
        skip_reason=None,
        reply_fit=ReplyFit(post_kind="question", span_check="ok", rule_version="v2"),
        reply_plan=ReplyPlan(
            reply_type="answer_question",
            target_point="reliability",
            mention_product=True,
            mention_product_reason="Directly relevant",
            model_used="gpt-4o-mini",
        ),
        reply_plan_errors=[],
        reply_plan_attempts=1,
        reply_plan_skip_rule=None,
        draft_mode=DRAFT_MODE_WRITTEN,
        draft_mode_note=None,
        product_url="https://example.com",
    )
    now = datetime.now(timezone.utc).isoformat()
    return ReviewCard(
        workflow_id=workflow_id,
        post=post,
        evidence=evidence,
        status="pending",
        created_at=now,
        updated_at=now,
        edited_text_gate_results=[
            SentenceGateResult(
                sentence="Great question.",
                passed=True,
                kind="non_claim",
                reason="",
                kept_segment=True,
                source_passage_id=None,
                sentence_index=None,
                phrase_id="greeting_1",
            )
        ],
        edited_text_gate_state="passed",
        post_anyway=False,
        post_anyway_failing_sentences=[],
    )


# ---------------------------------------------------------------------------
# 1. backend/database.py: worker-first WAL, busy_timeout, indexes, locking, db_session
# ---------------------------------------------------------------------------


def test_worker_first_get_engine_enables_wal_busy_timeout_and_migrations(tmp_path, monkeypatch):
    """Starting the worker before the API calls get_engine() without init_db():
    WAL mode, busy_timeout, secure_delete, columns (edit_seq, reach), and
    expression indexes must all be active immediately.
    """
    db_path = tmp_path / "worker_first.db"
    # Create a legacy pre-edit_seq, pre-reach review_cards table first
    seed_engine = create_engine(f"sqlite:///{db_path}")
    with seed_engine.connect() as conn:
        conn.execute(text(
            "CREATE TABLE review_cards ("
            "workflow_id VARCHAR PRIMARY KEY, post_data JSON NOT NULL, "
            "evidence_data JSON NOT NULL, status VARCHAR NOT NULL, "
            "created_at VARCHAR NOT NULL, updated_at VARCHAR NOT NULL, "
            "approved_by VARCHAR, posted_url VARCHAR, reply_post_id VARCHAR, "
            "skip_reason VARCHAR, followup_replies JSON, edited_text_gate_results JSON, "
            "edited_text_gate_state VARCHAR, post_anyway BOOLEAN, "
            "post_anyway_failing_sentences JSON)"
        ))
        conn.commit()
    seed_engine.dispose()

    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_path}")
    get_settings.cache_clear()
    if database._engine is not None:
        database._engine.dispose()
    database._engine = None
    database._SessionLocal = None

    engine = get_engine()
    with engine.connect() as conn:
        journal_mode = conn.execute(text("PRAGMA journal_mode")).scalar_one()
        busy_timeout = conn.execute(text("PRAGMA busy_timeout")).scalar_one()
        secure_delete = conn.execute(text("PRAGMA secure_delete")).scalar_one()
        columns = [row[1] for row in conn.execute(text("PRAGMA table_info(review_cards)")).fetchall()]
        indexes = {row[1] for row in conn.execute(text("PRAGMA index_list(review_cards)")).fetchall()}

    assert journal_mode.lower() == "wal"
    assert busy_timeout == 5000
    assert secure_delete == 1
    assert "edit_seq" in columns
    assert "reach" in columns
    assert "ix_review_cards_post_id" in indexes
    assert "ix_review_cards_text_removed" in indexes


def test_explain_query_plan_post_removal_recorded_uses_expression_index():
    """EXPLAIN QUERY PLAN for _post_removal_recorded must use ix_review_cards_post_id."""
    engine = get_engine()
    with db_session() as db:
        db.add(
            ReviewCardDB(
                workflow_id="review:test:idx_1",
                post_data={"id": "post_999", "text": "[removed - post deleted]", "text_removed": True},
                evidence_data={},
                status="skipped",
                created_at="2026-11-29T00:00:00Z",
                updated_at="2026-11-29T00:00:00Z",
            )
        )
        db.commit()

        assert _post_removal_recorded(db, "post_999") is True
        assert _post_removal_recorded(db, "post_other") is False

        # Capture the exact SQL emitted by _post_removal_recorded
        executed_sql = []

        def _capture(conn, cursor, statement, parameters, context, executemany):
            if "review_cards" in statement and statement.lstrip().upper().startswith("SELECT"):
                executed_sql.append((statement, parameters))

        event.listen(engine, "before_cursor_execute", _capture)
        try:
            assert _post_removal_recorded(db, "post_999") is True
        finally:
            event.remove(engine, "before_cursor_execute", _capture)

        assert len(executed_sql) == 1
        stmt, params = executed_sql[0]
        raw_conn = db.connection().connection
        plan_rows = raw_conn.execute(f"EXPLAIN QUERY PLAN {stmt}", params).fetchall()
        plan_text = " ".join(str(row[-1]) for row in plan_rows)
        assert "ix_review_cards_post_id" in plan_text, f"Unexpected query plan: {plan_rows}"
        assert "SCAN review_cards" not in plan_text


def test_review_card_index_migration_tolerates_concurrent_race(tmp_path):
    """_migrate_add_review_card_indexes succeeds even if another process creates
    the index between the check and CREATE INDEX."""
    path = tmp_path / "race_idx.db"
    engine = create_engine(f"sqlite:///{path}")
    database.Base.metadata.create_all(engine)
    real_connect = engine.connect
    raced = {"done": False}

    class RacingConnection:
        def __init__(self, conn):
            self._conn = conn

        def __getattr__(self, name):
            return getattr(self._conn, name)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return self._conn.__exit__(*exc)

        def execute(self, statement, *args, **kwargs):
            if str(statement).startswith("CREATE INDEX") and not raced["done"]:
                raced["done"] = True
                with real_connect() as other:
                    other.execute(
                        text(
                            "CREATE INDEX IF NOT EXISTS ix_review_cards_post_id "
                            "ON review_cards (json_extract(post_data, '$.id'))"
                        )
                    )
                    other.commit()
                from sqlalchemy.exc import OperationalError
                raise OperationalError(str(statement), {}, Exception("index already exists"))
            return self._conn.execute(statement, *args, **kwargs)

    with patch.object(engine, "connect", side_effect=lambda: RacingConnection(real_connect())):
        _migrate_add_review_card_indexes(engine)

    with engine.connect() as conn:
        indexes = {row[1] for row in conn.execute(text("PRAGMA index_list(review_cards)")).fetchall()}
    assert "ix_review_cards_post_id" in indexes
    assert "ix_review_cards_text_removed" in indexes
    engine.dispose()


def test_concurrent_get_engine_and_session_factory_return_singletons(tmp_path, monkeypatch):
    """Concurrent callers to get_engine()/get_session_factory() share one engine and factory."""
    db_path = tmp_path / "concurrent_init.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_path}")
    get_settings.cache_clear()
    if database._engine is not None:
        database._engine.dispose()
    database._engine = None
    database._SessionLocal = None

    barrier = threading.Barrier(8)

    def _init():
        barrier.wait()
        return get_engine(), get_session_factory()

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: _init(), range(8)))

    engines = {id(e) for e, _ in results}
    factories = {id(f) for _, f in results}
    assert len(engines) == 1
    assert len(factories) == 1


def test_db_session_rolls_back_on_error_and_closes():
    """db_session() rolls back uncommitted writes on exception and closes cleanly."""
    with pytest.raises(RuntimeError, match="boom"):
        with db_session() as db:
            db.add(
                StoredPostDB(
                    post_id="rollback_test",
                    post_data={"id": "rollback_test"},
                    stored_at="2026-11-29T00:00:00Z",
                )
            )
            db.flush()
            raise RuntimeError("boom")

    with db_session() as db:
        assert db.get(StoredPostDB, "rollback_test") is None


# ---------------------------------------------------------------------------
# 2. backend/skipped_accounts.py: BEGIN IMMEDIATE atomicity
# ---------------------------------------------------------------------------


def test_skipped_accounts_concurrent_edits_are_atomic():
    """Concurrent add_skipped_accounts / remove_skipped_accounts across threads
    lose no updates because each edit runs in a single BEGIN IMMEDIATE transaction."""
    set_skipped_accounts(["keep_a", "keep_b", "drop_0", "drop_1", "drop_2", "drop_3"])
    added_handles = [f"user_{i:02d}" for i in range(20)]
    removed_handles = [f"drop_{i}" for i in range(4)]

    barrier = threading.Barrier(len(added_handles) + len(removed_handles))

    def _add(handle: str):
        barrier.wait()
        add_skipped_accounts([handle])

    def _remove(handle: str):
        barrier.wait()
        remove_skipped_accounts([handle])

    with ThreadPoolExecutor(max_workers=24) as pool:
        futures = [pool.submit(_add, h) for h in added_handles]
        futures += [pool.submit(_remove, h) for h in removed_handles]
        for fut in futures:
            fut.result()

    final = get_skipped_accounts()
    assert set(final) == {"keep_a", "keep_b", *added_handles}
    assert len(final) == 2 + len(added_handles)


def test_skipped_accounts_failed_add_rolls_back_without_partial_write():
    """Adding past MAX_SKIPPED_ACCOUNTS rolls back cleanly and preserves the list."""
    initial = [f"u{i}" for i in range(MAX_SKIPPED_ACCOUNTS)]
    set_skipped_accounts(initial)
    with pytest.raises(ValueError, match=f"At most {MAX_SKIPPED_ACCOUNTS}"):
        add_skipped_accounts(["overflow_handle"])
    assert get_skipped_accounts() == initial


# ---------------------------------------------------------------------------
# 3. backend/budget.py: Decimal precision, rollback on idempotent early return, kill switch
# ---------------------------------------------------------------------------


def test_budget_no_float_drift_across_repeated_reserve_and_refund_cycles(tmp_path, caplog):
    """Repeated reserve+refund cycles with decimal rates that cause IEEE-754 float
    drift (0.1, 0.005, 1.5e-7, 6e-7) leave exact zero totals and emit no clamp warnings."""
    db_path = tmp_path / "drift.db"
    settings = Settings(
        database_url=f"sqlite:///{db_path}",
        daily_spend_limit_usd=100.0,
        daily_post_read_cap=100000,
        daily_inference_limit_usd=100.0,
        x_post_read_cost=0.1,
        inference_input_token_cost_usd=0.00000015,
        inference_output_token_cost_usd=0.0000006,
        budget_kill_switch=False,
    )

    with patch("backend.config.get_settings", return_value=settings), \
         patch("backend.budget.get_settings", return_value=settings), \
         patch("backend.database.get_settings", return_value=settings):
        if database._engine is not None:
            database._engine.dispose()
        database._engine = None
        database._SessionLocal = None
        get_engine()

        with caplog.at_level(logging.WARNING):
            # 100 full reserve+release cycles for X reads at $0.10/read (0.1*3 = 0.30000000000000004 in binary float)
            for i in range(100):
                _, res_date = reserve_x_budget(
                    reads_needed=3,
                    cost_per_read=0.1,
                    workflow_id="wf-drift-x",
                    workflow_run_id="run-1",
                    activity_id=f"x-{i}",
                    attempt=1,
                )
                release_x_reservation(
                    reserved_reads=3,
                    reservation_date=res_date,
                    workflow_id="wf-drift-x",
                    workflow_run_id="run-1",
                    activity_id=f"x-{i}",
                    cost_per_read=0.1,
                    attempt=1,
                )

            # 100 full reserve+release cycles for inference tokens
            for i in range(100):
                _, res_date = reserve_inference_budget(
                    input_tokens=333,
                    output_tokens=111,
                    workflow_id="wf-drift-inf",
                    workflow_run_id="run-1",
                    activity_id=f"inf-{i}",
                    attempt=1,
                )
                release_inference_reservation(
                    reserved_input=333,
                    reserved_output=111,
                    reservation_date=res_date,
                    workflow_id="wf-drift-inf",
                    workflow_run_id="run-1",
                    activity_id=f"inf-{i}",
                    attempt=1,
                )

        budget = get_today_budget()
        assert budget["x_reads"] == 0
        assert budget["x_cost_usd"] == 0.0
        assert budget["inference_calls"] == 0
        assert budget["inference_cost_usd"] == 0.0
        assert "Zero floor clamped" not in caplog.text

        # Exact cap boundary: 0.1 + 0.2 == 0.3 must NOT trigger false BudgetExceeded
        exact_settings = Settings(
            database_url=f"sqlite:///{db_path}",
            daily_spend_limit_usd=0.3,
            daily_post_read_cap=100,
            x_post_read_cost=0.1,
            budget_kill_switch=False,
        )
        with patch("backend.config.get_settings", return_value=exact_settings), \
             patch("backend.budget.get_settings", return_value=exact_settings):
            reserve_x_budget(1, 0.1)
            reserve_x_budget(2, 0.1)
            assert get_today_budget()["x_cost_usd"] == 0.3


def test_reconcile_idempotent_early_return_calls_rollback():
    """When reconciliation already exists, reconcile_x_reads and reconcile_inference_tokens
    explicitly roll back the BEGIN IMMEDIATE transaction before returning."""
    _, x_date = reserve_x_budget(
        reads_needed=5,
        cost_per_read=0.005,
        workflow_id="wf-idem",
        workflow_run_id="run-1",
        activity_id="act-x",
        attempt=1,
    )
    reconcile_x_reads(5, 3, x_date, "wf-idem", "run-1", "act-x", cost_per_read=0.005, attempt=1)

    _, inf_date = reserve_inference_budget(
        input_tokens=100,
        output_tokens=50,
        workflow_id="wf-idem",
        workflow_run_id="run-1",
        activity_id="act-inf",
        attempt=1,
    )
    reconcile_inference_tokens(100, 50, 80, 40, inf_date, "wf-idem", "run-1", "act-inf", attempt=1)

    rollback_calls = []
    real_get_db = get_db

    def _spy_get_db():
        session = real_get_db()
        real_rollback = session.rollback

        def _tracked_rollback():
            rollback_calls.append(True)
            return real_rollback()

        session.rollback = _tracked_rollback
        return session

    with patch("backend.budget.get_db", side_effect=_spy_get_db):
        reconcile_x_reads(5, 3, x_date, "wf-idem", "run-1", "act-x", cost_per_read=0.005, attempt=1)
        reconcile_inference_tokens(100, 50, 80, 40, inf_date, "wf-idem", "run-1", "act-inf", attempt=1)

    assert len(rollback_calls) == 2


def test_set_kill_switch_uses_begin_immediate():
    """set_kill_switch executes inside BEGIN IMMEDIATE and persists cleanly."""
    statements = []
    engine = get_engine()

    def _capture(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement.strip().upper())

    event.listen(engine, "before_cursor_execute", _capture)
    try:
        set_kill_switch(True)
        set_kill_switch(False)
    finally:
        event.remove(engine, "before_cursor_execute", _capture)

    assert statements.count("BEGIN IMMEDIATE") == 2
    assert get_today_budget()["kill_switch"] is False


# ---------------------------------------------------------------------------
# 4. backend/review_docs.py: batched store_posts removal check & prune_review_docs
# ---------------------------------------------------------------------------


def test_store_posts_batches_removal_checks_across_stored_posts_and_cards():
    """store_posts runs a single batch removal check (UNION) instead of N per-post queries,
    and redacts posts whose removal is recorded on either StoredPostDB or ReviewCardDB."""
    with db_session() as db:
        db.add(
            StoredPostDB(
                post_id="p_removed_stored",
                post_data={"id": "p_removed_stored", "text": "[removed - post deleted]", "text_removed": True},
                stored_at="2026-11-29T00:00:00Z",
            )
        )
        db.add(
            ReviewCardDB(
                workflow_id="review:other:p_removed_card",
                post_data={"id": "p_removed_card", "text": "[removed - post deleted]", "text_removed": True},
                evidence_data={},
                status="skipped",
                created_at="2026-11-29T00:00:00Z",
                updated_at="2026-11-29T00:00:00Z",
            )
        )
        db.commit()

    incoming = [
        _make_post("p_removed_stored", text_value="secret text 1"),
        _make_post("p_removed_card", text_value="secret text 2"),
        *[_make_post(f"p_ok_{i}", text_value=f"normal post {i}") for i in range(15)],
    ]

    removal_queries = []
    engine = get_engine()

    def _capture(conn, cursor, statement, parameters, context, executemany):
        if "review_cards" in statement and statement.lstrip().upper().startswith("SELECT"):
            removal_queries.append((statement, parameters))

    event.listen(engine, "before_cursor_execute", _capture)
    try:
        returned_ids = store_posts(incoming)
    finally:
        event.remove(engine, "before_cursor_execute", _capture)

    assert len(removal_queries) == 1, f"Expected 1 batched removal query, got {len(removal_queries)}"
    stmt, params = removal_queries[0]
    with db_session() as db:
        plan_rows = db.connection().connection.execute(f"EXPLAIN QUERY PLAN {stmt}", params).fetchall()
        plan_text = " ".join(str(row[-1]) for row in plan_rows)
        assert "ix_review_cards_post_id" in plan_text, f"Unexpected query plan: {plan_rows}"
    assert returned_ids == [p.id for p in incoming]

    with db_session() as db:
        stored_1 = db.get(StoredPostDB, "p_removed_stored")
        stored_2 = db.get(StoredPostDB, "p_removed_card")
        stored_ok = db.get(StoredPostDB, "p_ok_0")

        assert stored_1.post_data["text_removed"] is True
        assert "secret text 1" not in str(stored_1.post_data)
        assert "author" not in stored_1.post_data

        assert stored_2.post_data["text_removed"] is True
        assert "secret text 2" not in str(stored_2.post_data)
        assert "author" not in stored_2.post_data

        assert stored_ok.post_data["text"] == "normal post 0"


def test_prune_review_docs_deletes_working_docs_and_keeps_run_marker():
    """prune_review_docs deletes all non-#run documents for a terminal workflow
    while preserving #run and other workflows' documents."""
    wf_target = "review:test:terminal"
    wf_other = "review:test:active"

    with db_session() as db:
        db.add_all([
            ReviewDocDB(
                workflow_id=wf_target,
                slot=RUN_SLOT,
                post_id="p1",
                data={"owner": "run-1", "retired": []},
                updated_at="2026-11-29T00:00:00Z",
            ),
            ReviewDocDB(
                workflow_id=wf_target,
                slot=EVIDENCE_SLOT,
                post_id="p1",
                data={"post_id": "p1"},
                updated_at="2026-11-29T00:00:00Z",
            ),
            ReviewDocDB(
                workflow_id=wf_target,
                slot="draft:1",
                post_id="p1",
                data={"text": "hello"},
                updated_at="2026-11-29T00:00:00Z",
            ),
            ReviewDocDB(
                workflow_id=wf_other,
                slot=EVIDENCE_SLOT,
                post_id="p2",
                data={"post_id": "p2"},
                updated_at="2026-11-29T00:00:00Z",
            ),
        ])
        db.commit()

    deleted = prune_review_docs(wf_target)
    assert deleted == 2
    assert prune_review_docs(wf_target) == 0

    with db_session() as db:
        assert db.get(ReviewDocDB, (wf_target, RUN_SLOT)) is not None
        assert db.get(ReviewDocDB, (wf_target, EVIDENCE_SLOT)) is None
        assert db.get(ReviewDocDB, (wf_target, "draft:1")) is None
        assert db.get(ReviewDocDB, (wf_other, EVIDENCE_SLOT)) is not None


# ---------------------------------------------------------------------------
# 5. Unified serialization, field drift fixes, and SentenceGateResult parity
# ---------------------------------------------------------------------------


def test_sentence_gate_result_models_have_matching_fields():
    """Canonical SentenceGateResult in backend.models.review includes phrase_id
    and matches the fields of claim_gate_activity.SentenceGateResult."""
    model_fields = [(f.name, f.default) for f in fields(SentenceGateResult)]
    gate_fields = [(f.name, f.default) for f in fields(GateSentenceGateResult)]
    assert model_fields == gate_fields

    res = SentenceGateResult(
        sentence="Great question.",
        passed=True,
        kind="non_claim",
        reason="",
        kept_segment=True,
        phrase_id="greeting_1",
    )
    assert res.phrase_id == "greeting_1"


def test_unified_serialization_and_card_to_db_persists_edited_text_gate_state():
    """ReviewCard.to_dict(), _card_to_db(), and _update_card_in_transaction() share
    identical draft/evidence serialization, _card_to_db persists edited_text_gate_state,
    and _get_card_sync() returns the same complete dict as _card_dict()/get_stored_card()."""
    card = _make_rich_card(workflow_id="review:test:unified", post_id="p_unified")

    # 1. ReviewCard.to_dict() and _card_to_db() produce identical evidence & draft dicts
    as_dict = card.to_dict()
    card_db = _card_to_db(card)
    assert card_db.evidence_data == as_dict["evidence"]
    assert card_db.evidence_data == evidence_to_dict(card.evidence)
    assert card_db.evidence_data["draft"] == draft_to_dict(card.evidence.draft)
    assert card_db.edited_text_gate_state == "passed"

    # 2. Store card and verify _get_card_sync() matches get_stored_card() / _card_dict()
    _store_card_sync(StoreCardInput(card=card, idempotency_key="k1"))
    via_get_card = _get_card_sync(GetCardInput(workflow_id=card.workflow_id))
    via_stored = get_stored_card(card.workflow_id)
    assert via_get_card == via_stored
    assert via_get_card["edited_text_gate_state"] == "passed"
    assert via_get_card["edited_text_gate_results"] is not None
    assert via_get_card["edited_text_gate_results"][0]["phrase_id"] == "greeting_1"
    assert via_get_card["post_anyway"] is False
    assert via_get_card["reach"] is not None
    assert "reach_highlighted" in via_get_card
    assert "queue_priority" in via_get_card

    # 3. Update card's draft via _update_card_sync() and confirm identical draft serialization
    card.evidence.draft.text = "Updated draft text."
    card.evidence.draft.steers_applied.append("manual_edit")
    _update_card_sync(
        UpdateCardInput(
            workflow_id=card.workflow_id,
            idempotency_key="k2",
            evidence=card.evidence,
            edited_text_gate_state="failed",
            post_anyway=True,
            post_anyway_failing_sentences=["Updated draft text."],
        )
    )
    updated = _get_card_sync(GetCardInput(workflow_id=card.workflow_id))
    assert updated["evidence"]["draft"] == draft_to_dict(card.evidence.draft)
    assert updated["edited_text_gate_state"] == "failed"
    assert updated["post_anyway"] is True
    assert updated["post_anyway_failing_sentences"] == ["Updated draft text."]
