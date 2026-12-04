"""The TopicWatch search's retry policy (2026-12-02, follow-up to PR #61).

`watch:geediab:agent-babysitting` used its 3 search attempts within about
3 seconds after the laptop woke, before the network was back (DNS
ConnectError), so the poll was lost and the next search waited 3 hours. Now:

- The search retries after 5, 10, 20, 40 and 60 s (6 attempts, 2 min 15 s of
  waiting), long enough for a wake or a Wi-Fi reconnect.
- Only transient X request errors are retried. X 400, 401, 403, 404, a
  misconfigured request and anything not classified fail at once, and a
  rate limit (429) is left to the next poll.
- At most SEARCH_MAX_BILLED_ATTEMPTS (3) attempts of one search may hold X
  reads: the worst case a poll reserves against the daily caps is what it
  was with 3 attempts. Attempts whose request never reached X hold nothing.
- Replay does not compare retry policies or timeouts (temporalio 1.7.1), so
  the change needs no patch: watches recorded on main replay, and a control
  shows the replayer does compare the activity type.
"""

import asyncio
import json
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from temporalio import activity
from temporalio.client import WorkflowExecutionStatus, WorkflowFailureError, WorkflowHistory
from temporalio.converter import DataConverter
from temporalio.common import RetryPolicy
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, UnsandboxedWorkflowRunner, Worker

from backend.activities.x_activities import (
    XActivities,
    retry_search_attempt,
)
from backend.adapters.http_x_client import HttpXClient
from backend.budget import (
    count_possibly_billed_x_attempts,
    reconcile_x_reads,
    release_x_reservation,
    reserve_x_budget,
)
from backend.config import get_settings
from backend.database import BudgetLedgerDB, get_db
from backend.search_errors import (
    NOT_TRANSIENT_TRANSPORT_ERROR_TYPES,
    SEARCH_MAX_BILLED_ATTEMPTS,
    SEARCH_RETRIES_STOPPED_TYPE,
    TRANSIENT_TRANSPORT_ERROR_TYPES,
    X_HTTP_STATUS_ERROR_TYPE,
)
from backend.workflows.review import ReviewWorkflow
from backend.workflows.topic_watch import TopicWatchConfig, TopicWatchInput, TopicWatchWorkflow

FIXTURES = Path(__file__).parent / "fixtures"
SEARCH_URL = "https://api.x.com/2/tweets/search/recent"


# ---------- the policy ----------

def _waits(policy: RetryPolicy) -> list[float]:
    """The wait before each retry, as Temporal computes it."""
    waits, interval = [], policy.initial_interval.total_seconds()
    for _ in range(policy.maximum_attempts - 1):
        waits.append(min(interval, policy.maximum_interval.total_seconds()))
        interval *= policy.backoff_coefficient
    return waits


def test_the_default_policy_rides_out_a_wake():
    policy = TopicWatchConfig().search_retry_policy()
    assert policy.maximum_attempts == 6
    assert _waits(policy) == [5, 10, 20, 40, 60]
    assert sum(_waits(policy)) == 135  # 2 min 15 s of waiting
    assert policy.non_retryable_error_types is None  # the activity decides


def test_a_watch_recorded_before_the_fields_gets_the_policy():
    """A running watch's input has no search_* fields: it decodes to the
    defaults, whose policy is the one the watch passes to its search
    (test_a_wake_is_ridden_out_within_the_poll checks the scheduled
    policy). So a running watch needs no restart."""
    history = WorkflowHistory.from_json(
        "watch:test:reliability_main_68fd00d_recovered",
        (FIXTURES / "topic_watch_history_main_68fd00d_recovered.json").read_text(),
    )
    payload = history.events[0].workflow_execution_started_event_attributes.input.payloads[0]
    assert b"search_max_attempts" not in payload.data
    [watch_input] = asyncio.run(DataConverter.default.decode([payload], [TopicWatchInput]))
    assert watch_input.config == TopicWatchConfig(
        poll_interval_hours=1, activity_timeout_medium_sec=30, activity_max_attempts=3
    )
    assert watch_input.config.search_retry_policy() == TopicWatchConfig().search_retry_policy()


