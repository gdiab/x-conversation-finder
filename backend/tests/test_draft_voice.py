"""Issue #67: drafts that name the product sound like the founder.

- With a brief sentence that says who builds the product ("We build
  <product>."), the written drafter writes the product sentence in one
  founder shape, "In <product>, which we build, <feature>.".
- The product sentence's topic is the picked related link's note, and the
  note is never a source of facts or wording; a model draft that copies it
  fails its check and is drafted again.
- The first sentence adds a point instead of a verdict on the post.
- A passing draft gets the link only when a product-claim sentence names the
  product or uses "we": a claim the checker found in a sentence that does
  neither (a brief sentence about the problem) gets none.
- The checker is told the id format it must cite.

Prompt tests build the prompt; the workflow test runs with fake adapters and
a temporary database. Synthetic data only.
"""

import dataclasses

import pytest
from temporalio.testing import WorkflowEnvironment

from backend.adapters.fake_claim_checker import FakeClaimChecker
from backend.adapters.plain_claim_checker import build_check_prompt
from backend.adapters.plain_reply_agent import build_written_draft_prompt, founder_voice_rule
from backend.gate.brief import split_brief
from backend.gate.product_link import PRODUCT_LINK_CHARS
from backend.gate.written_check import COPIED_NOTE_FAILURE, names_product, prepare_check, says_who_builds
from backend.models import ReplyPlan
from backend.models.related_link import RelatedLink
from backend.models.written import BriefSentence, ClaimCheckRequest
from backend.ports.reply_agent import WrittenDraftRequest
from backend.tests.test_product_url import URL, _start, mention_plan
from backend.tests.test_written_drafter import _evidence
from backend.tests.test_written_workflow import PRODUCT, WritingAgent, _worker
from backend.tests.review_waits import wait_for_card_ready
from backend.tests.written_helpers import RELAY_ALIASES, RELAY_BRIEF, RELAY_NAME

WE_BRIEF = RELAY_BRIEF + "\n\nWe build Acme Relay."
NOTE = "Why Relay retries never need a watcher: each failed delivery is retried on a schedule"
LINK = RelatedLink(url="https://example.com/posts/retries", about=NOTE)
PLAN = ReplyPlan(
    reply_type="answer_question",
    target_point="How do you folks handle eventual consistency?",
    mention_product=True,
    mention_product_reason="The brief covers retries.",
)
NO_MENTION = dataclasses.replace(PLAN, reply_type="add_observation", mention_product=False)


def _request(sample_post, brief=WE_BRIEF, plan=PLAN):
    return WrittenDraftRequest(
        post=sample_post,
        evidence=_evidence(),
        plan=plan,
        brief_sentences=split_brief(brief),
        product_name=RELAY_NAME,
        product_aliases=RELAY_ALIASES,
        feature_terms=[],
    )


def _sentences(*texts):
    return [BriefSentence(id=f"b{i}", text=t, context="") for i, t in enumerate(texts, 1)]


# ---------- the founder's voice ----------


def test_a_we_sentence_that_names_the_product_says_who_builds_it():
    assert says_who_builds("We build Acme Relay.", "Relay")
    assert says_who_builds("we maintain relay together.", "Acme", ["Relay"])
    # "our" alone, or "we" without the product, says nothing about who builds it
    assert not says_who_builds("Our dashboard shows delivery latency per endpoint.", "Relay")
    assert not says_who_builds("We like webhooks.", "Relay")
    assert not says_who_builds("Relay delivers webhooks.", "Relay")
    # The triggers' own whole-word name matching: "Replaying" is not "Relay"
    assert not says_who_builds("We are replaying deliveries.", "Relay")


def test_the_founder_shape_is_offered_only_with_a_brief_sentence_saying_who_builds_it(sample_post):
    rule = founder_voice_rule("Relay", _sentences("Relay retries.", "We build Relay."))
    assert '"In Relay, which we build, <feature>."' in rule
    assert 'never write that "we" do what the' in rule
    # The synthetic brief has "Our dashboard ..." but no sentence saying who builds it
    assert founder_voice_rule("Relay", split_brief(RELAY_BRIEF)) == ""
    assert "which we build" not in build_written_draft_prompt(_request(sample_post, brief=RELAY_BRIEF))
    # An alias counts as the product's name
    assert founder_voice_rule("Acme Relay", _sentences("We build Relay."), ["Relay"])
    assert founder_voice_rule("Relay", _sentences("We are replaying deliveries.")) == ""


