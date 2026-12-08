"""Issue #65: a watch's related links, one chosen per reply.

A watch can list up to 8 related links (an https URL and a one-line note on
what it covers) besides its Product URL. When the reply plan says to mention
the product, the planner picks the link whose note fits the post, by its
number, or none. Code turns the pick into the URL and appends that link to a
passing draft instead of the Product URL, with the #41 rules (one link, 23
characters, never seen by the checks). An edit that ends with any of the
watch's links is checked without it. Watches without related links behave
as before, and histories recorded on main c9a6d50 replay.

Everything runs with fake adapters and a temporary database.
"""

import asyncio
import json
import uuid
from pathlib import Path

import pytest
from pydantic import ValidationError
from temporalio.client import WorkflowHistory
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer

from backend import api
from backend.adapters.plain_reply_agent import _parse_plan, related_link_note, related_links_for_plan
from backend.gate.product_link import (
    MAX_RELATED_LINKS,
    linked_max_chars,
    related_links_error,
    reply_link,
    strip_link,
    watch_links,
)
from backend.models import RelatedLink, ReplyPlan
from backend.planning import chosen_related_link_url, related_link_about, validate_reply_plan
from backend.tests.review_waits import query_card, wait_for_card_ready
from backend.tests.test_product_url import LONG_QUESTION, URL, _approve, _start, mention_plan
from backend.tests.test_written_workflow import CLAIM, FAKE_DRAFT, OPENER, PRODUCT, WritingAgent, _worker
from backend.workflows.review import ReviewWorkflow
from backend.workflows.topic_watch import TopicWatchWorkflow

FIXTURES = Path(__file__).parent / "fixtures"
POLLING = RelatedLink(url="https://x.com/example_dev/status/1111", about="How Acme wakes agents on events, no polling")
SETUP = RelatedLink(url="https://example.com/blog/acme-setup", about="How to set up a team of agents with Acme")
LINKS = [POLLING, SETUP]


def picked(number, mention: bool = True) -> ReplyPlan:
    plan = mention_plan(mention)
    plan.related_link = number
    return plan