# ---------- which failed attempts are retried ----------

def _request():
    return httpx.Request("GET", SEARCH_URL)


def _status_error(status: int) -> httpx.HTTPStatusError:
    return httpx.HTTPStatusError("synthetic", request=_request(), response=httpx.Response(status, request=_request()))


def test_only_transient_request_errors_are_retried():
    for name in TRANSIENT_TRANSPORT_ERROR_TYPES:
        assert retry_search_attempt(getattr(httpx, name)("synthetic", request=_request())), name
    for name in NOT_TRANSIENT_TRANSPORT_ERROR_TYPES:
        assert not retry_search_attempt(getattr(httpx, name)("synthetic", request=_request())), name
    for status in (408, 500, 502, 503, 504):
        assert retry_search_attempt(_status_error(status)), status
    for status in (400, 401, 403, 404, 429):
        assert not retry_search_attempt(_status_error(status)), status
    assert not retry_search_attempt(ApplicationError("rate limited", type="RateLimitError"))
    assert not retry_search_attempt(ValueError("nobody classified this"))


# ---------- the ledger count ----------

def _reserve(attempt, activity_id="1"):
    _, day = reserve_x_budget(
        reads_needed=10, cost_per_read=0.005, workflow_id="watch:test:count",
        workflow_run_id="run", activity_id=activity_id, attempt=attempt,
    )
    return day


def _settle(attempt, day, reads):
    reconcile_x_reads(
        reserved_reads=10, actual_reads=reads, reservation_date=day, workflow_id="watch:test:count",
        workflow_run_id="run", activity_id="1", cost_per_read=0.005, attempt=attempt,
    )


def test_the_count_of_attempts_that_may_have_cost_reads():
    day = _reserve(1)  # open: a 5xx or a timeout
    _reserve(2)
    release_x_reservation(10, day, "watch:test:count", "run", "1", 0.005, attempt=2)  # never reached X
    _reserve(3)
    _settle(3, day, 4)  # X returned 4 posts, then storing them failed
    _reserve(4)
    _settle(4, day, 0)  # X returned nothing
    _reserve(1, activity_id="2")  # another search
    assert count_possibly_billed_x_attempts("watch:test:count", "run", "1") == 2
    assert count_possibly_billed_x_attempts("watch:test:count", "other-run", "1") == 0


# ---------- end to end: the real activity and HTTP adapter, X mocked ----------

EMPTY_SEARCH = {"meta": {"result_count": 0}}


def _ledger_reads() -> float:
    db = get_db()
    try:
        return sum(row.x_reads for row in db.query(BudgetLedgerDB).all())
    finally:
        db.close()


class ScriptedX:
    """X answers each request with the next outcome of `script` (an
    exception to raise, a status, a response body, or "hang"); then an empty
    search result.
    Records each attempt and when it started."""

    def __init__(self, script):
        self.script = list(script)
        self.attempts = []

    async def handler(self, request):
        info = activity.info()
        self.attempts.append((info.attempt, info.started_time))
        outcome = self.script.pop(0) if self.script else None
        if outcome == "hang":
            await asyncio.sleep(30)
        if isinstance(outcome, Exception):
            raise outcome
        if isinstance(outcome, int):
            return httpx.Response(outcome, json={"title": "synthetic"}, request=request)
        if isinstance(outcome, dict):
            return httpx.Response(200, json=outcome, request=request)
        return httpx.Response(200, json=EMPTY_SEARCH, request=request)

    @property
    def gaps(self):
        times = [scheduled for _, scheduled in self.attempts]
        return [round((b - a).total_seconds()) for a, b in zip(times, times[1:])]


def _dns_error():
    return httpx.ConnectError("[Errno 8] nodename nor servname provided, or not known", request=_request())


