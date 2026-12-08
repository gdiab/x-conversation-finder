"""
Replay tests for Review workflow.

Per ADR-0003: Temporal replay tests catch non-determinism.
Uses fake adapters so no API keys needed.
"""

import pytest
import uuid
from datetime import datetime, timedelta

from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from backend.workflows.review import ReviewWorkflow, ReviewInput, ReviewConfig
from backend.activities.x_activities import XActivities
from backend.activities.reply_activities import ReplyActivities
from backend.activities.store_activities import store_card, update_card
from backend.activities.claim_gate_activity import claim_gate
from backend.adapters import FakeXClient, FakeReplyAgent
from backend.tests.review_waits import wait_for_card_ready, query_card


@pytest.mark.asyncio
async def test_review_workflow_approve(make_review_input, x_activities, reply_activities):
    """Test Review workflow with approval."""
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(
            env.client,
            task_queue="test",
            workflows=[ReviewWorkflow],
            activities=[
                x_activities.search_recent,
                x_activities.lookup_post, x_activities.fetch_author_thread,
                x_activities.check_followup,
                reply_activities.research_post,
                reply_activities.plan_reply,
                reply_activities.draft_reply,
                claim_gate,
                store_card,
                update_card,
            ],
        ):
            review_input = make_review_input()
            workflow_id = f"review:test:{review_input.post_id}"
            
            handle = await env.client.start_workflow(
                ReviewWorkflow.run,
                review_input,
                id=workflow_id,
                task_queue="test",
            )
            
            await wait_for_card_ready(handle)
            
            card = await query_card(handle)
            assert card["status"] == "pending"
            assert card["evidence"]["post_id"] == review_input.post_id
            
            # Approve
            client_request_id = str(uuid.uuid4())
            await handle.execute_update(
                "approve",
                args=["https://x.com/test/status/999", client_request_id, False]
            )
            
            await env.sleep(1)
            
            # Confirm posted with reply URL (different post ID, same conversation)
            client_request_id = str(uuid.uuid4())
            reply_msg = await handle.execute_update(
                "confirm_posted",
                args=["https://x.com/founder/status/9999", client_request_id]
            )
            assert "Confirmed" in reply_msg
            
            # Skip ahead 3 days for follow-up
            await env.sleep(timedelta(days=3, hours=1))
            
            result = await handle.result()
            assert result == "followup_due"


@pytest.mark.asyncio
async def test_review_workflow_skip(make_review_input, x_activities, reply_activities):
    """Test Review workflow with skip."""
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(
            env.client,
            task_queue="test",
            workflows=[ReviewWorkflow],
            activities=[
                x_activities.search_recent,
                x_activities.lookup_post, x_activities.fetch_author_thread,
                x_activities.check_followup,
                reply_activities.research_post,
                reply_activities.plan_reply,
                reply_activities.draft_reply,
                claim_gate,
                store_card,
                update_card,
            ],
        ):
            review_input = make_review_input()
            workflow_id = f"review:test:{review_input.post_id}_skip"
            
            handle = await env.client.start_workflow(
                ReviewWorkflow.run,
                review_input,
                id=workflow_id,
                task_queue="test",
            )
            
            await wait_for_card_ready(handle)
            
            client_request_id = str(uuid.uuid4())
            await handle.signal(
                "skip",
                args=["Not relevant", client_request_id]
            )
            
            result = await handle.result()
            assert result == "skipped"


@pytest.mark.asyncio
async def test_review_workflow_nudge(make_review_input, x_activities, reply_activities):
    """Test Review workflow with nudge (redraft)."""
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(
            env.client,
            task_queue="test",
            workflows=[ReviewWorkflow],
            activities=[
                x_activities.search_recent,
                x_activities.lookup_post, x_activities.fetch_author_thread,
                x_activities.check_followup,
                reply_activities.research_post,
                reply_activities.plan_reply,
                reply_activities.draft_reply,
                claim_gate,
                store_card,
                update_card,
            ],
        ):
            review_input = make_review_input()
            workflow_id = f"review:test:{review_input.post_id}_nudge"
            
            handle = await env.client.start_workflow(
                ReviewWorkflow.run,
                review_input,
                id=workflow_id,
                task_queue="test",
            )
            
            await wait_for_card_ready(handle)
            
            client_request_id = str(uuid.uuid4())
            new_draft = await handle.execute_update(
                "nudge",
                args=["Make it shorter", client_request_id]
            )
            
            assert len(new_draft) > 0
            
            # Approve
            client_request_id = str(uuid.uuid4())
            await handle.execute_update(
                "approve",
                args=["https://x.com/test/status/999", client_request_id, False]
            )
            
            await env.sleep(1)
            
            # Confirm posted
            client_request_id = str(uuid.uuid4())
            await handle.execute_update(
                "confirm_posted",
                args=["https://x.com/test/status/9999", client_request_id]
            )
            
            # Skip ahead for follow-up
            await env.sleep(timedelta(days=3, hours=1))
            
            result = await handle.result()
            assert result == "followup_due"


