"""A TopicWatch survives transient search failures (2026-12-02).

`watch:geediab:agent-babysitting` failed for good when a laptop network drop
made all 3 attempts of its search fail with httpx.ConnectError. Now:

- A transient failure (network or connection error, activity timeout, X 5xx,
  408 or 429) is recorded and the watch searches again at its next poll.
- A permanent one (X 400, 401, 403, 404, a misconfigured request) and any
  error not classified still fail the watch.
- The watch counts failed searches in a row; a successful search resets the
  count; Continue-As-New carries it. GET /api/watches flags a watch at
  SEARCH_FAILURE_WARNING_THRESHOLD.
- The new path is behind CONTINUE_ON_TRANSIENT_SEARCH_ERROR_PATCH_ID:
  histories recorded on main d32b268 (one of them failed on a ConnectError
  exactly as the live watch did) replay, and forcing the patch breaks the
  failed one, because the new code would have continued instead of failing.
"""

import asyncio
import base64
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from temporalio import activity
from temporalio.client import WorkflowExecutionStatus, WorkflowFailureError, WorkflowHistory
from temporalio.exceptions import (
    ActivityError,
    ApplicationError,
    RetryState,
    TimeoutError as TemporalTimeoutError,
    TimeoutType,
)
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, UnsandboxedWorkflowRunner, Worker

import backend.api as api
from backend.activities.x_activities import SearchRecentInput, SearchRecentOutput
from backend.budget import BudgetExceeded
from backend.search_errors import (
    MAX_SEARCH_ERROR_CHARS,
    NOT_TRANSIENT_TRANSPORT_ERROR_TYPES,
    SEARCH_FAILURE_WARNING_THRESHOLD,
    TRANSIENT_TRANSPORT_ERROR_TYPES,
    X_HTTP_STATUS_ERROR_TYPE,
    describe_search_error,
    is_transient_search_error,
)
from backend.workflows.review import ReviewWorkflow
from backend.workflows.topic_watch import (
    CONTINUE_ON_TRANSIENT_SEARCH_ERROR_PATCH_ID,
    TopicWatchConfig,
    TopicWatchWorkflow,
)

FIXTURES = Path(__file__).parent / "fixtures"
SEARCH_URL = "https://api.x.invalid/2/tweets/search/recent"


# ---------- classification ----------

def _activity_error(cause: BaseException) -> ActivityError:
    error = ActivityError(
        "Activity task failed",
        scheduled_event_id=5,
        started_event_id=6,
        identity="1@test-worker",
        activity_type="search_recent",
        activity_id="1",
        retry_state=RetryState.MAXIMUM_ATTEMPTS_REACHED,
    )
    error.__cause__ = cause
    return error


def _x_status(status: int) -> ApplicationError:
    return ApplicationError(f"Server error '{status}'", status, type=X_HTTP_STATUS_ERROR_TYPE)


TRANSIENT_CAUSES = [
    pytest.param(ApplicationError("[Errno 8] nodename nor servname provided", type="ConnectError"), id="dns-connect-error"),
    pytest.param(ApplicationError("timed out", type="ConnectTimeout"), id="connect-timeout"),
    pytest.param(ApplicationError("timed out", type="ReadTimeout"), id="read-timeout"),
    pytest.param(ApplicationError("reset", type="ReadError"), id="read-error"),
    pytest.param(ApplicationError("closed", type="RemoteProtocolError"), id="remote-protocol"),
    pytest.param(TemporalTimeoutError("activity timeout", type=TimeoutType.START_TO_CLOSE, last_heartbeat_details=[]), id="activity-timeout"),
    pytest.param(ApplicationError("X API rate limited", type="RateLimitError"), id="x-429"),
    pytest.param(_x_status(408), id="x-408"),
    pytest.param(_x_status(500), id="x-500"),
    pytest.param(_x_status(503), id="x-503"),
]

PERMANENT_CAUSES = [
    pytest.param(_x_status(400), id="x-400-malformed-query"),
    pytest.param(_x_status(401), id="x-401"),
    pytest.param(_x_status(403), id="x-403"),
    pytest.param(_x_status(404), id="x-404"),
    pytest.param(ApplicationError("no status", type=X_HTTP_STATUS_ERROR_TYPE), id="x-status-without-status"),
    pytest.param(ApplicationError("bool", True, type=X_HTTP_STATUS_ERROR_TYPE), id="x-status-not-an-int"),
    pytest.param(ApplicationError("Client error '401 Unauthorized'", type="HTTPStatusError"), id="raw-http-status-error"),
    pytest.param(ApplicationError("bad scheme", type="UnsupportedProtocol"), id="unsupported-protocol"),
    pytest.param(ApplicationError("bad request", type="LocalProtocolError"), id="local-protocol"),
    pytest.param(ApplicationError("< 1h", type="InvalidPollInterval", non_retryable=True), id="invalid-poll"),
    pytest.param(BudgetExceeded("Would exceed daily read cap"), id="budget-exceeded"),
    pytest.param(ApplicationError("Expecting value", type="JSONDecodeError"), id="unclassified"),
    pytest.param(ApplicationError("database is locked", type="OperationalError"), id="unclassified-sqlite"),
]