async def _run_watch(make_topic_watch_input, x: ScriptedX, workflow_id, *, config=None, until=timedelta(minutes=10)):
    """Start a watch on the real search activity, advance time by `until`
    and return (outcome, history): outcome is the watch's get_status answer
    (the watch is then stopped) or the WorkflowFailureError it failed with."""
    client = HttpXClient("synthetic-token")
    client._client = httpx.AsyncClient(transport=httpx.MockTransport(x.handler))
    activities = XActivities(client)
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(env.client, task_queue="retry", workflows=[TopicWatchWorkflow], activities=[activities.search_recent]):
            handle = await env.client.start_workflow(
                TopicWatchWorkflow.run,
                make_topic_watch_input(config=config or TopicWatchConfig(poll_interval_hours=1)),
                id=workflow_id,
                task_queue="retry",
            )
            await env.sleep(until)
            if (await handle.describe()).status == WorkflowExecutionStatus.RUNNING:
                outcome = await handle.query("get_status")
                await handle.signal("stop")
                assert await handle.result() == "stopped"
            else:
                with pytest.raises(WorkflowFailureError) as excinfo:
                    await handle.result()
                outcome = excinfo.value
            history = await handle.fetch_history()
    return outcome, history


@pytest.mark.asyncio
async def test_a_wake_is_ridden_out_within_the_poll(make_topic_watch_input):
    """The live case: DNS fails for the first attempts after a wake, then the
    network is back. The same poll searches, nothing is recorded as failed,
    and the failed attempts hold no X reads."""
    x = ScriptedX([_dns_error(), _dns_error(), _dns_error()])
    status, history = await _run_watch(make_topic_watch_input, x, "watch:test:wake")
    assert [attempt for attempt, _ in x.attempts] == [1, 2, 3, 4]
    assert x.gaps == [5, 10, 20]
    assert status["consecutive_search_failures"] == 0 and status["last_search_error"] is None
    assert _ledger_reads() == 0

    scheduled = [e.activity_task_scheduled_event_attributes for e in history.events if e.HasField("activity_task_scheduled_event_attributes")]
    policy = scheduled[0].retry_policy
    assert (policy.initial_interval.seconds, policy.backoff_coefficient, policy.maximum_interval.seconds, policy.maximum_attempts) == (5, 2.0, 60, 6)
    assert scheduled[0].start_to_close_timeout.seconds == 30
    await Replayer(workflows=[TopicWatchWorkflow]).replay_workflow(history)


@pytest.mark.asyncio
async def test_a_network_that_stays_down_uses_every_attempt_for_free(make_topic_watch_input):
    x = ScriptedX([_dns_error()] * 6)
    status, _ = await _run_watch(make_topic_watch_input, x, "watch:test:down")
    assert len(x.attempts) == 6
    assert x.gaps == [5, 10, 20, 40, 60]
    assert status["consecutive_search_failures"] == 1
    assert status["last_search_error"].startswith("ConnectError: [Errno 8]")
    assert _ledger_reads() == 0  # no request reached X


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [400, 401, 403, 404])
async def test_a_permanent_error_fails_at_once(make_topic_watch_input, status_code):
    x = ScriptedX([status_code] * 6)
    failure, _ = await _run_watch(make_topic_watch_input, x, f"watch:test:permanent-{status_code}")
    assert isinstance(failure, WorkflowFailureError)
    assert len(x.attempts) == 1
    cause = failure.cause.cause
    assert cause.type == X_HTTP_STATUS_ERROR_TYPE and cause.details == (status_code,)
    assert _ledger_reads() == 0  # X refused it: released


@pytest.mark.asyncio
async def test_an_unclassified_error_fails_at_once(make_topic_watch_input):
    x = ScriptedX([ValueError("nobody classified this")] * 6)
    failure, _ = await _run_watch(make_topic_watch_input, x, "watch:test:unclassified")
    assert isinstance(failure, WorkflowFailureError)
    assert len(x.attempts) == 1
    assert failure.cause.cause.type == "ValueError"