@pytest.mark.asyncio
async def test_review_workflow_timeout(make_review_input, x_activities, reply_activities):
    """Test Review workflow expires after 48h."""
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(
            env.client,
            task_queue="test",
            workflows=[ReviewWorkflow],
            activities=[
                x_activities.search_recent,
                x_activities.lookup_post, x_activities.fetch_author_thread,
                x_activities.check_followup,
                reply_activities.research_post,
                reply_activities.plan_reply,
                reply_activities.draft_reply,
                claim_gate,
                store_card,
                update_card,
            ],
        ):
            review_input = make_review_input()
            workflow_id = f"review:test:{review_input.post_id}_timeout"
            
            handle = await env.client.start_workflow(
                ReviewWorkflow.run,
                review_input,
                id=workflow_id,
                task_queue="test",
            )
            
            await env.sleep(timedelta(hours=49))
            
            result = await handle.result()
            assert result == "expired"


@pytest.mark.asyncio
async def test_review_workflow_low_confidence(make_review_input, x_activities, reply_activities):
    """Test Review workflow skips on low confidence."""
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(
            env.client,
            task_queue="test",
            workflows=[ReviewWorkflow],
            activities=[
                x_activities.search_recent,
                x_activities.lookup_post, x_activities.fetch_author_thread,
                x_activities.check_followup,
                reply_activities.research_post,
                reply_activities.plan_reply,
                reply_activities.draft_reply,
                claim_gate,
                store_card,
                update_card,
            ],
        ):
            # The sample post passes every skip rule and scores about 0.96 under
            # confidence rule v2, so only a threshold above that skips it.
            review_input = make_review_input(confidence_threshold=0.99)
            workflow_id = f"review:test:{review_input.post_id}_low_conf"
            
            handle = await env.client.start_workflow(
                ReviewWorkflow.run,
                review_input,
                id=workflow_id,
                task_queue="test",
            )
            
            result = await handle.result()
            assert result == "skipped"


@pytest.mark.asyncio
async def test_review_workflow_approved_not_confirmed(make_review_input, x_activities, reply_activities):
    """Test Review workflow expires to approved_not_confirmed if no confirmation."""
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(
            env.client,
            task_queue="test",
            workflows=[ReviewWorkflow],
            activities=[
                x_activities.search_recent,
                x_activities.lookup_post, x_activities.fetch_author_thread,
                x_activities.check_followup,
                reply_activities.research_post,
                reply_activities.plan_reply,
                reply_activities.draft_reply,
                claim_gate,
                store_card,
                update_card,
            ],
        ):
            review_input = make_review_input()
            workflow_id = f"review:test:{review_input.post_id}_not_confirmed"
            
            handle = await env.client.start_workflow(
                ReviewWorkflow.run,
                review_input,
                id=workflow_id,
                task_queue="test",
            )
            
            await wait_for_card_ready(handle)
            
            # Approve but don't confirm
            client_request_id = str(uuid.uuid4())
            await handle.execute_update(
                "approve",
                args=["https://x.com/test/status/999", client_request_id, False]
            )
            
            # Skip ahead 48h without confirming
            await env.sleep(timedelta(hours=49))
            
            result = await handle.result()
            assert result == "approved_not_confirmed"


@pytest.mark.asyncio
async def test_review_workflow_confirm_posted_invalid_url(make_review_input, x_activities, reply_activities):
    """Test confirm_posted rejects invalid URL."""
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(
            env.client,
            task_queue="test",
            workflows=[ReviewWorkflow],
            activities=[
                x_activities.search_recent,
                x_activities.lookup_post, x_activities.fetch_author_thread,
                x_activities.check_followup,
                reply_activities.research_post,
                reply_activities.plan_reply,
                reply_activities.draft_reply,
                claim_gate,
                store_card,
                update_card,
            ],
        ):
            review_input = make_review_input()
            workflow_id = f"review:test:{review_input.post_id}_invalid_url"
            
            handle = await env.client.start_workflow(
                ReviewWorkflow.run,
                review_input,
                id=workflow_id,
                task_queue="test",
            )
            
            await wait_for_card_ready(handle)
            
            # Approve
            client_request_id = str(uuid.uuid4())
            await handle.execute_update(
                "approve",
                args=["https://x.com/test/status/999", client_request_id, False]
            )
            
            await env.sleep(1)
            
            # Try to confirm with invalid URL
            client_request_id = str(uuid.uuid4())
            from temporalio.client import WorkflowUpdateFailedError
            try:
                await handle.execute_update(
                    "confirm_posted",
                    args=["https://invalid-url.com/foo", client_request_id]
                )
                assert False, "Should have raised WorkflowUpdateFailedError"
            except WorkflowUpdateFailedError as e:
                # Validator should reject bad URL
                error_msg = str(e)
                if e.__cause__:
                    error_msg += " " + str(e.__cause__)
                assert "Invalid X post URL" in error_msg