class LinkAgent(WritingAgent):
    """Records the related links each plan call was given."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.plan_links = []

    async def plan(self, post, evidence, idempotency_key, feedback=None, written=False, related_links=None):
        self.plan_links.append(related_links)
        return await super().plan(post, evidence, idempotency_key, feedback, written, related_links)


# ---------- the settings ----------


@pytest.mark.parametrize("links,error", [
    ([], None),
    (LINKS, None),
    ([RelatedLink(url=f"https://example.com/{i}", about="x") for i in range(MAX_RELATED_LINKS)], None),
    ([RelatedLink(url=f"https://example.com/{i}", about="x") for i in range(MAX_RELATED_LINKS + 1)],
     f"At most {MAX_RELATED_LINKS} related links"),
    ([RelatedLink(url="http://example.com/a", about="x")], "Related link 1 URL must start with https://"),
    ([POLLING, RelatedLink(url="https://example.com/a b", about="x")], "Related link 2 URL must not contain spaces"),
    ([POLLING, POLLING], "Related link 2 URL repeats another link of the watch"),
    ([RelatedLink(url=URL, about="x")], "Related link 1 URL repeats another link of the watch"),
    ([RelatedLink(url="https://example.com/a", about="")], "Related link 1 needs a note on what it covers"),
    ([RelatedLink(url="https://example.com/a", about="one\ntwo")], "Related link 1 note must be one line"),
    ([RelatedLink(url="https://example.com/a", about="x" * 201)], "Related link 1 note must be at most 200 characters"),
])
def test_related_links_are_checked_like_the_product_url(links, error):
    assert related_links_error(links, URL) == error


def _request(**overrides):
    body = {
        "account": "test", "topic": "reliability", "query": "reliability", "product_brief": "We build Acme.",
        "product_name": PRODUCT, "product_url": URL,
    }
    body.update(overrides)
    return api.StartWatchRequest(**body)


def test_the_start_watch_request_trims_and_checks_related_links():
    request = _request(related_links=[{"url": f"  {POLLING.url} ", "about": "  How Acme wakes\tagents  "}])
    assert request.related_links[0].url == POLLING.url
    assert request.related_links[0].about == "How Acme wakes agents"
    assert request.to_product_context().related_links == [RelatedLink(url=POLLING.url, about="How Acme wakes agents")]
    assert _request().related_links == []
    with pytest.raises(ValidationError, match="repeats another link"):
        _request(related_links=[{"url": URL, "about": "The repo"}])
    with pytest.raises(ValidationError, match="needs a note"):
        _request(related_links=[{"url": POLLING.url, "about": "   "}])


def test_the_cli_and_mcp_pass_related_links_to_the_api():
    from backend.cli import _related_links_arg
    from backend.mcp_server import InvalidParamsError, _optional_related_links

    assert _related_links_arg([f"{POLLING.url} {POLLING.about}", SETUP.url]) == [
        {"url": POLLING.url, "about": POLLING.about}, {"url": SETUP.url, "about": ""},
    ]
    assert _optional_related_links({}) == []
    assert _optional_related_links({"related_links": [{"url": SETUP.url, "about": SETUP.about}]}) == [
        {"url": SETUP.url, "about": SETUP.about},
    ]
    with pytest.raises(InvalidParamsError):
        _optional_related_links({"related_links": [SETUP.url]})


# ---------- the link a draft gets ----------


def test_the_watch_links_are_the_product_url_then_the_related_links():
    assert watch_links(URL, LINKS) == [URL, POLLING.url, SETUP.url]
    assert watch_links(None, None) == []
    assert watch_links(URL, None) == [URL]


def test_a_trailing_link_is_any_of_the_watch_links_and_the_longest_match_wins():
    links = watch_links(URL, LINKS)
    assert strip_link(f"Hi. {POLLING.url}", links) == ("Hi.", POLLING.url)
    assert strip_link(f"Hi. {URL}", links) == ("Hi.", URL)
    assert strip_link(f"Hi. {POLLING.url} there", links) == (f"Hi. {POLLING.url} there", None)
    longer = f"{URL}/docs"
    assert strip_link(f"Hi. {longer}", [URL, longer]) == ("Hi.", longer)
    text = f"Hi.\n\n{POLLING.url}"
    body, linked = strip_link(text, links)
    assert linked_max_chars(text, linked, body, 280) == 255


def test_the_reply_link_is_the_plans_pick_else_the_product_url():
    plan = picked(1)
    assert reply_link(plan, URL) == URL  # no URL until code sets it
    plan.related_link_url = POLLING.url
    assert reply_link(plan, URL) == POLLING.url
    assert reply_link(plan, None) == POLLING.url
    plan.mention_product = False
    assert reply_link(plan, URL) == URL
    assert reply_link(None, URL) == URL


# ---------- the plan picks one ----------


def test_the_plans_pick_is_a_listed_number_or_none():
    post = "How do you folks handle eventual consistency?"
    assert validate_reply_plan(picked(None), post, 2) == []
    assert validate_reply_plan(picked(2), post, 2) == []
    for bad in (0, 3, -1, True):
        assert validate_reply_plan(picked(bad), post, 2) == ["related_link must be a number from 1 to 2, or null"]
    # Without related links the key is not asked for, and a value is ignored
    assert validate_reply_plan(picked(5), post, 0) == []


def test_code_turns_the_pick_into_the_url_only_for_a_plan_that_names_the_product():
    assert chosen_related_link_url(picked(2), LINKS) == SETUP.url
    assert chosen_related_link_url(picked(None), LINKS) is None
    assert chosen_related_link_url(picked(2, mention=False), LINKS) is None
    assert chosen_related_link_url(picked(3), LINKS) is None
    assert chosen_related_link_url(picked(1), None) is None


def test_the_drafter_gets_the_picked_links_note_only():
    plan = picked(2)
    plan.related_link_url = SETUP.url
    assert related_link_about(plan, LINKS) == SETUP.about
    assert related_link_about(picked(None), LINKS) == ""
    plan.mention_product = False
    assert related_link_about(plan, LINKS) == ""
    assert related_link_about(None, LINKS) == ""
    note = related_link_note(SETUP.about, PRODUCT)
    assert f'about: "{SETUP.about}"' in note and "https://" not in note
    assert related_link_note("", PRODUCT) == ""


def test_the_plan_prompt_lists_the_notes_without_the_urls():
    links_text, key = related_links_for_plan(LINKS)
    assert f"1. {POLLING.about}" in links_text and f"2. {SETUP.about}" in links_text
    assert "https://" not in links_text + key
    assert key.startswith("\n- related_link:")
    assert related_links_for_plan(None) == ("", "")
    assert related_links_for_plan([]) == ("", "")


@pytest.mark.parametrize("value,parsed", [(2, 2), (None, None), ("2", 0), (True, 0), (1.5, 0)])
def test_the_plan_parser_keeps_a_number_and_marks_anything_else_invalid(value, parsed):
    result = {"reply_type": "add_observation", "target_point": "x", "mention_product": True,
              "mention_product_reason": "r", "related_link": value}
    assert _parse_plan(result)["related_link"] == parsed
    del result["related_link"]
    assert _parse_plan(result)["related_link"] is None


# ---------- written drafts ----------


@pytest.mark.asyncio
async def test_a_written_draft_ends_with_the_related_link_its_plan_picked(make_review_input):
    agent = LinkAgent(plans=[picked(1)])
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with _worker(env, agent=agent):
            handle = await _start(env, make_review_input, "65_written", product_url=URL, related_links=LINKS)
            card = await wait_for_card_ready(handle)
            evidence = card["evidence"]
            assert evidence["draft"]["text"] == f"{FAKE_DRAFT} {POLLING.url}"
            assert URL not in evidence["draft"]["text"]
            assert agent.plan_links == [LINKS]
            assert evidence["reply_plan"]["related_link_url"] == POLLING.url
            # The card lists the watch's links, so the edit box counts any of them
            assert evidence["related_links"] == [{"url": l.url, "about": l.about} for l in LINKS]
            # The writer got the link's room and what it covers, never the link
            assert agent.requests[0].max_chars == 256
            assert agent.requests[0].link_about == POLLING.about
            assert POLLING.about in agent.prompts[0]
            assert POLLING.url not in agent.prompts[0]
            history = await _approve(handle, evidence["draft"]["text"])
            await Replayer(workflows=[ReviewWorkflow]).replay_workflow(history)


@pytest.mark.asyncio
async def test_without_a_pick_the_draft_ends_with_the_product_url(make_review_input):
    agent = LinkAgent(plans=[picked(None)])
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with _worker(env, agent=agent):
            handle = await _start(env, make_review_input, "65_no_pick", product_url=URL, related_links=LINKS)
            card = await wait_for_card_ready(handle)
            assert card["evidence"]["draft"]["text"] == f"{FAKE_DRAFT} {URL}"
            assert card["evidence"]["reply_plan"]["related_link_url"] is None
            assert agent.requests[0].link_about == ""


@pytest.mark.asyncio
async def test_an_invalid_pick_is_replanned_with_the_reason(make_review_input):
    agent = LinkAgent(plans=[picked(7), picked(2)])
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with _worker(env, agent=agent):
            handle = await _start(env, make_review_input, "65_replan", product_url=URL, related_links=LINKS)
            card = await wait_for_card_ready(handle)
            assert card["evidence"]["draft"]["text"] == f"{FAKE_DRAFT} {SETUP.url}"
            assert len(agent.plan_links) == 2


@pytest.mark.asyncio
async def test_a_draft_that_does_not_name_the_product_gets_no_link_even_with_a_pick(make_review_input):
    text = "Good question about distributed clusters. What are you using today?"
    agent = LinkAgent(texts=[text], plans=[picked(1, mention=False)])
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with _worker(env, agent=agent):
            handle = await _start(env, make_review_input, "65_no_mention", product_url=URL, related_links=LINKS)
            card = await wait_for_card_ready(handle)
            assert card["evidence"]["draft"]["text"] == text
            assert card["evidence"]["reply_plan"]["related_link_url"] is None


@pytest.mark.asyncio
async def test_an_edit_ending_with_any_watch_link_is_checked_without_it(make_review_input):
    agent = LinkAgent(plans=[picked(1)])
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with _worker(env, agent=agent):
            handle = await _start(env, make_review_input, "65_edit", product_url=URL, related_links=LINKS)
            await wait_for_card_ready(handle)
            body = f"Hard thing to get right. {CLAIM}"
            results = []
            for link in ("", POLLING.url, SETUP.url, URL):
                text = f"{body} {link}".rstrip()
                await handle.execute_update("edit", args=[text, str(uuid.uuid4())])
                card = await query_card(handle)
                assert card["edited_text_gate_state"] == "passed", link
                results.append([r["sentence"] for r in card["edited_text_gate_results"]])
            assert all(r == results[0] for r in results)
            # A swapped-in link is a link, with X's 256-character budget before it
            long_edit = f"{OPENER} {CLAIM} {LONG_QUESTION}"
            assert 256 < len(long_edit) <= 280
            await handle.execute_update("edit", args=[f"{long_edit} {SETUP.url}", str(uuid.uuid4())])
            card = await query_card(handle)
            assert any("at most 256 characters" in r["reason"] for r in card["edited_text_gate_results"])


@pytest.mark.asyncio
async def test_a_nudged_redraft_gets_the_picked_link_once_and_the_drafter_never_sees_it(make_review_input):
    agent = LinkAgent(plans=[picked(2)])
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with _worker(env, agent=agent):
            handle = await _start(env, make_review_input, "65_nudge", product_url=URL, related_links=LINKS)
            await wait_for_card_ready(handle)
            nudged = await handle.execute_update("nudge", args=["Shorter please", str(uuid.uuid4())])
            assert nudged.endswith(f" {SETUP.url}") and nudged.count("https://") == 1
            assert all(t is None or "https://" not in t for t in agent.previous_texts)
            history = await _approve(handle, nudged)
            await Replayer(workflows=[ReviewWorkflow]).replay_workflow(history)


# ---------- assembled drafts ----------


@pytest.mark.asyncio
async def test_an_assembled_draft_ends_with_the_related_link_its_plan_picked(make_review_input):
    agent = LinkAgent(plans=[picked(2)])
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with _worker(env, agent=agent, draft_mode="assembled"):
            handle = await _start(env, make_review_input, "65_assembled", product_url=URL, related_links=LINKS)
            card = await wait_for_card_ready(handle)
            draft = card["evidence"]["draft"]
            assert any(seg["kind"] == "claim" for seg in draft["segments"])
            assert draft["text"].endswith(f" {SETUP.url}") and draft["text"].count("https://") == 1
            assert draft["claim_gate"]["passed"]
            # An edit that keeps the link is checked without it
            await handle.execute_update("edit", args=[draft["text"], str(uuid.uuid4())])
            assert (await query_card(handle))["edited_text_gate_state"] == "passed"


# ---------- a watch passes the links to its Reviews ----------


async def _wait_started(handle):
    for _ in range(200):
        try:
            await handle.describe()
            return
        except Exception:
            await asyncio.sleep(0.05)


@pytest.mark.asyncio
async def test_a_watch_with_related_links_gives_its_reviews_the_picked_link(make_topic_watch_input):
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with _worker(env, workflows=[TopicWatchWorkflow, ReviewWorkflow]):
            watch = await env.client.start_workflow(
                TopicWatchWorkflow.run,
                make_topic_watch_input(query="reliability distributed systems", product_name=PRODUCT,
                                       product_url=URL, related_links=LINKS),
                id="watch:test:reliability_65", task_queue="test",
            )
            review = env.client.get_workflow_handle("review:test:1001")
            await _wait_started(review)
            card = await wait_for_card_ready(review)
            # The fake planner picks the first link
            assert card["evidence"]["draft"]["text"].endswith(f" {POLLING.url}")
            await watch.signal("stop")
            await watch.result()
            await Replayer(workflows=[TopicWatchWorkflow, ReviewWorkflow]).replay_workflow(
                await watch.fetch_history()
            )


@pytest.mark.asyncio
async def test_continue_as_new_keeps_the_related_links(make_topic_watch_input):
    from datetime import timedelta

    from backend.workflows.review import ReviewConfig
    from backend.workflows.topic_watch import TopicWatchInput

    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with _worker(env, workflows=[TopicWatchWorkflow, ReviewWorkflow]):
            watch = await env.client.start_workflow(
                TopicWatchWorkflow.run,
                make_topic_watch_input(
                    query="reliability distributed systems", product_name=PRODUCT, product_url=URL,
                    related_links=LINKS, continue_as_new_after=1, max_results=2,
                    # As in test_topic_watch_workflow: keeps the Reviews' timers
                    # out of the way of the time-skipping server
                    review_config=ReviewConfig(review_timeout_hours=48),
                ),
                id="watch:test:reliability_65_can", task_queue="test",
            )
            first_run = watch.result_run_id
            await env.sleep(timedelta(hours=1.5))
            description = await watch.describe()
            assert description.run_id != first_run
            history = await env.client.get_workflow_handle(watch.id, run_id=description.run_id).fetch_history()
            started = history.events[0].workflow_execution_started_event_attributes
            (carried,) = await env.client.data_converter.decode(started.input.payloads, [TopicWatchInput])
            assert carried.related_links == LINKS
            assert carried.product_url == URL
            await watch.signal("stop")
            assert await watch.result() == "stopped"


@pytest.mark.asyncio
async def test_the_api_starts_a_watch_with_its_related_links_and_none_without(monkeypatch):
    """A watch without them gets None, so its input is what it was before."""
    import httpx

    started = []

    class _Temporal:
        async def start_workflow(self, workflow, input, **kwargs):
            started.append(input)

    monkeypatch.setattr(api, "temporal_client", _Temporal())
    body = {
        "account": "founder", "topic": "distributed systems", "query": "distributed systems reliability",
        "product_brief": "We build Acme.", "product_name": PRODUCT, "product_url": URL,
    }
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api.app), base_url="http://localhost:8000") as http:
        assert (await http.post("/api/watch/start", json=body)).status_code == 200
        with_links = {**body, "topic": "other", "related_links": [{"url": POLLING.url, "about": POLLING.about}]}
        assert (await http.post("/api/watch/start", json=with_links)).status_code == 200
        bad = {**body, "topic": "third", "related_links": [{"url": URL, "about": "again"}]}
        assert (await http.post("/api/watch/start", json=bad)).status_code == 422
    assert started[0].related_links is None
    assert started[1].related_links == [POLLING]


# ---------- replay of histories recorded before the change ----------

# Recorded on main c9a6d50 with fake adapters and a product URL, as the live
# workflows run: a TopicWatch in flight after its first search, a text-free
# written Review edited, nudged and approved, and a text-free assembled
# Review at its card. Synthetic data; worker identities scrubbed.
MAIN_C9A6D50_HISTORIES = [
    ("topic_watch_history_main_c9a6d50_in_flight.json", "watch:test:reliability_main_c9a6d50_in_flight"),
    ("review_history_main_c9a6d50_text_free_written_edit_nudge_approve.json",
     "review:test:1001_main_c9a6d50_written"),
    ("review_history_main_c9a6d50_text_free_assembled_card_ready.json", "review:test:1001_main_c9a6d50_assembled"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("fixture,workflow_id", MAIN_C9A6D50_HISTORIES)
async def test_histories_recorded_before_related_links_replay(fixture, workflow_id):
    history = WorkflowHistory.from_json(workflow_id, (FIXTURES / fixture).read_text())
    await Replayer(workflows=[TopicWatchWorkflow, ReviewWorkflow]).replay_workflow(history)


def test_the_recorded_histories_have_a_product_url_and_no_related_links():
    """Control: the fixtures are the shape the live workflows have."""
    import base64

    for fixture, _ in MAIN_C9A6D50_HISTORIES:
        events = json.loads((FIXTURES / fixture).read_text())["events"]
        started = events[0]["workflowExecutionStartedEventAttributes"]["input"]["payloads"][0]["data"]
        start_input = json.loads(base64.b64decode(started))
        assert start_input.get("product_url") == URL
        assert "related_links" not in start_input
        assert start_input.get("post") is None
