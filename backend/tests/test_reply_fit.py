"""
Issue #4: decide whether to reply before drafting; confidence separates posts.

The fixture (fixtures/reply_fit_posts.json) holds synthetic posts modeled on
the kinds of post in the first live runs, with the features a research model
would propose for each. The research "model" is a stub OpenAI client that
returns those features as JSON-mode content (a bare JSON object string), the
shape the real API returns with response_format={"type": "json_object"}.
"""

import json
import statistics
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from backend.activities.claim_gate_activity import claim_gate
from backend.activities.reply_activities import ReplyActivities
from backend.adapters import FakeReplyAgent
from backend.adapters.plain_reply_agent import PlainReplyAgent, parse_reply_fit
from backend.config.confidence import CONFIDENCE_RULE_VERSION, CONFIDENCE_THRESHOLD, POST_KINDS
from backend.activities.store_activities import (
    DeletePostTextInput,
    StoreCardInput,
    _delete_post_text_sync,
    _store_card_sync,
    get_all_cards,
    store_card,
    update_card,
)
from backend.gate.reply_fit import assess_reply_fit, check_span, thread_position, verify_materials
from backend.models import Author, Evidence, FounderMaterial, Post, ReplyFit, ReviewCard
from backend.workflows.review import ReviewWorkflow
from backend.tests.review_waits import wait_for_card_ready, query_card

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "reply_fit_posts.json").read_text())
NOW = datetime.fromisoformat(FIXTURE["now"])
BRIEF = FIXTURE["product_brief"]
TOPIC = FIXTURE["topic"]

MATERIALS = [{
    "source": "product_brief",
    "passage": "Our product records what each coding agent did in one durable ledger.",
    "relevance": "Tracks agent work",
}]


class JsonModeCompletions:
    """Stub of chat.completions returning a bare JSON object string, as JSON mode does."""

    def __init__(self, payload: dict):
        self.payload = payload
        self.calls = []

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        assert kwargs.get("response_format") == {"type": "json_object"}
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(self.payload)))],
            usage=SimpleNamespace(prompt_tokens=300, completion_tokens=80),
        )


def make_post(item: dict) -> Post:
    return Post(
        id=item["id"],
        text=item["text"],
        author=Author(
            id=f"u_{item['id']}",
            username=f"synthetic_{item['id']}",
            name="Synthetic Poster",
            followers_count=item["followers"],
        ),
        created_at=(NOW - timedelta(hours=item["hours_ago"])).isoformat(),
        like_count=0,
        reply_count=0,
        repost_count=0,
        quote_count=0,
        conversation_id=item.get("conversation_id", item["id"]),
        in_reply_to_user_id=item.get("in_reply_to_user_id"),
        reply_settings=item.get("reply_settings", "everyone"),
    )


async def research_and_assess(item: dict) -> tuple[Evidence, JsonModeCompletions]:
    payload = {
        "matched_topic": TOPIC,
        "why_it_fits": "Synthetic.",
        "founder_materials": MATERIALS,
        **item["model"],
    }
    completions = JsonModeCompletions(payload)
    agent = PlainReplyAgent(
        openai_client=SimpleNamespace(chat=SimpleNamespace(completions=completions)),
        require_budget_meter=False,
    )
    post = make_post(item)
    evidence = await agent.research(post, TOPIC, BRIEF, "key")
    return assess_reply_fit(evidence, post, BRIEF, now=NOW), completions


# --- fixture: skip rules and threshold ---------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("item", FIXTURE["posts"], ids=[p["id"] for p in FIXTURE["posts"]])
async def test_fixture_post_outcome(item):
    evidence, _ = await research_and_assess(item)
    expect = item["expect"]

    assert evidence.reply_fit.skip_rule == expect["skip_rule"], (item["label"], evidence.skip_reason)
    if expect["skip_rule"]:
        assert evidence.skip_reason, "a skip must record its reason"
    else:
        assert evidence.skip_reason is None

    passes = evidence.skip_reason is None and evidence.confidence_score >= CONFIDENCE_THRESHOLD
    assert passes == expect["passes"], (item["label"], evidence.confidence_score)
    assert evidence.reply_fit.rule_version == CONFIDENCE_RULE_VERSION
    if evidence.reply_fit.span_check != "ok":
        assert evidence.reply_fit.brief_problem_span is None
    else:
        assert evidence.reply_fit.brief_problem_span in item["text"]