@pytest.mark.asyncio
async def test_review_workflow_duplicate_approve_ignored(make_review_input, x_activities, reply_activities):
    """Test that duplicate approve requests with same request_id are ignored."""
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(
            env.client,
            task_queue="test",
            workflows=[ReviewWorkflow],
            activities=[
                x_activities.search_recent,
                x_activities.lookup_post, x_activities.fetch_author_thread,
                x_activities.check_followup,
                reply_activities.research_post,
                reply_activities.plan_reply,
                reply_activities.draft_reply,
                claim_gate,
                store_card,
                update_card,
            ],
        ):
            review_input = make_review_input()
            workflow_id = f"review:test:{review_input.post_id}_dup_approve"
            
            handle = await env.client.start_workflow(
                ReviewWorkflow.run,
                review_input,
                id=workflow_id,
                task_queue="test",
            )
            
            await wait_for_card_ready(handle)
            
            # Approve with first request ID
            request_id = str(uuid.uuid4())
            await handle.execute_update(
                "approve",
                args=["https://x.com/test/status/999", request_id, False]
            )
            
            await env.sleep(1)
            
            # Try to approve again with same request ID (should be idempotent)
            await handle.execute_update(
                "approve",
                args=["https://x.com/test/status/999", request_id, False]
            )
            
            await env.sleep(1)
            
            # Query the card to verify it's approved
            card = await query_card(handle)
            assert card["status"] == "approved"


@pytest.mark.asyncio
async def test_review_workflow_claim_gate_regenerate_then_skip(make_review_input, x_activities):
    """
    Test claim gate failure triggers regenerate, then skip after max attempts.
    
    Per R3-B2: This test uses the REAL gate activity with a fake reply agent 
    that generates unsupported claims (not a stub gate).
    """
    from backend.activities.claim_gate_activity import claim_gate
    from backend.ports import ReplyAgentPort
    from backend.activities.reply_activities import ReplyActivities
    from backend.models import Evidence, FounderMaterial, Claim, ClaimGateResult, Draft, ReplyFit
    from typing import Optional
    
    class BadClaimReplyAgent(FakeReplyAgent):  # issue #5: inherits plan()
        """Fake agent that generates unsupported claims for testing."""
        
        async def plan(self, post, evidence, idempotency_key, feedback=None, written=False, related_links=None):
            # issue #5: its drafts carry no claim segment, so plan no product
            # mention, as an observation (an answer without a mention would be
            # skipped by needs_written_drafts); this keeps the test about the
            # claim gate alone.
            from dataclasses import replace
            base = await super().plan(post, evidence, idempotency_key, feedback, written)
            return replace(
                base,
                reply_type="add_observation",
                target_point="Struggling with distributed systems reliability.",
                mention_product=False,
            )
        
        async def research(self, post, topic, product_brief, idempotency_key) -> Evidence:
            """Generate fake evidence."""
            evidence = Evidence(
                post_id=post.id,
                matched_topic=topic,
                why_it_fits="Post discusses relevant topics.",
                confidence_score=0.85,
                confidence_inputs={"topic_match_strength": 0.9},
                # Issue #4: research proposes reply features; these pass the skip rules
                reply_fit=ReplyFit(
                    post_kind="question",
                    brief_problem_span="How do you folks handle eventual consistency?",
                    in_others_thread=False,
                    is_vendor_post=False,
                ),
                founder_materials=[
                    FounderMaterial(
                        source="product_brief",
                        passage="Our platform is designed for reliability.",
                        relevance="high",
                        passage_id="passage_0",
                    )
                ],
            )
            return evidence
        
        async def draft(self, evidence, steer=None, idempotency_key=None, plan=None, max_chars=280) -> Evidence:
            """Generate draft with invalid segment structure (has text field on non_claim)."""
            from backend.models import Segment
            
            # QA R13: Per Architect decision 3, non_claim segments must have phrase_id only, NO text
            # This will fail gate validation because it has a text field
            segments = [
                Segment(
                    text="We guarantee 99.99% uptime with zero downtime.",
                    kind="non_claim",  # Invalid: non_claim with text field instead of phrase_id
                )
            ]
            draft_text = segments[0].text
            
            unsupported_claim = Claim(
                text="We guarantee 99.99% uptime with zero downtime",
                cited_passage_ids=["passage_0"],
                quoted_spans=["reliability"],  # Spans exist but don't support the numbers
            )
            
            evidence.draft = Draft(
                text=draft_text,
                segments=segments,
                claim_gate=ClaimGateResult(
                    passed=True,
                    segments=segments,
                    failed_sentences=[],
                    reasoning="Gate not yet run",
                    claims=[unsupported_claim],
                    failed_claims=[],
                ),
                steers_applied=[steer] if steer else [],
                token_count=len(draft_text.split()),
                model_used="bad-claim-agent",
            )
            return evidence
    
    bad_agent = BadClaimReplyAgent()
    bad_reply_activities = ReplyActivities(bad_agent)
    
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(
            env.client,
            task_queue="test",
            workflows=[ReviewWorkflow],
            activities=[
                bad_reply_activities.research_post,
                bad_reply_activities.plan_reply,
                bad_reply_activities.draft_reply,
                claim_gate,  # Use REAL claim gate (R3-B2)
                store_card,
                update_card,
                x_activities.lookup_post, x_activities.fetch_author_thread,
                x_activities.check_followup,
            ],
        ):
            review_input = make_review_input()
            workflow_id = f"review:test:{review_input.post_id}_claim_fail"
            
            handle = await env.client.start_workflow(
                ReviewWorkflow.run,
                review_input,
                id=workflow_id,
                task_queue="test",
            )
            
            # Wait for workflow to complete (should skip after 2 failed attempts)
            result = await handle.result()
            assert result == "skipped"
            
            # Query the card to verify final status
            card = await query_card(handle)
            assert card["status"] == "skipped"
            # Skip reason includes gate failure details
            assert "not enough evidence" in card["skip_reason"].lower()
            # QA R13: New architecture - segments must not have text field
            # The gate now rejects non_claim segments with text field (phrase_id only)
            assert "phrase_id" in card["skip_reason"].lower() or "text" in card["skip_reason"].lower()
            
            # Verify failed sentences are recorded in evidence
            assert card["evidence"]["draft"] is not None
            failed_sentences = card["evidence"]["draft"]["claim_gate"]["failed_sentences"]
            assert len(failed_sentences) >= 1  # At least one sentence failed
            # Verify all failures are recorded with reasons (not truncated to display summary)
            for failure in failed_sentences:
                assert "sentence" in failure
                assert "reason" in failure
                assert len(failure["sentence"]) > 0
                # QA R13: Segment structure validation failure message
                assert "phrase_id" in failure["reason"].lower() or "text" in failure["reason"].lower()
            # Verify this is more than what's in skip_reason (which is capped at 3 with 30 char limit)
            assert card["skip_reason"] is not None


