"""Product claims come only from the brief (written mode).

The PR #59 eval found the written drafter turning the poster's own
description of their approach ("isolates agent roles while sharing memory
plumbing") into a claim about the product: the plan's mention_product_reason
described the product with the poster's words, the drafter wrote them as the
product sentence, and the check rejected every draft. The written plan and
drafter prompts now say where product claims come from. The assembled
prompts (plan and drafter) stay byte-identical to main ad7c1c2: the fixture
holds the prompts main built for the same inputs.

All model calls are stubbed. Synthetic data only.
"""

import dataclasses
import json
from pathlib import Path

import pytest
from temporalio.testing import ActivityEnvironment

from backend.activities.reply_activities import PlanReplyInput, ReplyActivities
from backend.adapters import FakeReplyAgent
from backend.adapters.plain_reply_agent import WRITTEN_PLAN_SOURCE_RULE, build_written_draft_prompt
from backend.gate.brief import split_brief
from backend.models import AuthorThread, Evidence, FounderMaterial, ReplyPlan, ThreadPost
from backend.models.evidence import THREAD_READ
from backend.ports.reply_agent import WrittenDraftRequest
from backend.tests.test_plain_reply_agent import make_agent

FIXTURE = Path(__file__).parent / "fixtures" / "assembled_prompts_main_ad7c1c2.json"

POST_TEXT = (
    "One problem most frameworks still ignore is multi-agent persona bleed. "
    "Our setup isolates agent roles while sharing memory plumbing."
)
PLAN_JSON = {"reply_type": "add_observation",
             "target_point": "One problem most frameworks still ignore is multi-agent persona bleed.",
             "mention_product": True, "mention_product_reason": "The brief covers separate sessions."}
SOURCE_RULE_OPENING = "What Acme does comes only from the brief sentences."


def _evidence(thread: bool) -> Evidence:
    return Evidence(
        post_id="1001", matched_topic="agents", why_it_fits="The post is about persona bleed.",
        confidence_score=0.8, confidence_inputs={},
        founder_materials=[FounderMaterial(source="product_brief", passage="Each agent runs in its own session.",
                                           relevance="isolation", passage_id="passage_0")],
        author_thread=AuthorThread(status=THREAD_READ, later=[ThreadPost(id="1002", text="Part two of the thread.")])
        if thread else None,
    )


def _plan(mention: bool) -> ReplyPlan:
    return ReplyPlan(reply_type="add_observation", target_point=PLAN_JSON["target_point"],
                     mention_product=mention, mention_product_reason="The brief covers separate sessions.")


async def assembled_prompts(sample_post) -> dict:
    """The assembled-mode messages (system and user) for fixed inputs: the plan prompt (with and
    without a thread) and the assembled drafter prompt (with and without a
    product mention). The fixture holds what main ad7c1c2 built for these."""
    sample_post.text = POST_TEXT
    draft_json = {"segments": [{"kind": "non_claim", "phrase_id": "thanks.for_sharing"}]}
    agent, completions = make_agent([PLAN_JSON, PLAN_JSON, draft_json, draft_json])
    await agent.plan(sample_post, _evidence(thread=False), "k")
    await agent.plan(sample_post, _evidence(thread=True), "k", feedback=["previous error"])
    await agent.draft(_evidence(thread=True), plan=_plan(mention=True))
    await agent.draft(_evidence(thread=True), plan=_plan(mention=False))
    names = ["plan", "plan_thread_feedback", "draft_mention", "draft_no_mention"]
    return {name: call["messages"] for name, call in zip(names, completions.calls)}


@pytest.mark.asyncio
async def test_assembled_prompts_are_byte_identical_to_main(sample_post):
    assert await assembled_prompts(sample_post) == json.loads(FIXTURE.read_text())