@pytest.mark.asyncio
async def test_a_rate_limit_waits_for_the_next_poll(make_topic_watch_input):
    """A 429 is not retried within the poll; the watch counts it and the
    next poll (1 h later) searches again and succeeds."""
    x = ScriptedX([429])
    status, _ = await _run_watch(make_topic_watch_input, x, "watch:test:rate-limit")
    assert len(x.attempts) == 1
    assert status["consecutive_search_failures"] == 1
    assert status["last_search_error"].startswith("RateLimitError")
    assert _ledger_reads() == 0

    x = ScriptedX([429])
    status, _ = await _run_watch(
        make_topic_watch_input, x, "watch:test:rate-limit-then-ok", until=timedelta(hours=1, minutes=10)
    )
    assert [attempt for attempt, _ in x.attempts] == [1, 1]  # one attempt per poll
    assert status["consecutive_search_failures"] == 0 and status["last_search_error"] is None


@pytest.mark.asyncio
async def test_attempts_that_may_have_cost_reads_stop_at_the_old_worst_case(make_topic_watch_input, monkeypatch):
    """X 503 on every attempt: each may have been billed, so the search stops
    after 3, holding 3 × 10 reads, as 3 attempts did before. A Review can
    still reserve a read under a cap of 31."""
    x = ScriptedX([503] * 6)
    status, history = await _run_watch(make_topic_watch_input, x, "watch:test:outage")
    assert len(x.attempts) == SEARCH_MAX_BILLED_ATTEMPTS == 3
    assert status["consecutive_search_failures"] == 1
    assert status["last_search_error"].startswith("XHttpStatusError:")
    [failed] = [e.activity_task_failed_event_attributes for e in history.events if e.HasField("activity_task_failed_event_attributes")]
    assert failed.failure.application_failure_info.non_retryable
    assert failed.failure.message.endswith("(not retried: 3 attempts of this search may have cost X reads)")
    assert _ledger_reads() == 3 * 10

    monkeypatch.setenv("DAILY_POST_READ_CAP", "31")
    get_settings.cache_clear()
    reserve_x_budget(reads_needed=1, workflow_id="review:test:1", workflow_run_id="r", activity_id="1", attempt=1)


@pytest.mark.asyncio
async def test_free_attempts_do_not_count_toward_the_limit(make_topic_watch_input):
    x = ScriptedX([_dns_error(), 503, _dns_error(), 503, 503, 503])
    status, _ = await _run_watch(make_topic_watch_input, x, "watch:test:mixed")
    assert len(x.attempts) == 5  # the third 503 is the third paid attempt
    assert status["consecutive_search_failures"] == 1
    assert _ledger_reads() == 3 * 10


@pytest.mark.asyncio
async def test_attempts_that_timed_out_count_toward_the_limit(make_topic_watch_input):
    """An attempt that times out cannot release or count anything itself:
    its reservation stays open. The fourth attempt sees 3 of them and does
    not search."""
    x = ScriptedX(["hang"] * 6)
    status, _ = await _run_watch(
        make_topic_watch_input, x, "watch:test:hang",
        config=TopicWatchConfig(poll_interval_hours=1, activity_timeout_medium_sec=1),
    )
    assert len(x.attempts) == 3
    assert status["consecutive_search_failures"] == 1
    assert status["last_search_error"].startswith(f"{SEARCH_RETRIES_STOPPED_TYPE}: Not searching again")
    assert _ledger_reads() == 3 * 10


ONE_POST = {
    "data": [{
        "id": "9101",
        "text": "Synthetic post about reliability.",
        "author_id": "a1",
        "created_at": "2026-11-24T00:00:00.000Z",
        "conversation_id": "9101",
        "reply_settings": "everyone",
        "public_metrics": {"like_count": 0, "reply_count": 0, "retweet_count": 0, "quote_count": 0},
    }],
    "includes": {"users": [{
        "id": "a1", "username": "synthetic_a1", "name": "Synthetic User",
        "verified": False, "public_metrics": {"followers_count": 10},
    }]},
    "meta": {"newest_id": "9101", "result_count": 1},
}