@pytest.mark.asyncio
async def test_review_workflow_gate_fail_redraft_fail_skipped_full_evidence(make_review_input, x_activities):
    """
    QA r9 item 3c: Workflow-level test: gate fails, redraft, gate fails again,
    Review ends skipped with all failed sentences stored and no pending card shown.
    """
    from backend.activities.claim_gate_activity import claim_gate
    from backend.ports import ReplyAgentPort
    from backend.activities.reply_activities import ReplyActivities
    from backend.models import Evidence, FounderMaterial, Segment, ClaimGateResult, Draft, ReplyFit
    from typing import Optional
    
    class AlwaysFailingClaimAgent(FakeReplyAgent):  # issue #5: inherits plan()
        """Agent that generates drafts with valid composition that fail the gate."""
        
        def __init__(self):
            self.draft_call_count = 0
        
        async def research(self, post, topic, product_brief, idempotency_key) -> Evidence:
            """Generate fake evidence with a passage."""
            evidence = Evidence(
                post_id=post.id,
                matched_topic=topic,
                why_it_fits="Post discusses relevant topics.",
                confidence_score=0.85,
                confidence_inputs={"topic_match_strength": 0.9},
                # Issue #4: research proposes reply features; these pass the skip rules
                reply_fit=ReplyFit(
                    post_kind="question",
                    brief_problem_span="How do you folks handle eventual consistency?",
                    in_others_thread=False,
                    is_vendor_post=False,
                ),
                founder_materials=[
                    FounderMaterial(
                        source="product_brief",
                        passage="Our platform is designed for reliability.",
                        relevance="high",
                        passage_id="passage_0",
                    )
                ],
            )
            return evidence
        
        async def draft(self, evidence, steer=None, idempotency_key=None, plan=None, max_chars=280) -> Evidence:
            """
            Generate draft with valid composition that fails gate at insertion.
            
            QA R15: Valid composition [opener.hi, claim with out-of-range sentence_index].
            Composition rules pass, but claim insertion fails with per-sentence reason.
            """
            self.draft_call_count += 1
            from backend.models import Segment
            
            # Valid composition: opener + claim
            # The claim has out-of-range sentence_index (passage has 1 sentence, index 0)
            segments = [
                Segment(
                    kind="non_claim",
                    phrase_id="opener.hi",  # Valid opener
                ),
                Segment(
                    kind="claim",
                    source_passage_id="passage_0",
                    sentence_index=99,  # Out of range - passage only has 1 sentence at index 0
                ),
            ]
            
            # No draft_text yet - gate will fail during insertion
            evidence.draft = Draft(
                text="",
                segments=segments,
                claim_gate=ClaimGateResult(
                    passed=True,
                    segments=segments,
                    failed_sentences=[],
                    reasoning="Gate not yet run",
                ),
                steers_applied=[steer] if steer else [],
                token_count=0,
                model_used="failing-agent",
            )
            return evidence
    
    failing_agent = AlwaysFailingClaimAgent()
    failing_activities = ReplyActivities(failing_agent)
    
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(
            env.client,
            task_queue="test",
            workflows=[ReviewWorkflow],
            activities=[
                failing_activities.research_post,
                failing_activities.plan_reply,
                failing_activities.draft_reply,
                claim_gate,
                store_card,
                update_card,
                x_activities.lookup_post, x_activities.fetch_author_thread,
                x_activities.check_followup,
            ],
        ):
            from dataclasses import replace
            from backend.review_docs import load_post
            review_input = make_review_input()
            # A different post (issue #23: stored, as a search would)
            review_input = make_review_input(post=replace(load_post(review_input.post_id), id="1002"))
            workflow_id = f"review:test:1002_multi_fail"
            
            handle = await env.client.start_workflow(
                ReviewWorkflow.run,
                review_input,
                id=workflow_id,
                task_queue="test",
            )
            
            # Wait for workflow to complete (should skip after 2 failed attempts)
            result = await handle.result()
            assert result == "skipped"
            
            # Query the card to verify final status (workflow memory)
            card = await query_card(handle)
            assert card["status"] == "skipped"
            
            # QA R15: Verify failed sentence with per-sentence failure reason
            # Valid composition [opener.hi, claim with out-of-range sentence_index]
            # Gate fails during claim insertion with specific reason
            assert card["evidence"]["draft"] is not None
            failed_sentences = card["evidence"]["draft"]["claim_gate"]["failed_sentences"]
            assert len(failed_sentences) == 1
            assert failed_sentences[0]["sentence"] == "[claim segment]"
            assert "sentence_index out of range" in failed_sentences[0]["reason"]
            
            # Verify full evidence is stored for each failed sentence
            for failure in failed_sentences:
                assert "sentence" in failure
                assert "reason" in failure
                assert len(failure["sentence"]) > 0
                assert len(failure["reason"]) > 0
            
            # Verify card status is skipped, not pending
            assert card["status"] == "skipped"
            assert "not enough evidence" in card["skip_reason"].lower()
            
            # QA R15: Verify exactly 2 draft_reply calls (initial + 1 redraft)
            assert failing_agent.draft_call_count == 2
            
            # QA R16: Assert PERSISTED card from DB (not just workflow memory)
            from backend.database import ReviewCardDB, get_db
            db = get_db()
            try:
                persisted_card = db.query(ReviewCardDB).filter(
                    ReviewCardDB.workflow_id == workflow_id
                ).first()
                
                # Verify card was persisted
                assert persisted_card is not None, "Card should be persisted to DB"
                assert persisted_card.status == "skipped", "Persisted card status should be skipped"
                
                # Verify full evidence is in persisted card, including failed sentences
                assert persisted_card.evidence_data is not None
                assert persisted_card.evidence_data["draft"] is not None
                persisted_failed_sentences = persisted_card.evidence_data["draft"]["claim_gate"]["failed_sentences"]
                assert len(persisted_failed_sentences) == 1
                assert persisted_failed_sentences[0]["sentence"] == "[claim segment]"
                assert "sentence_index out of range" in persisted_failed_sentences[0]["reason"]
                
                # Verify skip_reason is persisted
                assert persisted_card.skip_reason is not None
                assert "not enough evidence" in persisted_card.skip_reason.lower()
            finally:
                db.close()