@pytest.mark.asyncio
async def test_fixture_covers_the_live_failure_kinds():
    """Promos, roundups, an explainer in another thread, a launch and an essay all skip."""
    by_label = {p["label"]: p for p in FIXTURE["posts"]}
    must_skip = [
        "vendor promo with a discount",
        "event promo, not the poster's product",
        "daily tool-update roundup that ends with a question",
        "weekly link roundup",
        "explainer inside someone else's thread",
        "competitor launch post",
        "pricing and economics essay",
        "news about a model release",
    ]
    for label in must_skip:
        evidence, _ = await research_and_assess(by_label[label])
        assert evidence.skip_reason, label


@pytest.mark.asyncio
async def test_confidence_spreads_across_fixture():
    """v1 put every fixture post in 0.79-0.96; v2 must spread them out."""
    scores = [(await research_and_assess(item))[0].confidence_score for item in FIXTURE["posts"]]

    assert max(scores) - min(scores) >= 0.6
    assert statistics.pstdev(scores) >= 0.2
    assert sum(1 for s in scores if s >= 0.85) <= len(scores) // 4

    passing = [
        item for item in FIXTURE["posts"] if item["expect"]["passes"]
    ]
    passing_scores = [(await research_and_assess(item))[0].confidence_score for item in passing]
    assert max(passing_scores) - min(passing_scores) >= 0.2, "passing posts are ranked, not tied"


@pytest.mark.asyncio
async def test_research_prompt_asks_for_features_not_a_strength():
    evidence, completions = await research_and_assess(FIXTURE["posts"][0])

    prompt = completions.calls[0]["messages"][1]["content"]
    assert "topic_match_strength" not in prompt
    for key in ("post_kind", "post_problem_quote", "in_others_thread", "is_vendor_post"):
        assert key in prompt
    for kind in POST_KINDS:
        assert kind in prompt
    assert "topic_match_strength" not in evidence.confidence_inputs


@pytest.mark.asyncio
async def test_model_typed_numbers_are_ignored():
    """A model that still sends topic_match_strength or a confidence gets no say."""
    item = dict(FIXTURE["posts"][0])
    base, _ = await research_and_assess(item)
    item["model"] = {**item["model"], "topic_match_strength": 0.01, "confidence": 0.01}
    typed, _ = await research_and_assess(item)
    assert typed.confidence_score == base.confidence_score


# --- code checks of the proposed features ------------------------------------

POST_TEXT = "Our agents keep “forgetting” what they did &amp; nobody can tell who changed what."


@pytest.mark.parametrize("span,expected", [
    ("nobody can tell who changed what", "ok"),
    ("  nobody can tell who changed what.  ", "ok"),  # surrounding whitespace is dropped
    ('"nobody can tell who changed what"', "ok"),  # one pair of wrapping quotes is dropped
    ("\u201cnobody can tell who changed what\u201d", "ok"),
    ("keep \u201cforgetting\u201d what they did", "ok"),  # exact copy of the post's curly quotes
    # The span must be exact: no case, spacing, quote, entity or punctuation changes.
    ("NOBODY CAN TELL who changed what", "not_in_post"),
    ("nobody can tell  who changed what", "not_in_post"),
    ('keep "forgetting" what they did', "not_in_post"),
    ("what they did & nobody", "not_in_post"),
    ("nobody can tell who changed what?", "not_in_post"),
    ("nobody knows who changed what", "not_in_post"),
    # Enough content words: function-word fragments are not a problem statement.
    ("who changed what", "too_short"),
    ("what they did", "too_short"),
    # Word boundaries: a span may not start or end inside a word.
    ("orgetting\u201d what they did", "not_in_post"),
    ("nobody can tell who changed wha", "not_in_post"),
    ("ur agents keep", "not_in_post"),
    ("Our agents keep", "ok"),  # two content words: enough
    ("", "missing"),
    ("   ", "missing"),
    (None, "missing"),
    (42, "missing"),
])
def test_check_span(span, expected):
    assert check_span(span, POST_TEXT) == expected