@pytest.mark.parametrize("cause", TRANSIENT_CAUSES)
def test_transient_causes(cause):
    assert is_transient_search_error(_activity_error(cause))


@pytest.mark.parametrize("cause", PERMANENT_CAUSES)
def test_permanent_and_unclassified_causes(cause):
    assert not is_transient_search_error(_activity_error(cause))


def test_only_activity_failures_are_classified():
    # The same cause outside an ActivityError (a bug in the workflow itself)
    assert not is_transient_search_error(ApplicationError("x", type="ConnectError"))
    assert not is_transient_search_error(RuntimeError("boom"))


def _subclasses(cls):
    for sub in cls.__subclasses__():
        yield sub
        yield from _subclasses(sub)


def test_every_httpx_transport_error_is_classified():
    """A new httpx transport error must be put on one side on purpose."""
    names = {cls.__name__ for cls in _subclasses(httpx.TransportError)} | {"TransportError"}
    assert names <= TRANSIENT_TRANSPORT_ERROR_TYPES | NOT_TRANSIENT_TRANSPORT_ERROR_TYPES
    assert not TRANSIENT_TRANSPORT_ERROR_TYPES & NOT_TRANSIENT_TRANSPORT_ERROR_TYPES
    assert "ConnectError" in TRANSIENT_TRANSPORT_ERROR_TYPES


def test_describe_search_error_is_short_and_single_line():
    error = _activity_error(ApplicationError("line one\nline two " + "x" * 1000, type="ConnectError"))
    text = describe_search_error(error)
    assert text.startswith("ConnectError: line one line two")
    assert len(text) == MAX_SEARCH_ERROR_CHARS and "\n" not in text
    timeout = _activity_error(TemporalTimeoutError("activity timeout", type=TimeoutType.START_TO_CLOSE, last_heartbeat_details=[]))
    assert describe_search_error(timeout) == "Timeout (START_TO_CLOSE): activity timeout"


# ---------- the watch, end to end on the time-skipping server ----------

def _request():
    return httpx.Request("GET", SEARCH_URL)


def _config(**overrides):
    # One attempt per search: these tests are about what the watch does with
    # a failed search. The search's retries are in test_search_retry_policy.py.
    values = dict(poll_interval_hours=1, activity_timeout_medium_sec=10, search_max_attempts=1)
    values.update(overrides)
    return TopicWatchConfig(**values)


def scripted_search(script):
    """A search_recent activity that takes each poll's outcome from `script`
    (keyed by the iteration in the idempotency key; missing keys succeed).
    An outcome is an exception to raise or None for an empty result."""
    calls = []

    @activity.defn(name="search_recent")
    async def search_recent(input: SearchRecentInput) -> SearchRecentOutput:
        calls.append(input.idempotency_key)
        outcome = script.get(len(calls) - 1)
        if outcome is not None:
            raise outcome() if callable(outcome) else outcome
        return SearchRecentOutput(posts=[], newest_id=str(5000 + len(calls)), cost_usd=0.0)

    return search_recent, calls


def _patch_ids(history) -> set:
    """The patch ids recorded in a history's patch markers."""
    ids = set()
    for event in history.events:
        if event.HasField("marker_recorded_event_attributes"):
            for payloads in event.marker_recorded_event_attributes.details.values():
                for payload in payloads.payloads:
                    data = json.loads(payload.data)
                    if isinstance(data, dict) and "id" in data:
                        ids.add(data["id"])
    return ids


async def _status(handle):
    return await handle.query("get_status")


async def _start(env, task_queue, workflow_id, make_topic_watch_input, **overrides):
    return await env.client.start_workflow(
        TopicWatchWorkflow.run,
        make_topic_watch_input(**overrides),
        id=workflow_id,
        task_queue=task_queue,
    )