@pytest.mark.asyncio
async def test_review_workflow_confirm_posted_with_post_1005(x_activities, reply_activities, product_brief):
    """Test confirm_posted works with post 1005 (not just 1001)."""
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(
            env.client,
            task_queue="test",
            workflows=[ReviewWorkflow],
            activities=[
                x_activities.search_recent,
                x_activities.lookup_post, x_activities.fetch_author_thread,
                x_activities.check_followup,
                reply_activities.research_post,
                reply_activities.plan_reply,
                reply_activities.draft_reply,
                claim_gate,
                store_card,
                update_card,
            ],
        ):
            # Use post 1005 specifically
            from backend.models import Post, Author
            post = Post(
                id="1005",
                text="Enterprise reliability challenges: how do you solve them?",
                author=Author(
                    id="author_1005",
                    username="enterprise_dev",
                    name="Enterprise Dev",
                    followers_count=30000,
                    verified=True,
                ),
                created_at="2026-11-21T00:00:00Z",
                like_count=100,
                reply_count=20,
                repost_count=50,
                quote_count=10,
                conversation_id="1005",
                in_reply_to_user_id=None,
                reply_settings="everyone",
                url="https://x.com/enterprise_dev/status/1005",
            )
            
            review_input = ReviewInput(
                post=post,
                account="test",
                topic="reliability",
                product_brief=product_brief,
                config=ReviewConfig(
                    review_timeout_hours=1,
                    followup_delay_days=3,
                    followup_delay_seconds=8,
                    activity_timeout_medium_sec=30,
                    activity_timeout_long_sec=60,
                    activity_max_attempts=2,
                    claim_gate_max_attempts=2,
                ),
            )
            
            workflow_id = "review:test:1005_confirm"
            
            handle = await env.client.start_workflow(
                ReviewWorkflow.run,
                review_input,
                id=workflow_id,
                task_queue="test",
            )
            
            await wait_for_card_ready(handle)
            
            # Approve
            client_request_id = str(uuid.uuid4())
            await handle.execute_update(
                "approve",
                args=["https://x.com/test/status/999", client_request_id, False]
            )
            
            await env.sleep(1)
            
            # Confirm posted with a reply ID > 1001 (fake client maps to conversation 1005)
            client_request_id = str(uuid.uuid4())
            await handle.execute_update(
                "confirm_posted",
                args=["https://x.com/founder/status/10005", client_request_id]
            )
            
            # Should work without error - fake client maps post 10005 to conversation 1005