def test_function_word_span_cannot_carry_an_unrelated_question():
    """A fragment like "How do you" is no problem span, so the post is skipped."""
    text = "How do you all pick a mechanical keyboard for long sessions?"
    fit = ReplyFit(post_kind="question", brief_problem_span="How do you", in_others_thread=False, is_vendor_post=False)
    evidence = assess_reply_fit(_evidence(fit), _post(text=text), BRIEF, now=NOW)
    assert evidence.reply_fit.span_check == "too_short"
    assert evidence.reply_fit.skip_rule == "no_problem_span"


def test_span_sharing_no_words_with_the_brief_is_skipped():
    text = "What is everyone's favorite mechanical keyboard for long sessions?"
    fit = ReplyFit(
        post_kind="question",
        brief_problem_span="favorite mechanical keyboard for long sessions",
        in_others_thread=False,
        is_vendor_post=False,
    )
    evidence = assess_reply_fit(_evidence(fit), _post(text=text), BRIEF, now=NOW)
    assert evidence.reply_fit.span_check == "off_brief"
    assert evidence.reply_fit.brief_problem_span is None
    assert evidence.reply_fit.rejected_span == "favorite mechanical keyboard for long sessions"
    assert evidence.reply_fit.skip_rule == "no_problem_span"
    assert "shares no words with the brief" in evidence.skip_reason


def test_span_with_altered_punctuation_is_rejected_and_not_shown_as_post_text():
    """A span that swaps the post's full-width question mark for '?' is not in the post."""
    text = "Weekly digest: how do you keep a record of what each coding agent did\uff1f"
    proposed = "how do you keep a record of what each coding agent did?"
    fit = ReplyFit(post_kind="roundup", brief_problem_span=proposed, in_others_thread=False, is_vendor_post=False)
    evidence = assess_reply_fit(_evidence(fit), _post(text=text), BRIEF, now=NOW)
    assert evidence.reply_fit.span_check == "not_in_post"
    assert evidence.reply_fit.brief_problem_span is None
    assert evidence.reply_fit.rejected_span == proposed
    # The post does have a (full-width) question, so the broadcast rule does not
    # claim "no question"; the missing span skips it.
    assert evidence.reply_fit.skip_rule == "no_problem_span"


def test_broadcast_rule_reads_the_post_for_a_question():
    statement = "nobody can tell which coding agent changed which file"
    with_q = f"Weekly digest. Also: {statement}. Anyone solved this?"
    fit = ReplyFit(post_kind="roundup", brief_problem_span=statement, in_others_thread=False, is_vendor_post=False)
    evidence = assess_reply_fit(_evidence(fit), _post(text=with_q), BRIEF, now=NOW)
    assert evidence.reply_fit.skip_rule is None  # has a question: scored, not skipped as broadcast
    assert evidence.confidence_inputs["asks_question"] == 0.5

    no_q = f"Weekly digest. Also: {statement}."
    fit = ReplyFit(post_kind="roundup", brief_problem_span=statement, in_others_thread=False, is_vendor_post=False)
    evidence = assess_reply_fit(_evidence(fit), _post(text=no_q), BRIEF, now=NOW)
    assert evidence.reply_fit.skip_rule == "broadcast_post"


def test_founder_passages_must_be_in_the_brief():
    brief = "Our product records agent work.\nStatus is computed from the record."
    materials = [
        FounderMaterial(source="b", passage="Our product records agent work.", relevance="r", passage_id="passage_0"),
        # Copied across a line break: whitespace differences are allowed.
        FounderMaterial(source="b", passage="Our product records agent work. Status is computed from the record.",
                        relevance="r", passage_id="passage_1"),
        # Invented or reworded: dropped.
        FounderMaterial(source="b", passage="Our product cuts agent costs by 90%.", relevance="r", passage_id="passage_2"),
        FounderMaterial(source="b", passage="our product records agent work.", relevance="r", passage_id="passage_3"),
        FounderMaterial(source="b", passage="   ", relevance="r", passage_id="passage_4"),
    ]
    kept, dropped = verify_materials(materials, brief)
    assert [m.passage_id for m in kept] == ["passage_0", "passage_1"]
    assert dropped == 3