def test_the_drafter_gets_the_founder_shape_only_when_the_plan_mentions_the_product(sample_post):
    assert "which we build, <feature>" in build_written_draft_prompt(_request(sample_post))
    assert "which we build" not in build_written_draft_prompt(_request(sample_post, plan=NO_MENTION))


# ---------- the picked link's note ----------


def test_the_notes_topic_is_part_of_the_product_rule_and_never_a_source(sample_post):
    prompt = build_written_draft_prompt(_request(sample_post, plan=dataclasses.replace(PLAN, related_link=LINK)))
    assert f'founder\'s post about: "{NOTE}". That is the topic' in prompt
    assert "The note is not a brief sentence" in prompt
    assert "do not copy it or any link into" in prompt
    # It follows the product rule, before the rules for the other sentences
    assert prompt.index("That is the topic") < prompt.index("- Every other sentence is about the post")
    # No link picked, or no mention: no note
    assert "That is the topic" not in build_written_draft_prompt(_request(sample_post))
    no_mention = dataclasses.replace(NO_MENTION, related_link=LINK)
    assert NOTE not in build_written_draft_prompt(_request(sample_post, plan=no_mention))


def _check(text, **kw):
    return prepare_check(text, split_brief(WE_BRIEF), RELAY_NAME, RELAY_ALIASES, [], True, **kw)


@pytest.mark.parametrize("text", [
    f"Retries hide misses. {NOTE}.",
    f"Retries hide misses.\n{NOTE.upper()}",
    f"Retries hide misses. {NOTE}, and more.",
])
def test_a_draft_that_copies_the_note_fails_its_check(text):
    assert ["[reply]", COPIED_NOTE_FAILURE] in _check(text, link_note=NOTE).structural_failures


def test_a_draft_without_the_note_or_without_a_note_passes_that_rule():
    assert ["[reply]", COPIED_NOTE_FAILURE] not in _check("Retries hide misses.", link_note=NOTE).structural_failures
    assert ["[reply]", COPIED_NOTE_FAILURE] not in _check(f"Retries hide misses. {NOTE}.").structural_failures


@pytest.mark.asyncio
async def test_a_draft_that_copied_the_note_is_drafted_again(make_review_input):
    first = f"{FEATURE} {NOTE}."
    agent = WritingAgent(
        texts=[first, f"{FEATURE} {QUESTION}"],
        plans=[dataclasses.replace(mention_plan(True), related_link=LINK)],
    )
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with _worker(env, agent=agent, checker=BriefReadingChecker()):
            handle = await _start(
                env, make_review_input, "67_copied_note", product_url=URL,
                product_brief=f"{PROBLEM}\n\n{FEATURE}", related_links=[LINK],
            )
            card = await wait_for_card_ready(handle)
            assert agent.previous_texts[1] == first
            assert COPIED_NOTE_FAILURE in agent.prompts[1]
            assert card["evidence"]["draft"]["text"] == f"{FEATURE} {QUESTION} {LINK.url}"


# ---------- the first sentence ----------


def test_the_first_sentence_adds_a_point_instead_of_a_verdict(sample_post):
    prompt = build_written_draft_prompt(_request(sample_post))
    assert "The first sentence adds one specific point to the target point" in prompt
    assert '"You\'re right"' in prompt and "do not call it a struggle" in prompt


# ---------- the link follows a sentence that names the product ----------

PROBLEM = "Eventual consistency fails quietly when nobody watches the replicas."
FEATURE = "Acme checks consistency across replicas on a schedule."
QUESTION = "What are you using today?"


class BriefReadingChecker(FakeClaimChecker):
    """The fake checker, but like the live one it also reads a sentence
    without a trigger as about the product when it is a brief sentence."""

    async def check(self, request, idempotency_key):
        response = await super().check(request, idempotency_key)
        brief = {b.text: b.id for b in request.brief_sentences}
        for verdict, sentence in zip(response.verdicts, request.sentences):
            if not verdict.about_product and sentence in brief:
                verdict.about_product, verdict.verdict = True, "supported"
                verdict.brief_sentence_ids = [brief[sentence]]
        return response