@pytest.mark.asyncio
async def test_review_workflow_url_validation_on_approve_and_confirm(make_review_input, x_activities, reply_activities):
    """Approve rejects non-https posted_url; confirm_posted enforces https:// on x.com or twitter.com."""
    from temporalio.client import WorkflowUpdateFailedError

    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(
            env.client,
            task_queue="test",
            workflows=[ReviewWorkflow],
            activities=[
                x_activities.search_recent,
                x_activities.lookup_post, x_activities.fetch_author_thread,
                x_activities.check_followup,
                reply_activities.research_post,
                reply_activities.plan_reply,
                reply_activities.draft_reply,
                claim_gate,
                store_card,
                update_card,
            ],
        ):
            review_input = make_review_input()
            workflow_id = f"review:test:{review_input.post_id}_url_validation"
            handle = await env.client.start_workflow(
                ReviewWorkflow.run,
                review_input,
                id=workflow_id,
                task_queue="test",
            )
            await wait_for_card_ready(handle)

            # Reject dangerous / non-https posted_url on approve
            for bad_posted_url in (
                "javascript:alert(1)",
                "http://x.com/test/status/999",
                "data:text/html,hi",
                "not-a-url",
            ):
                with pytest.raises(WorkflowUpdateFailedError) as exc_info:
                    await handle.execute_update(
                        "approve",
                        args=[bad_posted_url, str(uuid.uuid4()), False],
                    )
                assert exc_info.value.cause.type == "InvalidRequest"

            # Empty posted_url is still allowed
            await handle.execute_update("approve", args=["", str(uuid.uuid4()), False])
            await env.sleep(1)

            # Reject non-X domains, non-https, and javascript: URLs on confirm_posted
            for bad_reply_url in (
                "javascript:/status/9999",
                "https://evil.com/founder/status/9999",
                "https://x.com.evil.com/founder/status/9999",
                "http://x.com/founder/status/9999",
                "https://x.com/founder/status/9999extra",
            ):
                with pytest.raises(WorkflowUpdateFailedError) as exc_info:
                    await handle.execute_update(
                        "confirm_posted",
                        args=[bad_reply_url, str(uuid.uuid4())],
                    )
                assert exc_info.value.cause.type == "InvalidRequest"

            # Valid twitter.com / mobile.x.com status URL with query string succeeds
            reply_msg = await handle.execute_update(
                "confirm_posted",
                args=["https://mobile.twitter.com/founder/status/9999?s=20", str(uuid.uuid4())],
            )
            assert "Confirmed reply 9999" in reply_msg


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [False, True], ids=["text_free", "legacy"])
async def test_confirm_posted_accepts_only_a_direct_reply_by_the_account(make_review_input, reply_activities, legacy):
    """X gives every post in a thread the root's conversation_id. When the
    target is itself a reply, the founder's reply shares the root's id, and so
    does every other post in the thread: confirm_posted accepts only a post
    whose replied_to parent is the target and whose author is the account."""
    from dataclasses import replace
    from temporalio.client import WorkflowUpdateFailedError
    from backend.models import Author, Post

    def thread_post(post_id, replied_to_id, username="test", conversation_id="1000"):
        return Post(
            id=post_id,
            text=f"Post {post_id}",
            author=Author(id=f"u_{username}", username=username, name=username, followers_count=100),
            created_at="2026-11-29T00:00:00Z",
            like_count=0,
            reply_count=0,
            repost_count=0,
            quote_count=0,
            conversation_id=conversation_id,
            replied_to_id=replied_to_id,
        )

    # The target replies to the thread root 1000
    target = replace(thread_post("2000", "1000", username="alice_dev"),
                     text="Struggling with distributed systems reliability. How do you folks handle eventual consistency?")
    posts = {
        "2000": target,
        "3000": thread_post("3000", "2000", username="Test"),  # the founder's reply (handle case differs)
        "3100": thread_post("3100", "1000"),  # the account's sibling reply to the root
        "3200": thread_post("3200", "2000", username="someone_else"),  # someone else's reply to the target
        "3300": thread_post("3300", None, conversation_id="3300"),  # not a reply at all
    }

    class ThreadedXClient(FakeXClient):
        async def lookup_post(self, post_id: str):
            return posts.get(post_id)

    x_acts = XActivities(ThreadedXClient())
    review_input = make_review_input(post=target, legacy=legacy)

    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(
            env.client,
            task_queue="test",
            workflows=[ReviewWorkflow],
            activities=[
                x_acts.search_recent,
                x_acts.lookup_post, x_acts.fetch_author_thread,
                x_acts.check_followup,
                reply_activities.research_post,
                reply_activities.plan_reply,
                reply_activities.draft_reply,
                claim_gate,
                store_card,
                update_card,
            ],
        ):
            handle = await env.client.start_workflow(
                ReviewWorkflow.run,
                review_input,
                id=f"review:test:threaded_target_2000_{'legacy' if legacy else 'text_free'}",
                task_queue="test",
            )
            await wait_for_card_ready(handle)

            await handle.execute_update(
                "approve",
                args=["https://x.com/test/status/3000", str(uuid.uuid4()), False],
            )
            await env.sleep(1)

            for post_id, expected in [
                ("3100", "is not a reply to target post 2000 (it replies to post 1000)"),
                ("3200", "by this watch's account @test"),
                ("3300", "(it replies to no post)"),
            ]:
                with pytest.raises(WorkflowUpdateFailedError) as exc_info:
                    await handle.execute_update(
                        "confirm_posted",
                        args=[f"https://x.com/test/status/{post_id}", str(uuid.uuid4())],
                    )
                assert expected in str(exc_info.value.cause), post_id

            # Uppercase path segment (the validator accepts any case)
            msg = await handle.execute_update(
                "confirm_posted",
                args=["https://X.com/Test/STATUS/3000", str(uuid.uuid4())],
            )
            assert msg == "Confirmed reply 3000"
            history = await handle.fetch_history()

    if not legacy:
        # issue #23: the other author's handle never entered the history
        assert b"someone_else" not in history.to_json().encode()