@pytest.mark.asyncio
async def test_a_failure_after_x_answered_stops_at_the_limit(make_topic_watch_input, monkeypatch):
    """X answers with a post (billed: 1 read, settled) and storing it fails.
    Each attempt pays again, so the search stops after 3; the error keeps its
    type, so the watch fails on it as before (it is not classified)."""
    import backend.review_docs as review_docs

    def failing_store(posts):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(review_docs, "store_posts", failing_store)
    x = ScriptedX([ONE_POST] * 6)
    failure, history = await _run_watch(make_topic_watch_input, x, "watch:test:store-fails")
    assert len(x.attempts) == SEARCH_MAX_BILLED_ATTEMPTS == 3
    assert x.gaps == [5, 10]
    assert isinstance(failure, WorkflowFailureError)
    cause = failure.cause.cause
    assert cause.type == "RuntimeError" and cause.non_retryable
    assert cause.message.endswith("(not retried: 3 attempts of this search may have cost X reads)")
    assert _ledger_reads() == 3  # each attempt settled to the 1 post X returned


@pytest.mark.asyncio
async def test_a_failed_release_does_not_hide_a_permanent_error(make_topic_watch_input, monkeypatch):
    """X refuses the token (401) and releasing the reservation fails: the 401
    still fails the watch at once, not a database error that would be retried."""
    import backend.activities.x_activities as x_activities

    def failing_release(*args, **kwargs):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(x_activities, "release_x_reservation", failing_release)
    x = ScriptedX([401] * 6)
    failure, _ = await _run_watch(make_topic_watch_input, x, "watch:test:release-fails")
    assert isinstance(failure, WorkflowFailureError)
    assert len(x.attempts) == 1
    cause = failure.cause.cause
    assert cause.type == X_HTTP_STATUS_ERROR_TYPE and cause.details == (401,)


@pytest.mark.asyncio
async def test_an_unreadable_ledger_stops_retrying_without_failing_the_watch(make_topic_watch_input, monkeypatch):
    """A wake's DNS error (free, so the ledger is not read), then the ledger
    cannot be read before the retry: the search stops for this poll (as
    _billed_attempts_used_up does), and the watch records a failed search
    instead of failing."""
    import backend.activities.x_activities as x_activities

    def failing_count(*args, **kwargs):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(x_activities, "count_possibly_billed_x_attempts", failing_count)
    x = ScriptedX([_dns_error()] * 6)
    status, _ = await _run_watch(make_topic_watch_input, x, "watch:test:ledger-unreadable")
    assert len(x.attempts) == 1
    assert status["consecutive_search_failures"] == 1


# ---------- replay ----------

RECOVERED = ("topic_watch_history_main_68fd00d_recovered.json", "watch:test:reliability_main_68fd00d_recovered")
RECORDED_ON_MAIN = [
    RECOVERED,
    ("topic_watch_history_main_d32b268_transient_failed.json", "watch:test:reliability_main_d32b268_transient_failed"),
    ("topic_watch_history_main_d32b268_in_flight.json", "watch:test:reliability_main_d32b268_in_flight"),
]


def _history(fixture, workflow_id):
    return WorkflowHistory.from_json(workflow_id, (FIXTURES / fixture).read_text())