@pytest.mark.asyncio
@pytest.mark.parametrize("text, linked", [
    # The checker counts the brief's problem sentence as a claim, but nothing
    # names the product: no link (the live case of issue #67)
    (f"{PROBLEM} {QUESTION}", False),
    (f"{FEATURE} {QUESTION}", True),
])
async def test_only_a_claim_that_names_the_product_gets_the_link(make_review_input, text, linked):
    agent = WritingAgent(texts=[text], plans=[mention_plan(True)])
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with _worker(env, agent=agent, checker=BriefReadingChecker()):
            handle = await _start(
                env, make_review_input, f"67_link_{linked}", product_url=URL,
                product_brief=f"{PROBLEM}\n\n{FEATURE}",
            )
            card = await wait_for_card_ready(handle)
            draft = card["evidence"]["draft"]
            assert draft["claim_gate"]["passed"]
            assert any(c["kind"] == "claim" for c in draft["sentence_checks"])
            assert draft["text"] == (f"{text} {URL}" if linked else text)


@pytest.mark.asyncio
async def test_the_harness_fails_a_copied_note_as_the_live_check_does(sample_post):
    from backend.eval.written_harness import StoredReview, WatchSettings, run_written_path
    from backend.models import Evidence

    copied = f"{FEATURE} {NOTE}."
    agent = WritingAgent(texts=[copied, f"{FEATURE} {QUESTION}"])
    review = StoredReview(
        workflow_id="review:test:1001", topic="reliability", post=sample_post,
        evidence=Evidence(post_id="1001", matched_topic="reliability", why_it_fits="It asks.",
                          confidence_score=0.9, confidence_inputs={}, founder_materials=[]),
    )
    settings = WatchSettings(
        product_brief=f"{PROBLEM}\n\n{FEATURE}", product_name=PRODUCT, product_url=URL, related_links=[LINK],
    )
    plan = dataclasses.replace(mention_plan(True), related_link=LINK)
    attempts = await run_written_path(review, settings, plan, agent, BriefReadingChecker(), max_attempts=2)
    assert [a.passed for a in attempts] == [False, True]
    assert attempts[0].reasoning.endswith(f": {COPIED_NOTE_FAILURE}")


def test_a_draft_link_is_the_picked_link_with_its_note_else_the_product_url():
    from backend.gate.product_link import DraftLink, draft_link

    picked = dataclasses.replace(PLAN, related_link=LINK)
    assert draft_link(picked, URL) == DraftLink(url=LINK.url, note=NOTE)
    assert draft_link(picked, None) == DraftLink(url=LINK.url, note=NOTE)
    assert draft_link(PLAN, URL) == DraftLink(url=URL)
    assert draft_link(None, URL) == DraftLink(url=URL)
    assert draft_link(PLAN, None).chars == 0 and draft_link(None, URL).chars == PRODUCT_LINK_CHARS


@pytest.mark.asyncio
async def test_the_harness_reserves_the_picked_links_budget_without_a_product_url():
    from backend.adapters.fake_claim_checker import FakeClaimChecker
    from backend.eval.written_harness import WatchSettings, check_text

    named = "Relay can retry a failed delivery up to five times. " + "x" * (265 - 52)
    settings = WatchSettings(product_brief=WE_BRIEF, product_name=RELAY_NAME, product_aliases=RELAY_ALIASES)
    picked = dataclasses.replace(PLAN, related_link=LINK)
    result = await check_text(named, settings, True, FakeClaimChecker(), "k", picked)
    assert any("at most 256 characters" in reason for _, reason in result.failures)
    without = await check_text(named, settings, True, FakeClaimChecker(), "k", PLAN)
    assert not any("characters" in reason for _, reason in without.failures)


def test_the_link_budget_follows_the_same_rule_as_the_append():
    # A number alone is a trigger, but it does not name the product: 280
    text = "Two retries hide misses for a day. " + "x" * (270 - 35)
    prepared = _check(text, product_link_chars=PRODUCT_LINK_CHARS)
    assert not names_product(prepared.triggers)
    assert not any("characters" in reason for _, reason in prepared.structural_failures)
    named = _check("Relay retries hide misses. " + "x" * (265 - 27), product_link_chars=PRODUCT_LINK_CHARS)
    assert names_product(named.triggers)
    assert any("at most 256 characters" in reason for _, reason in named.structural_failures)


# ---------- the checker's citation format ----------


def test_the_checker_is_shown_the_id_format_to_cite():
    request = ClaimCheckRequest(
        sentences=["In Relay, which we build, a delivery is retried."],
        must_verify=[True],
        brief_sentences=split_brief(WE_BRIEF),
        product_name=RELAY_NAME,
        product_aliases=RELAY_ALIASES,
    )
    assert 'as strings exactly as shown, for example ["b3", "b7"]' in build_check_prompt(request, marker="m")