# ---------- confirm_posted: histories recorded before the direct-reply check ----------

FIXTURES = __import__("pathlib").Path(__file__).parent / "fixtures"
# Recorded on main 9da2078 (synthetic data, identities and stack traces
# scrubbed): a text-free Review whose target 2000 replies in thread 1000.
# The founder's reply 3000 carries conversation_id 1000, so main's check
# rejected the confirm; the Review stayed approved and running until its
# confirm wait ended ("approved_not_confirmed").
REJECTED_THREAD_CONFIRM = (
    "review_history_main_9da2078_text_free_rejected_thread_confirm.json",
    "review:test:2000_main_9da2078_rejected_thread_confirm",
)
# Recorded on main d296ec3: a confirm main accepted, then the follow-up
CONFIRMED_FOLLOWUP = (
    "review_history_main_d296ec3_text_free_assembled_followup.json",
    "review:test:1001_main_d296ec3_assembled",
)


def _with_confirm_lookup_fields(fixture, fields):
    """The fixture's history with fields added to its confirm lookup's result."""
    import base64
    import json as json_module
    from temporalio.client import WorkflowHistory

    name, workflow_id = fixture
    data = json_module.loads((FIXTURES / name).read_text())
    scheduled = {}
    changed = 0
    for event in data["events"]:
        attrs = event.get("activityTaskScheduledEventAttributes")
        if attrs:
            [arg] = attrs["input"]["payloads"]
            scheduled[event["eventId"]] = json_module.loads(base64.b64decode(arg["data"]))
        attrs = event.get("activityTaskCompletedEventAttributes")
        if attrs and ":confirm:" in scheduled.get(attrs["scheduledEventId"], {}).get("idempotency_key", ""):
            [result] = attrs["result"]["payloads"]
            value = {**json_module.loads(base64.b64decode(result["data"])), **fields}
            result["data"] = base64.b64encode(json_module.dumps(value).encode()).decode()
            changed += 1
    assert changed == 1
    return WorkflowHistory.from_json(workflow_id, json_module.dumps(data))


def _fixture_history(fixture):
    from temporalio.client import WorkflowHistory

    name, workflow_id = fixture
    return WorkflowHistory.from_json(workflow_id, (FIXTURES / name).read_text())


@pytest.mark.asyncio
@pytest.mark.parametrize("fixture", [REJECTED_THREAD_CONFIRM, CONFIRMED_FOLLOWUP], ids=["rejected", "confirmed"])
async def test_confirms_recorded_before_the_direct_reply_check_replay(fixture):
    """Without the patch marker in the history, confirm_posted takes main's
    conversation_id comparison, so neither a rejected confirm (no card write
    after it) nor an accepted one (a card write, then the follow-up) changes
    the commands on replay."""
    from temporalio.worker import Replayer

    await Replayer(workflows=[ReviewWorkflow]).replay_workflow(_fixture_history(fixture))