TRANSIENT_ACTIVITY_ERRORS = [
    pytest.param(lambda: httpx.ConnectError("[Errno 8] nodename nor servname provided, or not known", request=_request()), id="connect-error"),
    pytest.param(lambda: httpx.ReadTimeout("timed out", request=_request()), id="read-timeout"),
    pytest.param(lambda: ApplicationError("X API rate limited", type="RateLimitError"), id="x-429"),
    pytest.param(lambda: ApplicationError("Server error '503'", 503, type=X_HTTP_STATUS_ERROR_TYPE), id="x-503"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("make_error", TRANSIENT_ACTIVITY_ERRORS)
async def test_a_transient_failure_is_recorded_and_the_next_poll_searches(make_topic_watch_input, make_error):
    search, calls = scripted_search({0: make_error, 1: make_error})
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(env.client, task_queue="transient", workflows=[TopicWatchWorkflow], activities=[search]):
            handle = await _start(env, "transient", "watch:test:transient", make_topic_watch_input, config=_config())

            await env.sleep(timedelta(minutes=10))
            first = await _status(handle)
            assert first["consecutive_search_failures"] == 1
            assert first["last_search_error"]
            assert first["last_search_error_at"]

            await env.sleep(timedelta(hours=1))
            assert (await _status(handle))["consecutive_search_failures"] == 2

            # the third poll succeeds: the count and the error are cleared
            await env.sleep(timedelta(hours=1))
            ok = await _status(handle)
            assert ok["consecutive_search_failures"] == 0
            assert ok["last_search_error"] is None and ok["last_search_error_at"] is None
            assert len(calls) == 3

            await handle.signal("stop")
            assert await handle.result() == "stopped"
            history = await handle.fetch_history()
            assert CONTINUE_ON_TRANSIENT_SEARCH_ERROR_PATCH_ID in _patch_ids(history)
            await Replayer(workflows=[TopicWatchWorkflow]).replay_workflow(history)


@pytest.mark.asyncio
async def test_the_live_failure_retries_its_attempts_then_continues(make_topic_watch_input):
    """As in the live watch on main: 3 attempts, each a DNS ConnectError
    (the default policy now makes 6, test_search_retry_policy.py)."""
    calls = []

    # every attempt of the first search fails, not just the first
    def failing_attempts():
        return httpx.ConnectError("[Errno 8] nodename nor servname provided, or not known", request=_request())

    @activity.defn(name="search_recent")
    async def search_recent(input: SearchRecentInput) -> SearchRecentOutput:
        calls.append(input.idempotency_key)
        if input.idempotency_key.endswith(":0"):
            raise failing_attempts()
        return SearchRecentOutput(posts=[], newest_id="5001", cost_usd=0.0)

    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(env.client, task_queue="live-shape", workflows=[TopicWatchWorkflow], activities=[search_recent]):
            handle = await _start(
                env, "live-shape", "watch:test:live_shape", make_topic_watch_input,
                config=_config(search_max_attempts=3),
            )
            await env.sleep(timedelta(minutes=10))
            status = await _status(handle)
            assert calls == ["test:reliability:0"] * 3
            assert status["consecutive_search_failures"] == 1
            assert status["last_search_error"].startswith("ConnectError: [Errno 8]")

            await env.sleep(timedelta(hours=1))
            assert calls[-1] == "test:reliability:1"
            assert (await _status(handle))["consecutive_search_failures"] == 0
            await handle.signal("stop")
            assert await handle.result() == "stopped"


@pytest.mark.asyncio
async def test_an_activity_timeout_is_transient(make_topic_watch_input):
    attempts = []

    @activity.defn(name="search_recent")
    async def slow_then_ok(input: SearchRecentInput) -> SearchRecentOutput:
        attempts.append(input.idempotency_key)
        if len(attempts) == 1:
            await asyncio.sleep(3)
        return SearchRecentOutput(posts=[], newest_id="5001", cost_usd=0.0)

    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(env.client, task_queue="timeout", workflows=[TopicWatchWorkflow], activities=[slow_then_ok]):
            handle = await _start(
                env, "timeout", "watch:test:timeout", make_topic_watch_input,
                config=_config(activity_timeout_medium_sec=1),
            )
            await env.sleep(timedelta(minutes=10))
            status = await _status(handle)
            assert status["consecutive_search_failures"] == 1
            assert status["last_search_error"].startswith("Timeout (START_TO_CLOSE)")
            await handle.signal("stop")
            assert await handle.result() == "stopped"


PERMANENT_ACTIVITY_ERRORS = [
    pytest.param(lambda: ApplicationError("Client error '400'", 400, type=X_HTTP_STATUS_ERROR_TYPE), id="x-400"),
    pytest.param(lambda: ApplicationError("Client error '401'", 401, type=X_HTTP_STATUS_ERROR_TYPE), id="x-401"),
    pytest.param(lambda: ApplicationError("Client error '403'", 403, type=X_HTTP_STATUS_ERROR_TYPE), id="x-403"),
    pytest.param(lambda: httpx.UnsupportedProtocol("bad scheme", request=_request()), id="unsupported-protocol"),
    pytest.param(lambda: ValueError("something nobody classified"), id="unclassified"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("make_error", PERMANENT_ACTIVITY_ERRORS)
async def test_a_permanent_or_unclassified_failure_still_fails_the_watch(make_topic_watch_input, make_error):
    search, calls = scripted_search({0: make_error})
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(env.client, task_queue="permanent", workflows=[TopicWatchWorkflow], activities=[search]):
            handle = await _start(env, "permanent", "watch:test:permanent", make_topic_watch_input, config=_config())
            with pytest.raises(WorkflowFailureError) as excinfo:
                await handle.result()
            assert isinstance(excinfo.value.cause, ActivityError)
            assert len(calls) == 1
            history = await handle.fetch_history()
            # the patch is consulted only for a transient error
            assert CONTINUE_ON_TRANSIENT_SEARCH_ERROR_PATCH_ID not in _patch_ids(history)


@pytest.mark.asyncio
async def test_a_failure_after_transient_ones_still_fails_the_watch(make_topic_watch_input):
    connect = lambda: httpx.ConnectError("down", request=_request())
    search, calls = scripted_search({0: connect, 1: ApplicationError("Client error '401'", 401, type=X_HTTP_STATUS_ERROR_TYPE)})
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(env.client, task_queue="mixed", workflows=[TopicWatchWorkflow], activities=[search]):
            handle = await _start(env, "mixed", "watch:test:mixed", make_topic_watch_input, config=_config())
            with pytest.raises(WorkflowFailureError):
                await handle.result()
            assert len(calls) == 2


@pytest.mark.asyncio
async def test_a_budget_pause_leaves_the_failure_count_alone(make_topic_watch_input):
    connect = lambda: httpx.ConnectError("down", request=_request())
    search, calls = scripted_search({0: connect, 1: lambda: BudgetExceeded("Budget kill switch enabled in database")})
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(env.client, task_queue="budget", workflows=[TopicWatchWorkflow], activities=[search]):
            handle = await _start(env, "budget", "watch:test:budget", make_topic_watch_input, config=_config())
            await env.sleep(timedelta(minutes=10))
            assert (await _status(handle))["budget_paused_at"] is None
            await env.sleep(timedelta(hours=1))
            assert len(calls) == 2
            paused = await _status(handle)
            assert paused["consecutive_search_failures"] == 1
            # Codex review round 3: a budget pause is shown, not counted
            assert paused["budget_paused_at"]
            # round 4: with its reason (a cap resets, the kill switch does not)
            assert paused["budget_pause_reason"] == "BudgetExceeded: Budget kill switch enabled in database"

            # the next search succeeds: both are cleared
            await env.sleep(timedelta(hours=1))
            ok = await _status(handle)
            assert ok["consecutive_search_failures"] == 0 and ok["budget_paused_at"] is None
            assert ok["budget_pause_reason"] is None
            await handle.signal("stop")
            assert await handle.result() == "stopped"


@pytest.mark.asyncio
async def test_the_failure_count_survives_continue_as_new(make_topic_watch_input):
    connect = lambda: httpx.ConnectError("down", request=_request())
    # the first run's search fails, then the budget pauses it; Continue-As-New
    # after 2; the next run's first search fails too, then one succeeds
    search, calls = scripted_search({0: connect, 1: lambda: BudgetExceeded("cap"), 2: connect})
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(env.client, task_queue="can", workflows=[TopicWatchWorkflow], activities=[search]):
            first_run = await _start(
                env, "can", "watch:test:can", make_topic_watch_input,
                config=_config(), continue_as_new_after=2,
            )
            await env.sleep(timedelta(hours=2, minutes=10))
            latest = env.client.get_workflow_handle("watch:test:can")
            assert len(calls) == 3
            assert (await latest.describe()).run_id != first_run.result_run_id
            status = await _status(latest)
            # iteration 1's budget pause did not reset or add to the count
            assert status["consecutive_search_failures"] == 2
            assert status["last_search_error"] == "ConnectError: down"
            assert status["budget_paused_at"]  # carried from the first run
            assert status["iteration"] == 0

            # the input the new run was started with carries the count
            history = await latest.fetch_history()
            started = history.events[0].workflow_execution_started_event_attributes
            carried = json.loads(started.input.payloads[0].data)
            assert carried["consecutive_search_failures"] == 1
            assert carried["last_search_error"] == "ConnectError: down"
            assert carried["last_search_error_at"]
            assert carried["budget_paused_at"]
            assert carried["budget_pause_reason"] == "BudgetExceeded: cap"

            await env.sleep(timedelta(hours=1))
            ok = await _status(latest)
            assert ok["consecutive_search_failures"] == 0 and ok["budget_paused_at"] is None
            await latest.signal("stop")
            assert await latest.result() == "stopped"
            await Replayer(workflows=[TopicWatchWorkflow]).replay_workflow(await latest.fetch_history())


# ---------- replay: histories recorded on main d32b268 ----------

# Recorded on main d32b268 with a scripted search activity (synthetic data;
# identities and stack traces scrubbed). "transient_failed": the first
# search succeeds, the second fails 3 times with ConnectError ([Errno 8],
# as the live watch's did) and the watch fails. "in_flight": two searches
# succeed and the watch sleeps, as the running watches do.
TRANSIENT_FAILED = ("topic_watch_history_main_d32b268_transient_failed.json",
                    "watch:test:reliability_main_d32b268_transient_failed")
IN_FLIGHT = ("topic_watch_history_main_d32b268_in_flight.json", "watch:test:reliability_main_d32b268_in_flight")


def _history(fixture, workflow_id):
    return WorkflowHistory.from_json(workflow_id, (FIXTURES / fixture).read_text())


@pytest.mark.asyncio
@pytest.mark.parametrize("fixture,workflow_id", [TRANSIENT_FAILED, IN_FLIGHT])
async def test_watches_recorded_before_the_patch_replay(fixture, workflow_id):
    await Replayer(workflows=[TopicWatchWorkflow, ReviewWorkflow]).replay_workflow(_history(fixture, workflow_id))


def _force_patch(monkeypatch):
    from temporalio import workflow as temporal_workflow
    from backend.workflows import topic_watch as topic_watch_module

    real_patched = temporal_workflow.patched
    monkeypatch.setattr(
        topic_watch_module.workflow, "patched",
        lambda patch_id: True if patch_id == CONTINUE_ON_TRANSIENT_SEARCH_ERROR_PATCH_ID else real_patched(patch_id),
    )


@pytest.mark.asyncio
async def test_control_forcing_the_patch_continues_where_main_failed(monkeypatch):
    """Positive control: with the patch forced (as an unguarded change
    would), the watch that failed on main schedules its next poll's timer
    instead of failing, so the replay breaks. This is the path the live
    watch would have taken, and it shows the replay above tests the guard."""
    _force_patch(monkeypatch)
    result = await Replayer(
        workflows=[TopicWatchWorkflow], workflow_runner=UnsandboxedWorkflowRunner()
    ).replay_workflow(_history(*TRANSIENT_FAILED), raise_on_replay_failure=False)
    assert result.replay_failure is not None
    failure = f"{type(result.replay_failure).__name__} {result.replay_failure}"
    assert "nondetermin" in failure.lower()
    assert "timer" in failure.lower()


@pytest.mark.asyncio
async def test_control_forcing_the_patch_leaves_a_healthy_watch_alone(monkeypatch):
    """The patch is consulted only on a transient error, so a history
    without one replays even with the patch forced."""
    _force_patch(monkeypatch)
    await Replayer(
        workflows=[TopicWatchWorkflow], workflow_runner=UnsandboxedWorkflowRunner()
    ).replay_workflow(_history(*IN_FLIGHT))


def test_the_recorded_failure_has_the_live_shape():
    """Control: the fixture failed on main the way the live watch did."""
    data = (FIXTURES / TRANSIENT_FAILED[0]).read_text()
    assert _patch_ids(_history(*TRANSIENT_FAILED)) == set()
    events = json.loads(data)["events"]
    assert events[-1]["eventType"] == "EVENT_TYPE_WORKFLOW_EXECUTION_FAILED"
    cause = events[-1]["workflowExecutionFailedEventAttributes"]["failure"]["cause"]
    assert cause["applicationFailureInfo"]["type"] == "ConnectError"
    assert "[Errno 8]" in cause["message"]
    started = events[0]["workflowExecutionStartedEventAttributes"]["input"]["payloads"][0]["data"]
    assert "consecutive_search_failures" not in json.loads(base64.b64decode(started))


# ---------- the activity reports X's status ----------

@pytest.mark.asyncio
@pytest.mark.parametrize("status,transient", [(400, False), (401, False), (403, False), (408, True), (429, True), (500, True), (503, True)])
async def test_the_activity_reports_x_status_for_the_watch(monkeypatch, status, transient):
    """An X error status reaches the workflow with its status (the SDK
    alone reports only the class name, HTTPStatusError)."""
    from temporalio.testing import ActivityEnvironment
    from backend.activities.x_activities import XActivities
    from backend.adapters.http_x_client import HttpXClient

    def handler(request):
        return httpx.Response(status, json={"title": "synthetic"}, headers={"Retry-After": "1"}, request=request)

    client = HttpXClient("synthetic-token")
    client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    activities = XActivities(client)
    with pytest.raises(ApplicationError) as excinfo:
        await ActivityEnvironment().run(
            activities.search_recent, SearchRecentInput(query="synthetic", max_results=10, idempotency_key="k")
        )
    error = excinfo.value
    # retried within the poll only when transient, and never on a rate
    # limit (test_search_retry_policy.py)
    assert error.non_retryable is (not transient or status == 429)
    if status != 429:
        assert error.type == X_HTTP_STATUS_ERROR_TYPE and error.details == (status,)
        assert isinstance(error.__cause__, httpx.HTTPStatusError)
    else:
        assert error.type == "RateLimitError"
    assert is_transient_search_error(_activity_error(error)) is transient


# ---------- GET /api/watches ----------

NOW = datetime(2026, 12, 2, 17, 0, tzinfo=timezone.utc)
RUNNING, FAILED, COMPLETED, CONTINUED = (
    WorkflowExecutionStatus.RUNNING,
    WorkflowExecutionStatus.FAILED,
    WorkflowExecutionStatus.COMPLETED,
    WorkflowExecutionStatus.CONTINUED_AS_NEW,
)


def _execution(workflow_id, run_id, status, started, closed=None):
    return SimpleNamespace(id=workflow_id, run_id=run_id, status=status, start_time=started, close_time=closed)


class FakeTemporal:
    """list_workflows over `executions` (in no particular order, as
    visibility may return them) and get_status answers keyed by run id."""

    def __init__(self, executions, statuses):
        self.executions, self.statuses = executions, statuses
        self.queries = []

    def list_workflows(self, query=None, *, page_size=1000, next_page_token=None, rpc_metadata={}, rpc_timeout=None):
        self.queries.append(query)

        async def rows_iter():
            for row in self.executions:
                yield row

        return rows_iter()

    def get_workflow_handle(self, workflow_id, run_id=None):
        answer = self.statuses[run_id]

        async def query(name):
            assert name == "get_status"
            if isinstance(answer, Exception):
                raise answer
            if answer == "hang":
                await asyncio.sleep(60)
            return answer

        return SimpleNamespace(query=query)


def test_the_fake_lists_workflows_as_the_sdk_client_does():
    """The API calls list_workflows with the SDK's own parameters (an
    earlier draft passed `limit`, which temporalio 1.7 does not take)."""
    import inspect
    from temporalio.client import Client

    real = inspect.signature(Client.list_workflows)
    fake = inspect.signature(FakeTemporal.list_workflows)
    assert list(real.parameters) == list(fake.parameters)
    assert [p.kind for p in real.parameters.values()] == [p.kind for p in fake.parameters.values()]


def _status_answer(failures, error=None, budget_paused_at=None):
    return {
        "iteration": 4, "poll_interval_hours": 3, "consecutive_search_failures": failures,
        "last_search_error": error, "last_search_error_at": "2026-12-02T16:36:19+00:00" if error else None,
        "budget_paused_at": budget_paused_at,
        "budget_pause_reason": "BudgetExceeded: Would exceed daily read cap" if budget_paused_at else None,
        "stop_requested": False,
    }


@pytest.fixture
def watches_http(monkeypatch):
    def _make(fake):
        monkeypatch.setattr(api, "temporal_client", fake)
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=api.app), base_url="http://localhost:8000")
    return _make


async def _list(watches_http, fake):
    async with watches_http(fake) as http:
        response = await http.get("/api/watches")
    assert response.status_code == 200
    body = response.json()
    by_id = {}
    for watch in body["watches"]:
        by_id.setdefault(watch["workflow_id"], []).append(watch)
    return body, by_id


@pytest.mark.asyncio
async def test_the_watch_list_flags_repeated_failures_and_lists_failed_watches(watches_http, monkeypatch):
    monkeypatch.setattr(api, "WATCH_STATUS_QUERY_TIMEOUT_SEC", 0.05)
    day = NOW - timedelta(days=1)
    fake = FakeTemporal(
        executions=[
            _execution("watch:acct:healthy", "r1", RUNNING, day),
            _execution("watch:acct:healthy", "r1-old", CONTINUED, day - timedelta(days=3), day),
            _execution("watch:acct:flaky", "r2", RUNNING, day),
            _execution("watch:acct:failing: with colon", "r3", RUNNING, day),
            _execution("watch:acct:no-worker", "r4", RUNNING, day),
            # failed, then restarted: listed once, as running
            _execution("watch:acct:restarted", "r5", RUNNING, NOW - timedelta(minutes=30)),
            _execution("watch:acct:restarted", "f2", FAILED, day, NOW - timedelta(hours=1)),
            # failed twice: listed once, with the newest failure
            _execution("watch:acct:dead", "f0", FAILED, day - timedelta(days=2), NOW - timedelta(days=2)),
            _execution("watch:acct:dead", "f1", FAILED, day, NOW - timedelta(hours=3)),
            # stopped by its owner: not listed
            _execution("watch:acct:stopped", "c1", COMPLETED, day, NOW - timedelta(hours=2)),
        ],
        statuses={
            "r1": _status_answer(0, budget_paused_at="2026-12-02T15:00:00+00:00"),
            "r2": _status_answer(SEARCH_FAILURE_WARNING_THRESHOLD - 1, "ConnectError: down"),
            "r3": _status_answer(SEARCH_FAILURE_WARNING_THRESHOLD, "ConnectError: down"),
            "r4": "hang",
            "r5": RuntimeError("unknown queryType get_status"),
        },
    )
    body, by_id = await _list(watches_http, fake)
    assert body["search_failure_warning_threshold"] == SEARCH_FAILURE_WARNING_THRESHOLD

    flagged = by_id["watch:acct:failing: with colon"][0]
    assert flagged["search_warning"] is True
    assert (flagged["account"], flagged["topic"]) == ("acct", "failing: with colon")
    assert by_id["watch:acct:flaky"][0]["search_warning"] is False
    assert [w["state"] for w in by_id["watch:acct:healthy"]] == ["running"]
    assert by_id["watch:acct:healthy"][0]["status"]["consecutive_search_failures"] == 0
    assert by_id["watch:acct:healthy"][0]["budget_paused"] is True
    assert by_id["watch:acct:flaky"][0]["budget_paused"] is False
    assert by_id["watch:acct:dead"][0]["budget_paused"] is False
    assert "did not answer" in by_id["watch:acct:no-worker"][0]["status_error"]
    assert by_id["watch:acct:no-worker"][0]["status"] is None
    assert [w["state"] for w in by_id["watch:acct:restarted"]] == ["running"]
    assert "could not be read" in by_id["watch:acct:restarted"][0]["status_error"]
    dead = by_id["watch:acct:dead"]
    assert len(dead) == 1 and dead[0]["state"] == "failed"
    assert dead[0]["closed_at"] == (NOW - timedelta(hours=3)).isoformat()
    assert "watch:acct:stopped" not in by_id
    # failed first, then flagged, then the rest
    order = [w["workflow_id"] for w in body["watches"]]
    assert order[:2] == ["watch:acct:dead", "watch:acct:failing: with colon"]
    # one query: TopicWatch runs, running or closed in a bounded window
    assert len(fake.queries) == 1
    assert 'WorkflowType="TopicWatch"' in fake.queries[0] and "CloseTime >" in fake.queries[0]


@pytest.mark.asyncio
async def test_a_failure_restarted_then_stopped_is_not_listed(watches_http):
    """Codex review round 1: a failure followed by a restart that the owner
    later stopped is not shown as a failed watch."""
    day = NOW - timedelta(days=1)
    fake = FakeTemporal(
        executions=[
            _execution("watch:acct:topic", "f1", FAILED, day - timedelta(days=1), day),
            _execution("watch:acct:topic", "c1", COMPLETED, day + timedelta(hours=1), NOW - timedelta(hours=1)),
        ],
        statuses={},
    )
    body, _ = await _list(watches_http, fake)
    assert body["watches"] == []


@pytest.mark.asyncio
async def test_a_failure_after_a_stopped_run_is_listed(watches_http):
    day = NOW - timedelta(days=1)
    fake = FakeTemporal(
        executions=[
            _execution("watch:acct:topic", "f1", FAILED, day + timedelta(hours=1), NOW - timedelta(hours=1)),
            _execution("watch:acct:topic", "c1", COMPLETED, day - timedelta(days=1), day),
        ],
        statuses={},
    )
    _, by_id = await _list(watches_http, fake)
    assert [w["state"] for w in by_id["watch:acct:topic"]] == ["failed"]


async def _wait_for(predicate, timeout=20.0):
    """Visibility is eventually consistent: poll until `predicate()` holds."""
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        result = await predicate()
        if result:
            return result
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("visibility did not catch up")
        await asyncio.sleep(0.2)


@pytest.mark.asyncio
async def test_the_watch_list_against_a_real_visibility_store(make_topic_watch_input, watches_http, monkeypatch):
    """Codex review round 2: the fake above returns every row whatever the
    query and has no pages. Here a local Temporal dev server (in memory, its
    own port; the CLI on PATH if there is one, otherwise the SDK downloads
    it) answers the API's real query, two rows per page:
    - a watch that failed, was restarted and then stopped is not listed;
    - a watch whose only run failed is listed as failed;
    - three running watches (more than one page) are all listed."""
    import shutil
    import uuid

    monkeypatch.setattr(api, "WATCH_LIST_PAGE_SIZE", 2)
    prefix = f"watch:acct:{uuid.uuid4().hex[:8]}"

    @activity.defn(name="search_recent")
    async def search(input: SearchRecentInput) -> SearchRecentOutput:
        # the topic is in the key: "... fails" topics fail, "fails again" does not
        if "fails" in input.idempotency_key and "again" not in input.idempotency_key:
            raise ApplicationError("Client error '401'", 401, type=X_HTTP_STATUS_ERROR_TYPE)
        return SearchRecentOutput(posts=[], newest_id="5001", cost_usd=0.0)

    async with await WorkflowEnvironment.start_local(dev_server_existing_path=shutil.which("temporal")) as env:
        async with Worker(env.client, task_queue="visibility", workflows=[TopicWatchWorkflow], activities=[search]):
            async def run(topic, **overrides):
                return await env.client.start_workflow(
                    TopicWatchWorkflow.run, make_topic_watch_input(topic=topic, config=_config(), **overrides),
                    id=f"{prefix}:{topic}", task_queue="visibility",
                )

            # failed, then restarted (the restart's search succeeds), then stopped
            first = await run("fails")
            with pytest.raises(WorkflowFailureError):
                await first.result()
            # same workflow id; its topic (and so its search key) differs
            again = await env.client.start_workflow(
                TopicWatchWorkflow.run, make_topic_watch_input(topic="fails again", config=_config()),
                id=f"{prefix}:fails", task_queue="visibility",
            )
            await again.signal("stop")
            assert await again.result() == "stopped"
            # failed and not restarted
            dead = await run("dead fails")
            with pytest.raises(WorkflowFailureError):
                await dead.result()
            running = [await run(f"r{i}") for i in range(3)]

            async def listed():
                async with watches_http(env.client) as http:
                    body = (await http.get("/api/watches")).json()
                ours = {w["workflow_id"]: w for w in body["watches"] if w["workflow_id"].startswith(prefix)}
                done = len([w for w in ours.values() if w["state"] == "running" and w["status"]]) == 3
                return ours if done and f"{prefix}:dead fails" in ours else None

            ours = await _wait_for(listed)
            assert f"{prefix}:fails" not in ours
            assert ours[f"{prefix}:dead fails"]["state"] == "failed"
            assert sorted(k for k, w in ours.items() if w["state"] == "running") == [f"{prefix}:r{i}" for i in range(3)]
            for handle in running:
                await handle.signal("stop")


@pytest.mark.asyncio
async def test_the_watch_list_without_temporal_is_a_server_error(watches_http):
    async with watches_http(None) as http:
        response = await http.get("/api/watches")
    assert response.status_code == 500
    assert response.json()["code"] == "server_error"


@pytest.mark.asyncio
async def test_the_watch_list_answers_a_listing_failure_with_a_code(watches_http):
    class Broken(FakeTemporal):
        def list_workflows(self, query=None, *, page_size=1000, next_page_token=None, rpc_metadata={}, rpc_timeout=None):
            raise RuntimeError("visibility unavailable")

    async with watches_http(Broken([], {})) as http:
        response = await http.get("/api/watches")
    assert response.status_code == 500
    assert response.json()["code"] == "server_error"


@pytest.mark.asyncio
async def test_a_real_watch_answers_get_status_before_its_first_search(make_topic_watch_input):
    """The query the API sends works on a running watch from its start."""
    gate = asyncio.Event()

    @activity.defn(name="search_recent")
    async def blocked(input: SearchRecentInput) -> SearchRecentOutput:
        await gate.wait()
        return SearchRecentOutput(posts=[], newest_id="5001", cost_usd=0.0)

    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(env.client, task_queue="status", workflows=[TopicWatchWorkflow], activities=[blocked]):
            handle = await _start(env, "status", "watch:test:status", make_topic_watch_input, config=_config())
            status = await _status(handle)
            assert status["consecutive_search_failures"] == 0
            assert status["poll_interval_hours"] == 1
            gate.set()
            await handle.signal("stop")
            assert await handle.result() == "stopped"
