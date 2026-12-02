"""Which failed TopicWatch searches are transient.

A TopicWatch runs on a laptop that sleeps and changes networks, so a search
can fail because the network is briefly down. Such a failure must not end the
long-lived watch: it records the failure and searches again at its next poll.
Errors that retrying cannot fix (a revoked token, a malformed query) and
errors not classified here still fail the watch, so the owner sees them.

The classification reads the failure the `search_recent` activity reports:

- The Temporal SDK reports an exception that is not an ApplicationError as
  an ApplicationError whose `type` is the exception's class name, so an
  httpx connection error arrives as type "ConnectError", "ReadTimeout" and so
  on (the failed history of `watch:geediab:agent-babysitting`, 2026-12-02,
  shows "ConnectError").
- An X error status arrives as X_HTTP_STATUS_ERROR_TYPE with the status as
  its first detail (`search_recent` wraps httpx.HTTPStatusError, whose class
  name carries no status). A 429 arrives as "RateLimitError" from the HTTP
  adapter.
- An activity timeout arrives as temporalio's TimeoutError.

The same classes decide which failed attempts `search_recent` retries
within one poll (`retry_search_attempt` in backend/activities/x_activities.py):
it retries only the transient ones, except a rate limit, and no more than
SEARCH_MAX_BILLED_ATTEMPTS attempts that may have cost X reads.

Pure functions of the failure, so the workflow may call them on replay.
"""

from typing import Optional

from temporalio.exceptions import ActivityError, ApplicationError, TimeoutError

# The ApplicationError type `search_recent` raises for an X error status; the
# status is the error's first detail
X_HTTP_STATUS_ERROR_TYPE = "XHttpStatusError"

# The httpx.TransportError subclasses that mean the network or the
# connection failed (names as the SDK reports them). Retrying later can fix
# these. A test checks that every httpx.TransportError subclass is in this
# set or in NOT_TRANSIENT_TRANSPORT_ERROR_TYPES.
TRANSIENT_TRANSPORT_ERROR_TYPES = frozenset({
    "TransportError",
    "TimeoutException",
    "ConnectTimeout",
    "ReadTimeout",
    "WriteTimeout",
    "PoolTimeout",
    "NetworkError",
    "ConnectError",
    "ReadError",
    "WriteError",
    "CloseError",
    "ProtocolError",
    "RemoteProtocolError",
    "ProxyError",
})

# httpx.TransportError subclasses that mean our request or configuration is
# wrong: a retry cannot fix them, so they fail the watch
NOT_TRANSIENT_TRANSPORT_ERROR_TYPES = frozenset({
    "UnsupportedProtocol",
    "LocalProtocolError",
})

# The HTTP adapter's 429 (backend/adapters/http_x_client.py)
RATE_LIMIT_ERROR_TYPE = "RateLimitError"

# search_recent stops retrying once this many attempts of one search may
# have cost X reads (budget.count_possibly_billed_x_attempts). 3 is the
# attempt count before the search's longer retry policy, so the worst case
# a poll can reserve against the daily caps is unchanged: 3 × max_results
# reads. Attempts whose request never reached X (a DNS or connection
# failure) or that X refused (4xx) hold nothing and do not count.
SEARCH_MAX_BILLED_ATTEMPTS = 3

# The ApplicationError type search_recent raises when an attempt starts
# after SEARCH_MAX_BILLED_ATTEMPTS earlier attempts that may have cost X
# reads ended in a way the activity could not report itself (they timed
# out or the worker stopped). The watch treats it as transient: the next
# poll searches again.
SEARCH_RETRIES_STOPPED_TYPE = "SearchRetriesStopped"

# X statuses a later poll can succeed after: request timeout, rate limit and
# any server error. Other statuses (400 malformed query, 401/403 auth, 404)
# fail the watch.
TRANSIENT_X_STATUSES = frozenset({408, 429})

# After this many failed searches in a row, the review app warns the owner
SEARCH_FAILURE_WARNING_THRESHOLD = 3

# Longest error text a watch keeps (it goes into the watch's history through
# Continue-As-New, and onto the review app)
MAX_SEARCH_ERROR_CHARS = 300


def x_status_of(error: ApplicationError) -> Optional[int]:
    """The X status carried by an X_HTTP_STATUS_ERROR_TYPE error, or None."""
    if error.type != X_HTTP_STATUS_ERROR_TYPE or not error.details:
        return None
    status = error.details[0]
    return status if isinstance(status, int) and not isinstance(status, bool) else None


def is_transient_x_status(status: int) -> bool:
    return status in TRANSIENT_X_STATUSES or 500 <= status <= 599


def is_transient_search_error(error: BaseException) -> bool:
    """True when a failed `search_recent` call is worth trying again at the
    next poll: a network or connection error, an activity timeout, an X
    server error (5xx), 408 or 429. False for everything else, including
    a budget refusal (the watch has its own path for that) and any error
    this module does not know."""
    if not isinstance(error, ActivityError):
        return False
    cause = error.cause
    if isinstance(cause, TimeoutError):
        return True
    if not isinstance(cause, ApplicationError):
        return False
    if cause.type in TRANSIENT_TRANSPORT_ERROR_TYPES or cause.type in (
        RATE_LIMIT_ERROR_TYPE,
        SEARCH_RETRIES_STOPPED_TYPE,
    ):
        return True
    status = x_status_of(cause)
    return status is not None and is_transient_x_status(status)


def describe_search_error(error: BaseException) -> str:
    """A short description of a failed search for the review app, e.g.
    "ConnectError: [Errno 8] nodename nor servname provided, or not known"."""
    cause = error.cause if isinstance(error, ActivityError) and error.cause is not None else error
    if isinstance(cause, TimeoutError):
        kind = cause.type.name if cause.type is not None else "unknown"
        text = f"Timeout ({kind}): {cause.message}"
    elif isinstance(cause, ApplicationError):
        text = f"{cause.type or 'ApplicationError'}: {cause.message}"
    else:
        text = f"{type(cause).__name__}: {cause}"
    text = " ".join(text.split())
    if len(text) > MAX_SEARCH_ERROR_CHARS:
        text = text[: MAX_SEARCH_ERROR_CHARS - 1] + "…"
    return text