@pytest.mark.asyncio
@pytest.mark.parametrize("fixture", [REJECTED_THREAD_CONFIRM, CONFIRMED_FOLLOWUP], ids=["rejected", "confirmed"])
async def test_control_the_direct_reply_check_without_its_patch_breaks_those_replays(fixture, monkeypatch):
    """Positive control: taking the new check on those histories (patched()
    forced True for its id) fails the replay, so the replays above test the
    patch. The rejected history (its confirm lookup given the fields the
    patched lookup returns) would schedule update_card where the recorded
    confirm failed; the confirmed one fails its reply's check (the recorded
    lookup has no replied_to id) where the recorded confirm wrote the card."""
    from temporalio import workflow as temporal_workflow
    from temporalio.worker import Replayer, UnsandboxedWorkflowRunner
    from backend.workflows import review as review_module

    real_patched = temporal_workflow.patched

    def forced(patch_id):
        if patch_id == review_module.CONFIRM_DIRECT_REPLY_PATCH_ID:
            return True
        return real_patched(patch_id)

    monkeypatch.setattr(review_module.workflow, "patched", forced)
    history = _fixture_history(fixture)
    if fixture is REJECTED_THREAD_CONFIRM:
        # The new check accepts only what X now reports for the reply (its
        # replied_to parent and author verdict); give the recorded lookup
        # those fields, so the unmodified check accepts and schedules update_card
        history = _with_confirm_lookup_fields(
            fixture, {"replied_to_id": "2000", "by_author_account": True}
        )
    # Unsandboxed, so the patches above reach the workflow class (the sandbox
    # imports the workflow module afresh)
    result = await Replayer(
        workflows=[ReviewWorkflow], workflow_runner=UnsandboxedWorkflowRunner()
    ).replay_workflow(history, raise_on_replay_failure=False)
    assert result.replay_failure is not None
    assert "nondetermin" in f"{type(result.replay_failure).__name__} {result.replay_failure}".lower()


@pytest.mark.asyncio
async def test_a_watch_without_an_account_confirms_no_reply(make_review_input, x_activities, reply_activities):
    """Nothing to check the reply's author against: the confirm is refused,
    not waved through."""
    from temporalio.client import WorkflowUpdateFailedError

    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(
            env.client,
            task_queue="test",
            workflows=[ReviewWorkflow],
            activities=[
                x_activities.lookup_post, x_activities.fetch_author_thread, x_activities.check_followup,
                reply_activities.research_post, reply_activities.plan_reply, reply_activities.draft_reply,
                claim_gate, store_card, update_card,
            ],
        ):
            review_input = make_review_input(account="  ")
            handle = await env.client.start_workflow(
                ReviewWorkflow.run, review_input, id="review:blank:1001", task_queue="test",
            )
            await wait_for_card_ready(handle)
            await handle.execute_update("approve", args=["https://x.com/test/status/999", str(uuid.uuid4()), False])
            with pytest.raises(WorkflowUpdateFailedError) as exc_info:
                await handle.execute_update(
                    "confirm_posted", args=["https://x.com/test/status/9999", str(uuid.uuid4())]
                )
            assert "has no X account" in str(exc_info.value.cause)


@pytest.mark.parametrize("url,expected", [
    ("https://x.com/test/status/3000", "3000"),
    ("https://X.COM/Test/STATUS/3000?s=20", "3000"),
    ("https://x.com/i/web/status/3000/photo/1", "3000"),
    # The id in the validated path, not one in the query
    ("https://x.com/test/STATUS/3000?next=/status/456", "3000"),
    ("https://x.com/test/status/3000?ref=/status/9", "3000"),
])
def test_the_patched_reply_id_parse_reads_the_validated_path(url, expected):
    from backend.workflows.review import X_POST_URL_RE, _reply_post_id_from_url

    assert X_POST_URL_RE.match(url)
    assert _reply_post_id_from_url(url, validated_path=True) == expected


def test_the_unpatched_reply_id_parse_is_mains():
    """Replays of histories recorded before the patch: main's first
    case-sensitive /status/<id> match (main's validator required one)."""
    from backend.workflows.review import _reply_post_id_from_url

    assert _reply_post_id_from_url("https://x.com/STATUS/1/status/2", validated_path=False) == "2"
    assert _reply_post_id_from_url("http://example.com/a/status/7?x", validated_path=False) == "7"


@pytest.mark.parametrize("validated_path", [True, False])
def test_the_reply_id_parse_fails_only_the_update(validated_path):
    from temporalio.exceptions import ApplicationError
    from backend.workflows.review import _reply_post_id_from_url

    with pytest.raises(ApplicationError):
        _reply_post_id_from_url("https://x.com/test/posts/3000", validated_path=validated_path)