def test_only_invented_material_skips_with_reason():
    text = "How do you keep a record of what each coding agent did?"
    fit = ReplyFit(post_kind="question", brief_problem_span=text, in_others_thread=False, is_vendor_post=False)
    evidence = _evidence(fit)
    evidence.founder_materials = [
        FounderMaterial(source="b", passage="Our product cuts agent costs by 90%.", relevance="r", passage_id="passage_0"),
    ]
    evidence = assess_reply_fit(evidence, _post(text=text), BRIEF, now=NOW)
    assert evidence.founder_materials == []
    assert evidence.reply_fit.materials_dropped == 1
    assert evidence.reply_fit.skip_rule == "no_founder_material"
    assert "not in the brief" in evidence.skip_reason
    assert evidence.confidence_score == 0.0


def test_post_text_removal_clears_the_problem_span_and_quote():
    text = "How do you keep a record of what each coding agent did?"
    fit = ReplyFit(post_kind="question", brief_problem_span=text, in_others_thread=False, is_vendor_post=False)
    evidence = assess_reply_fit(_evidence(fit), _post(text=text), BRIEF, now=NOW)
    evidence.why_it_fits = f'The post asks "{text}"'
    workflow_id = f"review:test:removal_{uuid.uuid4().hex[:6]}"
    card = ReviewCard(
        workflow_id=workflow_id, post=_post(text=text), evidence=evidence, status="skipped",
        created_at=NOW.isoformat(), updated_at=NOW.isoformat(),
    )
    assert _store_card_sync(StoreCardInput(card=card, idempotency_key=f"{workflow_id}:store"))

    assert _delete_post_text_sync(DeletePostTextInput(workflow_id=workflow_id, idempotency_key="k"))

    stored = next(c for c in get_all_cards() if c["workflow_id"] == workflow_id)
    assert text not in json.dumps(stored)
    assert stored["evidence"]["reply_fit"]["brief_problem_span"] == "[removed - post deleted]"
    assert stored["evidence"]["reply_fit"]["skip_rule"] is None


def test_post_text_removal_clears_a_rejected_span():
    text = "Honestly my agents are a mess right now, no idea who touched what."
    fit = ReplyFit(post_kind="problem", brief_problem_span="a mess right now, no idea who touched what",
                   in_others_thread=False, is_vendor_post=False)
    evidence = assess_reply_fit(_evidence(fit), _post(text=text), BRIEF, now=NOW)
    assert evidence.reply_fit.span_check == "off_brief"
    workflow_id = f"review:test:removal_{uuid.uuid4().hex[:6]}"
    card = ReviewCard(
        workflow_id=workflow_id, post=_post(text=text), evidence=evidence, status="skipped",
        created_at=NOW.isoformat(), updated_at=NOW.isoformat(),
    )
    assert _store_card_sync(StoreCardInput(card=card, idempotency_key=f"{workflow_id}:store"))
    assert _delete_post_text_sync(DeletePostTextInput(workflow_id=workflow_id, idempotency_key="k"))
    stored = next(c for c in get_all_cards() if c["workflow_id"] == workflow_id)
    assert "no idea who touched" not in json.dumps(stored)
    assert stored["evidence"]["reply_fit"]["rejected_span"] == "[removed - post deleted]"


def _post(**kw) -> Post:
    defaults = dict(
        id="p1", text="t", author=Author(id="a1", username="synthetic_a", name="A", followers_count=10),
        created_at=NOW.isoformat(), like_count=0, reply_count=0, repost_count=0, quote_count=0,
        conversation_id="p1",
    )
    defaults.update(kw)
    return Post(**defaults)


@pytest.mark.parametrize("post_kw,model_value,expected", [
    ({}, True, (False, "metadata")),  # starts its own conversation: metadata wins
    ({"conversation_id": "root", "in_reply_to_user_id": "other"}, False, (True, "metadata")),
    ({"conversation_id": "root", "in_reply_to_user_id": "a1"}, True, (True, "model")),  # self-reply
    ({"conversation_id": "root", "in_reply_to_user_id": "a1"}, None, (None, "missing")),
    ({"conversation_id": ""}, False, (False, "model")),
])
def test_thread_position(post_kw, model_value, expected):
    assert thread_position(_post(**post_kw), model_value) == expected