@pytest.mark.asyncio
async def test_the_written_plan_prompt_adds_the_source_rule_and_nothing_else(sample_post):
    sample_post.text = POST_TEXT
    agent, completions = make_agent([PLAN_JSON, PLAN_JSON])
    await agent.plan(sample_post, _evidence(thread=True), "k", feedback=["previous error"])
    await agent.plan(sample_post, _evidence(thread=True), "k", feedback=["previous error"], written=True)
    assembled, written = (call["messages"][1]["content"] for call in completions.calls)
    assert WRITTEN_PLAN_SOURCE_RULE not in assembled
    assert written.count(WRITTEN_PLAN_SOURCE_RULE) == 1
    # Right after the reason's own line, before the feedback
    assert written.replace(WRITTEN_PLAN_SOURCE_RULE, "", 1) == assembled
    assert written.index("explaining that decision." + WRITTEN_PLAN_SOURCE_RULE) < written.index("previous error")
    rule = " ".join(WRITTEN_PLAN_SOURCE_RULE.split())
    assert "never present what the poster built" in rule
    assert "unless the founder material says the product does it too" in rule  # brief-backed overlap stays allowed


def _written_prompt(sample_post, mention: bool) -> str:
    sample_post.text = POST_TEXT
    return build_written_draft_prompt(WrittenDraftRequest(
        post=sample_post, evidence=_evidence(thread=True), plan=_plan(mention),
        brief_sentences=split_brief("Each agent runs in its own session."), product_name="Acme",
    ))


def test_the_written_drafter_takes_product_claims_only_from_the_brief(sample_post):
    prompt = _written_prompt(sample_post, mention=True)
    assert prompt.count(SOURCE_RULE_OPENING) == 1
    rule = " ".join(prompt[prompt.index(SOURCE_RULE_OPENING):].split("\n- ", 1)[0].split())
    for phrase in ("never a source for the product sentence",
                   "Never say that Acme does what the poster built, does or proposes, also not in other words, "
                   "unless a cited brief sentence says Acme does it too",
                   "in the poster's words for their approach unless a cited brief sentence uses them too",
                   "You may respond to the poster's approach as theirs"):
        assert phrase in rule
    # Among the product rules, before the rules for the other sentences
    assert prompt.index(SOURCE_RULE_OPENING) < prompt.index("- Every other sentence is about the post")


def test_a_written_draft_without_a_product_mention_gets_no_source_rule(sample_post):
    """Without a mention the reply says nothing about the product at all, so
    the prompt is as before."""
    assert SOURCE_RULE_OPENING not in _written_prompt(sample_post, mention=False)


@pytest.mark.parametrize("mention,answer", [(True, "yes"), (False, "no")])
def test_the_written_drafter_is_not_shown_the_plans_reason(sample_post, mention, answer):
    """The plan's free-text reason was where the poster's approach became a
    product claim; the written drafter gets the plan's decision without it.
    (The assembled drafter keeps it: see the fixture test above.)"""
    prompt = _written_prompt(sample_post, mention=mention)
    assert _plan(mention).mention_product_reason not in prompt
    assert f"- Mention the product: {answer}\n" in prompt
    assert f"- Respond to this part of the post: \"{PLAN_JSON['target_point']}\"" in prompt


class RecordingPlanAgent(FakeReplyAgent):
    def __init__(self):
        self.written_seen = []

    async def plan(self, post, evidence, idempotency_key, feedback=None, written=False, related_links=None):
        self.written_seen.append(written)
        return await super().plan(post, evidence, idempotency_key, feedback, written)


@pytest.mark.asyncio
@pytest.mark.parametrize("setting,product_name,written", [
    ("written", "Acme", True),
    ("written", "", False),  # no product name: the Review stays assembled
    ("assembled", "Acme", False),
])
async def test_plan_reply_plans_in_the_reviews_draft_mode(sample_post, setting, product_name, written):
    agent = RecordingPlanAgent()
    result = await ActivityEnvironment().run(
        ReplyActivities(agent, draft_mode=setting).plan_reply,
        PlanReplyInput(post=sample_post, evidence=dataclasses.replace(_evidence(thread=False)),
                       idempotency_key="k", product_name=product_name),
    )
    assert agent.written_seen == [written]
    assert result.draft_mode == ("written" if written else "assembled")