def test_the_main_fixture_was_scheduled_with_the_old_policy():
    """Recorded on main 68fd00d (synthetic, scrubbed): the first search fails
    3 times on a DNS error within the old policy, the watch continues, the
    next poll's search succeeds and the watch sleeps."""
    events = json.loads((FIXTURES / RECOVERED[0]).read_text())["events"]
    scheduled = [e["activityTaskScheduledEventAttributes"] for e in events if e["eventType"] == "EVENT_TYPE_ACTIVITY_TASK_SCHEDULED"]
    assert len(scheduled) == 2
    assert all(s["retryPolicy"] == {"initialInterval": "1s", "backoffCoefficient": 2.0, "maximumInterval": "100s", "maximumAttempts": 3} for s in scheduled)
    outcomes = [e for e in events if e["eventType"] in ("EVENT_TYPE_ACTIVITY_TASK_FAILED", "EVENT_TYPE_ACTIVITY_TASK_COMPLETED")]
    assert [e["eventType"] for e in outcomes] == ["EVENT_TYPE_ACTIVITY_TASK_FAILED", "EVENT_TYPE_ACTIVITY_TASK_COMPLETED"]
    failed = outcomes[0]["activityTaskFailedEventAttributes"]
    assert failed["retryState"] == "RETRY_STATE_MAXIMUM_ATTEMPTS_REACHED"
    assert failed["failure"]["applicationFailureInfo"]["type"] == "ConnectError"
    assert "[Errno 8]" in failed["failure"]["message"]
    started = [e["activityTaskStartedEventAttributes"] for e in events if e["eventType"] == "EVENT_TYPE_ACTIVITY_TASK_STARTED"]
    assert [s["attempt"] for s in started] == [3, 1]  # the failed search's last attempt, then the next poll's
    assert "EVENT_TYPE_WORKFLOW_EXECUTION_FAILED" not in {e["eventType"] for e in events}
    assert events[-1]["eventType"] == "EVENT_TYPE_TIMER_STARTED"


@pytest.mark.asyncio
@pytest.mark.parametrize("fixture,workflow_id", RECORDED_ON_MAIN)
async def test_watches_recorded_on_main_replay(fixture, workflow_id):
    await Replayer(workflows=[TopicWatchWorkflow, ReviewWorkflow]).replay_workflow(_history(fixture, workflow_id))


def _rewrite_search(monkeypatch, **changes):
    from backend.workflows import topic_watch

    real = topic_watch.workflow.execute_activity

    async def execute_activity(activity_name, *args, **kwargs):
        if "activity" in changes:
            activity_name = changes["activity"]
        for key in ("retry_policy", "start_to_close_timeout", "schedule_to_close_timeout"):
            if key in changes:
                kwargs[key] = changes[key]
        return await real(activity_name, *args, **kwargs)

    monkeypatch.setattr(topic_watch.workflow, "execute_activity", execute_activity)


async def _replay_failure(history):
    result = await Replayer(
        workflows=[TopicWatchWorkflow], workflow_runner=UnsandboxedWorkflowRunner()
    ).replay_workflow(history, raise_on_replay_failure=False)
    return result.replay_failure


@pytest.mark.asyncio
async def test_replay_does_not_compare_retry_policies_or_timeouts(monkeypatch):
    """Why the policy change needs no patch: temporalio 1.7.1 replays a
    history whose search was scheduled with another retry policy and other
    timeouts. If an SDK upgrade starts comparing them, this fails, and the
    change must go behind workflow.patched."""
    _rewrite_search(
        monkeypatch,
        retry_policy=RetryPolicy(initial_interval=timedelta(seconds=7), maximum_attempts=9, non_retryable_error_types=["X"]),
        start_to_close_timeout=timedelta(seconds=123),
        schedule_to_close_timeout=timedelta(minutes=17),
    )
    assert await _replay_failure(_history(*RECOVERED)) is None


@pytest.mark.asyncio
async def test_control_replay_compares_the_activity_type(monkeypatch):
    """Control: the same replay catches a changed scheduling command, so the
    test above passes because the policy is not compared, not because
    nothing is."""
    _rewrite_search(monkeypatch, activity="search_recent_renamed")
    failure = await _replay_failure(_history(*RECOVERED))
    assert failure is not None and "nondetermin" in str(failure).lower()