def test_parse_reply_fit_rejects_malformed_values():
    fit = parse_reply_fit({
        "post_kind": "Rant",
        "post_problem_quote": 17,
        "in_others_thread": "yes",
        "is_vendor_post": "FALSE",
    })
    assert fit == ReplyFit(post_kind=None, brief_problem_span=None, in_others_thread=None, is_vendor_post=False)
    assert parse_reply_fit({"post_kind": " Question "}).post_kind == "question"


def _evidence(fit, materials=True) -> Evidence:
    return Evidence(
        post_id="p1", matched_topic="t", why_it_fits="", confidence_score=0.99,
        confidence_inputs={"topic_match_strength": 0.99},
        founder_materials=[FounderMaterial(source="b", passage=MATERIALS[0]["passage"], relevance="r")]
        if materials else [],
        reply_fit=fit,
    )


def test_adapter_without_features_is_skipped_not_guessed():
    post = _post(text="How do you keep a record of what each coding agent did?")
    evidence = assess_reply_fit(_evidence(None), post, BRIEF, now=NOW)
    assert evidence.reply_fit.skip_rule == "research_incomplete"
    assert "topic_match_strength" not in evidence.confidence_inputs


def test_no_founder_material_skips():
    text = "How do you keep a record of what each coding agent did?"
    fit = ReplyFit(post_kind="question", brief_problem_span=text, in_others_thread=False, is_vendor_post=False)
    evidence = assess_reply_fit(_evidence(fit, materials=False), _post(text=text), BRIEF, now=NOW)
    assert evidence.reply_fit.skip_rule == "no_founder_material"
    assert evidence.confidence_score == 0.0


def test_broadcast_post_with_a_quoted_question_is_not_skipped_as_broadcast():
    text = "Shipped our weekly digest. How do you keep a record of what each coding agent did?"
    fit = ReplyFit(
        post_kind="roundup",
        brief_problem_span="How do you keep a record of what each coding agent did?",
        in_others_thread=False,
        is_vendor_post=False,
    )
    evidence = assess_reply_fit(_evidence(fit), _post(text=text), BRIEF, now=NOW)
    assert evidence.reply_fit.skip_rule is None
    # The roundup kind scores 0, so it ranks below the same post read as a question.
    as_question = ReplyFit(**{**fit.__dict__, "post_kind": "question"})
    question = assess_reply_fit(_evidence(as_question), _post(text=text), BRIEF, now=NOW)
    assert evidence.confidence_score < question.confidence_score - 0.3


# --- workflow: a skipped post never reaches plan_reply or draft_reply --------

class CountingFakeAgent(FakeReplyAgent):
    def __init__(self, fit: ReplyFit, passage: str = MATERIALS[0]["passage"]):
        self.fit = fit
        self.passage = passage
        self.draft_calls = 0
        self.plan_calls = 0  # issue #5: the plan step runs after these skip rules

    async def research(self, post, topic, product_brief, idempotency_key):
        evidence = await super().research(post, topic, product_brief, idempotency_key)
        evidence.reply_fit = self.fit
        # A passage that is in BRIEF, so it survives the brief check.
        evidence.founder_materials = [
            FounderMaterial(source="product_brief", passage=self.passage, relevance="r", passage_id="passage_0")
        ]
        return evidence

    async def plan(self, post, evidence, idempotency_key, feedback=None, written=False, related_links=None):
        self.plan_calls += 1
        return await super().plan(post, evidence, idempotency_key, feedback, written)

    async def draft(self, evidence, steer=None, idempotency_key=None, plan=None, max_chars=280):
        self.draft_calls += 1
        return await super().draft(evidence, steer, idempotency_key, plan)


def _fresh_post(text: str) -> Post:
    return Post(
        id="7001", text=text,
        author=Author(id="a7", username="synthetic_vendor", name="Synthetic", followers_count=5000),
        created_at=datetime.now(timezone.utc).isoformat(), like_count=0, reply_count=0,
        repost_count=0, quote_count=0, conversation_id="7001",
    )


async def _run_review(agent, make_review_input, x_activities, post, suffix):
    reply_activities = ReplyActivities(agent)
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(
            env.client,
            task_queue="test",
            workflows=[ReviewWorkflow],
            activities=[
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
            review_input = make_review_input(
                post=post, confidence_threshold=CONFIDENCE_THRESHOLD, product_brief=BRIEF,
            )
            workflow_id = f"review:test:{post.id}_{suffix}_{uuid.uuid4().hex[:6]}"
            handle = await env.client.start_workflow(
                ReviewWorkflow.run,
                review_input,
                id=workflow_id,
                task_queue="test",
            )
            result = await handle.result()
            card = await query_card(handle)
            return result, card


@pytest.mark.asyncio
async def test_skipped_post_makes_no_draft_call(make_review_input, x_activities):
    post = _fresh_post("Our agent toolkit is 40% off this week only. Link below.")
    agent = CountingFakeAgent(ReplyFit(
        post_kind="promo", brief_problem_span=None, in_others_thread=False, is_vendor_post=True,
    ))

    result, card = await _run_review(agent, make_review_input, x_activities, post, "vendor")

    assert result == "skipped"
    assert agent.plan_calls == 0
    assert agent.draft_calls == 0
    assert card["status"] == "skipped"
    assert card["skip_reason"].startswith("Vendor post")
    assert card["evidence"]["draft"] is None
    assert card["evidence"]["skip_reason"] == card["skip_reason"]
    assert card["evidence"]["reply_fit"]["skip_rule"] == "vendor_post"

    # The stored card (what the UI's "Show skipped" section reads) has the reason too.
    stored = [c for c in get_all_cards() if c["workflow_id"] == card["workflow_id"]]
    assert len(stored) == 1
    assert stored[0]["skip_reason"].startswith("Vendor post")
    assert stored[0]["evidence"]["reply_fit"]["skip_rule"] == "vendor_post"


@pytest.mark.asyncio
async def test_low_confidence_skip_records_reason_and_makes_no_draft_call(make_review_input, x_activities):
    text = "Hot take: an agent is only as useful as the record it leaves behind."
    post = _fresh_post(text)
    agent = CountingFakeAgent(ReplyFit(
        post_kind="opinion",
        brief_problem_span="an agent is only as useful as the record it leaves behind",
        in_others_thread=False,
        is_vendor_post=False,
    ))

    result, card = await _run_review(agent, make_review_input, x_activities, post, "lowconf")

    assert result == "skipped"
    assert agent.plan_calls == 0
    assert agent.draft_calls == 0
    assert card["skip_reason"].startswith("Low confidence")
    assert card["evidence"]["reply_fit"]["skip_rule"] is None


@pytest.mark.asyncio
async def test_passing_post_is_drafted(make_review_input, x_activities):
    text = "How do you keep a record of what each coding agent did in the same repository?"
    post = _fresh_post(text)
    agent = CountingFakeAgent(ReplyFit(
        post_kind="question", brief_problem_span=text, in_others_thread=False, is_vendor_post=False,
    ))

    reply_activities = ReplyActivities(agent)
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(
            env.client,
            task_queue="test",
            workflows=[ReviewWorkflow],
            activities=[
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
            review_input = make_review_input(
                post=post, confidence_threshold=CONFIDENCE_THRESHOLD, product_brief=BRIEF,
            )
            handle = await env.client.start_workflow(
                ReviewWorkflow.run, review_input,
                id=f"review:test:{post.id}_pass_{uuid.uuid4().hex[:6]}", task_queue="test",
            )
            await wait_for_card_ready(handle)
            card = await query_card(handle)
            assert card["status"] == "pending"
            assert agent.plan_calls == 1
            assert agent.draft_calls == 1
            assert card["evidence"]["reply_plan"]["reply_type"] == "answer_question"
            assert card["evidence"]["confidence_score"] >= CONFIDENCE_THRESHOLD
            assert card["evidence"]["reply_fit"]["span_check"] == "ok"
            await handle.signal("skip", args=["done", str(uuid.uuid4())])
            assert await handle.result() == "skipped"


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [
    {"founder_materials": 42},
    {"founder_materials": True},
    {"founder_materials": "a passage"},
])
async def test_malformed_founder_materials_skip_instead_of_failing(payload):
    text = "How do you keep a record of what each coding agent did?"
    completions = JsonModeCompletions({
        "post_kind": "question", "post_problem_quote": text,
        "in_others_thread": False, "is_vendor_post": False, **payload,
    })
    agent = PlainReplyAgent(
        openai_client=SimpleNamespace(chat=SimpleNamespace(completions=completions)),
        require_budget_meter=False,
    )
    post = _post(text=text)
    evidence = assess_reply_fit(await agent.research(post, TOPIC, BRIEF, "k"), post, BRIEF, now=NOW)
    assert evidence.founder_materials == []
    assert evidence.reply_fit.skip_rule == "no_founder_material"


@pytest.mark.asyncio
async def test_non_object_json_is_research_incomplete():
    completions = JsonModeCompletions(["not", "an", "object"])
    agent = PlainReplyAgent(
        openai_client=SimpleNamespace(chat=SimpleNamespace(completions=completions)),
        require_budget_meter=False,
    )
    post = _post(text="How do you keep a record of what each coding agent did?")
    evidence = assess_reply_fit(await agent.research(post, TOPIC, BRIEF, "k"), post, BRIEF, now=NOW)
    assert evidence.reply_fit.skip_rule == "research_incomplete"


@pytest.mark.asyncio
async def test_legacy_research_result_without_reply_fit_is_not_drafted(make_review_input, x_activities):
    """A research result recorded before the gate (no reply_fit, old high score) must not be drafted."""
    from temporalio import activity as temporal_activity

    from backend.activities import ResearchPostInput

    draft_calls = []

    @temporal_activity.defn(name="research_post")
    async def legacy_research_post(input: ResearchPostInput) -> Evidence:
        return Evidence(
            post_id=input.post_id, matched_topic="t", why_it_fits="legacy",
            confidence_score=0.95, confidence_inputs={"topic_match_strength": 0.9},
            founder_materials=[FounderMaterial(source="b", passage="p", relevance="r", passage_id="passage_0")],
        )

    @temporal_activity.defn(name="draft_reply")
    async def draft_reply(input) -> Evidence:
        draft_calls.append(1)
        raise RuntimeError("draft_reply must not run")

    @temporal_activity.defn(name="plan_reply")
    async def plan_reply(input):
        draft_calls.append("plan")
        raise RuntimeError("plan_reply must not run")

    post = _fresh_post("Our agent toolkit is 40% off this week only. Link below.")
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(
            env.client,
            task_queue="test",
            workflows=[ReviewWorkflow],
            activities=[legacy_research_post, plan_reply, draft_reply, claim_gate, store_card, update_card,
                        x_activities.lookup_post, x_activities.fetch_author_thread, x_activities.check_followup],
        ):
            handle = await env.client.start_workflow(
                ReviewWorkflow.run,
                # A research result recorded before issue #4 exists only in old
                # histories, whose input carries the post (issue #23)
                make_review_input(
                    legacy=True, post=post, confidence_threshold=CONFIDENCE_THRESHOLD, product_brief=BRIEF
                ),
                id=f"review:test:legacy_{uuid.uuid4().hex[:6]}",
                task_queue="test",
            )
            assert await handle.result() == "skipped"
            card = await query_card(handle)
    assert draft_calls == []
    assert "predates" in card["skip_reason"]


def test_span_cut_from_inside_words_is_rejected():
    text = "Is a reliable database enough for this?"
    fit = ReplyFit(post_kind="question", brief_problem_span="liable data", in_others_thread=False, is_vendor_post=False)
    evidence = assess_reply_fit(_evidence(fit), _post(text=text), "We store data.", now=NOW)
    assert evidence.reply_fit.span_check == "not_in_post"
    assert evidence.reply_fit.skip_rule == "no_problem_span"


@pytest.mark.asyncio
async def test_fake_adapter_takes_material_from_any_brief():
    brief = "# Acme\n\nAcme keeps a log of every deploy. Acme alerts on failed deploys.\n\n- Feature list"
    post = _post(text="How do you keep a log of every deploy across teams?")
    evidence = await FakeReplyAgent().research(post, "deploy", brief, "k")
    evidence = assess_reply_fit(evidence, post, brief, now=NOW)
    assert [m.passage for m in evidence.founder_materials] == [
        "Acme keeps a log of every deploy. Acme alerts on failed deploys."
    ]
    assert evidence.reply_fit.materials_dropped == 0
    assert evidence.skip_reason is None
